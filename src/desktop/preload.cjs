const { contextBridge, ipcRenderer } = require("electron");

function subscribe(channel, listener) {
  const forward = (_event, payload) => listener(payload);
  ipcRenderer.on(channel, forward);
  return () => ipcRenderer.removeListener(channel, forward);
}

contextBridge.exposeInMainWorld("virtualmate", {
  onChatUpdate: (listener) => subscribe("virtualmate:chat", listener),
  onBackendFailure: (listener) => subscribe("virtualmate:failure", listener),
  call: (method, params = {}) =>
    ipcRenderer.invoke("virtualmate:call", method, params),
  pickDirectory: () => ipcRenderer.invoke("virtualmate:pickDirectory"),
});
