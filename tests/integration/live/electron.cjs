const { app, BrowserWindow } = require("electron");
const path = require("node:path");

const windows = [];
app.whenReady().then(() => {
  for (let i = 0; i < 2; i++) {
    const win = new BrowserWindow({
      width: 660, height: 520, autoHideMenuBar: true,
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false }
    });
    windows.push(win);
    win.loadFile(path.join(__dirname, "page.html"));
  }
});
app.on("window-all-closed", () => app.quit());
