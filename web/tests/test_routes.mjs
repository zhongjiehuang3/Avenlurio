import test from "node:test";
import assert from "node:assert/strict";
import { StreamRoutes } from "../static/routes.js";

const hosts = { jp: "85.92.155.89", de: "8.211.120.109", uk: "13.42.147.134" };
const actions = ["display", "tabs", "audio", "microphone"];
const grants = node => ({ node, tickets: Object.fromEntries(actions.map(a => [a, a[0].repeat(43)])) });
const gateway = (action, node) => new URL("wss://avenlurio.zhongjiehuang.com/api/session/" + action + "?node=" + node);
function make(node = "jp", opts = {}) {
  return new StreamRoutes({selected: () => node, current: () => node, fresh: async () => grants(node),
    fallback: action => gateway(action, node), changed: () => {}, ...opts});
}
test("each locked channel uses its own IP, no session or ticket in URLs", async () => {
  for (const [node, ip] of Object.entries(hosts)) {
    const routes = make(node, {fresh: async () => null});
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
  for (const value of ["", "uk", "jp"]) {
    let count = 0;
    const r = make("jp", {selected: () => value, fresh: async () => { count++; throw Error(); }});
    r.seed(grants("uk"));
    const spec = await r.route("display", "ave-video-v1");
    assert.deepEqual(spec.protocols, ["ave-video-v1"]);
    assert.equal(spec.url, gateway("display", "jp").href);
    assert.equal(count, value === "jp" ? 1 : 0);
  }
});
test("failed direct display only cools down its channel and retains the locked workspace", async t => {
  let now = 100;
  t.mock.method(performance, "now", () => now);
  const r = make();
  const spec = await r.route("display", "ave-video-v1");
  assert.equal(spec.protocols[0], "ave-video-v1");
  r.failed(spec.choice);
  assert.equal((await r.route("display")).url, gateway("display", "jp").href);
  assert.equal((await r.route("audio")).choice.direct, true);
  now += 61000;
  assert.equal((await r.route("display")).choice.direct, true);
});
test("expired grants renew together and pending results are dropped when leaving a workspace", async t => {
  let now = 0, count = 0, complete;
  t.mock.method(performance, "now", () => now);
  const r = make("de", {fresh: async () => { count++; return new Promise(resolve => { complete = resolve; }); }});
  r.seed(grants("de"));
  now += 46000;
  const links = Promise.all(["audio","tabs"].map(channel => r.route(channel)));
  assert.equal(count, 1);
  complete(grants("de"));
  assert.ok((await links).every(spec => spec.choice.direct));
  const pending = r.route("audio");
  r.reset();
  complete(grants("de"));
  assert.equal(await pending, null);
  assert.deepEqual(r.grants, {});
});
test("channel status follows real opens and ignores a superseded socket", async t => {
  const saved = globalThis.WebSocket;
  t.after(() => { globalThis.WebSocket = saved; });
  globalThis.WebSocket = class extends EventTarget {
    constructor(url) { super(); this.url = String(url); }
  };
  for (const action of ["tabs", "audio", "microphone"]) {
    const r = make();
    const ws = (await r.socket(action))();
    assert.equal(r.opened[action], undefined);
    ws.dispatchEvent(new Event("error"));
    ws.dispatchEvent(new Event("close"));
    const backup = (await r.socket(action))();
    assert.equal(backup.url, gateway(action,"jp").href);
    backup.dispatchEvent(new Event("open"));
    assert.equal(r.opened[action].direct, false);
    ws.dispatchEvent(new Event("open"));
    assert.equal(r.opened[action].direct, false);
    backup.dispatchEvent(new Event("close"));
    assert.equal(r.opened[action], undefined);
  }
});
