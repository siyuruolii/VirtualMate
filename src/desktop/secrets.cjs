const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const SECRET_FILE_NAME = "model-secrets.json";
const STORE_VERSION = 1;

function resolveSafeStorage(provided) {
  if (provided !== undefined) return provided;
  try {
    return require("electron").safeStorage;
  } catch {
    return null;
  }
}

function normalizeModelId(modelId) {
  if (typeof modelId !== "string") {
    throw new Error("模型配置 ID 必须为字符串。");
  }
  const trimmed = modelId.trim();
  if (!trimmed) {
    throw new Error("模型配置 ID 不能为空。");
  }
  return trimmed;
}

class ModelSecretStore {
  constructor(dataDir, options = {}) {
    this.dataDir = dataDir;
    this.filePath = path.join(dataDir, SECRET_FILE_NAME);
    this._providedSafeStorage = options.safeStorage;
  }

  _storage() {
    return resolveSafeStorage(this._providedSafeStorage);
  }

  isEncryptionAvailable() {
    const storage = this._storage();
    return Boolean(
      storage &&
      typeof storage.isEncryptionAvailable === "function" &&
      storage.isEncryptionAvailable(),
    );
  }

  _readRawEntries() {
    try {
      const raw = fs.readFileSync(this.filePath, "utf8");
      const parsed = JSON.parse(raw);
      if (
        !parsed ||
        typeof parsed !== "object" ||
        typeof parsed.entries !== "object" ||
        parsed.entries === null ||
        Array.isArray(parsed.entries)
      ) {
        return {};
      }
      return { ...parsed.entries };
    } catch (error) {
      if (error && error.code === "ENOENT") return {};
      return {};
    }
  }

  _writeRawEntries(entries) {
    fs.mkdirSync(this.dataDir, { recursive: true });
    const tmpPath = path.join(
      this.dataDir,
      `.${SECRET_FILE_NAME}.tmp-${process.pid}-${crypto.randomUUID()}`,
    );
    const serialized =
      JSON.stringify({ version: STORE_VERSION, entries }, null, 2) + "\n";
    try {
      fs.writeFileSync(tmpPath, serialized, { encoding: "utf8", mode: 0o600 });
      fs.renameSync(tmpPath, this.filePath);
    } catch (error) {
      try {
        fs.unlinkSync(tmpPath);
      } catch {
        // Ignore cleanup failure after write/rename error.
      }
      throw error;
    }
  }

  _encrypt(plaintext) {
    const storage = this._storage();
    if (this.isEncryptionAvailable()) {
      const encrypted = storage.encryptString(plaintext);
      return {
        encoding: "safeStorage",
        payload: Buffer.from(encrypted).toString("base64"),
      };
    }
    return {
      encoding: "plain_base64",
      payload: Buffer.from(plaintext, "utf8").toString("base64"),
    };
  }

  _decrypt(entry) {
    if (
      !entry ||
      typeof entry !== "object" ||
      typeof entry.payload !== "string" ||
      !entry.payload
    ) {
      return null;
    }
    if (entry.encoding === "safeStorage") {
      if (!this.isEncryptionAvailable()) return null;
      try {
        const decrypted = this._storage().decryptString(
          Buffer.from(entry.payload, "base64"),
        );
        return typeof decrypted === "string" && decrypted.trim()
          ? decrypted.trim()
          : null;
      } catch {
        return null;
      }
    }
    if (entry.encoding === "plain_base64") {
      try {
        const decoded = Buffer.from(entry.payload, "base64").toString("utf8");
        return decoded.trim() ? decoded.trim() : null;
      } catch {
        return null;
      }
    }
    return null;
  }

  readAll() {
    const entries = this._readRawEntries();
    const secrets = {};
    for (const [rawId, entry] of Object.entries(entries)) {
      if (typeof rawId !== "string" || !rawId.trim()) continue;
      const value = this._decrypt(entry);
      if (value) {
        secrets[rawId.trim()] = value;
      }
    }
    return {
      secrets,
      encryption_available: this.isEncryptionAvailable(),
    };
  }

  get(modelId) {
    const id = normalizeModelId(modelId);
    const entries = this._readRawEntries();
    return this._decrypt(entries[id]);
  }

  set(modelId, apiKey) {
    const id = normalizeModelId(modelId);
    if (apiKey === null || apiKey === undefined) {
      return this.delete(id);
    }
    if (typeof apiKey !== "string") {
      throw new Error("API 密钥必须为字符串。");
    }
    const trimmed = apiKey.trim();
    if (!trimmed) {
      return this.delete(id);
    }
    const entries = this._readRawEntries();
    entries[id] = this._encrypt(trimmed);
    this._writeRawEntries(entries);
    return true;
  }

  delete(modelId) {
    const id = normalizeModelId(modelId);
    const entries = this._readRawEntries();
    if (!Object.hasOwn(entries, id)) return false;
    delete entries[id];
    this._writeRawEntries(entries);
    return true;
  }
}

function createModelSecretStore(dataDir, options = {}) {
  return new ModelSecretStore(dataDir, options);
}

async function dispatchModelCall(method, params, backendCall, secretStore) {
  if (method === "models.create") {
    const payload =
      params && typeof params === "object" && !Array.isArray(params)
        ? { ...params }
        : {};
    const assignedId =
      typeof payload.id === "string" && payload.id.trim()
        ? payload.id.trim()
        : crypto.randomUUID().replaceAll("-", "");
    payload.id = assignedId;
    const result = await backendCall("models.create", payload);
    if (typeof payload.api_key === "string" && payload.api_key.trim()) {
      secretStore.set(assignedId, payload.api_key.trim());
    }
    return result;
  }

  if (method === "models.update") {
    const payload =
      params && typeof params === "object" && !Array.isArray(params)
        ? params
        : {};
    const result = await backendCall("models.update", payload);
    if (typeof payload.id === "string" && payload.id.trim()) {
      const modelId = payload.id.trim();
      if (
        payload.api_key_change === "replace" &&
        typeof payload.api_key === "string" &&
        payload.api_key.trim()
      ) {
        secretStore.set(modelId, payload.api_key.trim());
      } else if (payload.api_key_change === "clear") {
        secretStore.delete(modelId);
      }
    }
    return result;
  }

  if (method === "models.delete") {
    const payload =
      params && typeof params === "object" && !Array.isArray(params)
        ? params
        : {};
    const result = await backendCall("models.delete", payload);
    if (typeof payload.id === "string" && payload.id.trim()) {
      secretStore.delete(payload.id.trim());
    }
    return result;
  }

  return backendCall(method, params);
}

module.exports = {
  ModelSecretStore,
  SECRET_FILE_NAME,
  createModelSecretStore,
  dispatchModelCall,
};
