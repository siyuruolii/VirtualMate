import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { _electron as electron } from "playwright";

test(
  "manual role memory survives restart, stays isolated and is never extracted from chat",
  { timeout: 120000 },
  async () => {
    const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-memory-"));
    const environment = {
      ...process.env,
      VIRTUALMATE_MODEL_MODE: "fixture",
      VIRTUALMATE_DATA_DIR: dataDir,
    };
    delete environment.ELECTRON_RUN_AS_NODE;
    delete environment.OPENAI_API_KEY;
    const launch = () =>
      electron.launch({
        args: process.platform === "linux" ? ["--no-sandbox", "."] : ["."],
        env: environment,
      });
    let application;
    try {
      application = await launch();
      let page = await application.firstWindow();
      await page.getByRole("button", { name: "创建第一个角色" }).click();
      await page.getByLabel("角色名称").fill("小岚");
      await page.getByLabel("性格设定").fill("温和而务实");
      await page
        .getByRole("button", { name: "创建角色", exact: true })
        .last()
        .click();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page.getByLabel("记忆内容").fill("   ");
      assert.equal(
        await page
          .getByRole("button", { name: "添加记忆", exact: true })
          .isDisabled(),
        true,
      );
      await page.getByLabel("记忆内容").fill("我喜欢无糖咖啡");
      await page.getByRole("button", { name: "添加记忆", exact: true }).click();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByText("我喜欢无糖咖啡", { exact: true })
        .waitFor();
      await application.close();
      application = await launch();
      page = await application.firstWindow();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByText("我喜欢无糖咖啡", { exact: true })
        .waitFor();
      await page.screenshot({ path: "test-results/desktop-memory.png" });
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      const send = async (text) => {
        const replies = page.locator(".message.assistant");
        const previousCount = await replies.count();
        await page.getByLabel("消息", { exact: true }).fill(text);
        await page.getByRole("button", { name: "发送", exact: true }).click();
        await replies.nth(previousCount).waitFor();
        return replies.nth(previousCount).textContent();
      };
      assert.match(await send("推荐一种饮品"), /我喜欢无糖咖啡/);
      await send("我也喜欢茉莉花茶");
      assert.match(await send("我刚才说还喜欢什么？"), /我也喜欢茉莉花茶/);
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      const saved = page.getByRole("list", { name: "已保存的记忆" });
      assert.equal(await saved.getByRole("listitem").count(), 1);
      assert.equal(
        await saved.locator(".memory-text").textContent(),
        "我喜欢无糖咖啡",
      );
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      assert.doesNotMatch(await send("推荐一种饮品"), /茉莉花茶/);
      await page.getByRole("button", { name: "创建角色", exact: true }).click();
      await page.getByLabel("角色名称").fill("阿衡");
      await page.getByLabel("性格设定").fill("直率而简洁");
      await page
        .getByRole("button", { name: "创建角色", exact: true })
        .last()
        .click();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page.getByText("还没有保存记忆。", { exact: true }).waitFor();
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      assert.doesNotMatch(await send("推荐一种饮品"), /无糖咖啡|茉莉花茶/);
      const traces = await Promise.all(
        (await readdir(path.join(dataDir, "traces"))).map(async (file) =>
          JSON.parse(
            await readFile(path.join(dataDir, "traces", file), "utf8"),
          ),
        ),
      );
      assert.equal(traces.length, 5);
      const memoryRuns = traces.filter(
        (trace) => trace.memory_ids.length === 1,
      );
      assert.equal(memoryRuns.length, 4);
      assert.equal(
        new Set(memoryRuns.map((trace) => trace.memory_ids[0])).size,
        1,
      );
      assert.equal(
        traces.filter((trace) => trace.memory_ids.length === 0).length,
        1,
      );
      assert.doesNotMatch(
        JSON.stringify(traces),
        /无糖咖啡|茉莉花茶|推荐一种饮品|温和而务实/,
      );
    } finally {
      if (application) await application.close();
      await rm(dataDir, { recursive: true, force: true });
    }
  },
);

test(
  "create a role, chat, restart and start an isolated conversation",
  { timeout: 120000 },
  async () => {
    const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-ui-"));
    const environment = {
      ...process.env,
      VIRTUALMATE_MODEL_MODE: "fixture",
      VIRTUALMATE_DATA_DIR: dataDir,
    };
    delete environment.ELECTRON_RUN_AS_NODE;
    delete environment.OPENAI_API_KEY;
    const launch = () =>
      electron.launch({
        args: process.platform === "linux" ? ["--no-sandbox", "."] : ["."],
        env: environment,
      });
    let application;
    try {
      application = await launch();
      let page = await application.firstWindow();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.getByRole("button", { name: "创建第一个角色" }).click();
      await page.getByLabel("角色名称").fill("小岚");
      await page.getByLabel("性格设定").fill("温和而务实");
      await page
        .getByRole("button", { name: "创建角色", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("今天有点累");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("温和而务实 · 已收到 1 条消息。", { exact: false })
        .waitFor();
      await page.getByLabel("消息", { exact: true }).fill("然后呢");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: false })
        .waitFor();
      await application.close();
      application = await launch();
      page = await application.firstWindow();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: false })
        .waitFor();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("你好");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("温和而务实 · 已收到 1 条消息。", { exact: false })
        .waitFor();
      await page
        .getByRole("navigation", { name: "对话" })
        .getByRole("button", { name: "今天有点累" })
        .click();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: false })
        .waitFor();
      await page.screenshot({ path: "test-results/desktop-chat.png" });
      await page.getByRole("button", { name: "创建角色", exact: true }).click();
      await page.getByLabel("角色名称").fill("阿衡");
      await page.getByLabel("性格设定").fill("直率而简洁");
      await page
        .getByRole("button", { name: "创建角色", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("第一次见面");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("直率而简洁 · 已收到 1 条消息。", { exact: false })
        .waitFor();
      await page
        .getByRole("navigation", { name: "角色" })
        .getByRole("button")
        .filter({ hasText: "小岚" })
        .click();
      await page
        .getByRole("navigation", { name: "对话" })
        .getByRole("button", { name: "今天有点累" })
        .click();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: false })
        .waitFor();
      await application.close();
      delete environment.VIRTUALMATE_MODEL_MODE;
      application = await launch();
      page = await application.firstWindow();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("请保留这段输入");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByRole("alert")
        .filter({ hasText: "OPENAI_API_KEY" })
        .waitFor();
      assert.equal(
        await page.getByLabel("消息", { exact: true }).inputValue(),
        "请保留这段输入",
      );
      assert.deepEqual(errors, []);
    } finally {
      if (application) await application.close();
      await rm(dataDir, { recursive: true, force: true });
    }
  },
);
