import test from "node:test";
import assert from "node:assert/strict";
import { StreamRoutes } from "../static/routes.js";

const hosts = { jp: "85.92.155.89", de: "8.211.120.109", uk: "13.42.147.134" };
const actions = ["display", "tabs", "audio", "microphone"];
const grants = node => ({
  node,
  tickets: Object.fromEntries(actions.map(action => [action, action[0].repeat(43)])),
});
const gateway = (action, node) => new URL("wss://avenlurio.zhongjiehuang.com/api/session/" + action + "?node=" + node);

function makeRoutes(node = "jp", overrides = {}) {
  return new StreamRoutes({
    selected: () => node,
    current: () => node,
    fresh: async () => grants(node),
    fallback: action => gateway(action, node),
    changed: () => {},
    ...overrides,
  });
}

test("each locked channel uses its own IP, no session or ticket in URLs", async () => {
  for (const [node, ip] of Object.entries(hosts)) {
    const routes = makeRoutes(node, { fresh: async () => null });
    routes.seed(grants(node));
    for (const action of actions) {
      const spec = await routes.route(action);
      assert.equal(spec.url, "wss://" + ip + "/ave-stream/" + action);
      assert.deepEqual(spec.protocols, ["binary", "ave-ticket." + grants(node).tickets[action]]);
      assert.equal((await routes.route(action)).url, gateway(action, node).href);
    }
    await assert.rejects(routes.route("upload"));
  }
});

test("automatic selection, mismatched cookies and missing grants stay on the domain", async () => {
  for (const selectedNode of ["", "uk", "jp"]) {
    let refreshCount = 0;
    const routes = makeRoutes("jp", {
      selected: () => selectedNode,
      fresh: async () => {
        refreshCount++;
        throw Error();
      },
    });
    routes.seed(grants("uk"));
    const spec = await routes.route("display", "ave-video-v1");
    assert.deepEqual(spec.protocols, ["ave-video-v1"]);
    assert.equal(spec.url, gateway("display", "jp").href);
    assert.equal(refreshCount, selectedNode === "jp" ? 1 : 0);
  }
});

test("failed direct display only cools down its channel and retains the locked workspace", async t => {
  let now = 100;
  t.mock.method(performance, "now", () => now);
  const routes = makeRoutes();
  const spec = await routes.route("display", "ave-video-v1");
  assert.equal(spec.protocols[0], "ave-video-v1");

  routes.failed(spec.choice);
  assert.equal((await routes.route("display")).url, gateway("display", "jp").href);
  assert.equal((await routes.route("audio")).choice.direct, true);

  now += 61000;
  assert.equal((await routes.route("display")).choice.direct, true);
});

test("expired grants renew together and pending results are dropped when leaving a workspace", async t => {
  let now = 0;
  let refreshCount = 0;
  let resolveGrants;
  t.mock.method(performance, "now", () => now);
  const routes = makeRoutes("de", {
    fresh: async () => {
      refreshCount++;
      return new Promise(resolve => { resolveGrants = resolve; });
    },
  });
  routes.seed(grants("de"));

  now += 46000;
  const links = Promise.all(["audio", "tabs"].map(channel => routes.route(channel)));
  assert.equal(refreshCount, 1);
  resolveGrants(grants("de"));
  assert.ok((await links).every(spec => spec.choice.direct));

  const pending = routes.route("audio");
  routes.reset();
  resolveGrants(grants("de"));
  assert.equal(await pending, null);
  assert.deepEqual(routes.grants, {});
});

test("channel status follows real opens and ignores a superseded socket", async t => {
  const originalWebSocket = globalThis.WebSocket;
  t.after(() => { globalThis.WebSocket = originalWebSocket; });
  globalThis.WebSocket = class extends EventTarget {
    constructor(url) {
      super();
      this.url = String(url);
    }
  };

  for (const action of ["tabs", "audio", "microphone"]) {
    const routes = makeRoutes();
    const directSocket = (await routes.socket(action))();
    assert.equal(routes.opened[action], undefined);
    directSocket.dispatchEvent(new Event("error"));
    directSocket.dispatchEvent(new Event("close"));

    const backupSocket = (await routes.socket(action))();
    assert.equal(backupSocket.url, gateway(action, "jp").href);
    backupSocket.dispatchEvent(new Event("open"));
    assert.equal(routes.opened[action].direct, false);

    directSocket.dispatchEvent(new Event("open"));
    assert.equal(routes.opened[action].direct, false);
    backupSocket.dispatchEvent(new Event("close"));
    assert.equal(routes.opened[action], undefined);
  }
});
