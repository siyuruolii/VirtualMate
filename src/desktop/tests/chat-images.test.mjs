import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readdir, rm, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { deflateSync } from "node:zlib";
import { _electron as electron } from "playwright";
import { waitForCount } from "./ui-helpers.mjs";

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

function makeValidPng([r, g, b], width = 4, height = 4) {
  const signature = Buffer.from([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
  ]);
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;
  ihdr[9] = 6;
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

function createGate() {
  let resolveGate;
  const promise = new Promise((resolve) => {
    resolveGate = resolve;
  });
  return {
    wait: () => promise,
    release: () => resolveGate(),
  };
}

async function startOpenAiMockServer(handler) {
  const requests = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) {
      chunks.push(chunk);
    }
    const rawBody = Buffer.concat(chunks).toString("utf8");
    const body = rawBody ? JSON.parse(rawBody) : null;
    const entry = {
      method: req.method,
      url: req.url,
      authorization: req.headers.authorization ?? null,
      body,
    };
    requests.push(entry);

    if (req.method !== "POST" || req.url !== "/v1/chat/completions") {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { message: "Not found" } }));
      return;
    }

    if (body && body.stream === false) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          id: "chatcmpl-probe",
          object: "chat.completion",
          created: 1700000000,
          model: body.model,
          choices: [
            {
              index: 0,
              message: { role: "assistant", content: "ok" },
              finish_reason: "stop",
            },
          ],
          usage: {
            prompt_tokens: 2,
            completion_tokens: 1,
            total_tokens: 3,
          },
        }),
      );
      return;
    }

    const plan = await handler(entry, requests);
    res.writeHead(200, {
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "no-cache",
      Connection: "keep-alive",
    });

    const textChunk = {
      id: "chatcmpl-stream",
      object: "chat.completion.chunk",
      created: 1700000000,
      model: body.model,
      choices: [
        {
          index: 0,
          delta: { role: "assistant", content: plan.text },
          finish_reason: null,
        },
      ],
    };
    const endChunk = {
      id: "chatcmpl-stream",
      object: "chat.completion.chunk",
      created: 1700000000,
      model: body.model,
      choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
      usage: { prompt_tokens: 18, completion_tokens: 8, total_tokens: 26 },
    };
    res.write(`data: ${JSON.stringify(textChunk)}\n\n`);
    res.write(`data: ${JSON.stringify(endChunk)}\n\n`);
    res.write("data: [DONE]\n\n");
    res.end();
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  return {
    port: address.port,
    baseUrl: `http://127.0.0.1:${address.port}/v1`,
    requests,
    async close() {
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

async function withDesktop(handler, exercise) {
  const dataDir = await mkdtemp(
    path.join(tmpdir(), "virtualmate-chat-images-"),
  );
  const fixtureDir = await mkdtemp(
    path.join(tmpdir(), "virtualmate-image-fixtures-"),
  );
  const server = await startOpenAiMockServer(handler);
  const environment = {
    ...process.env,
    VIRTUALMATE_DATA_DIR: dataDir,
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
  };
  delete environment.ELECTRON_RUN_AS_NODE;
  delete environment.VIRTUALMATE_MODEL_MODE;
  delete environment.VIRTUALMATE_MODEL_FIXTURE_PORT;
  delete environment.OPENAI_API_KEY;
  delete environment.OPENAI_BASE_URL;
  delete environment.OPENAI_MODEL;
  delete environment.VIRTUALMATE_MODEL_CONTEXT_WINDOW;
  delete environment.VIRTUALMATE_MODEL_VISION;
  delete environment.VIRTUALMATE_PROJECT_ROOT;

  let application;
  try {
    await exercise({
      server,
      dataDir,
      fixtureDir,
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
    if (application) await application.close();
    await server.close();
    await rm(dataDir, { recursive: true, force: true });
    await rm(fixtureDir, { recursive: true, force: true });
  }
}

function call(page, method, params = {}) {
  return page.evaluate(
    ({ method, params }) => globalThis.window.virtualmate.call(method, params),
    { method, params },
  );
}

async function addModelViaSettings(
  page,
  { name, modelId, baseUrl, apiKey, supportsVision = false },
) {
  await page.getByRole("button", { name: "全局设置", exact: true }).click();
  const panel = page.locator('section[aria-label="全局设置"]');
  await panel.waitFor();
  const emptyAdd = panel.getByTestId("empty-add-model-btn");
  if ((await emptyAdd.count()) > 0) {
    await emptyAdd.click();
  } else {
    await panel.getByTestId("add-model-btn").click();
  }
  const form = panel.getByTestId("model-form");
  await form.waitFor();
  await form.getByTestId("model-name-input").fill(name);
  await form.getByTestId("model-id-input").fill(modelId);
  await form.getByTestId("model-base-url-input").fill(baseUrl);
  await form.getByTestId("model-api-key-input").fill(apiKey);
  const visionCheckbox = form.getByTestId("model-supports-vision");
  if (supportsVision) {
    await visionCheckbox.check();
  } else {
    await visionCheckbox.uncheck();
  }
  await form.getByTestId("save-model-btn").click();
  await form.waitFor({ state: "detached" });
  await panel.getByRole("button", { name: "返回", exact: true }).click();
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

const settled = (page) =>
  page.locator(".message.assistant:not([data-streaming])");

function messageHasImageUrl(msg) {
  return (
    Array.isArray(msg.content) &&
    msg.content.some(
      (part) =>
        part.type === "image_url" &&
        typeof part.image_url?.url === "string" &&
        part.image_url.url.startsWith("data:image/"),
    )
  );
}

function readConversationEntriesFromSqlite(dataDir) {
  const dbPath = path.join(dataDir, "virtualmate-v8.sqlite3");
  const db = new DatabaseSync(dbPath, { readOnly: true });
  try {
    const versionRow = db.prepare("PRAGMA user_version").get();
    const rows = db
      .prepare("SELECT entry_id, kind, payload FROM conversation_entries")
      .all();
    return {
      userVersion: versionRow.user_version,
      rows: rows.map((row) => ({
        entryId: row.entry_id,
        kind: row.kind,
        rawPayload: row.payload,
        parsedPayload: JSON.parse(row.payload),
      })),
    };
  } finally {
    db.close();
  }
}

async function waitForLoadedThumbnails(page, expectedCount) {
  const thumbs = page.getByTestId("message-image-thumb");
  await waitForCount(thumbs, expectedCount);
  await page.waitForFunction((count) => {
    const imgs = Array.from(
      globalThis.document.querySelectorAll(
        '[data-testid="message-image-thumb"]',
      ),
    );
    return (
      imgs.length === count &&
      imgs.every((img) => img.complete && img.naturalWidth > 0)
    );
  }, expectedCount);
  return thumbs;
}

test(
  "direct vision image-only & text+image, no-vision guard, lightbox, older-turn degradation, restart persistence, zero-base64 SQLite, and role-delete cleanup",
  { timeout: 120000 },
  () => {
    const firstReplyGate = createGate();
    return withDesktop(
      async (entry, requests) => {
        if (requests.length === 1) {
          await firstReplyGate.wait();
          return { text: "我看到了红色 4x4 图片。" };
        }
        if (requests.length === 2) {
          return { text: "我看到了蓝色图片与文字说明。" };
        }
        return { text: "两张图片均已处理。" };
      },
      async ({ launch, close, server, dataDir, fixtureDir }) => {
        const redPngBuffer = makeValidPng([220, 40, 40], 4, 4);
        const bluePngBuffer = makeValidPng([40, 90, 220], 4, 4);
        const redPngPath = path.join(fixtureDir, "red-sample.png");
        const bluePngPath = path.join(fixtureDir, "blue-sample.png");
        await writeFile(redPngPath, redPngBuffer);
        await writeFile(bluePngPath, bluePngBuffer);

        let page = await launch();

        // Add a text-only chat model first
        await addModelViaSettings(page, {
          name: "主力对话模型",
          modelId: "vision-or-text-model",
          baseUrl: server.baseUrl,
          apiKey: "sk-chat-images-1111",
          supportsVision: false,
        });
        await createRole(page, { name: "小岚", soul: "细心观察画面细节" });

        const modelsState = await call(page, "models.state");
        const chatModel = modelsState.models[0];
        assert.ok(chatModel);

        // Attach an image while model is text-only -> warning banner renders & submit disabled
        const fileInput = page.getByTestId("attach-image-input");
        await fileInput.setInputFiles(redPngPath);
        await page.getByTestId("pending-images-strip").waitFor();
        await page
          .getByTestId("pending-images-count")
          .getByText("1/4", { exact: true })
          .waitFor();
        await page.getByTestId("vision-unsupported-banner").waitFor();

        const sendButton = page.getByRole("button", {
          name: "发送",
          exact: true,
        });
        assert.equal(await sendButton.isDisabled(), true);

        // Remove the pending image -> strip & warning disappear
        await page.locator('[data-testid^="remove-pending-image-"]').click();
        await page
          .getByTestId("pending-images-strip")
          .waitFor({ state: "detached" });
        await page
          .getByTestId("vision-unsupported-banner")
          .waitFor({ state: "detached" });

        // Re-attach PNG and enable supports_vision via Settings shortcut in warning banner
        await fileInput.setInputFiles(redPngPath);
        await page.getByTestId("vision-unsupported-banner").waitFor();
        await page.getByTestId("vision-open-settings-btn").click();
        const settingsPanel = page.locator('section[aria-label="全局设置"]');
        await settingsPanel.waitFor();
        await settingsPanel.getByTestId(`model-card-${chatModel.id}`).click();
        await settingsPanel.getByTestId("model-supports-vision").check();
        await settingsPanel.getByTestId("save-model-btn").click();
        await settingsPanel
          .getByTestId("model-form")
          .waitFor({ state: "detached" });
        await settingsPanel
          .getByRole("button", { name: "返回", exact: true })
          .click();
        await settingsPanel.waitFor({ state: "detached" });

        // Pending image persisted across settings navigation; banner gone & submit enabled
        await page.getByTestId("pending-images-strip").waitFor();
        await page
          .getByTestId("vision-unsupported-banner")
          .waitFor({ state: "detached" });
        assert.equal(await sendButton.isDisabled(), false);

        // Send image-only message (empty text draft) & verify [图片] sidebar preview while turn streams
        await sendButton.click();
        await page
          .locator(".role-button-preview")
          .getByText("[图片]", { exact: true })
          .waitFor();
        firstReplyGate.release();
        await settled(page).nth(0).waitFor();
        await settled(page)
          .nth(0)
          .getByText("我看到了红色 4x4 图片。")
          .waitFor();

        // Request 1 must carry multimodal image_url on the latest user turn
        assert.equal(server.requests.length, 1);
        const firstReqUsers = server.requests[0].body.messages.filter(
          (msg) => msg.role === "user",
        );
        assert.equal(firstReqUsers.length, 1);
        assert.equal(messageHasImageUrl(firstReqUsers[0]), true);

        // Verify thumbnail renders via virtualmate-attachment://file/... with naturalWidth > 0
        const thumbsAfterFirst = await waitForLoadedThumbnails(page, 1);
        const firstSrc = await thumbsAfterFirst.nth(0).getAttribute("src");
        assert.match(
          firstSrc ?? "",
          /^virtualmate-attachment:\/\/file\/[0-9a-f]{32}\.png$/,
        );

        // Click thumbnail -> opens lightbox; Escape dismisses it
        await thumbsAfterFirst.nth(0).click();
        const lightbox = page.getByTestId("image-lightbox");
        await lightbox.waitFor();
        await page.waitForFunction(() => {
          const img = globalThis.document.querySelector(".image-lightbox-img");
          return Boolean(img && img.complete && img.naturalWidth > 0);
        });
        assert.equal(
          await lightbox.locator(".image-lightbox-img").getAttribute("src"),
          firstSrc,
        );
        await page.keyboard.press("Escape");
        await lightbox.waitFor({ state: "detached" });

        // Re-open lightbox and dismiss via close button
        await thumbsAfterFirst.nth(0).click();
        await lightbox.waitFor();
        await page.getByTestId("image-lightbox-close").click();
        await lightbox.waitFor({ state: "detached" });

        // Send text + image message
        await fileInput.setInputFiles(bluePngPath);
        await page.getByTestId("pending-images-strip").waitFor();
        await page.getByLabel("消息", { exact: true }).fill("请对比这张蓝图");
        await sendButton.click();
        await settled(page).nth(1).waitFor();
        await settled(page)
          .nth(1)
          .getByText("我看到了蓝色图片与文字说明。")
          .waitFor();
        await waitForLoadedThumbnails(page, 2);

        // Request 2 must carry image_url ONLY on the latest user turn; older turn is text placeholder
        assert.equal(server.requests.length, 2);
        const secondReqUsers = server.requests[1].body.messages.filter(
          (msg) => msg.role === "user",
        );
        assert.equal(secondReqUsers.length, 2);
        assert.equal(messageHasImageUrl(secondReqUsers[0]), false);
        assert.match(
          secondReqUsers[0].content,
          /\[用户发送了图片（image\/png，4×4）\]/,
        );
        assert.equal(messageHasImageUrl(secondReqUsers[1]), true);
        assert.equal(
          secondReqUsers[1].content.some(
            (part) => part.type === "text" && part.text === "请对比这张蓝图",
          ),
          true,
        );

        // Send third text-only follow-up -> NO user turn carries image_url
        await page.getByLabel("消息", { exact: true }).fill("总结一下这两张图");
        await sendButton.click();
        await settled(page).nth(2).waitFor();
        await settled(page).nth(2).getByText("两张图片均已处理。").waitFor();

        assert.equal(server.requests.length, 3);
        const thirdReq = server.requests[2];
        assert.equal(
          thirdReq.body.messages.some((msg) => messageHasImageUrl(msg)),
          false,
          "older image turns must degrade to text placeholders on follow-up turns",
        );
        const thirdReqUsers = thirdReq.body.messages.filter(
          (msg) => msg.role === "user",
        );
        assert.equal(thirdReqUsers.length, 3);
        assert.match(
          thirdReqUsers[0].content,
          /\[用户发送了图片（image\/png，4×4）\]/,
        );
        assert.match(
          thirdReqUsers[1].content,
          /\[用户发送了图片（image\/png，4×4）\]/,
        );

        // Inspect SQLite conversation_entries: ZERO base64 persisted, attachments exist on disk
        const sqliteState = readConversationEntriesFromSqlite(dataDir);
        assert.equal(sqliteState.userVersion, 8);
        const redBase64 = redPngBuffer.toString("base64");
        const blueBase64 = bluePngBuffer.toString("base64");
        const attachmentFilenames = [];
        for (const row of sqliteState.rows) {
          assert.equal(row.rawPayload.includes("data:image/"), false);
          assert.equal(row.rawPayload.includes(redBase64), false);
          assert.equal(row.rawPayload.includes(blueBase64), false);
          if (
            row.kind === "message" &&
            Array.isArray(row.parsedPayload?.content)
          ) {
            for (const block of row.parsedPayload.content) {
              if (block.type === "image") {
                assert.match(block.filename, /^[0-9a-f]{32}\.png$/);
                assert.equal("base64" in block, false);
                assert.equal("data_base64" in block, false);
                attachmentFilenames.push(block.filename);
              }
            }
          }
        }
        assert.equal(attachmentFilenames.length, 2);

        const attachmentsDir = path.join(dataDir, "attachments");
        for (const filename of attachmentFilenames) {
          const fileStat = await stat(path.join(attachmentsDir, filename));
          assert.ok(fileStat.isFile() && fileStat.size > 0);
        }

        // Restart Electron against the SAME VIRTUALMATE_DATA_DIR and verify thumbnails still render
        await close();
        page = await launch();
        const restartedThumbs = await waitForLoadedThumbnails(page, 2);
        const restartedSrcs = [
          await restartedThumbs.nth(0).getAttribute("src"),
          await restartedThumbs.nth(1).getAttribute("src"),
        ];
        assert.deepEqual(
          restartedSrcs,
          attachmentFilenames.map(
            (name) => `virtualmate-attachment://file/${name}`,
          ),
        );

        // Delete the role and verify attachment files in <dataDir>/attachments/ are cleaned up
        await page
          .getByRole("button", { name: "角色中心", exact: true })
          .click();
        await page
          .getByRole("button", { name: "删除角色", exact: true })
          .click();
        await page
          .getByRole("button", { name: "确认删除", exact: true })
          .click();
        await page.getByRole("button", { name: "创建第一个角色" }).waitFor();

        const remainingAttachments = await readdir(attachmentsDir);
        assert.deepEqual(remainingAttachments, []);
      },
    );
  },
);

test(
  "separate vision_model_id bridge sends image_url only to vision model and passes extracted description to text-only chat model",
  { timeout: 120000 },
  () =>
    withDesktop(
      (entry) => {
        if (entry.body.model === "gpt-4o-vision") {
          return { text: "画面中心是一个 4x4 纯绿色测试方块。" };
        }
        return { text: "已收到图片描述，这是一个绿色方块。" };
      },
      async ({ launch, server, dataDir, fixtureDir }) => {
        const greenPngBuffer = makeValidPng([20, 190, 90], 4, 4);
        const greenPngPath = path.join(fixtureDir, "green-sample.png");
        await writeFile(greenPngPath, greenPngBuffer);

        const page = await launch();

        await addModelViaSettings(page, {
          name: "纯文本主模型",
          modelId: "deepseek-chat",
          baseUrl: server.baseUrl,
          apiKey: "sk-text-main-1111",
          supportsVision: false,
        });
        await addModelViaSettings(page, {
          name: "独立识图模型",
          modelId: "gpt-4o-vision",
          baseUrl: server.baseUrl,
          apiKey: "sk-vision-bridge-2222",
          supportsVision: true,
        });
        await createRole(page, { name: "阿衡", soul: "严谨客观" });

        const modelsState = await call(page, "models.state");
        const textModel = modelsState.models.find(
          (item) => item.model_id === "deepseek-chat",
        );
        const visionModel = modelsState.models.find(
          (item) => item.model_id === "gpt-4o-vision",
        );
        assert.ok(textModel);
        assert.ok(visionModel);

        // Select text-only chat model & independent vision_model_id via ModelPicker
        await page.getByTestId("model-picker-trigger").click();
        const popover = page.getByTestId("model-picker-popover");
        await popover.waitFor();
        await popover.getByTestId(`model-picker-chat-${textModel.id}`).click();
        await popover
          .locator(
            `[data-testid="model-picker-chat-${textModel.id}"][aria-selected="true"]`,
          )
          .waitFor();
        await popover
          .getByTestId(`model-picker-vision-${visionModel.id}`)
          .click();
        await popover
          .locator(
            `[data-testid="model-picker-vision-${visionModel.id}"][aria-selected="true"]`,
          )
          .waitFor();
        await page.keyboard.press("Escape");
        await popover.waitFor({ state: "detached" });

        // Attach PNG & send message -> no warning banner because vision_model_id is selected
        await page
          .getByTestId("attach-image-input")
          .setInputFiles(greenPngPath);
        await page.getByTestId("pending-images-strip").waitFor();
        await page
          .getByTestId("vision-unsupported-banner")
          .waitFor({ state: "detached" });
        await page
          .getByLabel("消息", { exact: true })
          .fill("请说明这张附件图片的内容");
        await page.getByRole("button", { name: "发送", exact: true }).click();

        await settled(page).nth(0).waitFor();
        await settled(page)
          .nth(0)
          .getByText("已收到图片描述，这是一个绿色方块。")
          .waitFor();
        await waitForLoadedThumbnails(page, 1);

        // Expect 2 HTTP calls: 1) vision describer receives image_url, 2) text chat receives objective description without image_url
        assert.equal(server.requests.length, 2);
        const [visionReq, chatReq] = server.requests;

        assert.equal(visionReq.body.model, "gpt-4o-vision");
        assert.equal(visionReq.authorization, "Bearer sk-vision-bridge-2222");
        assert.equal(
          visionReq.body.messages.some((msg) => messageHasImageUrl(msg)),
          true,
          "vision model request must carry transient image_url",
        );

        assert.equal(chatReq.body.model, "deepseek-chat");
        assert.equal(chatReq.authorization, "Bearer sk-text-main-1111");
        assert.equal(
          chatReq.body.messages.some((msg) => messageHasImageUrl(msg)),
          false,
          "text-only chat model must NOT receive raw image_url",
        );
        const latestChatUser = chatReq.body.messages
          .filter((msg) => msg.role === "user")
          .at(-1);
        assert.ok(latestChatUser);
        assert.equal(typeof latestChatUser.content, "string");
        assert.match(
          latestChatUser.content,
          /画面中心是一个 4x4 纯绿色测试方块/,
        );
        assert.match(latestChatUser.content, /请说明这张附件图片的内容/);

        // Confirm zero base64 persisted in SQLite
        const sqliteState = readConversationEntriesFromSqlite(dataDir);
        const greenBase64 = greenPngBuffer.toString("base64");
        for (const row of sqliteState.rows) {
          assert.equal(row.rawPayload.includes("data:image/"), false);
          assert.equal(row.rawPayload.includes(greenBase64), false);
        }
      },
    ),
);
