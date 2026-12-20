import assert from "node:assert/strict";
import test from "node:test";
import { browserLanguage, fileSize, serverMessage, t } from "../static/language.js";

test("the sign-in language starts in English without browser storage", () => {
  assert.equal(browserLanguage(), "en-GB");
  assert.equal(t("Server {0} ({1})", 1, "Available"), "Server 1 (Available)");
  assert.equal(serverMessage("密码错误"), "Incorrect password");
  assert.equal(
    serverMessage("Server 2 is temporarily unavailable."),
    "Server 2 is temporarily unavailable."
  );
  assert.equal(serverMessage(null), "");
});

test("Chinese selection applies to errors and live server labels", async () => {
  globalThis.sessionStorage = { getItem: key => (key === "ave.interface" ? "zh-CN" : null) };
  try {
    const ui = await import("../static/language.js?test=zh");
    assert.equal(ui.browserLanguage(), "zh-CN");
    assert.equal(ui.serverMessage("Incorrect password"), "密码错误");
    assert.equal(ui.serverMessage("Server 2 is temporarily unavailable."), "服务器 2 暂不可用。");
    assert.equal(ui.t("Server {0} ({1})", 1, ui.t("Available")), "服务器 1（空闲）");
  } finally {
    delete globalThis.sessionStorage;
  }
});

test("file sizes keep small attachments visible", () => {
  assert.equal(fileSize(0), "0 B");
  assert.equal(fileSize(1023), "1023 B");
  assert.equal(fileSize(1024), "1 KB");
  assert.equal(fileSize(2432), "2.38 KB");
  assert.equal(fileSize(2 * 1024 ** 2), "2 MB");
  assert.equal(fileSize(2 * 1024 ** 3), "2 GB");
  assert.equal(fileSize(1536 * 1024 ** 2), "1.5 GB");
  assert.equal(fileSize(-1), "—");
});
