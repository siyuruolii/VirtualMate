import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { _electron as electron } from "playwright";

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

function call(page, method, params = {}) {
  return page.evaluate(
    ({ method, params }) => globalThis.window.virtualmate.call(method, params),
    { method, params },
  );
}

async function waitForCount(locator, expected, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if ((await locator.count()) === expected) return;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  assert.equal(await locator.count(), expected);
}

test(
  "governance MemoryPanel supports categories, keywords, pin, archive/restore, and cancellable consolidation",
  { timeout: 120000 },
  async () => {
    const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-gov-"));
    const model = await controlledModel();
    const environment = {
      ...process.env,
      VIRTUALMATE_MODEL_MODE: "fixture-controlled",
      VIRTUALMATE_MODEL_FIXTURE_PORT: String(model.port),
      VIRTUALMATE_DATA_DIR: dataDir,
    };
    delete environment.ELECTRON_RUN_AS_NODE;
    delete environment.OPENAI_API_KEY;

    let application;
    try {
      application = await electron.launch({
        args: process.platform === "linux" ? ["--no-sandbox", "."] : ["."],
        env: environment,
      });
      const page = await application.firstWindow();
      await page.getByRole("button", { name: "创建第一个角色" }).click();
      await page.getByLabel("角色名称").fill("小岚");
      await page.getByLabel("灵魂设定").fill("温和而细致");
      await page
        .getByRole("button", { name: "创建角色", exact: true })
        .last()
        .click();

      await page.getByRole("button", { name: "角色记忆", exact: true }).click();

      // Add a preference memory with keywords and pinned
      await page
        .getByLabel("记忆分类", { exact: true })
        .selectOption("preference");
      await page.getByLabel("置顶此记忆", { exact: true }).check();
      await page
        .getByLabel("记忆内容", { exact: true })
        .fill("每天早上喝美式咖啡");
      await page.getByLabel("检索关键词", { exact: true }).fill("喝, 饮品");
      await page.getByRole("button", { name: "添加记忆", exact: true }).click();

      // Add a second preference memory
      await page
        .getByLabel("记忆分类", { exact: true })
        .selectOption("preference");
      await page.getByLabel("记忆内容", { exact: true }).fill("喝咖啡从不加糖");
      await page.getByLabel("检索关键词", { exact: true }).fill("黑咖啡");
      await page.getByRole("button", { name: "添加记忆", exact: true }).click();

      // Add a note memory with ttl_days
      await page.getByLabel("记忆分类", { exact: true }).selectOption("note");
      await page
        .getByLabel("记忆内容", { exact: true })
        .fill("周五前提交月度报销");
      await page.getByLabel("便签时效", { exact: true }).selectOption("ttl");
      await page.getByLabel("有效天数（1-365）", { exact: true }).fill("5");
      await page.getByRole("button", { name: "添加记忆", exact: true }).click();

      const savedList = page.getByRole("list", { name: "已保存的记忆" });
      await savedList
        .getByText("每天早上喝美式咖啡", { exact: true })
        .waitFor();
      await savedList.getByText("喝咖啡从不加糖", { exact: true }).waitFor();
      await savedList
        .getByText("周五前提交月度报销", { exact: true })
        .waitFor();

      // Never show manual/auto source labels
      const panelText = await page
        .getByRole("region", { name: "角色记忆管理" })
        .textContent();
      assert.doesNotMatch(panelText, /人工来源|自动来源|manual|auto/);

      // Filter by category and keyword search
      await page.getByRole("button", { name: "近期便签", exact: true }).click();
      await waitForCount(savedList.locator("li"), 1);
      await savedList
        .getByText("周五前提交月度报销", { exact: true })
        .waitFor();
      await page.getByRole("button", { name: "全部分类", exact: true }).click();
      await waitForCount(savedList.locator("li"), 3);

      await page.getByLabel("搜索记忆").fill("饮品");
      await page.getByRole("button", { name: "搜索", exact: true }).click();
      await waitForCount(savedList.locator("li"), 1);
      await savedList
        .getByText("每天早上喝美式咖啡", { exact: true })
        .waitFor();
      await page.getByRole("button", { name: "清除", exact: true }).click();
      await waitForCount(savedList.locator("li"), 3);

      // Archive and restore via archived view
      const noteItem = savedList
        .locator("li")
        .filter({ hasText: "周五前提交月度报销" });
      await noteItem.getByRole("button", { name: "归档", exact: true }).click();
      await waitForCount(savedList.locator("li"), 2);
      await page.getByRole("button", { name: "已归档", exact: true }).click();
      await savedList
        .getByText("周五前提交月度报销", { exact: true })
        .waitFor();
      await savedList
        .getByRole("button", { name: "恢复", exact: true })
        .click();
      await waitForCount(savedList.locator("li"), 0);
      await page.getByRole("button", { name: /生效中/ }).click();
      await waitForCount(savedList.locator("li"), 3);
      await savedList
        .getByText("周五前提交月度报销", { exact: true })
        .waitFor();

      // Add 7 more memories (total 10 writes_since_consolidation) -> recommendation banner appears
      const [role] = await call(page, "roles.list");
      for (let i = 1; i <= 7; i += 1) {
        await call(page, "memories.add", {
          role_id: role.id,
          text: `补充记录 ${i}`,
          category: "profile",
        });
      }
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page.getByText(/建议整理合并/).waitFor();

      // Cancellable consolidation: cancel mid-stream leaves active memories unchanged
      await page.getByRole("button", { name: "整理记忆", exact: true }).click();
      const firstRun = await model.accept();
      firstRun.start();
      await firstRun.holdCancel();
      await page.getByRole("button", { name: "取消整理", exact: true }).click();
      assert.deepEqual(await firstRun.read(), { cancelled: true });
      firstRun.finish("interrupted");
      await firstRun.closed;
      await page.getByText("记忆整理已取消，未写入任何变更。").waitFor();
      await waitForCount(savedList.locator("li"), 10);

      // Successful consolidation merges 2 memories and archives 1 -> panel auto-refreshes
      const activeMemories = await call(page, "memories.list", {
        role_id: role.id,
      });
      const m1 = activeMemories.find((m) => m.text === "每天早上喝美式咖啡");
      const m2 = activeMemories.find((m) => m.text === "喝咖啡从不加糖");
      const mNote = activeMemories.find((m) => m.text === "周五前提交月度报销");

      await page.getByRole("button", { name: "整理记忆", exact: true }).click();
      const secondRun = await model.accept();
      secondRun.start();
      secondRun.text(
        JSON.stringify({
          merges: [
            {
              replaces_ids: [m1.id, m2.id],
              text: "每天早上喝无糖美式咖啡",
              category: "preference",
              keywords: ["咖啡", "饮品"],
            },
          ],
          archives: [{ memory_id: mNote.id }],
        }),
      );
      secondRun.finish("stop");
      await secondRun.closed;

      await page.getByText(/已将 2 条记忆合并为 1 条/).waitFor();
      await savedList
        .getByText("每天早上喝无糖美式咖啡", { exact: true })
        .waitFor();
      await waitForCount(savedList.locator("li"), 8);

      // Archived view shows superseded_by trace and allows restoring
      await page.getByRole("button", { name: "已归档", exact: true }).click();
      await savedList
        .getByText("每天早上喝美式咖啡", { exact: true })
        .waitFor();
      await savedList
        .getByText(/合并或替代/)
        .first()
        .waitFor();
    } finally {
      await model.close();
      if (application) await application.close();
      await rm(dataDir, { recursive: true, force: true });
    }
  },
);
