import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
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

function makeValidPng([r, g, b], width = 2, height = 2) {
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

    if (plan.toolCall) {
      const toolChunk = {
        id: "chatcmpl-stream",
        object: "chat.completion.chunk",
        created: 1700000000,
        model: body.model,
        choices: [
          {
            index: 0,
            delta: {
              role: "assistant",
              tool_calls: [
                {
                  index: 0,
                  id: plan.toolCall.id,
                  type: "function",
                  function: {
                    name: plan.toolCall.name,
                    arguments: JSON.stringify(plan.toolCall.arguments),
                  },
                },
              ],
            },
            finish_reason: null,
          },
        ],
      };
      const endChunk = {
        id: "chatcmpl-stream",
        object: "chat.completion.chunk",
        created: 1700000000,
        model: body.model,
        choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
        usage: { prompt_tokens: 18, completion_tokens: 8, total_tokens: 26 },
      };
      res.write(`data: ${JSON.stringify(toolChunk)}\n\n`);
      res.write(`data: ${JSON.stringify(endChunk)}\n\n`);
      res.write("data: [DONE]\n\n");
      res.end();
      return;
    }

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
      usage: { prompt_tokens: 16, completion_tokens: 6, total_tokens: 22 },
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
  const dataDir = await mkdtemp(path.join(tmpdir(), "virtualmate-models-"));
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
  }
}

function call(page, method, params = {}) {
  return page.evaluate(
    ({ method, params }) => globalThis.window.virtualmate.call(method, params),
    { method, params },
  );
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

const settled = (page) =>
  page.locator(".message.assistant:not([data-streaming])");

function readAppSettingsFromSqlite(dataDir) {
  const dbPath = path.join(dataDir, "virtualmate-v8.sqlite3");
  const db = new DatabaseSync(dbPath, { readOnly: true });
  try {
    const versionRow = db.prepare("PRAGMA user_version").get();
    const row = db
      .prepare("SELECT payload FROM app_settings WHERE id = 1")
      .get();
    return {
      userVersion: versionRow.user_version,
      rawPayload: row ? row.payload : null,
      parsed: row ? JSON.parse(row.payload) : null,
    };
  } finally {
    db.close();
  }
}

async function readSecretsFile(dataDir) {
  const secretsPath = path.join(dataDir, "model-secrets.json");
  const raw = await readFile(secretsPath, "utf8");
  return { raw, parsed: JSON.parse(raw) };
}

test(
  "model settings CRUD, masked key hint, SQLite/safeStorage isolation, ModelPicker switch, restart persistence, and deletion",
  { timeout: 90000 },
  () =>
    withDesktop(
      (entry) => {
        const latestUserText =
          entry.body.messages.filter((msg) => msg.role === "user").at(-1)
            ?.content ?? "";
        if (
          typeof latestUserText === "string" &&
          latestUserText.includes("重启后")
        ) {
          return { text: "重启后密钥与配置均正常。" };
        }
        return { text: "收到高思考强度回复。" };
      },
      async ({ launch, close, server, dataDir }) => {
        const secretOne = "sk-e2e-secret-9876";
        const secretTwo = "sk-vis-secret-4321";

        let page = await launch();

        // Renderer must never be allowed to call internal models.hydrate_secrets directly
        await assert.rejects(
          call(page, "models.hydrate_secrets", { secrets: { m1: "sk-x" } }),
          /无效操作/,
        );

        // Open Settings -> defaults to 模型 tab, secondary tab 能力与目录 switches cleanly
        await page
          .getByRole("button", { name: "全局设置", exact: true })
          .click();
        const panel = page.locator('section[aria-label="全局设置"]');
        await panel.waitFor();
        assert.equal(
          await panel
            .getByTestId("settings-tab-models")
            .getAttribute("aria-current"),
          "page",
        );
        await panel.getByTestId("models-empty-state").waitFor();
        await panel
          .getByTestId("models-count-subtitle")
          .getByText("0 个模型", { exact: true })
          .waitFor();

        await panel.getByTestId("settings-tab-capabilities").click();
        await panel.getByLabel("允许执行本机宿主命令（bash 总开关）").waitFor();
        await panel.getByTestId("settings-tab-models").click();
        await panel.getByTestId("models-empty-state").waitFor();

        // Add first model via UI form + preset + test connection
        await panel.getByTestId("empty-add-model-btn").click();
        const form = panel.getByTestId("model-form");
        await form.waitFor();

        await form.getByTestId("provider-preset-openai").click();
        assert.equal(
          await form.getByTestId("model-base-url-input").inputValue(),
          "https://api.openai.com/v1",
        );
        await form.getByTestId("provider-preset-deepseek").click();
        assert.equal(
          await form.getByTestId("model-base-url-input").inputValue(),
          "https://api.deepseek.com",
        );

        await form.getByTestId("model-name-input").fill("DeepSeek 主力");
        await form.getByTestId("model-id-input").fill("deepseek-chat");
        await form.getByTestId("model-base-url-input").fill(server.baseUrl);
        await form.getByTestId("model-api-key-input").fill(secretOne);
        assert.equal(
          await form.getByTestId("model-api-key-input").getAttribute("type"),
          "password",
        );
        await form.getByTestId("toggle-api-key-visibility").click();
        assert.equal(
          await form.getByTestId("model-api-key-input").getAttribute("type"),
          "text",
        );
        await form.getByTestId("toggle-api-key-visibility").click();

        await form.getByTestId("model-context-window-input").fill("200000");
        await form.getByTestId("model-supports-reasoning").check();

        // Test connection probe against local OpenAI mock server
        await form.getByTestId("test-model-btn").click();
        const testResult = form.getByTestId("model-test-result");
        await testResult.waitFor();
        await testResult.getByText("连接成功", { exact: true }).waitFor();
        const probeReq = server.requests.at(-1);
        assert.equal(probeReq.authorization, `Bearer ${secretOne}`);
        assert.equal(probeReq.body.stream, false);
        assert.equal(probeReq.body.model, "deepseek-chat");

        // Save model and inspect rendered card & masked edit form
        await form.getByTestId("save-model-btn").click();
        await form.waitFor({ state: "detached" });
        await panel
          .getByTestId("models-count-subtitle")
          .getByText("1 个模型", { exact: true })
          .waitFor();

        const stateAfterCreate = await call(page, "models.state");
        assert.equal(stateAfterCreate.models.length, 1);
        const modelOne = stateAfterCreate.models[0];
        assert.equal(modelOne.has_api_key, true);
        assert.equal(modelOne.api_key_hint, "sk-***9876");
        assert.equal("api_key" in modelOne, false);
        assert.equal(
          JSON.stringify(stateAfterCreate).includes(secretOne),
          false,
        );

        const cardOne = panel.getByTestId(`model-card-${modelOne.id}`);
        await cardOne.waitFor();
        await cardOne.getByText("DeepSeek 主力").waitFor();
        await cardOne.getByText("思考", { exact: true }).waitFor();
        await cardOne.getByText("当前使用", { exact: true }).waitFor();

        // Click card to open edit form -> shows masked hint and NEVER plaintext
        await cardOne.click();
        await form.waitFor();
        await form
          .getByTestId("saved-api-key-hint")
          .getByText("已保存 sk-***9876", { exact: true })
          .waitFor();
        assert.equal(
          await form.getByTestId("model-api-key-input").inputValue(),
          "",
        );
        const leakedInDom = await page.evaluate(
          (secret) =>
            globalThis.document.body.innerText.includes(secret) ||
            globalThis.document.documentElement.innerHTML.includes(secret),
          secretOne,
        );
        assert.equal(leakedInDom, false);

        // Inspect SQLite (virtualmate-v8.sqlite3) & model-secrets.json directly
        const sqliteState = readAppSettingsFromSqlite(dataDir);
        assert.equal(sqliteState.userVersion, 8);
        assert.ok(sqliteState.rawPayload);
        assert.equal(
          sqliteState.rawPayload.includes(secretOne),
          false,
          "plaintext API key must NEVER be stored in SQLite",
        );
        assert.equal(sqliteState.parsed.models.length, 1);
        assert.equal(sqliteState.parsed.models[0].id, modelOne.id);
        assert.equal("api_key" in sqliteState.parsed.models[0], false);
        assert.equal(sqliteState.parsed.active_chat_model_id, modelOne.id);

        const secretsAfterCreate = await readSecretsFile(dataDir);
        assert.equal(
          secretsAfterCreate.raw.includes(secretOne),
          false,
          "plaintext API key must NEVER appear verbatim in model-secrets.json",
        );
        assert.equal(secretsAfterCreate.parsed.version, 1);
        assert.ok(secretsAfterCreate.parsed.entries[modelOne.id]);
        assert.equal(
          secretsAfterCreate.parsed.entries[modelOne.id].encoding,
          stateAfterCreate.encryption_available
            ? "safeStorage"
            : "plain_base64",
        );

        // Edit first model name while keeping existing key
        await form.getByTestId("model-name-input").fill("DeepSeek 对话增强");
        await form.getByTestId("save-model-btn").click();
        await form.waitFor({ state: "detached" });
        await cardOne.getByText("DeepSeek 对话增强").waitFor();

        // Add second vision model (64k context, no reasoning)
        await panel.getByTestId("add-model-btn").click();
        await form.waitFor();
        await form.getByTestId("provider-preset-openai").click();
        await form.getByTestId("model-name-input").fill("GPT 识图");
        await form.getByTestId("model-id-input").fill("gpt-4o-vision");
        await form.getByTestId("model-base-url-input").fill(server.baseUrl);
        await form.getByTestId("model-api-key-input").fill(secretTwo);
        await form.getByTestId("model-context-window-input").fill("64000");
        await form.getByTestId("model-supports-vision").check();
        await form.getByTestId("save-model-btn").click();
        await form.waitFor({ state: "detached" });
        await panel
          .getByTestId("models-count-subtitle")
          .getByText("2 个模型", { exact: true })
          .waitFor();

        const stateAfterTwo = await call(page, "models.state");
        const modelTwo = stateAfterTwo.models.find(
          (item) => item.model_id === "gpt-4o-vision",
        );
        assert.ok(modelTwo);
        assert.equal(modelTwo.api_key_hint, "sk-***4321");

        // Leave Settings and create a role in Chat
        await panel.getByRole("button", { name: "返回", exact: true }).click();
        await panel.waitFor({ state: "detached" });
        await createRole(page, { name: "小岚", soul: "细致客观" });

        // Verify ContextUsageBar & ModelPicker reflect Model 1 (200k)
        const usagePill = page.getByRole("button", {
          name: "上下文与 Token 用量",
          exact: true,
        });
        await usagePill.getByText("/200k", { exact: false }).waitFor();

        const pickerTrigger = page.getByTestId("model-picker-trigger");
        await pickerTrigger.getByText("DeepSeek 对话增强").waitFor();
        await pickerTrigger.click();

        const popover = page.getByTestId("model-picker-popover");
        await popover.waitFor();

        // Switch active chat model to Model 2 (64k, no reasoning) -> ContextUsageBar updates immediately
        await popover.getByTestId(`model-picker-chat-${modelTwo.id}`).click();
        await pickerTrigger.getByText("GPT 识图").waitFor();
        await usagePill.getByText("/64k", { exact: false }).waitFor();
        await popover
          .getByTestId("reasoning-disabled-hint")
          .getByText("当前模型未开启思考强度支持")
          .waitFor();
        assert.equal(
          await popover.getByTestId("reasoning-effort-high").isDisabled(),
          true,
        );

        // Switch back to Model 1 (200k), set reasoning effort high & independent vision model Model 2
        await popover.getByTestId(`model-picker-chat-${modelOne.id}`).click();
        await pickerTrigger.getByText("DeepSeek 对话增强").waitFor();
        await usagePill.getByText("/200k", { exact: false }).waitFor();

        await popover.getByTestId("reasoning-effort-high").click();
        await popover
          .locator('[data-testid="reasoning-effort-high"][aria-pressed="true"]')
          .waitFor();
        await popover.getByTestId(`model-picker-vision-${modelTwo.id}`).click();
        await popover
          .locator(
            `[data-testid="model-picker-vision-${modelTwo.id}"][aria-selected="true"]`,
          )
          .waitFor();

        await page.keyboard.press("Escape");
        await popover.waitFor({ state: "detached" });

        // Send a chat message and verify real HTTP request uses hydrated secret & reasoning_effort
        const reqCountBeforeChat = server.requests.length;
        await send(page, "你好");
        await settled(page).getByText("收到高思考强度回复。").waitFor();
        const chatReq = server.requests[reqCountBeforeChat];
        assert.equal(chatReq.authorization, `Bearer ${secretOne}`);
        assert.equal(chatReq.body.model, "deepseek-chat");
        assert.equal(chatReq.body.reasoning_effort, "high");

        // Restart Electron against the SAME dataDir and verify full persistence & secret hydration
        await close();
        page = await launch();

        const restartedTrigger = page.getByTestId("model-picker-trigger");
        await restartedTrigger.getByText("DeepSeek 对话增强").waitFor();
        await page
          .getByRole("button", { name: "上下文与 Token 用量", exact: true })
          .getByText("/200k", { exact: false })
          .waitFor();

        await restartedTrigger.click();
        const restartedPopover = page.getByTestId("model-picker-popover");
        await restartedPopover.waitFor();
        await restartedPopover
          .locator(
            `[data-testid="model-picker-chat-${modelOne.id}"][aria-selected="true"]`,
          )
          .waitFor();
        await restartedPopover
          .locator('[data-testid="reasoning-effort-high"][aria-pressed="true"]')
          .waitFor();
        await restartedPopover
          .locator(
            `[data-testid="model-picker-vision-${modelTwo.id}"][aria-selected="true"]`,
          )
          .waitFor();
        await page.keyboard.press("Escape");
        await restartedPopover.waitFor({ state: "detached" });

        // Verify hydrated secret works across restart
        const reqCountAfterRestart = server.requests.length;
        await send(page, "重启后继续");
        await settled(page).getByText("重启后密钥与配置均正常。").waitFor();
        const postRestartReq = server.requests[reqCountAfterRestart];
        assert.equal(postRestartReq.authorization, `Bearer ${secretOne}`);
        assert.equal(postRestartReq.body.model, "deepseek-chat");
        assert.equal(postRestartReq.body.reasoning_effort, "high");

        // Open Settings and delete both models cleanly
        await page
          .getByRole("button", { name: "全局设置", exact: true })
          .click();
        const settingsAfterRestart = page.locator(
          'section[aria-label="全局设置"]',
        );
        await settingsAfterRestart.waitFor();

        // Confirm masked hint survived restart before deleting
        await settingsAfterRestart
          .getByTestId(`model-card-${modelOne.id}`)
          .click();
        await settingsAfterRestart
          .getByTestId("saved-api-key-hint")
          .getByText("已保存 sk-***9876", { exact: true })
          .waitFor();
        await settingsAfterRestart.getByTestId("cancel-model-btn").click();

        // Delete Model 2 first -> resets vision_model_id cleanly
        await settingsAfterRestart
          .getByTestId(`model-card-${modelTwo.id}`)
          .click();
        await settingsAfterRestart.getByTestId("delete-model-btn").click();
        await settingsAfterRestart
          .getByTestId("confirm-delete-model-btn")
          .click();
        await settingsAfterRestart
          .getByTestId("model-form")
          .waitFor({ state: "detached" });
        await waitForCount(
          settingsAfterRestart.getByTestId(`model-card-${modelTwo.id}`),
          0,
        );
        await settingsAfterRestart
          .getByTestId("models-count-subtitle")
          .getByText("1 个模型", { exact: true })
          .waitFor();

        const stateAfterFirstDelete = await call(page, "models.state");
        assert.equal(stateAfterFirstDelete.vision_model_id, null);
        const secretsAfterFirstDelete = await readSecretsFile(dataDir);
        assert.equal(
          Object.hasOwn(secretsAfterFirstDelete.parsed.entries, modelTwo.id),
          false,
        );
        assert.equal(
          Object.hasOwn(secretsAfterFirstDelete.parsed.entries, modelOne.id),
          true,
        );

        // Delete Model 1 -> returns to empty state and clears secrets
        await settingsAfterRestart
          .getByTestId(`model-card-${modelOne.id}`)
          .click();
        await settingsAfterRestart.getByTestId("delete-model-btn").click();
        await settingsAfterRestart
          .getByTestId("confirm-delete-model-btn")
          .click();
        await settingsAfterRestart.getByTestId("models-empty-state").waitFor();
        await settingsAfterRestart
          .getByTestId("models-count-subtitle")
          .getByText("0 个模型", { exact: true })
          .waitFor();

        const finalSqlite = readAppSettingsFromSqlite(dataDir);
        assert.deepEqual(finalSqlite.parsed.models, []);
        assert.equal(finalSqlite.parsed.active_chat_model_id, null);
        assert.equal(finalSqlite.parsed.vision_model_id, null);
        const finalSecrets = await readSecretsFile(dataDir);
        assert.deepEqual(finalSecrets.parsed.entries, {});
      },
    ),
);

test(
  "independent ImageDescriber delegates read_file PNG to vision_model_id when active chat model is text-only",
  { timeout: 60000 },
  () =>
    withDesktop(
      (entry) => {
        if (entry.body.model === "gpt-4o-vision") {
          return { text: "一张绿色 2x2 测试图。" };
        }
        const hasToolResult = entry.body.messages.some(
          (msg) => msg.role === "tool",
        );
        if (!hasToolResult) {
          return {
            toolCall: {
              id: "call-read-img-1",
              name: "read_file",
              arguments: { path: "sample.png" },
            },
          };
        }
        return { text: "识图结果：一张绿色 2x2 测试图。" };
      },
      async ({ launch, server }) => {
        const page = await launch();

        const created = await call(page, "models.create", {
          name: "纯文本主模型",
          provider: "deepseek",
          base_url: server.baseUrl,
          model_id: "deepseek-chat",
          supports_vision: false,
          supports_reasoning: false,
          api_key: "sk-text-main-1111",
        });
        const chatModelId = created.models[0].id;

        const withVision = await call(page, "models.create", {
          name: "独立识图模型",
          provider: "openai",
          base_url: server.baseUrl,
          model_id: "gpt-4o-vision",
          supports_vision: true,
          supports_reasoning: false,
          api_key: "sk-vision-helper-2222",
        });
        const visionModelId = withVision.models.find(
          (item) => item.model_id === "gpt-4o-vision",
        ).id;

        await createRole(page, { name: "小岚", soul: "客观细心" });
        const [role] = await call(page, "roles.list");
        await writeFile(
          path.join(role.effective_workspace_dir, "sample.png"),
          makeValidPng([0, 180, 90]),
        );

        // Select independent vision model via ModelPicker UI
        await page.getByTestId("model-picker-trigger").click();
        const popover = page.getByTestId("model-picker-popover");
        await popover.waitFor();
        await popover.getByTestId(`model-picker-chat-${chatModelId}`).click();
        await popover
          .getByTestId(`model-picker-vision-${visionModelId}`)
          .click();
        await popover
          .locator(
            `[data-testid="model-picker-vision-${visionModelId}"][aria-selected="true"]`,
          )
          .waitFor();
        await page.keyboard.press("Escape");
        await popover.waitFor({ state: "detached" });

        await send(page, "请读取 sample.png");
        await settled(page)
          .getByText("识图结果：一张绿色 2x2 测试图。")
          .waitFor();

        // Expect 3 HTTP calls: 1) text chat requests read_file, 2) vision describer describes PNG, 3) text chat summarizes
        assert.equal(server.requests.length, 3);
        const [firstChatReq, visionReq, secondChatReq] = server.requests;

        assert.equal(firstChatReq.body.model, "deepseek-chat");
        assert.equal(firstChatReq.authorization, "Bearer sk-text-main-1111");

        assert.equal(visionReq.body.model, "gpt-4o-vision");
        assert.equal(visionReq.authorization, "Bearer sk-vision-helper-2222");
        assert.equal(
          visionReq.body.messages.some(
            (msg) =>
              Array.isArray(msg.content) &&
              msg.content.some((part) => part.type === "image_url"),
          ),
          true,
          "vision model request must carry transient image_url",
        );

        assert.equal(secondChatReq.body.model, "deepseek-chat");
        assert.equal(
          secondChatReq.body.messages.some(
            (msg) =>
              Array.isArray(msg.content) &&
              msg.content.some((part) => part.type === "image_url"),
          ),
          false,
          "text-only main chat model must NOT receive raw image_url",
        );
        const toolMsg = secondChatReq.body.messages.find(
          (msg) => msg.role === "tool",
        );
        assert.ok(toolMsg);
        assert.match(toolMsg.content, /一张绿色 2x2 测试图/);
      },
    ),
);
