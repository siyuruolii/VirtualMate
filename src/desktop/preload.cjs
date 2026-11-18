const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("virtualmate", {
  call: (method, params = {}) =>
    ipcRenderer.invoke("virtualmate:call", method, params),
});
