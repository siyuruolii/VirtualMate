import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { _electron as electron } from "playwright";

test(
  "edit and delete memory without restoring it from old conversations",
  { timeout: 120000 },
  async () => {
    const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-edit-"));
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
      await page.getByLabel("记忆内容").fill("我喜欢无糖咖啡");
      await page.getByRole("button", { name: "添加记忆", exact: true }).click();
      const saved = page.getByRole("list", { name: "已保存的记忆" });
      await saved.getByRole("button", { name: "编辑", exact: true }).click();
      await page.getByLabel("编辑记忆").fill("  ");
      assert.equal(
        await page.getByRole("button", { name: "保存修改" }).isDisabled(),
        true,
      );
      await page.getByLabel("编辑记忆").fill("我喜欢低糖豆浆");
      await page.getByRole("button", { name: "取消编辑" }).click();
      await saved.getByText("我喜欢无糖咖啡", { exact: true }).waitFor();
      await saved.getByRole("button", { name: "编辑", exact: true }).click();
      await page.getByLabel("编辑记忆").fill("我喜欢低糖豆浆");
      await page.getByRole("button", { name: "保存修改" }).click();
      await saved.getByText("我喜欢低糖豆浆", { exact: true }).waitFor();
      await application.close();
      application = await launch();
      page = await application.firstWindow();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByText("我喜欢低糖豆浆", { exact: true })
        .waitFor();
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("推荐一种饮品");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page.locator(".message.assistant").waitFor();
      const reply = await page.locator(".message.assistant").textContent();
      assert.match(reply, /低糖豆浆/);
      assert.doesNotMatch(reply, /无糖咖啡/);
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByRole("button", { name: "删除", exact: true })
        .click();
      await page.getByRole("button", { name: "取消删除" }).click();
      await page.getByText("我喜欢低糖豆浆", { exact: true }).waitFor();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByRole("button", { name: "删除", exact: true })
        .click();
      await page.getByRole("button", { name: "确认删除" }).click();
      await page.getByText("还没有保存记忆。", { exact: true }).waitFor();
      await application.close();
      application = await launch();
      page = await application.firstWindow();
      await page
        .locator(".message.assistant")
        .filter({ hasText: "低糖豆浆" })
        .waitFor();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page.getByText("还没有保存记忆。", { exact: true }).waitFor();
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page.getByLabel("消息", { exact: true }).fill("继续聊聊");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page.locator(".message.assistant").nth(1).waitFor();
      await page.getByRole("button", { name: "角色记忆", exact: true }).click();
      await page.getByText("还没有保存记忆。", { exact: true }).waitFor();
      await page.getByRole("button", { name: "返回聊天", exact: true }).click();
      await page
        .getByRole("button", { name: "新对话", exact: true })
        .last()
        .click();
      await page.getByLabel("消息", { exact: true }).fill("推荐一种饮品");
      await page.getByRole("button", { name: "发送", exact: true }).click();
      await page.locator(".message.assistant").waitFor();
      assert.doesNotMatch(
        await page.locator(".message.assistant").textContent(),
        /无糖咖啡|低糖豆浆/,
      );
    } finally {
      if (application) await application.close();
      await rm(dataDir, { recursive: true, force: true });
    }
  },
);
