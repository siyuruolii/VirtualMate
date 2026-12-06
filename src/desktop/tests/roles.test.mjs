import { test } from "node:test";
import assert from "node:assert/strict";
import { on, once } from "node:events";
import { mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";
import { deflateSync } from "node:zlib";
import { _electron as electron } from "playwright";

const AVATAR_SRC_RE = /^virtualmate-avatar:\/\/file\/([0-9a-f]{32}\.png)$/;

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(buffer) {
  let crc = 0xffffffff;
  for (let i = 0; i < buffer.length; i += 1) {
    crc = CRC_TABLE[(crc ^ buffer[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const typeBytes = Buffer.from(type, "ascii");
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length, 0);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([typeBytes, data])), 0);
  return Buffer.concat([length, typeBytes, data, crc]);
}

function makeValidPng([r, g, b], width = 2, height = 2) {
  const signature = Buffer.from([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
  ]);
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  const rowSize = 1 + width * 4;
  const raw = Buffer.alloc(rowSize * height);
  for (let y = 0; y < height; y += 1) {
    const rowStart = y * rowSize;
    raw[rowStart] = 0;
    for (let x = 0; x < width; x += 1) {
      const px = rowStart + 1 + x * 4;
      raw[px] = r;
      raw[px + 1] = g;
      raw[px + 2] = b;
      raw[px + 3] = 255;
    }
  }
  return Buffer.concat([
    signature,
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", deflateSync(raw)),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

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
        start: () => send({ type: "response_start", model: "controlled" }),
        text: (text) => send({ type: "text_delta", delta: text }),
        finish: (
          reason = "stop",
          usage = { input_tokens: 12, output_tokens: 6 },
        ) =>
          send({
            type: "response_end",
            finish_reason: reason,
            message: { usage },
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

async function withDesktop(exercise) {
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-roles-"));
  const fixturesDir = await mkdtemp(
    path.join(tmpdir(), "virtualmate-role-pngs-"),
  );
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
    await exercise({
      model,
      dataDir,
      fixturesDir,
      async launch() {
        application = await electron.launch({
          args:
            process.platform === "linux"
              ? ["--no-sandbox", "."]
              : ["--disable-gpu", "."],
          env: environment,
        });
        const page = await application.firstWindow();
        const pageErrors = [];
        const consoleErrors = [];
        page.on("pageerror", (error) => pageErrors.push(error));
        page.on("console", (message) => {
          if (message.type() === "error") consoleErrors.push(message.text());
        });
        return { page, pageErrors, consoleErrors };
      },
      async close() {
        if (!application) return;
        const child = application.process();
        const exited =
          child && child.exitCode === null && child.signalCode === null
            ? once(child, "exit")
            : Promise.resolve();
        await application.close();
        await exited;
        application = undefined;
      },
    });
  } finally {
    await model.close();
    if (application) await application.close();
    await rm(dataDir, { recursive: true, force: true });
    await rm(fixturesDir, { recursive: true, force: true });
  }
}

async function fillRoleForm(
  page,
  { name, soul, summary, relationship, exampleDialogue, avatarPath },
) {
  if (avatarPath !== undefined) {
    await page.getByLabel("角色头像").setInputFiles(avatarPath);
    await page.getByAltText("头像预览").waitFor();
  }
  await page.getByLabel("角色名称").fill(name);
  if (summary !== undefined) {
    await page.getByLabel("一句话简介").fill(summary);
  }
  await page.getByLabel("灵魂设定").fill(soul);
  if (relationship !== undefined) {
    await page.getByLabel("与你的关系与称呼").fill(relationship);
  }
  if (exampleDialogue !== undefined) {
    await page.getByLabel("说话示例").fill(exampleDialogue);
  }
}

async function createRole(page, input) {
  await page
    .getByRole("button", { name: "创建角色", exact: true })
    .first()
    .click();
  await fillRoleForm(page, input);
  await page
    .getByRole("button", { name: "创建角色", exact: true })
    .last()
    .click();
  await page
    .getByRole("navigation", { name: "角色" })
    .getByRole("button")
    .filter({ hasText: input.name })
    .waitFor();
}

async function selectRole(page, name) {
  const nav = page.getByRole("navigation", { name: "角色" });
  await nav.getByRole("button").filter({ hasText: name }).click();
  await nav
    .locator(".role-button.selected")
    .filter({ hasText: name })
    .waitFor();
}

async function remember(page, text) {
  await page.getByRole("button", { name: "角色记忆", exact: true }).click();
  await page.getByLabel("记忆内容").fill(text);
  await page.getByRole("button", { name: "添加记忆", exact: true }).click();
  await page
    .getByRole("list", { name: "已保存的记忆" })
    .getByText(text, { exact: true })
    .waitFor();
  await page.getByRole("button", { name: "去聊天", exact: true }).click();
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

async function expectLoadedAvatarImage(
  page,
  selector,
  expectedSrc = null,
  { excludeSrc = null } = {},
) {
  const handle = await page.waitForFunction(
    ({ css, pattern, expected, excluded }) => {
      const img = globalThis.document?.querySelector(css);
      if (!img || img.tagName !== "IMG") return null;
      const src = img.getAttribute("src");
      if (!src || !new RegExp(pattern).test(src)) return null;
      if (expected && src !== expected) return null;
      if (excluded && src === excluded) return null;
      if (!img.complete || img.naturalWidth <= 0) return null;
      return src;
    },
    {
      css: selector,
      pattern: AVATAR_SRC_RE.source,
      expected: expectedSrc,
      excluded: excludeSrc,
    },
  );
  const src = await handle.jsonValue();
  assert.ok(src);
  assert.match(src, AVATAR_SRC_RE);
  return src;
}

function queryRoleSnapshot(dataDir, roleId, conversationId) {
  const database = new DatabaseSync(
    path.join(dataDir, "virtualmate-v9.sqlite3"),
  );
  try {
    return {
      roles: database
        .prepare("SELECT COUNT(*) AS count FROM roles WHERE id = ?")
        .get(roleId).count,
      conversations: database
        .prepare(
          "SELECT COUNT(*) AS count FROM conversations WHERE role_id = ?",
        )
        .get(roleId).count,
      entries: conversationId
        ? database
            .prepare(
              "SELECT COUNT(*) AS count FROM conversation_entries WHERE conversation_id = ?",
            )
            .get(conversationId).count
        : 0,
      memories: database
        .prepare(
          "SELECT COUNT(*) AS count FROM role_memories WHERE role_id = ?",
        )
        .get(roleId).count,
      totalRoles: database.prepare("SELECT COUNT(*) AS count FROM roles").get()
        .count,
      totalConversations: database
        .prepare("SELECT COUNT(*) AS count FROM conversations")
        .get().count,
      totalEntries: database
        .prepare("SELECT COUNT(*) AS count FROM conversation_entries")
        .get().count,
      totalMemories: database
        .prepare("SELECT COUNT(*) AS count FROM role_memories")
        .get().count,
    };
  } finally {
    database.close();
  }
}

test(
  "create minimal and full roles with PNG avatar, block fetch, and survive restart",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close, fixturesDir }) => {
      const pngPath = path.join(fixturesDir, "avatar-a.png");
      await writeFile(pngPath, makeValidPng([45, 110, 195]));

      let session = await launch();
      let { page } = session;

      await createRole(page, {
        name: "极简角色",
        soul: "仅填名称和灵魂设定。",
      });
      assert.equal(
        await page.locator(".role-button.selected img.role-avatar").count(),
        0,
      );
      assert.equal(
        await page.locator(".header-role img.role-avatar").count(),
        0,
      );
      assert.equal(
        await page.locator(".chat-empty img.role-avatar").count(),
        0,
      );
      assert.equal(
        await page
          .locator(".header-role .role-avatar.avatar-fallback")
          .textContent(),
        "极",
      );

      await createRole(page, {
        name: "林雾",
        summary: "喜欢手冲咖啡的温柔学姐",
        soul: "温和细心，喜欢在傍晚和人聊生活琐事。",
        relationship: "认识多年的学姐，习惯叫我阿远。",
        exampleDialogue: "今天风有点凉，先喝口热咖啡再说吧。",
        avatarPath: pngPath,
      });

      const headerAvatarSrc = await expectLoadedAvatarImage(
        page,
        ".header-role img.role-avatar",
      );
      await expectLoadedAvatarImage(
        page,
        ".role-button.selected img.role-avatar",
        headerAvatarSrc,
      );
      await expectLoadedAvatarImage(
        page,
        ".chat-empty img.role-avatar",
        headerAvatarSrc,
      );

      assert.deepEqual(session.pageErrors, []);
      assert.deepEqual(session.consoleErrors, []);

      const fetchResult = await page.evaluate(async (url) => {
        try {
          await fetch(url);
          return "allowed";
        } catch {
          return "blocked";
        }
      }, headerAvatarSrc);
      assert.equal(fetchResult, "blocked");
      assert.deepEqual(session.pageErrors, []);

      await close();
      session = await launch();
      page = session.page;

      await selectRole(page, "林雾");
      const header = page.locator("main > header");
      await header.getByText("林雾", { exact: true }).waitFor();
      await header
        .getByText("喜欢手冲咖啡的温柔学姐", { exact: true })
        .waitFor();
      assert.equal(
        await header.getByText("温和细心，喜欢在傍晚和人聊生活琐事。").count(),
        0,
      );
      await expectLoadedAvatarImage(
        page,
        ".header-role img.role-avatar",
        headerAvatarSrc,
      );

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      const detail = page.locator('section[aria-label="角色卡"]');
      await detail.waitFor();
      assert.equal(
        await detail.getByLabel("一句话简介").inputValue(),
        "喜欢手冲咖啡的温柔学姐",
      );
      assert.equal(
        await detail.getByLabel("灵魂设定").inputValue(),
        "温和细心，喜欢在傍晚和人聊生活琐事。",
      );
      assert.equal(
        await detail.getByLabel("与你的关系与称呼").inputValue(),
        "认识多年的学姐，习惯叫我阿远。",
      );
      assert.equal(
        await detail.getByLabel("说话示例").inputValue(),
        "今天风有点凉，先喝口热咖啡再说吧。",
      );
      await expectLoadedAvatarImage(
        page,
        ".role-hero-card img.role-avatar",
        headerAvatarSrc,
      );
      assert.deepEqual(session.pageErrors, []);
      assert.deepEqual(session.consoleErrors, []);
    }),
);

test(
  "replace avatar releasing old file, degrade on missing file, and remove avatar",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, close, dataDir, fixturesDir }) => {
      const pngA = path.join(fixturesDir, "avatar-a.png");
      const pngB = path.join(fixturesDir, "avatar-b.png");
      await writeFile(pngA, makeValidPng([45, 110, 195]));
      await writeFile(pngB, makeValidPng([200, 70, 70]));

      let session = await launch();
      let { page } = session;
      const avatarsDir = path.join(dataDir, "avatars");

      await createRole(page, {
        name: "阿澄",
        soul: "冷静观察者",
        avatarPath: pngA,
      });
      const src1 = await expectLoadedAvatarImage(
        page,
        ".header-role img.role-avatar",
      );
      const file1 = src1.match(AVATAR_SRC_RE)[1];
      assert.deepEqual(await readdir(avatarsDir), [file1]);

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      await page.getByLabel("角色头像").setInputFiles(pngB);
      await page.getByAltText("头像预览").waitFor();
      await page.getByRole("button", { name: "保存", exact: true }).click();
      await page.getByAltText("头像预览").waitFor({ state: "detached" });

      const hero = page.locator(".role-hero-card");
      await hero.waitFor();
      const src2 = await expectLoadedAvatarImage(
        page,
        ".role-hero-card img.role-avatar",
        null,
        { excludeSrc: src1 },
      );
      assert.notEqual(src2, src1);
      const file2 = src2.match(AVATAR_SRC_RE)[1];
      assert.notEqual(file2, file1);
      assert.deepEqual(await readdir(avatarsDir), [file2]);

      await rm(path.join(avatarsDir, file2));
      await close();

      session = await launch();
      page = session.page;
      await page.locator(".header-role .role-avatar.avatar-fallback").waitFor();
      assert.equal(
        await page.locator(".header-role img.role-avatar").count(),
        0,
      );
      assert.equal(
        await page.locator(".role-button.selected img.role-avatar").count(),
        0,
      );
      assert.equal(
        await page
          .locator(".header-role .role-avatar.avatar-fallback")
          .textContent(),
        "阿",
      );
      assert.deepEqual(session.pageErrors, []);

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      await page.getByRole("button", { name: "移除头像", exact: true }).click();
      await page.getByRole("button", { name: "保存", exact: true }).click();

      const heroAfterRestart = page.locator(".role-hero-card");
      await heroAfterRestart.waitFor();
      assert.equal(
        await heroAfterRestart.locator("img.role-avatar").count(),
        0,
      );
      await heroAfterRestart
        .locator(".role-avatar.avatar-fallback")
        .getByText("阿", { exact: true })
        .waitFor();
      assert.deepEqual(await readdir(avatarsDir), []);
      assert.deepEqual(session.pageErrors, []);
    }),
);

test(
  "edit role card preserves history and memories and updates next-turn instructions",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model }) => {
      const { page, pageErrors } = await launch();
      await createRole(page, {
        name: "小岚",
        summary: "初始简介",
        soul: "初始灵魂",
        relationship: "初始关系",
        exampleDialogue: "初始示例",
      });

      await send(page, "第一轮问候");
      const turn1 = await model.accept();
      turn1.start();
      turn1.text("第一轮回复");
      turn1.finish();
      await settled(page).getByText("第一轮回复", { exact: true }).waitFor();

      await remember(page, "用户喜欢乌龙茶");

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      await fillRoleForm(page, {
        name: "林栀",
        summary: "更新后的简介",
        soul: "更新后的灵魂设定",
        relationship: "更新后的关系称呼",
        exampleDialogue: "更新后的说话示例",
      });
      await page.getByRole("button", { name: "保存", exact: true }).click();

      await page
        .locator(".role-hero-card")
        .getByText("林栀", { exact: true })
        .waitFor();
      const sidebarNav = page.getByRole("navigation", { name: "角色" });
      await sidebarNav.getByText("林栀", { exact: true }).waitFor();
      assert.equal(
        await sidebarNav.getByText("小岚", { exact: true }).count(),
        0,
      );

      await page.getByRole("tab", { name: "记忆", exact: true }).click();
      await page
        .getByRole("list", { name: "已保存的记忆" })
        .getByText("用户喜欢乌龙茶", { exact: true })
        .waitFor();
      await page.getByRole("button", { name: "去聊天", exact: true }).click();

      const header = page.locator("main > header");
      await header.getByText("林栀", { exact: true }).waitFor();
      await header.getByText("更新后的简介", { exact: true }).waitFor();

      await page.getByText("第一轮问候", { exact: true }).waitFor();
      await settled(page).getByText("第一轮回复", { exact: true }).waitFor();

      await send(page, "第二轮提问");
      const turn2 = await model.accept();
      assert.match(turn2.request.instructions, /林栀/);
      assert.match(turn2.request.instructions, /更新后的灵魂设定/);
      assert.match(turn2.request.instructions, /更新后的关系称呼/);
      assert.match(turn2.request.instructions, /更新后的说话示例/);
      assert.match(turn2.request.instructions, /用户喜欢乌龙茶/);
      assert.doesNotMatch(turn2.request.instructions, /更新后的简介/);
      assert.doesNotMatch(turn2.request.instructions, /初始灵魂/);
      turn2.start();
      turn2.text("第二轮回复");
      turn2.finish();
      await settled(page).getByText("第二轮回复", { exact: true }).waitFor();
      assert.deepEqual(pageErrors, []);
    }),
);

test(
  "protect running role from edit/delete while allowing another role to edit/delete",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model }) => {
      const { page, pageErrors } = await launch();
      await createRole(page, { name: "小岚", soul: "灵魂A" });
      await createRole(page, { name: "阿衡", soul: "灵魂B" });
      const [roleA] = await call(page, "roles.list");

      await selectRole(page, "小岚");
      await send(page, "请慢点回答");
      const streamA = await model.accept();
      streamA.start();
      streamA.text("正在输出中的回复");
      await page
        .locator("[data-streaming]")
        .getByText("正在输出中的回复", { exact: true })
        .waitFor();

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      const detail = page.locator('section[aria-label="角色卡"]');
      await page
        .locator(".role-hero-card")
        .getByText("小岚", { exact: true })
        .waitFor();
      assert.equal(await detail.getByLabel("灵魂设定").inputValue(), "灵魂A");
      await page
        .getByRole("status")
        .getByText("当前角色正在回复，暂不可编辑或删除。", { exact: true })
        .waitFor();
      assert.equal(
        await page
          .getByRole("button", { name: "保存", exact: true })
          .isDisabled(),
        true,
      );
      assert.equal(
        await detail
          .getByRole("button", { name: "删除角色", exact: true })
          .isDisabled(),
        true,
      );
      assert.equal(await detail.getByLabel("角色名称").isDisabled(), true);

      await assert.rejects(
        call(page, "roles.update", {
          role_id: roleA.id,
          name: "非法改名",
          soul: "非法灵魂",
        }),
        /正在回复/,
      );
      await assert.rejects(
        call(page, "roles.delete", { role_id: roleA.id }),
        /正在回复/,
      );

      await selectRole(page, "阿衡");
      await fillRoleForm(page, { name: "阿衡新", soul: "灵魂B更新" });
      await page.getByRole("button", { name: "保存", exact: true }).click();
      await page
        .locator(".role-hero-card")
        .getByText("阿衡新", { exact: true })
        .waitFor();

      await detail
        .getByRole("button", { name: "删除角色", exact: true })
        .click();
      await detail
        .getByRole("group", { name: "删除角色确认" })
        .getByRole("button", { name: "确认删除", exact: true })
        .click();
      await page
        .getByRole("navigation", { name: "角色" })
        .getByText("阿衡新", { exact: true })
        .waitFor({ state: "detached" });

      await page.getByRole("button", { name: "去聊天", exact: true }).click();
      await page
        .locator("[data-streaming]")
        .getByText("正在输出中的回复", { exact: true })
        .waitFor();
      streamA.text("完成");
      streamA.finish();
      await settled(page)
        .getByText("正在输出中的回复完成", { exact: true })
        .waitFor();

      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      assert.equal(
        await page
          .getByRole("button", { name: "保存", exact: true })
          .isDisabled(),
        false,
      );
      assert.equal(
        await detail
          .getByRole("button", { name: "删除角色", exact: true })
          .isDisabled(),
        false,
      );
      assert.deepEqual(pageErrors, []);
    }),
);

test(
  "inline double-confirmation delete cascades SQLite/avatar and returns to welcome when empty",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model, dataDir, fixturesDir }) => {
      const pngA = path.join(fixturesDir, "avatar-a.png");
      const pngB = path.join(fixturesDir, "avatar-b.png");
      await writeFile(pngA, makeValidPng([45, 110, 195]));
      await writeFile(pngB, makeValidPng([60, 150, 95]));

      const { page, pageErrors } = await launch();
      const avatarsDir = path.join(dataDir, "avatars");

      await createRole(page, {
        name: "待删角色",
        soul: "很快会被删除",
        avatarPath: pngA,
      });
      await send(page, "待删角色消息");
      const turnA = await model.accept();
      turnA.start();
      turnA.text("待删角色回复");
      turnA.finish();
      await settled(page).getByText("待删角色回复", { exact: true }).waitFor();
      await remember(page, "待删角色记忆");

      await createRole(page, {
        name: "保留角色",
        soul: "先留下来的角色",
        avatarPath: pngB,
      });
      await send(page, "保留角色消息");
      const turnB = await model.accept();
      turnB.start();
      turnB.text("保留角色回复");
      turnB.finish();
      await settled(page).getByText("保留角色回复", { exact: true }).waitFor();
      await remember(page, "保留角色记忆");

      const [role1, role2] = await call(page, "roles.list");
      const role1History = await call(page, "messages.list", {
        role_id: role1.id,
      });
      const role2History = await call(page, "messages.list", {
        role_id: role2.id,
      });
      const role1ConvId = role1History[0].conversation_id;
      const role2ConvId = role2History[0].conversation_id;

      await selectRole(page, "待删角色");
      await page.getByRole("button", { name: "角色卡", exact: true }).click();
      const detail = page.locator('section[aria-label="角色卡"]');
      await detail
        .getByRole("button", { name: "删除角色", exact: true })
        .click();

      const confirmGroup = detail.getByRole("group", { name: "删除角色确认" });
      await confirmGroup.waitFor();
      await confirmGroup
        .getByRole("button", { name: "取消删除", exact: true })
        .click();
      assert.equal(await confirmGroup.count(), 0);
      assert.deepEqual(queryRoleSnapshot(dataDir, role1.id, role1ConvId), {
        roles: 1,
        conversations: 1,
        entries: 3,
        memories: 1,
        totalRoles: 2,
        totalConversations: 2,
        totalEntries: 6,
        totalMemories: 2,
      });
      assert.equal((await readdir(avatarsDir)).length, 2);

      await detail
        .getByRole("button", { name: "删除角色", exact: true })
        .click();
      await confirmGroup
        .getByRole("button", { name: "确认删除", exact: true })
        .click();

      const sidebarNav = page.getByRole("navigation", { name: "角色" });
      await sidebarNav
        .getByText("待删角色", { exact: true })
        .waitFor({ state: "detached" });
      await page
        .locator(".role-hero-card")
        .getByText("保留角色", { exact: true })
        .waitFor();

      assert.deepEqual(queryRoleSnapshot(dataDir, role1.id, role1ConvId), {
        roles: 0,
        conversations: 0,
        entries: 0,
        memories: 0,
        totalRoles: 1,
        totalConversations: 1,
        totalEntries: 3,
        totalMemories: 1,
      });
      assert.deepEqual(queryRoleSnapshot(dataDir, role2.id, role2ConvId), {
        roles: 1,
        conversations: 1,
        entries: 3,
        memories: 1,
        totalRoles: 1,
        totalConversations: 1,
        totalEntries: 3,
        totalMemories: 1,
      });
      assert.deepEqual(await readdir(avatarsDir), [role2.avatar]);

      await detail
        .getByRole("button", { name: "删除角色", exact: true })
        .click();
      await confirmGroup
        .getByRole("button", { name: "确认删除", exact: true })
        .click();

      await page.getByText("欢迎来到 VirtualMate", { exact: true }).waitFor();
      await page
        .getByRole("heading", { name: "让陪伴，有自己的性格。" })
        .waitFor();
      assert.deepEqual(queryRoleSnapshot(dataDir, role2.id, role2ConvId), {
        roles: 0,
        conversations: 0,
        entries: 0,
        memories: 0,
        totalRoles: 0,
        totalConversations: 0,
        totalEntries: 0,
        totalMemories: 0,
      });
      assert.deepEqual(await readdir(avatarsDir), []);
      assert.deepEqual(pageErrors, []);
    }),
);

test(
  "QQ chat search, previews, Enter/Shift+Enter, Role Hub reset/draft isolation, and Token/Context popover",
  { timeout: 60000 },
  () =>
    withDesktop(async ({ launch, model }) => {
      const { page, pageErrors, consoleErrors } = await launch();

      await createRole(page, {
        name: "林雾",
        summary: "温柔咖啡学姐",
        soul: "温和细心",
      });
      await createRole(page, {
        name: "苏瑾",
        summary: "理性技术搭档",
        soul: "逻辑清晰",
      });

      // Shift+Enter inserts newline, Enter sends
      const composer = page.getByLabel("消息", { exact: true });
      await composer.fill("第一行");
      await composer.press("Shift+Enter");
      await composer.type("第二行");
      assert.equal(await composer.inputValue(), "第一行\n第二行");
      await composer.press("Enter");

      const turn = await model.accept();
      turn.start();
      turn.text("收到，两行我都看到了。");
      turn.finish("stop", {
        input_tokens: 1200,
        output_tokens: 300,
        cached_tokens: 600,
      });
      await settled(page)
        .getByText("收到，两行我都看到了。", { exact: true })
        .waitFor();

      // Sidebar preview & relative time update live
      const nav = page.getByRole("navigation", { name: "角色" });
      const sujinBtn = nav.getByRole("button").filter({ hasText: "苏瑾" });
      await sujinBtn
        .locator(".role-button-preview")
        .getByText("收到，两行我都看到了。", { exact: true })
        .waitFor();
      const timeLabel = await sujinBtn
        .locator(".role-button-time")
        .textContent();
      assert.match(timeLabel ?? "", /^\d{2}:\d{2}$/);

      // Search filtering in ChatSidebar
      const searchBox = page.getByLabel("搜索角色");
      await searchBox.fill("咖啡");
      await nav.getByRole("button").filter({ hasText: "林雾" }).waitFor();
      assert.equal(
        await nav.getByRole("button").filter({ hasText: "苏瑾" }).count(),
        0,
      );
      await searchBox.fill("");
      await sujinBtn.waitFor();

      // Token / Cache / Context bar & popover
      const usagePill = page.getByRole("button", {
        name: "上下文与 Token 用量",
      });
      const pillText = await usagePill.textContent();
      assert.match(pillText ?? "", /缓存 50%/);
      assert.match(pillText ?? "", /本次 ↑1\.2k ↓300/);
      await usagePill.click();
      const popover = page.getByRole("dialog", {
        name: "上下文与 Token 详情",
      });
      await popover.waitFor();
      await popover.getByText("实测", { exact: true }).waitFor();
      await popover.getByText("600 (50%)", { exact: true }).first().waitFor();
      await popover.getByText("fixture", { exact: true }).waitFor();
      await page.keyboard.press("Escape");
      await popover.waitFor({ state: "detached" });

      // Role Hub navigation, reset, and role-switch draft isolation
      await page.getByRole("button", { name: "角色中心", exact: true }).click();
      const nameInput = page.getByLabel("角色名称");
      await nameInput.fill("未保存草稿");
      await page.getByRole("button", { name: "重置", exact: true }).click();
      assert.equal(await nameInput.inputValue(), "苏瑾");

      await nameInput.fill("苏瑾草稿");
      await selectRole(page, "林雾");
      assert.equal(await page.getByLabel("角色名称").inputValue(), "林雾");
      await selectRole(page, "苏瑾");
      assert.equal(await page.getByLabel("角色名称").inputValue(), "苏瑾");

      // Settings return restores previousSection ("roles")
      await page.getByRole("button", { name: "全局设置", exact: true }).click();
      await page.locator('section[aria-label="全局设置"]').waitFor();
      await page.getByRole("button", { name: "返回", exact: true }).click();
      await page.locator(".role-hero-card").waitFor();

      await page.getByRole("button", { name: "去聊天", exact: true }).click();
      await page.locator("main > header").waitFor();

      assert.deepEqual(pageErrors, []);
      assert.deepEqual(consoleErrors, []);
    }),
);
