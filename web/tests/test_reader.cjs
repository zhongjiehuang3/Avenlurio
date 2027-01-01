const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../chrome-reader/background.js"), "utf8");
const event = { addListener() {} };

async function snapshot({ url = "https://example.org/article?private=1", change, pendingUrl } = {}) {
  let receive;
  let reply;
  let injected;
  const port = {
    onMessage: { addListener(listener) { receive = listener; } },
    onDisconnect: event,
    postMessage(data) { reply = data; },
  };
  const tab = { id: 5, url, pendingUrl };
  const frame = { documentId: "one", url };
  const chrome = {
    runtime: { connectNative: () => port, onInstalled: event, onStartup: event },
    tabs: { query: async () => [{ ...tab }] },
    webNavigation: { getFrame: async () => ({ ...frame }) },
    scripting: {
      async executeScript({ target, world }) {
        injected = target;
        assert.equal(world, "ISOLATED");
        change?.(tab, frame);
        return [{ frameId: 0, documentId: "one", result: { title: "Title", blocks: [] } }];
      },
    },
  };
  vm.runInNewContext(source, { chrome, URL });
  assert.equal(reply.event, "reader-ready");
  await receive({ id: 1, action: "reader", url: "https://unrelated.example/" });
  return { injected, result: reply.result };
}

test("reader targets the current document and returns only the source host", async () => {
  const { injected, result } = await snapshot();
  assert.equal(injected.tabId, 5);
  assert.deepEqual(Array.from(injected.documentIds), ["one"]);
  assert.equal(result.host, "example.org");
  assert.doesNotMatch(JSON.stringify(result), /private|unrelated/);
});

test("no script is run in privileged pages, credential URLs or pending navigations", async () => {
  for (const options of [
    { url: "chrome://settings" },
    { url: "about:blank" },
    { url: "file:///test" },
    { url: "https://user@example.org/" },
    { pendingUrl: "https://example.org/next" },
  ]) {
    assert.deepEqual(await snapshot(options), { injected: undefined, result: null });
  }
});

test("discard text on tab switch, URL change or a reload of the same URL", async () => {
  for (const change of [
    tab => tab.id++,
    tab => tab.url += "#next",
    (_, frame) => frame.documentId = "two",
  ]) {
    assert.equal((await snapshot({ change })).result, null);
  }
});
