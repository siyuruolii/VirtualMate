import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdir, mkdtemp, realpath, rm } from "node:fs/promises";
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
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-perms-"));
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
          args: process.platform === "linux" ? ["--no-sandbox", "."] : ["."],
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

async function enableHostCommandInSettings(page, { defaultWorkspaceDir } = {}) {
  await page.getByRole("button", { name: "全局设置", exact: true }).click();
  const panel = page.locator('section[aria-label="全局设置"]');
  await panel.waitFor();
  if (defaultWorkspaceDir !== undefined) {
    await panel.getByLabel("全局默认工作区目录").fill(defaultWorkspaceDir);
  }
  await panel.getByLabel("允许执行本机宿主命令（bash 总开关）").check();
  await panel.getByRole("button", { name: "保存设置", exact: true }).click();
  await panel.waitFor({ state: "detached" });
}

async function createRole(
  page,
  { name, soul, preset, domains, workspaceDir } = {},
) {
  await page.getByRole("button", { name: "创建角色", exact: true }).click();
  await page.getByLabel("角色名称").fill(name);
  await page.getByLabel("灵魂设定").fill(soul);
  if (preset) {
    await page.getByLabel("能力预设").selectOption(preset);
  }
  if (domains) {
    for (const [label, checked] of Object.entries(domains)) {
      const box = page.getByLabel(label);
      if (checked) await box.check();
      else await box.uncheck();
    }
  }
  if (workspaceDir !== undefined) {
    await page.getByLabel("角色独立工作区目录（可选）").fill(workspaceDir);
  }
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

const echoCmd = (text) =>
  process.platform === "win32" ? `Write-Output ${text}` : `printf ${text}`;

test(
  "reject pending approval with reason so model adapts and tool intent renders",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model }) => {
        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, {
          name: "小岚",
          soul: "温和务实",
          preset: "developer",
        });

        await send(page, "尝试运行清理命令");
        const cmd = echoCmd("cleanup-action");
        const first = await model.accept();
        first.start();
        first.tool("cmd-reject", "bash", {
          cwd: ".",
          command: cmd,
          timeout: 5,
          intent: "执行环境清理",
        });
        first.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();
        await card.locator(".approval-raw-params").getByText(cmd).waitFor();
        await card
          .locator(".approval-claimed-intent")
          .getByText("执行环境清理")
          .waitFor();
        await card
          .getByLabel("拒绝理由（可选）")
          .fill("请改用只读工具检查，不要执行命令");
        await card.getByRole("button", { name: "拒绝", exact: true }).click();

        const second = await model.accept();
        const rejectedMsg = second.request.messages[2];
        assert.equal(rejectedMsg.is_error, true);
        assert.equal(rejectedMsg.metadata.error_type, "denied");
        assert.equal(rejectedMsg.metadata.approval_decision, "rejected");
        assert.match(
          rejectedMsg.content[0].text,
          /请改用只读工具检查，不要执行命令/,
        );

        second.start();
        second.text("明白，已取消命令执行。");
        second.finish();
        await settled(page).getByText("明白，已取消命令执行。").waitFor();
        await page
          .locator(".message.tool details summary")
          .filter({ hasText: "执行环境清理" })
          .waitFor();
      },
      { workspace: true },
    ),
);

test(
  "pending approval shows sidebar badge, isolates other role, and restores on switch back",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model }) => {
        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, {
          name: "小岚",
          soul: "开发搭档",
          preset: "developer",
        });
        await createRole(page, {
          name: "阿衡",
          soul: "安静陪伴",
          preset: "companion",
        });
        const [roleA] = await call(page, "roles.list");

        await selectRole(page, "小岚");
        await send(page, "请执行受控脚本");
        const cmd = echoCmd("bg-approved");
        const a1 = await model.accept();
        a1.start();
        a1.tool("cmd-bg", "bash", {
          cwd: ".",
          command: cmd,
          timeout: 5,
          intent: "后台运行脚本",
        });
        a1.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();
        const nav = page.getByRole("navigation", { name: "角色" });
        const roleAButton = nav.getByRole("button").filter({ hasText: "小岚" });
        await roleAButton
          .locator(".pending-badge")
          .getByText("待确认", { exact: true })
          .waitFor();

        // Switch to Role B while Role A waits in background
        await selectRole(page, "阿衡");
        await waitForCount(card, 0);
        await roleAButton
          .locator(".pending-badge")
          .getByText("待确认", { exact: true })
          .waitFor();

        await send(page, "阿衡你好");
        const b1 = await model.accept();
        assert.deepEqual(
          b1.request.tools.map((tool) => tool.name),
          [
            "get_local_time",
            "search_memories",
            "search_history",
            "save_memory",
            "archive_memory",
          ],
        );
        b1.start();
        b1.text("你好，我在。");
        b1.finish();
        await settled(page).getByText("你好，我在。").waitFor();

        // Verify backend chat.history carries pending_approval & switch back restores card
        const histA = await call(page, "chat.history", { role_id: roleA.id });
        assert.ok(histA.active_run_id);
        assert.equal(histA.pending_approval.display.command, cmd);

        await selectRole(page, "小岚");
        await card.waitFor();
        await card.locator(".approval-raw-params").getByText(cmd).waitFor();
        await card
          .getByRole("button", { name: "批准本次", exact: true })
          .click();

        const a2 = await model.accept();
        assert.equal(a2.request.messages[2].is_error, false);
        assert.match(a2.request.messages[2].content[0].text, /bg-approved/);
        a2.start();
        a2.text("脚本已在切角后完成。");
        a2.finish();
        await settled(page).getByText("脚本已在切角后完成。").waitFor();
        await waitForCount(roleAButton.locator(".pending-badge"), 0);
      },
      { workspace: true },
    ),
);

test(
  "stop while approval is pending persists paired interrupted tool result cleanly",
  { timeout: 60000 },
  () =>
    withDesktop(
      async ({ launch, model }) => {
        const page = await launch();
        await enableHostCommandInSettings(page);
        await createRole(page, {
          name: "小岚",
          soul: "务实",
          preset: "developer",
        });
        const [role] = await call(page, "roles.list");

        await send(page, "等待审批时点击停止");
        const cmd = echoCmd("never-runs");
        const first = await model.accept();
        first.start();
        first.tool("cmd-stop", "bash", {
          cwd: ".",
          command: cmd,
          timeout: 5,
          intent: "待中止命令",
        });
        first.finish("tool_calls");

        const card = page.locator('section[aria-label="工具执行审批"]');
        await card.waitFor();

        await page.getByRole("button", { name: "停止", exact: true }).click();
        await waitForCount(card, 0);
        await page.getByRole("button", { name: "继续", exact: true }).waitFor();

        assert.deepEqual(await call(page, "chat.pending_approvals"), {});
        const history = await call(page, "messages.list", { role_id: role.id });
        assert.deepEqual(
          history.map((entry) => entry.message.role),
          ["user", "assistant", "tool"],
        );
        assert.equal(history[2].message.tool_call_id, "cmd-stop");
        assert.equal(history[2].message.is_error, true);
        assert.equal(history[2].message.metadata.error_type, "interrupted");

        // Continue after interrupted approval finishes cleanly
        await page.getByRole("button", { name: "继续", exact: true }).click();
        const resumed = await model.accept();
        assert.equal(resumed.request.messages.length, 3);
        resumed.start();
        resumed.text("中断已妥善处理。");
        resumed.finish();
        await settled(page).getByText("中断已妥善处理。").waitFor();
      },
      { workspace: true },
    ),
);

test(
  "lock role edits while approval is pending and persist settings and role capabilities across restart",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close, model, dataDir }) => {
      const globalWs = path.join(dataDir, "global-ws");
      const roleWs = path.join(dataDir, "role-ws");
      await mkdir(globalWs, { recursive: true });
      await mkdir(roleWs, { recursive: true });
      const resolvedGlobalWs = await realpath(globalWs);

      let page = await launch();
      await enableHostCommandInSettings(page, {
        defaultWorkspaceDir: globalWs,
      });
      await createRole(page, {
        name: "开发角色",
        soul: "使用全局工作区",
        preset: "developer",
      });
      await createRole(page, {
        name: "定制角色",
        soul: "使用独立工作区",
        domains: {
          "工作区只读（find_files / read / search_files）": true,
        },
        workspaceDir: roleWs,
      });

      await close();
      page = await launch();

      // Verify settings persisted across restart
      await page.getByRole("button", { name: "全局设置", exact: true }).click();
      const settingsPanel = page.locator('section[aria-label="全局设置"]');
      await settingsPanel.waitFor();
      assert.equal(
        await settingsPanel.getByLabel("全局默认工作区目录").inputValue(),
        globalWs,
      );
      assert.equal(
        await settingsPanel
          .getByLabel("允许执行本机宿主命令（bash 总开关）")
          .isChecked(),
        true,
      );
      await settingsPanel
        .getByRole("button", { name: "返回", exact: true })
        .click();

      // Verify custom role capabilities & workspace persisted
      await selectRole(page, "定制角色");
      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      const detail = page.locator('section[aria-label="角色卡"]');
      await detail.getByText("自定义（custom）", { exact: false }).waitFor();
      await detail.getByText(roleWs, { exact: false }).waitFor();

      // Switch to developer role, enter pending approval, and verify role edit/delete locked
      await selectRole(page, "开发角色");
      const [devRole] = await call(page, "roles.list");
      await send(page, "检查全局工作区并锁定编辑");
      const cmd = echoCmd("global-ws-ok");
      const first = await model.accept();
      first.start();
      first.tool("cmd-lock", "bash", {
        cwd: ".",
        command: cmd,
        timeout: 5,
      });
      first.finish("tool_calls");

      const card = page.locator('section[aria-label="工具执行审批"]');
      await card.waitFor();
      await card
        .locator(".approval-raw-params")
        .getByText(resolvedGlobalWs, { exact: false })
        .waitFor();

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      await detail
        .getByRole("status")
        .getByText(
          "当前角色有待确认的工具审批，暂不可编辑权限、工作区或删除角色。",
          { exact: true },
        )
        .waitFor();
      assert.equal(
        await detail
          .getByRole("button", { name: "编辑角色", exact: true })
          .isDisabled(),
        true,
      );
      assert.equal(
        await detail
          .getByRole("button", { name: "删除角色", exact: true })
          .isDisabled(),
        true,
      );
      await assert.rejects(
        call(page, "roles.update", {
          role_id: devRole.id,
          name: "开发角色改",
          soul: "使用全局工作区",
          capabilities: { preset: "companion" },
        }),
        /正在回复/,
      );

      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await card.waitFor();
      await card.getByRole("button", { name: "批准本次", exact: true }).click();
      const second = await model.accept();
      second.start();
      second.text("解锁完成。");
      second.finish();
      await settled(page).getByText("解锁完成。").waitFor();

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      assert.equal(
        await detail
          .getByRole("button", { name: "编辑角色", exact: true })
          .isDisabled(),
        false,
      );
    }),
);
