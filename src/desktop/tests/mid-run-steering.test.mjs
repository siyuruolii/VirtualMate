import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { _electron as electron } from "playwright";
import { waitForCount } from "./ui-helpers.mjs";

async function controlledModel() {
  const server = createServer();
  const connections = on(server, "connection");
  const sockets = new Set();
  const requests = [];
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("error", () => {});
    socket.once("close", () => sockets.delete(socket));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return {
    port: server.address().port,
    requests,
    async accept() {
      const {
        value: [socket],
      } = await connections.next();
      const closed = once(socket, "close");
      const input = on(createInterface({ input: socket }), "line");
      const read = async () => JSON.parse((await input.next()).value[0]);
      const send = (event) => socket.write(JSON.stringify(event) + "\n");
      const request = await read();
      requests.push(request);
      return {
        request,
        closed,
        read,
        async holdCancel() {
          send({ hold_cancel: true });
          assert.deepEqual(await read(), { hold_cancel_ack: true });
        },
        start: () => send({ type: "response_start", model: "controlled" }),
        text: (text) => send({ type: "text_delta", delta: text }),
        tool: (id, name, args = {}) =>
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
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-steer-"));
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
    const workspaceDir = path.join(dataDir, ".virtualmate", "workspace");
    if (workspace) {
      environment.VIRTUALMATE_PROJECT_ROOT = dataDir;
      await mkdir(workspaceDir, { recursive: true });
    }
    await exercise({
      model,
      dataDir,
      workspaceDir,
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
        if (application) {
          await application.close();
          application = undefined;
        }
      },
    });
  } finally {
    await model.close();
    if (application) await application.close();
    await rm(dataDir, { recursive: true, force: true });
  }
}

async function enableHostCommandInSettings(page) {
  await page.getByRole("button", { name: "全局设置", exact: true }).click();
  const panel = page.locator('section[aria-label="全局设置"]');
  await panel.waitFor();
  await panel.getByTestId("settings-tab-capabilities").click();
  await panel.getByLabel("允许执行本机宿主命令（bash 总开关）").check();
  await panel.getByRole("button", { name: "保存设置", exact: true }).click();
  await panel.waitFor({ state: "detached" });
}

async function createRole(page, { name, soul }) {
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

async function waitForFile(filePath, timeoutMs = 10000) {
  const { stat } = await import("node:fs/promises");
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      await stat(filePath);
      return;
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  }
  await stat(filePath);
}

function nodeScriptCommand(scriptName) {
  return process.platform === "win32"
    ? `& "${process.execPath}" ${scriptName}`
    : `"${process.execPath}" ${scriptName}`;
}

const settled = (page) =>
  page.locator(".message.assistant:not([data-streaming])");

test(
  "mid-run queue via Enter and button executes queued messages in strict FIFO order",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model }) => {
      const page = await launch();
      await createRole(page, { name: "小岚", soul: "条理清晰" });

      await send(page, "第一条问题");
      const first = await model.accept();
      first.start();
      first.text("正在回复第一条…");
      await page
        .locator("[data-streaming]")
        .getByText("正在回复第一条…")
        .waitFor();

      // Composer textarea remains unlocked during active run; image upload is disabled
      const textarea = page.getByLabel("消息", { exact: true });
      assert.equal(await textarea.isDisabled(), false);
      assert.equal(
        await page.getByTestId("attach-image-btn").isDisabled(),
        true,
      );

      // Enqueue first item via Enter, second via 排队 button
      await textarea.fill("第二条排队");
      await textarea.press("Enter");

      const pendingBar = page.getByTestId("pending-inputs-bar");
      await pendingBar.waitFor();
      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (1)", { exact: true })
        .waitFor();

      await textarea.fill("第三条排队");
      await page.getByTestId("enqueue-queue-btn").click();
      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (2)", { exact: true })
        .waitFor();

      // Finish turn 1 -> turn 2 launches automatically with FIFO head ("第二条排队")
      first.finish();
      await settled(page)
        .getByText("正在回复第一条…", { exact: true })
        .waitFor();

      const second = await model.accept();
      assert.equal(
        second.request.messages.at(-1).content[0].text,
        "第二条排队",
      );
      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (1)", { exact: true })
        .waitFor();

      second.start();
      second.text("回复第二条。");
      second.finish();
      await settled(page).getByText("回复第二条。", { exact: true }).waitFor();

      // Turn 3 launches automatically with "第三条排队" and clears pending bar
      const third = await model.accept();
      assert.equal(third.request.messages.at(-1).content[0].text, "第三条排队");
      await waitForCount(pendingBar, 0);

      third.start();
      third.text("回复第三条。");
      third.finish();
      await settled(page).getByText("回复第三条。", { exact: true }).waitFor();
      await waitForCount(page.locator(".message.user"), 3);
    }),
);

test(
  "mid-run steer skips remaining tools in batch and preserves causal persistence order",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model, workspaceDir }) => {
        const startedFlag = path.join(workspaceDir, "t1.started");
        const releaseFlag = path.join(workspaceDir, "t1.release");
        const scriptPath = path.join(workspaceDir, "wait-step.mjs");
        await writeFile(
          scriptPath,
          [
            'import { existsSync, writeFileSync, writeSync } from "node:fs";',
            'writeFileSync("t1.started", "1");',
            "const deadline = Date.now() + 30000;",
            'while (!existsSync("t1.release") && Date.now() < deadline) {',
            "  await new Promise((resolve) => setTimeout(resolve, 50));",
            "}",
            'writeSync(1, "STEP1_OK\\n");',
          ].join("\n"),
          "utf8",
        );

        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, { name: "小岚", soul: "果断高效" });

        await send(page, "请执行两个步骤");
        const first = await model.accept();
        first.start();
        first.tool("t1", "bash", {
          cwd: ".",
          command: nodeScriptCommand("wait-step.mjs"),
          timeout: 60,
          intent: "执行步骤一",
        });
        first.tool("t2", "get_local_time", {});
        first.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();
        await card
          .getByRole("button", { name: "批准本次", exact: true })
          .click();
        await waitForCount(card, 0);

        // Wait until T1 is actively running before submitting steer
        await waitForFile(startedFlag);
        const textarea = page.getByLabel("消息", { exact: true });
        await textarea.fill("先别看时间，直接汇报步骤一");
        const steerShortcut =
          process.platform === "darwin" ? "Meta+Enter" : "Control+Enter";
        await textarea.press(steerShortcut);

        const pendingBar = page.getByTestId("pending-inputs-bar");
        await pendingBar.waitFor();
        await pendingBar.getByText("转向", { exact: true }).waitFor();

        // Release T1 -> T2 must be skipped and steered UserMessage must be placed after T1+T2
        await writeFile(releaseFlag, "1", "utf8");
        const second = await model.accept();
        await waitForCount(pendingBar, 0);

        const roles = second.request.messages.map((m) => m.role);
        assert.deepEqual(roles, ["user", "assistant", "tool", "tool", "user"]);
        const r1 = second.request.messages[2];
        const r2 = second.request.messages[3];
        const steeredUser = second.request.messages[4];

        assert.equal(r1.tool_call_id, "t1");
        assert.equal(r1.is_error, false);
        assert.match(r1.content[0].text, /STEP1_OK/);

        assert.equal(r2.tool_call_id, "t2");
        assert.equal(r2.is_error, true);
        assert.equal(r2.metadata.error_type, "interrupted");
        assert.equal(r2.metadata.steered, true);

        assert.equal(steeredUser.content[0].text, "先别看时间，直接汇报步骤一");

        second.start();
        second.text("已按转向跳过步骤二，步骤一输出 STEP1_OK。");
        second.finish();
        await settled(page)
          .getByText("已按转向跳过步骤二，步骤一输出 STEP1_OK。", {
            exact: true,
          })
          .waitFor();
      },
      { workspace: true },
    ),
);

test(
  "mid-run steer auto-rejects pending ApprovalCard without deadlocking",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model }) => {
        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, { name: "小岚", soul: "谨慎稳妥" });

        await send(page, "运行一下命令");
        const first = await model.accept();
        first.start();
        first.tool("cmd-1", "bash", {
          cwd: ".",
          command: "echo should_not_run",
          timeout: 30,
          intent: "测试审批自动拒绝",
        });
        first.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();

        // Trigger steer while ApprovalCard is pending
        await page
          .getByLabel("消息", { exact: true })
          .fill("取消运行命令，直接总结");
        await page.getByTestId("enqueue-steer-btn").click();
        await waitForCount(card, 0);

        const second = await model.accept();
        assert.deepEqual(
          second.request.messages.map((m) => m.role),
          ["user", "assistant", "tool", "user"],
        );
        const rejectedTool = second.request.messages[2];
        assert.equal(rejectedTool.is_error, true);
        assert.match(rejectedTool.content[0].text, /用户已发送转向消息/);
        assert.equal(
          second.request.messages[3].content[0].text,
          "取消运行命令，直接总结",
        );

        second.start();
        second.text("已取消命令执行并直接为你总结。");
        second.finish();
        await settled(page)
          .getByText("已取消命令执行并直接为你总结。", { exact: true })
          .waitFor();
      },
      { workspace: true },
    ),
);

test(
  "chat.stop pauses queued items, supports inline edit/mode-toggle/remove without clobbering draft, and resumes on 立即发送",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model }) => {
      const page = await launch();
      await createRole(page, { name: "小岚", soul: "细腻可靠" });

      await send(page, "第一轮长回复");
      const first = await model.accept();
      await first.holdCancel();
      first.start();
      first.text("正在生成较长内容…");
      await page
        .locator("[data-streaming]")
        .getByText("正在生成较长内容…")
        .waitFor();

      const textarea = page.getByLabel("消息", { exact: true });
      await textarea.fill("临时清理一");
      await page.getByTestId("enqueue-queue-btn").click();
      await textarea.fill("临时清理二");
      await page.getByTestId("enqueue-queue-btn").click();

      const pendingBar = page.getByTestId("pending-inputs-bar");
      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (2)", { exact: true })
        .waitFor();
      await pendingBar.getByTestId("pending-input-clear").click();
      await waitForCount(pendingBar, 0);

      await textarea.fill("待发消息甲");
      await page.getByTestId("enqueue-queue-btn").click();
      await textarea.fill("待发消息乙");
      await page.getByTestId("enqueue-queue-btn").click();

      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (2)", { exact: true })
        .waitFor();

      // Leave unsaved composer draft to ensure inline edit does not clobber it
      await textarea.fill("主输入框草稿");

      const requestsBeforeStop = model.requests.length;
      await page
        .locator(".composer")
        .getByRole("button", { name: "停止", exact: true })
        .click();
      assert.deepEqual(await first.read(), { cancelled: true });
      first.finish("interrupted");

      await pendingBar.getByTestId("pending-inputs-paused").waitFor();
      await pendingBar.getByTestId("pending-input-resume").waitFor();
      assert.equal(model.requests.length, requestsBeforeStop);

      const items = pendingBar.locator('[data-testid^="pending-input-item-"]');
      await waitForCount(items, 2);
      const idOne = (await items.nth(0).getAttribute("data-testid")).replace(
        "pending-input-item-",
        "",
      );
      const idTwo = (await items.nth(1).getAttribute("data-testid")).replace(
        "pending-input-item-",
        "",
      );

      // Inline edit item 1 without touching composer draft
      await pendingBar.getByTestId(`pending-input-edit-${idOne}`).click();
      const editInput = pendingBar.getByTestId(
        `pending-input-edit-input-${idOne}`,
      );
      await editInput.fill("待发消息甲-已更新");
      await pendingBar.getByTestId(`pending-input-edit-save-${idOne}`).click();
      await pendingBar
        .getByText("待发消息甲-已更新", { exact: true })
        .waitFor();
      assert.equal(await textarea.inputValue(), "主输入框草稿");

      // Toggle item 2 mode queue -> steer, then withdraw item 2
      await pendingBar.getByTestId(`pending-input-toggle-${idTwo}`).click();
      await pendingBar
        .getByTestId(`pending-input-mode-${idTwo}`)
        .getByText("转向", { exact: true })
        .waitFor();
      await pendingBar.getByTestId(`pending-input-remove-${idTwo}`).click();
      await pendingBar
        .getByTestId("pending-inputs-count")
        .getByText("待发消息 (1)", { exact: true })
        .waitFor();

      // Click 立即发送 -> resumes queue and launches turn 2
      await pendingBar.getByTestId("pending-input-resume").click();
      const resumed = await model.accept();
      await waitForCount(pendingBar, 0);
      assert.equal(
        resumed.request.messages.at(-1).content[0].text,
        "待发消息甲-已更新",
      );

      resumed.start();
      resumed.text("恢复发送成功。");
      resumed.finish();
      await settled(page)
        .getByText("恢复发送成功。", { exact: true })
        .waitFor();
      assert.equal(await textarea.inputValue(), "主输入框草稿");
    }),
);

test(
  "settings capabilities tab validates, saves, persists across restart, and clears max_model_requests",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close }) => {
      let page = await launch();

      await page.getByRole("button", { name: "全局设置", exact: true }).click();
      let panel = page.locator('section[aria-label="全局设置"]');
      await panel.waitFor();
      await panel.getByTestId("settings-tab-capabilities").click();

      const input = panel.getByTestId("max-model-requests-input");
      assert.equal(await input.inputValue(), "");

      // Invalid input shows inline error and blocks submit
      await input.fill("1001");
      await panel
        .getByRole("button", { name: "保存设置", exact: true })
        .click();
      await panel.getByTestId("max-model-requests-error").waitFor();

      // Valid integer persists
      await input.fill("12");
      await panel
        .getByRole("button", { name: "保存设置", exact: true })
        .click();
      await panel.waitFor({ state: "detached" });

      const afterSave = await call(page, "settings.get");
      assert.equal(afterSave.settings.max_model_requests, 12);

      // Restart Electron and verify persistence
      await close();
      page = await launch();
      await page.getByRole("button", { name: "全局设置", exact: true }).click();
      panel = page.locator('section[aria-label="全局设置"]');
      await panel.waitFor();
      await panel.getByTestId("settings-tab-capabilities").click();
      assert.equal(
        await panel.getByTestId("max-model-requests-input").inputValue(),
        "12",
      );

      // Clear back to empty -> null
      await panel.getByTestId("max-model-requests-input").fill("");
      await panel
        .getByRole("button", { name: "保存设置", exact: true })
        .click();
      await panel.waitFor({ state: "detached" });

      const afterClear = await call(page, "settings.get");
      assert.equal(afterClear.settings.max_model_requests, null);
    }),
);
