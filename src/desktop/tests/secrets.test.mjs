import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const {
  SECRET_FILE_NAME,
  createModelSecretStore,
  dispatchModelCall,
} = require("../secrets.cjs");

const currentDir = path.dirname(fileURLToPath(import.meta.url));
const mainCjsPath = path.resolve(currentDir, "../main.cjs");

function createMockSafeStorage({ available = true } = {}) {
  const prefix = "enc:v1:";
  return {
    isEncryptionAvailable: () => available,
    encryptString: (plaintext) => Buffer.from(`${prefix}${plaintext}`, "utf8"),
    decryptString: (buffer) => {
      const text = Buffer.from(buffer).toString("utf8");
      if (!text.startsWith(prefix)) {
        throw new Error("corrupt ciphertext");
      }
      return text.slice(prefix.length);
    },
  };
}

test("ModelSecretStore encrypts with safeStorage, writes atomically, and never stores plaintext", () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "vm-secrets-enc-"));
  try {
    const store = createModelSecretStore(dataDir, {
      safeStorage: createMockSafeStorage({ available: true }),
    });
    assert.equal(store.isEncryptionAvailable(), true);
    assert.deepEqual(store.readAll(), {
      secrets: {},
      encryption_available: true,
    });

    const apiKey = "sk-dpapi-secret-998877";
    store.set("model-a", `  ${apiKey}  `);
    assert.equal(store.get("model-a"), apiKey);
    assert.deepEqual(store.readAll(), {
      secrets: { "model-a": apiKey },
      encryption_available: true,
    });

    const secretFile = path.join(dataDir, SECRET_FILE_NAME);
    const rawDisk = fs.readFileSync(secretFile, "utf8");
    assert.ok(
      !rawDisk.includes(apiKey),
      "plaintext key must not appear on disk",
    );
    const parsed = JSON.parse(rawDisk);
    assert.equal(parsed.entries["model-a"].encoding, "safeStorage");

    // No leftover temp files
    const entries = fs.readdirSync(dataDir);
    assert.deepEqual(entries, [SECRET_FILE_NAME]);

    // Deleting removes key cleanly
    assert.equal(store.delete("model-a"), true);
    assert.equal(store.delete("model-a"), false);
    assert.equal(store.get("model-a"), null);
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test("ModelSecretStore falls back gracefully when safeStorage encryption is unavailable", () => {
  const dataDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "vm-secrets-fallback-"),
  );
  try {
    const store = createModelSecretStore(dataDir, {
      safeStorage: createMockSafeStorage({ available: false }),
    });
    assert.equal(store.isEncryptionAvailable(), false);

    store.set("model-ci", "sk-headless-ci-1234");
    assert.deepEqual(store.readAll(), {
      secrets: { "model-ci": "sk-headless-ci-1234" },
      encryption_available: false,
    });
    const parsed = JSON.parse(
      fs.readFileSync(path.join(dataDir, SECRET_FILE_NAME), "utf8"),
    );
    assert.equal(parsed.entries["model-ci"].encoding, "plain_base64");

    // Corrupted JSON recovers gracefully to empty
    fs.writeFileSync(path.join(dataDir, SECRET_FILE_NAME), "{not-valid-json");
    assert.deepEqual(store.readAll(), {
      secrets: {},
      encryption_available: false,
    });
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test("dispatchModelCall syncs secrets on models.create/update/delete only after backend success and skips models.test", async () => {
  const dataDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "vm-secrets-dispatch-"),
  );
  try {
    const store = createModelSecretStore(dataDir, {
      safeStorage: createMockSafeStorage({ available: true }),
    });

    // Failed backend create must NOT persist secret
    await assert.rejects(
      () =>
        dispatchModelCall(
          "models.create",
          {
            id: "m-fail",
            name: "Bad",
            api_key: "sk-should-not-save",
          },
          async () => {
            throw new Error("validation error");
          },
          store,
        ),
      /validation error/,
    );
    assert.equal(store.get("m-fail"), null);

    // Successful create assigns id if omitted and persists secret
    const forwardedCreates = [];
    const created = await dispatchModelCall(
      "models.create",
      {
        name: "Good",
        api_key: "sk-initial-1111",
      },
      async (method, params) => {
        forwardedCreates.push({ method, params });
        return { ok: true, assigned: params.id };
      },
      store,
    );
    assert.equal(forwardedCreates.length, 1);
    assert.ok(
      typeof created.assigned === "string" && created.assigned.length > 0,
    );
    assert.equal(store.get(created.assigned), "sk-initial-1111");

    // models.test never mutates secrets file
    await dispatchModelCall(
      "models.test",
      { id: created.assigned, api_key: "sk-temporary-probe" },
      async () => ({ ok: true, latency_ms: 12, message: "连接成功" }),
      store,
    );
    assert.equal(store.get(created.assigned), "sk-initial-1111");

    // models.update keep preserves secret
    await dispatchModelCall(
      "models.update",
      { id: created.assigned, api_key_change: "keep" },
      async () => ({ ok: true }),
      store,
    );
    assert.equal(store.get(created.assigned), "sk-initial-1111");

    // models.update replace updates secret
    await dispatchModelCall(
      "models.update",
      {
        id: created.assigned,
        api_key_change: "replace",
        api_key: "sk-replaced-2222",
      },
      async () => ({ ok: true }),
      store,
    );
    assert.equal(store.get(created.assigned), "sk-replaced-2222");

    // models.update clear deletes secret
    await dispatchModelCall(
      "models.update",
      { id: created.assigned, api_key_change: "clear" },
      async () => ({ ok: true }),
      store,
    );
    assert.equal(store.get(created.assigned), null);

    // models.delete deletes secret
    store.set(created.assigned, "sk-before-delete-3333");
    await dispatchModelCall(
      "models.delete",
      { id: created.assigned },
      async () => null,
      store,
    );
    assert.equal(store.get(created.assigned), null);
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test("main.cjs exposes models.* methods to renderer allowlist and excludes models.hydrate_secrets", () => {
  const source = fs.readFileSync(mainCjsPath, "utf8");
  const setMatch = source.match(/const methods = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(setMatch, "methods allowlist must exist in main.cjs");
  const allowlistText = setMatch[1];
  for (const method of [
    "models.state",
    "models.create",
    "models.update",
    "models.delete",
    "models.select",
    "models.test",
  ]) {
    assert.ok(
      allowlistText.includes(`"${method}"`),
      `${method} must be in main.cjs renderer allowlist`,
    );
  }
  assert.ok(
    !allowlistText.includes("models.hydrate_secrets"),
    "models.hydrate_secrets must NEVER be in main.cjs renderer allowlist",
  );
  assert.ok(
    source.includes('"models.hydrate_secrets"'),
    "main.cjs must call models.hydrate_secrets internally on startup",
  );
});
