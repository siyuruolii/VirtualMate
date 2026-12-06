import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdir, mkdtemp, rm, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";
import { _electron as electron } from "playwright";
import { readTraces } from "./trace-helpers.mjs";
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
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-bgtask-"));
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
  "background bash approval mode, conditional status bar, output drawer, chat.stop isolation, task stop, wakeup without fake user bubble, and dismiss",
  { timeout: 90000 },
  () =>
    withDesktop(
      async ({ launch, model, workspaceDir }) => {
        const startedFlag = path.join(workspaceDir, "started.flag");
        const finishFlag = path.join(workspaceDir, "finish.flag");
        const scriptOne = path.join(workspaceDir, "bg-wait.mjs");
        await writeFile(
          scriptOne,
          [
            'import { existsSync, writeFileSync, writeSync } from "node:fs";',
            'writeSync(1, "BG_TAIL_READY\\n");',
            'writeFileSync("started.flag", "1");',
            "const deadline = Date.now() + 30000;",
            'while (!existsSync("finish.flag") && Date.now() < deadline) {',
            "  await new Promise((resolve) => setTimeout(resolve, 50));",
            "}",
            'if (existsSync("finish.flag")) {',
            '  writeSync(1, "BG_FINAL_DONE\\n");',
            "}",
          ].join("\n"),
          "utf8",
        );

        const startedTwoFlag = path.join(workspaceDir, "started2.flag");
        const scriptTwo = path.join(workspaceDir, "bg-stop.mjs");
        await writeFile(
          scriptTwo,
          [
            'import { writeFileSync, writeSync } from "node:fs";',
            'writeSync(1, "BG_STOP_READY\\n");',
            'writeFileSync("started2.flag", "1");',
            "await new Promise((resolve) => setTimeout(resolve, 30000));",
          ].join("\n"),
          "utf8",
        );

        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, { name: "小岚", soul: "冷静务实" });
        const [role] = await call(page, "roles.list");

        const taskBar = page.getByTestId("background-tasks-bar");
        await waitForCount(taskBar, 0);

        // 1. Send message -> background bash approval card shows execution mode
        await send(page, "启动后台检查任务");
        const first = await model.accept();
        first.start();
        first.tool("bg-1", "bash", {
          cwd: ".",
          command: nodeScriptCommand("bg-wait.mjs"),
          background: true,
          timeout: 60,
          intent: "后台运行检查脚本",
        });
        first.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();
        await card
          .locator(".approval-raw-params")
          .getByText("执行模式", { exact: true })
          .waitFor();
        await card
          .locator(".approval-raw-params")
          .getByText("后台异步（不阻塞对话）", { exact: true })
          .waitFor();

        await card
          .getByRole("button", { name: "批准本次", exact: true })
          .click();
        await waitForCount(card, 0);

        // 2. Background task starts -> conditional status bar appears; test chat.stop isolation while streaming
        const second = await model.accept();
        assert.equal(second.request.messages[2].is_error, false);
        assert.match(
          second.request.messages[2].content[0].text,
          /后台任务已启动/,
        );

        await taskBar.waitFor();
        await taskBar
          .getByTestId("background-task-status")
          .getByText("运行中", { exact: true })
          .waitFor();
        await waitForFile(startedFlag);

        await second.holdCancel();
        second.start();
        second.text("正在整理中…");
        await page
          .locator("[data-streaming]")
          .getByText("正在整理中…")
          .waitFor();

        const composerStop = page
          .locator(".composer")
          .getByRole("button", { name: "停止", exact: true });
        const taskStopBtn = taskBar.getByTestId("background-task-stop");
        assert.equal(await composerStop.isEnabled(), true);
        assert.equal(await taskStopBtn.isEnabled(), true);

        await composerStop.click();
        assert.deepEqual(await second.read(), { cancelled: true });
        second.finish("interrupted");

        await page
          .locator(".composer")
          .getByRole("button", { name: "继续", exact: true })
          .waitFor();

        // Background task MUST still be running after chat.stop
        await taskBar
          .getByTestId("background-task-status")
          .getByText("运行中", { exact: true })
          .waitFor();
        const tasksWhileRunning = await call(page, "tasks.list", {
          role_id: role.id,
        });
        assert.equal(tasksWhileRunning.length, 1);
        assert.equal(tasksWhileRunning[0].status, "running");

        // 3. Open "查看输出" drawer -> fetches live tail output on demand
        await taskBar.getByTestId("background-task-output-toggle").click();
        const drawer = taskBar.getByTestId("background-task-output-drawer");
        await drawer.waitFor();
        await drawer.getByText("BG_TAIL_READY", { exact: false }).waitFor();

        // 4. Let task finish -> wakeup reply arrives with ZERO fake user bubble
        await writeFile(finishFlag, "1", "utf8");
        const wakeup = await model.accept();
        assert.ok(
          wakeup.request.messages.some(
            (msg) =>
              msg.role === "system_event" &&
              JSON.stringify(msg.content).includes("system_event"),
          ),
        );

        wakeup.start();
        wakeup.text("后台检查已完成，结果正常。");
        wakeup.finish();

        await settled(page)
          .getByText("后台检查已完成，结果正常。", { exact: true })
          .waitFor();
        await waitForCount(page.locator(".message.user"), 1);

        await taskBar
          .getByTestId("background-task-status")
          .getByText("已完成", { exact: true })
          .waitFor();
        await drawer.getByText("BG_FINAL_DONE", { exact: false }).waitFor();
        await drawer.getByText("退出码：0", { exact: true }).waitFor();

        const screenshotDir = process.env.VIRTUALMATE_E2E_SCREENSHOT_DIR;
        if (screenshotDir) {
          await page.screenshot({
            path: path.join(screenshotDir, "background-tasks-bar.png"),
          });
        }

        // Dismiss terminal task -> conditional status bar disappears completely
        await taskBar.getByTestId("background-task-dismiss").click();
        await waitForCount(taskBar, 0);

        // 5. Start a second background task and stop it via task "停止" button while assistant reply is streaming
        await send(page, "再跑一个需要手动停止的任务");
        const third = await model.accept();
        third.start();
        third.tool("bg-2", "bash", {
          cwd: ".",
          command: nodeScriptCommand("bg-stop.mjs"),
          background: true,
          timeout: 60,
          intent: "测试手动停止后台任务",
        });
        third.finish("tool_calls");

        await card.waitFor();
        await card
          .getByRole("button", { name: "批准本次", exact: true })
          .click();
        await waitForCount(card, 0);

        const fourth = await model.accept();
        await waitForFile(startedTwoFlag);
        await taskBar.waitFor();
        await taskBar
          .getByTestId("background-task-status")
          .getByText("运行中", { exact: true })
          .waitFor();

        fourth.start();
        fourth.text("任务已启动，我先继续说明。");
        await page
          .locator("[data-streaming]")
          .getByText("任务已启动，我先继续说明。")
          .waitFor();

        // Task stop button stays active while assistant reply is streaming
        assert.equal(await taskStopBtn.isEnabled(), true);
        await taskStopBtn.click();
        await taskBar
          .getByTestId("background-task-status")
          .getByText("已停止", { exact: true })
          .waitFor();

        fourth.finish();
        await settled(page)
          .getByText("任务已启动，我先继续说明。", { exact: true })
          .waitFor();

        const tasksAfterStop = await call(page, "tasks.list", {
          role_id: role.id,
        });
        assert.equal(tasksAfterStop[0].status, "cancelled");

        await taskBar.getByTestId("background-task-dismiss").click();
        await waitForCount(taskBar, 0);
      },
      { workspace: true },
    ),
);

test(
  "cold restart marks stale running task as interrupted silently with zero auto-wakeup",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close, model, dataDir }) => {
      let page = await launch();
      await createRole(page, { name: "阿衡", soul: "沉着冷静" });
      const [role] = await call(page, "roles.list");

      await send(page, "你好");
      const first = await model.accept();
      first.start();
      first.text("你好，我在。");
      first.finish();
      await settled(page).getByText("你好，我在。", { exact: true }).waitFor();
      await close();

      // Seed a stale 'running' task and a non-restart-deliverable inbox event in virtualmate-v9.sqlite3
      const db = new DatabaseSync(path.join(dataDir, "virtualmate-v9.sqlite3"));
      const now = "2026-12-06T00:00:00+00:00";
      try {
        db.prepare(
          `INSERT INTO task_registry (
            id, role_id, kind, recovery_policy, status, summary,
            metadata_json, output_tail, output_truncated,
            created_at, started_at, ended_at, updated_at
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
        ).run(
          "stale-task-1",
          role.id,
          "bash",
          "ephemeral",
          "running",
          "后台命令：sleep 300",
          "{}",
          "partial line before crash\n",
          0,
          now,
          now,
          null,
          now,
        );
        db.prepare(
          `INSERT INTO inbox (
            id, role_id, source, kind, trust, dedupe_key, task_id,
            deliver_on_restart, status, payload_json, created_at
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
        ).run(
          "stale-inbox-1",
          role.id,
          "bash",
          "task_terminal",
          "workspace",
          "task:stale-task-1:terminal",
          "stale-task-1",
          0,
          "pending",
          JSON.stringify({ summary: "不应在重启后触发唤醒" }),
          now,
        );
      } finally {
        db.close();
      }

      const requestsBeforeRestart = model.requests.length;
      page = await launch();

      const taskBar = page.getByTestId("background-tasks-bar");
      await taskBar.waitFor();
      await taskBar
        .getByTestId("background-task-status")
        .getByText("已中断", { exact: true })
        .waitFor();
      await taskBar.getByText("后台命令：sleep 300", { exact: true }).waitFor();

      // Zero auto-wakeup model calls and zero extra chat bubbles
      assert.equal(model.requests.length, requestsBeforeRestart);
      await waitForCount(page.locator(".message.user"), 1);
      await waitForCount(settled(page), 1);

      const tasks = await call(page, "tasks.list", { role_id: role.id });
      assert.equal(tasks.length, 1);
      assert.equal(tasks[0].id, "stale-task-1");
      assert.equal(tasks[0].status, "interrupted");

      await taskBar.getByTestId("background-task-dismiss").click();
      await waitForCount(taskBar, 0);
    }),
);

test(
  "background spawn subagent pre-approval, BackgroundTasksBar kind badge, live progress/output, chat.stop isolation, and wakeup",
  { timeout: 90000 },
  () =>
    withDesktop(
      async ({ launch, model, dataDir, workspaceDir }) => {
        await mkdir(path.join(workspaceDir, "notes"), { recursive: true });
        await writeFile(
          path.join(workspaceDir, "notes", "info.txt"),
          "SUBAGENT_FACT=NOVA-42\n",
          "utf8",
        );

        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, { name: "小岚", soul: "冷静务实" });
        const [role] = await call(page, "roles.list");

        const taskBar = page.getByTestId("background-tasks-bar");
        await waitForCount(taskBar, 0);

        // 1. Trigger background spawn with general profile -> L3 pre-approval card with combo risk warning
        await send(page, "派后台子代理调研并核验工作区");
        const parentTurn1 = await model.accept();
        assert.equal(parentTurn1.request.tools.at(-1).name, "spawn");
        parentTurn1.start();
        parentTurn1.tool("spawn-bg-1", "spawn", {
          task: "后台盘点 notes/info.txt 并汇报事实代号",
          profile: "general",
          background: true,
          timeout: 120,
          intent: "后台调研工作区",
        });
        parentTurn1.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();
        await card
          .locator(".approval-summary")
          .getByText("在后台启动子代理（general，含本机命令权限）", {
            exact: false,
          })
          .waitFor();
        await card
          .locator(".approval-taint-warning")
          .getByText("高风险能力组合（general）", { exact: false })
          .waitFor();
        await card
          .locator(".approval-raw-params")
          .getByText("后台异步（不阻塞对话）", { exact: true })
          .waitFor();
        await card
          .locator(".approval-raw-params")
          .getByText("子代理配置", { exact: true })
          .waitFor();
        await card
          .locator(".approval-raw-params")
          .getByText("授予能力", { exact: true })
          .waitFor();

        await card
          .getByRole("button", { name: "批准本次", exact: true })
          .click();
        await waitForCount(card, 0);

        // 2. Parent round 2 and background subagent round 1 start concurrently -> classify by instructions
        const [connA, connB] = [await model.accept(), await model.accept()];
        const isParent = (conn) => conn.request.instructions.includes("小岚");
        const parentTurn2 = isParent(connA) ? connA : connB;
        const subTurn1 = isParent(connA) ? connB : connA;
        assert.ok(isParent(parentTurn2));
        assert.match(subTurn1.request.instructions, /专职上下文隔离的内部/);

        assert.equal(parentTurn2.request.messages[2].is_error, false);
        assert.match(
          parentTurn2.request.messages[2].content[0].text,
          /后台子代理已启动/,
        );

        await taskBar.waitFor();
        await taskBar
          .getByTestId("background-task-status")
          .getByText("运行中", { exact: true })
          .waitFor();
        await taskBar
          .getByTestId("background-task-kind")
          .getByText("后台子代理", { exact: true })
          .waitFor();
        await taskBar
          .getByText("后台子代理（general）：", { exact: false })
          .waitFor();

        // 3. Test chat.stop isolation while background subagent is waiting/running
        await parentTurn2.holdCancel();
        parentTurn2.start();
        parentTurn2.text("已经安排去查了");
        await page
          .locator("[data-streaming]")
          .getByText("已经安排去查了")
          .waitFor();

        await page
          .locator(".composer")
          .getByRole("button", { name: "停止", exact: true })
          .click();
        assert.deepEqual(await parentTurn2.read(), { cancelled: true });
        parentTurn2.finish("interrupted");
        await page
          .locator(".composer")
          .getByRole("button", { name: "继续", exact: true })
          .waitFor();

        const tasksWhileRunning = await call(page, "tasks.list", {
          role_id: role.id,
        });
        assert.equal(tasksWhileRunning.length, 1);
        assert.equal(tasksWhileRunning[0].kind, "subagent");
        assert.equal(tasksWhileRunning[0].status, "running");

        // 4. Drive subagent tool call (auto-allowed via approval_gate=None) & inspect live progress in drawer
        subTurn1.start();
        subTurn1.tool("sub-read-1", "read_file", {
          path: "notes/info.txt",
          intent: "读取信息文件",
        });
        subTurn1.finish("tool_calls");

        const subTurn2 = await model.accept();
        assert.doesNotMatch(subTurn2.request.instructions, /小岚/);
        assert.match(
          subTurn2.request.messages[2].content[0].text,
          /SUBAGENT_FACT=NOVA-42/,
        );

        await taskBar.getByTestId("background-task-output-toggle").click();
        const drawer = taskBar.getByTestId("background-task-output-drawer");
        await drawer.waitFor();
        await drawer.getByText("后台子代理", { exact: true }).waitFor();
        await drawer.getByText("第 1/24 轮", { exact: false }).waitFor();

        // 5. Complete subagent -> wakeup arrives with ZERO fake user bubble and independent trigger="subagent" trace
        subTurn2.start();
        subTurn2.text("后台调研结论：NOVA-42 已核实。");
        subTurn2.finish();

        const wakeup = await model.accept();
        assert.ok(wakeup.request.instructions.includes("小岚"));
        assert.ok(
          wakeup.request.messages.some(
            (msg) =>
              msg.role === "system_event" &&
              JSON.stringify(msg.content).includes("NOVA-42"),
          ),
        );
        wakeup.start();
        wakeup.text("后台子代理已经查明：NOVA-42 已核实。");
        wakeup.finish();

        await settled(page)
          .getByText("后台子代理已经查明：NOVA-42 已核实。", { exact: true })
          .waitFor();
        await waitForCount(page.locator(".message.user"), 1);

        await taskBar
          .getByTestId("background-task-status")
          .getByText("已完成", { exact: true })
          .waitFor();
        await drawer
          .getByText("后台调研结论：NOVA-42 已核实。", { exact: false })
          .waitFor();
        assert.equal(await drawer.getByText("退出码：").count(), 0);

        const traces = readTraces(dataDir);
        const subagentTrace = traces.find(
          (trace) => trace.trigger === "subagent",
        );
        assert.ok(subagentTrace);
        assert.equal(subagentTrace.status, "ok");
        assert.equal(subagentTrace.content_captured, 0);
        assert.equal(subagentTrace.attributes.profile, "general");

        await taskBar.getByTestId("background-task-dismiss").click();
        await waitForCount(taskBar, 0);
      },
      { workspace: true },
    ),
);
