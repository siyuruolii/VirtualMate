import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { _electron as electron } from "playwright";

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
        .getByText("温和而务实 · 已收到 1 条消息。", { exact: true })
        .waitFor();
      await page.getByLabel("消息", { exact: true }).fill("然后呢");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: true })
        .waitFor();
      await application.close();
      application = await launch();
      page = await application.firstWindow();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: true })
        .waitFor();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("你好");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page
        .getByText("温和而务实 · 已收到 1 条消息。", { exact: true })
        .waitFor();
      await page
        .getByRole("navigation", { name: "对话" })
        .getByRole("button", { name: "今天有点累" })
        .click();
      await page
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: true })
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
        .getByText("直率而简洁 · 已收到 1 条消息。", { exact: true })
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
        .getByText("温和而务实 · 已收到 3 条消息。", { exact: true })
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
