const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../chrome-extension/background.js"), "utf8");
const event = { addListener() {} };

function background(id, overrides = {}) {
  return {
    id,
    active: false,
    autoDiscardable: true,
    status: "complete",
    lastAccessed: id,
    ...overrides,
  };
}

function extension(tabs, { downloading = false, beforeGet } = {}) {
  const discarded = [];
  let receive, reply;
  const port = {
    onDisconnect: event,
    onMessage: {
      addListener(listener) {
        receive = listener;
      },
    },
    postMessage(message) {
      if (message.id) reply = message;
    },
  };
  const chrome = {
    runtime: { connectNative: () => port, onStartup: event, onInstalled: event },
    webNavigation: {
      onCommitted: event,
      onHistoryStateUpdated: event,
      onReferenceFragmentUpdated: event,
    },
    downloads: {
      onCreated: event,
      onChanged: event,
      search: async () => (downloading ? [{}] : []),
    },
    tabs: {
      onCreated: event,
      onRemoved: event,
      SPLIT_VIEW_ID_NONE: -1,
      async query({ active }) {
        return tabs
          .filter(tab => active === undefined || tab.active === active)
          .map(tab => ({ ...tab }));
      },
      async get(id) {
        const tab = tabs.find(item => item.id === id);
        beforeGet?.(tab);
        return { ...tab };
      },
      async discard(id) {
        discarded.push(id);
        const tab = tabs.find(item => item.id === id);
        tab.discarded = true;
        return tab;
      },
    },
  };
  vm.runInNewContext(source, { chrome });
  return {
    discarded,
    async reclaim(action = "reclaim-background-tab") {
      reply = undefined;
      await receive({ id: 1, action });
      assert.equal(reply.ok, true);
      return reply.result;
    },
  };
}

test("never discard the last visible page or fall back to the old command", async () => {
  const app = extension([background(1, { active: true })]);
  assert.equal(await app.reclaim(), false);
  assert.equal(await app.reclaim("reclaim-memory"), null);
  assert.deepEqual(app.discarded, []);
});

test("repeated pressure selects one explicit background ID at a time, oldest first", async () => {
  const app = extension([background(1, { active: true }), background(4), background(2)]);
  assert.equal(await app.reclaim(), true);
  assert.equal(await app.reclaim(), true);
  assert.equal(await app.reclaim(), false);
  assert.deepEqual(app.discarded, [2, 4]);
});

test("skip protected, loading, already discarded and unidentifiable tabs", async () => {
  const exclusions = [
    { active: true },
    { highlighted: true },
    { splitViewId: 0 },
    { pinned: true },
    { audible: true },
    { discarded: true },
    { autoDiscardable: false },
    { status: "loading" },
    { pendingUrl: "https://example.org/" },
    { id: undefined },
    { id: -1 },
  ];
  const app = extension(exclusions.map((fields, id) => background(id, fields)));
  assert.equal(await app.reclaim(), false);
  assert.deepEqual(app.discarded, []);
});

test("skip a candidate that became visible or disappeared after the query", async () => {
  for (const beforeGet of [
    tab => {
      tab.active = true;
    },
    () => {
      throw new Error("closed");
    },
  ]) {
    const app = extension([background(1)], { beforeGet });
    assert.equal(await app.reclaim(), false);
    assert.deepEqual(app.discarded, []);
  }
});

test("a download blocks reclamation", async () => {
  const app = extension([background(1)], { downloading: true });
  assert.equal(await app.reclaim(), false);
  assert.deepEqual(app.discarded, []);
});
