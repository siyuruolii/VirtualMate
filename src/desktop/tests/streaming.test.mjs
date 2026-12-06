import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";
import { _electron as electron } from "playwright";
import { readTraces } from "./trace-helpers.mjs";

async function controlledModel() {
  const server = createServer();
  const connections = on(server, "connection");
  const sockets = new Set();
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("error", () => {});
    socket.once("close", () => sockets.delete(socket));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return {
    port: server.address().port,
    async accept() {
      const {
        value: [socket],
      } = await connections.next();
      const closed = once(socket, "close");
      const input = on(createInterface({ input: socket }), "line");
      const read = async () => JSON.parse((await input.next()).value[0]);
      const send = (event) => socket.write(JSON.stringify(event) + "\n");
      return {
        request: await read(),
        closed,
        read,
        async holdCancel() {
          send({ hold_cancel: true });
          assert.deepEqual(await read(), { hold_cancel_ack: true });
        },
        start: () => send({ type: "response_start", model: "controlled" }),
        text: (text) => send({ type: "text_delta", delta: text }),
        tool: (id, name = "get_local_time", args = {}) =>
          send({
            type: "tool_call",
            tool_call: {
              type: "tool_call",
              tool_call_id: id,
              name,
              arguments: args,
            },
          }),
        finish: (reason = "stop") =>
          send({
            type: "response_end",
            finish_reason: reason,
            message: { usage: { input_tokens: 12, output_tokens: 6 } },
          }),
        fail: () => send({ type: "error" }),
      };
    },
    async close() {
      await connections.return();
      for (const socket of sockets) socket.destroy();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

async function withDesktop(exercise, { workspace = false } = {}) {
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-stream-"));
  const model = await controlledModel();
  const environment = {
    ...process.env,
    VIRTUALMATE_MODEL_MODE: "fixture-controlled",
    VIRTUALMATE_MODEL_FIXTURE_PORT: String(model.port),
    VIRTUALMATE_DATA_DIR: dataDir,
  };
  delete environment.ELECTRON_RUN_AS_NODE;
  delete environment.OPENAI_API_KEY;
  delete environment.VIRTUALMATE_PROJECT_ROOT;
  let application;
  try {
    if (workspace) {
      environment.VIRTUALMATE_PROJECT_ROOT = dataDir;
      await mkdir(path.join(dataDir, ".virtualmate", "workspace"), {
        recursive: true,
      });
    }
    await exercise({
      model,
      dataDir,
      async launch() {
        application = await electron.launch({
          args:
            process.platform === "linux"
              ? ["--no-sandbox", "."]
              : ["--disable-gpu", "."],
          env: environment,
        });
        return application.firstWindow();
      },
      async close() {
        await application.close();
        application = undefined;
      },
    });
  } finally {
    await model.close();
    if (application) await application.close();
    await rm(dataDir, { recursive: true, force: true });
  }
}

async function createRole(page, name, soul) {
  await page.getByRole("button", { name: "创建角色", exact: true }).click();
  await page.getByLabel("角色名称").fill(name);
  await page.getByLabel("灵魂设定").fill(soul);
  await page
    .getByRole("button", { name: "创建角色", exact: true })
    .last()
    .click();
  await page
    .getByRole("navigation", { name: "角色" })
    .getByRole("button")
    .filter({ hasText: name })
    .waitFor();
}

async function selectRole(page, name) {
  await page
    .getByRole("navigation", { name: "角色" })
    .getByRole("button")
    .filter({ hasText: name })
    .click();
}

async function remember(page, text) {
  await page.getByRole("button", { name: "角色记忆" }).click();
  const input = page.getByLabel("记忆内容");
  await input.fill(text);
  await page.getByRole("button", { name: "添加记忆" }).click();
  await page
    .getByRole("list", { name: "已保存的记忆" })
    .getByText(text, { exact: true })
    .waitFor();
  await page.getByRole("button", { name: "去聊天" }).click();
}

async function send(page, text) {
  await page.getByLabel("消息", { exact: true }).fill(text);
  await page.getByRole("button", { name: "发送", exact: true }).click();
}

function call(page, method, params = {}) {
  return page.evaluate(
    ({ method, params }) => globalThis.window.virtualmate.call(method, params),
    { method, params },
  );
}

const settled = (page) =>
  page.locator(".message.assistant:not([data-streaming])");

test(
  "save a time call and its result as a pair, then continue after restart",
  { timeout: 60000 },
  async () => {
    await withDesktop(async ({ model, launch, close }) => {
      let page = await launch();
      await createRole(page, "小岚", "简短回答");
      await send(page, "现在几点？");
      const first = await model.accept();
      assert.deepEqual(
        first.request.tools.map((tool) => tool.name),
        [
          "get_local_time",
          "task_output",
          "task_stop",
          "search_memories",
          "search_history",
          "save_memory",
          "archive_memory",
          "list_dir",
          "glob",
          "read_file",
          "grep",
          "write_file",
          "edit_file",
          "delete_file",
          "web_search",
          "web_fetch",
          "spawn",
        ],
      );
      first.start();
      first.tool("clock");
      first.finish("tool_calls");
      const second = await model.accept();
      assert.deepEqual(
        second.request.messages.map((message) => message.role),
        ["user", "assistant", "tool"],
      );
      const result = second.request.messages[2];
      assert.equal(result.tool_call_id, "clock");
      assert.equal(result.is_error, false);
      assert.equal(result.metadata.iso_time, result.content[0].text);
      assert.match(
        result.content[0].text,
        /T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$/,
      );
      const results = page.locator(".message.tool details");
      await results.waitFor();
      assert.equal(await results.getAttribute("open"), null);
      await results.locator("summary").click();
      await results
        .getByText(result.content[0].text, { exact: true })
        .waitFor();
      await page.getByRole("button", { name: "停止", exact: true }).click();
      await second.closed;
      await page.getByRole("button", { name: "继续", exact: true }).waitFor();
      await close();

      page = await launch();
      await selectRole(page, "小岚");
      await page.getByRole("button", { name: "继续", exact: true }).click();
      const resumed = await model.accept();
      assert.deepEqual(resumed.request.messages, second.request.messages);
      resumed.start();
      resumed.text("已根据时间工具回答。");
      resumed.finish();
      await settled(page).getByText("已根据时间工具回答。").waitFor();
      assert.equal(await page.locator(".message.tool").count(), 1);
    });
  },
);

test(
  "run a workspace command and save its paired result",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model, dataDir }) => {
        const page = await launch();
        await page
          .getByRole("button", { name: "全局设置", exact: true })
          .click();
        const settingsSection = page.locator('section[aria-label="全局设置"]');
        await settingsSection.waitFor();
        await settingsSection.getByTestId("settings-tab-capabilities").click();
        await settingsSection.getByText("环境变量覆盖生效中").waitFor();
        await settingsSection
          .getByLabel("允许执行本机宿主命令（bash 总开关）")
          .check();
        await settingsSection
          .getByRole("button", { name: "保存设置", exact: true })
          .click();
        await settingsSection.waitFor({ state: "detached" });

        await createRole(page, "小岚", "简短回答");
        await send(page, "运行工作区命令");
        const first = await model.accept();
        const bash = first.request.tools.find((tool) => tool.name === "bash");
        assert.deepEqual(bash.parameters.required, ["cwd", "command"]);
        assert.ok(Object.hasOwn(bash.parameters.properties, "timeout"));
        assert.ok(Object.hasOwn(bash.parameters.properties, "background"));
        const commandText =
          process.platform === "win32"
            ? "Write-Output desktop-command"
            : "printf desktop-command";
        first.start();
        first.tool("command", "bash", {
          cwd: ".",
          command: commandText,
          timeout: 5,
          intent: "打印桌面命令输出",
        });
        first.finish("tool_calls");

        const approvalCard = page.locator('section[aria-label="工具执行审批"]');
        await approvalCard.waitFor();
        const rawParams = approvalCard.locator(".approval-raw-params");
        await rawParams.getByText(commandText, { exact: true }).waitFor();
        await rawParams
          .getByText(path.join(dataDir, ".virtualmate", "workspace"), {
            exact: false,
          })
          .waitFor();
        await approvalCard
          .locator(".approval-claimed-intent")
          .getByText("打印桌面命令输出")
          .waitFor();
        await approvalCard
          .getByRole("button", { name: "批准本次", exact: true })
          .click();

        const second = await model.accept();
        const result = second.request.messages[2];
        assert.equal(result.tool_call_id, "command");
        assert.equal(result.is_error, false);
        assert.match(result.content[0].text, /desktop-command/);
        assert.equal(result.metadata.termination, "exited");
        assert.equal(result.metadata.exit_code, 0);
        const [role] = await call(page, "roles.list");
        const history = await call(page, "messages.list", { role_id: role.id });
        assert.deepEqual(history[2].message, result);
        second.start();
        second.text("命令已完成。");
        second.finish();
        await settled(page).getByText("命令已完成。").waitFor();
        await page
          .locator(".message.tool details summary")
          .filter({ hasText: "打印桌面命令输出" })
          .waitFor();
      },
      { workspace: true },
    ),
);

test(
  "stream, stop while waiting, continue, and keep concurrent roles isolated",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model, dataDir }) => {
      const page = await launch();
      await createRole(page, "小岚", "温和");
      await remember(page, "小岚的记忆");
      await createRole(page, "阿衡", "务实");
      await remember(page, "阿衡的记忆");
      const [roleA, roleB] = await call(page, "roles.list");

      await selectRole(page, "小岚");
      await send(page, "小岚问题");
      const a = await model.accept();
      assert.match(a.request.instructions, /小岚的记忆/);
      assert.doesNotMatch(a.request.instructions, /阿衡/);
      assert.equal(
        (await call(page, "messages.list", { role_id: roleA.id }))[0].message
          .content[0].text,
        "小岚问题",
      );
      a.start();
      a.text("第一段");
      await page
        .locator("[data-streaming]")
        .getByText("第一段", { exact: true })
        .waitFor();
      a.text("第二段");
      await page
        .locator("[data-streaming]")
        .getByText("第一段第二段", { exact: true })
        .waitFor();
      await a.holdCancel();

      await selectRole(page, "阿衡");
      await send(page, "阿衡问题");
      const b = await model.accept();
      assert.match(b.request.instructions, /阿衡的记忆/);
      assert.doesNotMatch(JSON.stringify(b.request), /小岚|第一段/);
      b.start();
      b.text("阿衡独立输出");
      await page
        .locator("[data-streaming]")
        .getByText("阿衡独立输出")
        .waitFor();

      await selectRole(page, "小岚");
      await page.getByRole("button", { name: "停止", exact: true }).click();
      assert.deepEqual(await a.read(), { cancelled: true });
      await page.getByText("正在停止…", { exact: true }).waitFor();
      for (const method of ["chat.send", "chat.continue", "chat.retry"]) {
        await assert.rejects(
          call(page, method, {
            role_id: roleA.id,
            ...(method === "chat.send" ? { text: "重复" } : {}),
          }),
          /仍在回复/,
        );
      }
      a.text("迟到片段");
      await a.closed;
      await settled(page).getByText("第一段第二段", { exact: true }).waitFor();
      await settled(page).getByText("已中断").waitFor();
      const interrupted = (
        await call(page, "messages.list", { role_id: roleA.id })
      )[1].message;
      assert.equal(interrupted.finish_reason, "interrupted");
      assert.equal(interrupted.content[0].text, "第一段第二段");

      await page.getByRole("button", { name: "继续", exact: true }).click();
      const resumed = await model.accept();
      assert.equal(resumed.request.messages.length, 2);
      assert.equal(
        resumed.request.messages[1].message_id,
        interrupted.message_id,
      );
      assert.equal(resumed.request.messages[1].finish_reason, "interrupted");
      assert.match(resumed.request.messages[1].content[1].text, /中断/);
      resumed.fail();
      await page.getByRole("button", { name: "重试", exact: true }).click();
      const retry = await model.accept();
      assert.deepEqual(retry.request, resumed.request);
      retry.start();
      retry.text("继续后的回复");
      retry.finish();
      await settled(page).getByText("继续后的回复").waitFor();
      const history = await call(page, "messages.list", { role_id: roleA.id });
      assert.equal(history.length, 3);
      assert.deepEqual(history[1].message, interrupted);
      assert.notEqual(history[2].message.message_id, interrupted.message_id);
      assert.equal(history[2].message.model, "controlled");
      assert.deepEqual(history[2].message.usage, {
        input_tokens: 12,
        output_tokens: 6,
        cached_tokens: null,
      });

      await selectRole(page, "阿衡");
      await page
        .locator("[data-streaming]")
        .getByText("阿衡独立输出")
        .waitFor();
      b.text("完成");
      b.finish();
      await settled(page).getByText("阿衡独立输出完成").waitFor();
      assert.equal(
        (await call(page, "messages.list", { role_id: roleB.id })).length,
        2,
      );

      const traces = readTraces(dataDir);
      const cancelled = traces.find(
        (trace) =>
          trace.status === "cancelled" &&
          trace.spans.some((span) => span.status === "cancelled"),
      );
      assert.ok(cancelled);
      assert.equal(cancelled.stop_reason, "cancelled");
      assert.equal(JSON.parse(cancelled.memory_ids_json).length, 1);
      for (const trace of traces) {
        assert.equal(trace.content_captured, 0);
        for (const span of trace.spans) {
          assert.equal(span.payload_json, null);
        }
      }
      assert.doesNotMatch(
        JSON.stringify(traces),
        /小岚问题|阿衡问题|第一段|迟到片段/,
      );
    }),
);

test(
  "surface save failure, retry the original input and save partial content on quit",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close, model, dataDir }) => {
      let page = await launch();
      await createRole(page, "小岚", "温和");
      const [role] = await call(page, "roles.list");

      await send(page, "保存检查");
      const failedSave = await model.accept();
      failedSave.start();
      failedSave.text("会保存失败");
      await page.locator("[data-streaming]").getByText("会保存失败").waitFor();
      const database = new DatabaseSync(
        path.join(dataDir, "virtualmate-v9.sqlite3"),
      );
      try {
        database.exec("BEGIN IMMEDIATE");
        failedSave.finish();
        const alert = page.getByRole("alert");
        await alert
          .filter({ hasText: "助手回复保存失败，未写入聊天记录。" })
          .waitFor();
        assert.doesNotMatch(
          await alert.textContent(),
          /private storage detail/,
        );
        assert.equal(await settled(page).count(), 0);
        assert.equal(
          (await call(page, "messages.list", { role_id: role.id })).length,
          1,
        );
        database.exec("ROLLBACK");
      } finally {
        database.close();
      }

      await page.getByRole("button", { name: "重试", exact: true }).click();
      const retry = await model.accept();
      assert.deepEqual(retry.request, failedSave.request);
      retry.start();
      retry.text("退出时的部分回复");
      await page
        .locator("[data-streaming]")
        .getByText("退出时的部分回复")
        .waitFor();
      await close();
      await retry.closed;

      page = await launch();
      await settled(page).getByText("退出时的部分回复").waitFor();
      await settled(page).getByText("已中断").waitFor();
      const history = await call(page, "messages.list", { role_id: role.id });
      assert.deepEqual(
        history.map(({ message }) => message.role),
        ["user", "assistant"],
      );
      assert.equal(history[1].message.finish_reason, "interrupted");
      await page.getByRole("button", { name: "继续", exact: true }).waitFor();
    }),
);
