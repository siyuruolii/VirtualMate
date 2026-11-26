const { app, BrowserWindow, ipcMain } = require("electron");
const path = require("node:path");
const { Backend } = require("./backend.cjs");

const root = path.resolve(__dirname, "../..");
const methods = new Set([
  "roles.list",
  "roles.get",
  "roles.create",
  "roles.update",
  "roles.delete",
  "messages.list",
  "chat.history",
  "chat.send",
  "chat.continue",
  "chat.retry",
  "chat.stop",
  "memories.list",
  "memories.add",
  "memories.update",
  "memories.delete",
]);
let backend;
let quitting = false;

function broadcast(channel, payload) {
  if (quitting) return;
  for (const window of BrowserWindow.getAllWindows()) {
    if (!window.webContents.isDestroyed())
      window.webContents.send(channel, payload);
  }
}

async function openWindow() {
  const window = new BrowserWindow({
    width: 1160,
    height: 800,
    minWidth: 780,
    minHeight: 600,
    backgroundColor: "#f7f8fc",
    title: "VirtualMate",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  await window.loadFile(path.join(root, "dist/index.html"));
}

if (!app.requestSingleInstanceLock()) app.quit();
else
  app.whenReady().then(async () => {
    backend = new Backend(
      root,
      process.env.VIRTUALMATE_DATA_DIR || app.getPath("userData"),
      (update) => broadcast("virtualmate:chat", update),
      (message) => broadcast("virtualmate:failure", message),
    );
    ipcMain.handle("virtualmate:call", async (event, method, params) => {
      if (event.senderFrame !== event.sender.mainFrame || !methods.has(method))
        throw new Error("无效操作。");
      return backend.call(method, params);
    });
    await openWindow();
    app.on("activate", () => {
      if (!BrowserWindow.getAllWindows().length) void openWindow();
    });
  });
app.on("window-all-closed", () => app.quit());
app.on("before-quit", (event) => {
  if (quitting || !backend) return;
  event.preventDefault();
  quitting = true;
  void backend.close().finally(() => app.quit());
});
