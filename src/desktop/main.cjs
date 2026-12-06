const {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  protocol,
  safeStorage,
} = require("electron");
const fs = require("node:fs");
const path = require("node:path");
const { Backend } = require("./backend.cjs");
const { createModelSecretStore, dispatchModelCall } = require("./secrets.cjs");

const root = path.resolve(__dirname, "../..");
const MAX_AVATAR_BASE64_CHARS = 4_000_000;
const MAX_CHAT_IMAGES = 4;
const MAX_CHAT_IMAGE_BASE64_CHARS = 28_000_000;
const AVATAR_FILENAME_RE = /^\/([0-9a-f]{32}\.(png|jpg|webp))$/;
const ATTACHMENT_FILENAME_RE = /^\/([0-9a-f]{32}\.(png|jpg|webp|gif))$/;
const IMAGE_MIME_TYPES = {
  png: "image/png",
  jpg: "image/jpeg",
  webp: "image/webp",
  gif: "image/gif",
};
const methods = new Set([
  "roles.list",
  "roles.get",
  "roles.create",
  "roles.update",
  "roles.delete",
  "messages.list",
  "chat.history",
  "chat.previews",
  "chat.send",
  "chat.enqueue",
  "chat.pending_update",
  "chat.pending_remove",
  "chat.pending_resume",
  "chat.continue",
  "chat.retry",
  "chat.stop",
  "chat.resolve_approval",
  "chat.pending_approvals",
  "tasks.list",
  "tasks.get",
  "tasks.stop",
  "settings.get",
  "settings.update",
  "models.state",
  "models.create",
  "models.update",
  "models.delete",
  "models.select",
  "models.test",
  "memories.list",
  "memories.maintenance",
  "memories.add",
  "memories.update",
  "memories.set_pinned",
  "memories.archive",
  "memories.restore",
  "memories.delete",
  "memories.consolidate",
  "memories.consolidate_cancel",
]);
let backend;
let quitting = false;

protocol.registerSchemesAsPrivileged([
  {
    scheme: "virtualmate-avatar",
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: false,
      bypassCSP: false,
    },
  },
  {
    scheme: "virtualmate-attachment",
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: false,
      bypassCSP: false,
    },
  },
]);

async function handleManagedImageRequest(rootDir, filenameRe, request) {
  if (request.method !== "GET") return new Response(null, { status: 405 });
  let url;
  try {
    url = new URL(request.url);
  } catch {
    return new Response(null, { status: 400 });
  }
  const match = url.hostname === "file" ? filenameRe.exec(url.pathname) : null;
  if (!match) return new Response(null, { status: 400 });

  try {
    const dirStat = await fs.promises.lstat(rootDir);
    if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) {
      return new Response(null, { status: 400 });
    }
    const dirReal = await fs.promises.realpath(rootDir);
    const candidate = path.join(dirReal, match[1]);
    const stat = await fs.promises.lstat(candidate);
    if (!stat.isFile() || stat.isSymbolicLink()) {
      return new Response(null, { status: 400 });
    }
    const realCandidate = await fs.promises.realpath(candidate);
    if (path.dirname(realCandidate) !== dirReal) {
      return new Response(null, { status: 400 });
    }
    const buffer = await fs.promises.readFile(realCandidate);
    const mime = IMAGE_MIME_TYPES[match[2]];
    return new Response(buffer, {
      status: 200,
      headers: {
        "Content-Type": mime,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "public, max-age=31536000, immutable",
      },
    });
  } catch (error) {
    if (error && error.code === "ENOENT") {
      return new Response(null, { status: 404 });
    }
    if (error && (error.code === "ENOTDIR" || error.code === "ELOOP")) {
      return new Response(null, { status: 400 });
    }
    return new Response(null, { status: 500 });
  }
}

function broadcast(channel, payload) {
  if (quitting) return;
  for (const window of BrowserWindow.getAllWindows()) {
    if (!window.webContents.isDestroyed())
      window.webContents.send(channel, payload);
  }
}

async function openWindow() {
  const isMac = process.platform === "darwin";
  const window = new BrowserWindow({
    width: 1160,
    height: 800,
    minWidth: 780,
    minHeight: 600,
    backgroundColor: "#f6f7fb",
    title: "VirtualMate",
    ...(isMac
      ? { titleBarStyle: "hiddenInset" }
      : {
          titleBarStyle: "hidden",
          titleBarOverlay: {
            color: "#f6f7fb",
            symbolColor: "#4b556b",
            height: 36,
          },
        }),
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  if (!isMac) {
    window.setMenuBarVisibility(false);
  }
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  await window.loadFile(path.join(root, "dist/index.html"));
  if (!window.isVisible()) window.show();
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on("second-instance", () => {
    const [existing] = BrowserWindow.getAllWindows();
    if (!existing) return;
    if (existing.isMinimized()) existing.restore();
    existing.show();
    existing.focus();
  });
  app.whenReady().then(async () => {
    const dataDir = process.env.VIRTUALMATE_DATA_DIR || app.getPath("userData");
    const avatarsDir = path.join(dataDir, "avatars");
    const attachmentsDir = path.join(dataDir, "attachments");
    backend = new Backend(
      root,
      dataDir,
      (update) => broadcast("virtualmate:chat", update),
      (message) => broadcast("virtualmate:failure", message),
    );
    const secretStore = createModelSecretStore(dataDir, { safeStorage });
    const { secrets, encryption_available } = secretStore.readAll();
    const hydrationPromise = backend
      .call("models.hydrate_secrets", {
        secrets,
        replace: true,
        encryption_available,
      })
      .catch(() => {});
    ipcMain.handle("virtualmate:call", async (event, method, params) => {
      if (event.senderFrame !== event.sender.mainFrame || !methods.has(method))
        throw new Error("无效操作。");
      await hydrationPromise;
      if (params && typeof params === "object") {
        const hasOversizedBase64 =
          (typeof params.avatar_base64 === "string" &&
            params.avatar_base64.length > MAX_AVATAR_BASE64_CHARS) ||
          (params.avatar &&
            typeof params.avatar === "object" &&
            typeof params.avatar.base64 === "string" &&
            params.avatar.base64.length > MAX_AVATAR_BASE64_CHARS);
        if (hasOversizedBase64)
          throw new Error("头像图片过大，不能超过 2 MB。");
      }
      if (method === "chat.send" && params && typeof params === "object") {
        const { images } = params;
        if (images !== undefined) {
          if (!Array.isArray(images)) {
            throw new Error("图片参数无效。");
          }
          if (images.length > MAX_CHAT_IMAGES) {
            throw new Error(`单条消息最多只能发送 ${MAX_CHAT_IMAGES} 张图片。`);
          }
          for (const item of images) {
            if (
              !item ||
              typeof item !== "object" ||
              typeof item.base64 !== "string" ||
              item.base64.length === 0
            ) {
              throw new Error("图片数据无效。");
            }
            if (item.base64.length > MAX_CHAT_IMAGE_BASE64_CHARS) {
              throw new Error("单张图片大小不能超过 20 MB。");
            }
          }
        }
      }
      return dispatchModelCall(
        method,
        params,
        (callMethod, callParams) => backend.call(callMethod, callParams),
        secretStore,
      );
    });
    ipcMain.handle("virtualmate:pickDirectory", async (event) => {
      if (event.senderFrame !== event.sender.mainFrame) {
        throw new Error("无效操作。");
      }
      const owner = BrowserWindow.fromWebContents(event.sender);
      const result = owner
        ? await dialog.showOpenDialog(owner, { properties: ["openDirectory"] })
        : await dialog.showOpenDialog({ properties: ["openDirectory"] });
      if (result.canceled || !result.filePaths.length) return null;
      return result.filePaths[0];
    });
    protocol.handle("virtualmate-avatar", (request) =>
      handleManagedImageRequest(avatarsDir, AVATAR_FILENAME_RE, request),
    );
    protocol.handle("virtualmate-attachment", (request) =>
      handleManagedImageRequest(
        attachmentsDir,
        ATTACHMENT_FILENAME_RE,
        request,
      ),
    );
    await hydrationPromise;
    await openWindow();
    app.on("activate", () => {
      if (!BrowserWindow.getAllWindows().length) void openWindow();
    });
  });
}
app.on("window-all-closed", () => app.quit());
app.on("before-quit", (event) => {
  if (quitting || !backend) return;
  event.preventDefault();
  quitting = true;
  void backend.close().finally(() => app.quit());
});
