const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");
const path = require("node:path");

class Backend {
  constructor(root, dataDir, onUpdate, onFailure) {
    this.nextId = 0;
    this.onFailure = onFailure;
    this.pending = new Map();
    this.stopped = false;
    const python = path.join(
      root,
      ".venv",
      process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
    );
    this.process = spawn(
      python,
      ["-m", "virtualmate.desktop", "--data-dir", dataDir],
      {
        cwd: root,
        env: { ...process.env, PYTHONIOENCODING: "utf-8" },
        windowsHide: true,
        stdio: ["pipe", "pipe", "pipe"],
      },
    );
    this.process.stderr.on("data", () => {});
    createInterface({ input: this.process.stdout }).on("line", (line) => {
      try {
        const response = JSON.parse(line);
        if (response.update) {
          onUpdate(response.update);
          return;
        }
        const pending = this.pending.get(response.id);
        if (!pending) return;
        clearTimeout(pending.timeout);
        this.pending.delete(response.id);
        if (response.error) pending.reject(new Error(response.error));
        else pending.resolve(response.result);
      } catch {
        this.fail("后端通信失败，请重新打开应用。");
      }
    });
    this.process.on("error", () =>
      this.fail("无法启动本机服务，请先运行 uv sync --locked。"),
    );
    this.process.on("exit", () =>
      this.fail("本机服务已停止，请重新打开应用。"),
    );
    this.process.stdin.on("error", () => this.fail("本机服务连接已断开。"));
  }

  fail(message) {
    if (this.stopped) return;
    this.stopped = true;
    this.failure = message;
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timeout);
      pending.reject(new Error(message));
    }
    this.pending.clear();
    this.onFailure(message);
  }

  call(method, params) {
    if (this.stopped) return Promise.reject(new Error(this.failure));
    return new Promise((resolve, reject) => {
      const id = ++this.nextId;
      const timeout = setTimeout(() => {
        this.fail("本机服务响应超时，请重新打开应用后查看聊天记录。");
        this.process.kill();
      }, 45000);
      this.pending.set(id, { resolve, reject, timeout });
      this.process.stdin.write(JSON.stringify({ id, method, params }) + "\n");
    });
  }

  async close() {
    if (
      !this.process.pid ||
      this.process.exitCode !== null ||
      this.process.signalCode !== null
    )
      return;
    await new Promise((resolve) => {
      const timeout = setTimeout(() => this.process.kill(), 8000);
      this.process.once("exit", () => {
        clearTimeout(timeout);
        resolve();
      });
      this.process.stdin.end();
    });
  }
}

module.exports = { Backend };
