const fileLimit = 32 * 1024 * 1024;
const downloads = new Set();
const navigationFilter = { url: [{ schemes: ["http", "https"] }] };
let port;

function send(message) {
  port?.postMessage(message);
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true, windowType: "normal" });
  return tab;
}

function canReclaim(tab) {
  const inSplitView = tab.splitViewId !== undefined &&
    tab.splitViewId !== chrome.tabs.SPLIT_VIEW_ID_NONE;
  return (
    Number.isInteger(tab.id) && tab.id >= 0 &&
    tab.active === false && !tab.highlighted && !inSplitView &&
    !tab.discarded && tab.autoDiscardable && !tab.pinned && !tab.audible &&
    tab.status === "complete" && !tab.pendingUrl
  );
}

async function reclaimBackgroundTab() {
  const downloading = await chrome.downloads.search({ state: "in_progress", limit: 1 });
  if (downloading.length) return false;

  // A discard without an ID can unload even the last visible page.
  const tabs = await chrome.tabs.query({ windowType: "normal", active: false });
  const [candidate] = tabs.filter(canReclaim).sort((a, b) => a.lastAccessed - b.lastAccessed);
  if (!candidate) return false;

  // The user may have switched tabs or closed the candidate after the query.
  const current = await chrome.tabs.get(candidate.id).catch(() => undefined);
  if (!current || !canReclaim(current)) return false;
  const discarded = await chrome.tabs.discard(candidate.id).catch(() => undefined);
  return discarded?.discarded === true;
}

async function run(action, url) {
  switch (action) {
    case "current-page":
      return (await activeTab())?.url || null;
    case "downloads-active":
      return (await chrome.downloads.search({ state: "in_progress", limit: 1 })).length > 0;
    case "reclaim-background-tab":
      return reclaimBackgroundTab();
    case "navigate":
    case "restore-page": {
      const target = new URL(url);
      if (!["http:", "https:"].includes(target.protocol) || target.username || target.password) return false;
      const tab = await activeTab();
      if (action === "restore-page") {
        const tabs = await chrome.tabs.query({ windowType: "normal" });
        if (
          tabs.length !== 1 || !tab ||
          !["about:blank", "chrome://newtab/"].includes(tab.pendingUrl || tab.url)
        ) {
          return false;
        }
      }
      if (tab) await chrome.tabs.update(tab.id, { url: target.href });
      else await chrome.tabs.create({ url: target.href });
      return true;
    }
    case "restore-window": {
      const window = await chrome.windows.getLastFocused({ windowTypes: ["normal"] });
      if (window.state === "minimized") await chrome.windows.update(window.id, { state: "normal" });
      return true;
    }
    default:
      return null;
  }
}

function connect() {
  if (port) return;
  const connection = chrome.runtime.connectNative("com.avenlurio.browser");
  port = connection;
  connection.onMessage.addListener(async ({ id, action, url }) => {
    try {
      const result = await run(action, url);
      if (port === connection) connection.postMessage({ id, ok: true, result });
    } catch {
      if (port === connection) connection.postMessage({ id, ok: false });
    }
  });
  connection.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    if (port !== connection) return;
    port = undefined;
    setTimeout(connect, 1000);
  });
  send({ event: "ready" });
  announceTabs();
}

function recordVisit({ frameId, url, documentLifecycle }) {
  if (frameId === 0 && documentLifecycle === "active") send({ event: "visit", url });
}

for (const event of [
  chrome.webNavigation.onCommitted,
  chrome.webNavigation.onHistoryStateUpdated,
  chrome.webNavigation.onReferenceFragmentUpdated,
]) {
  event.addListener(recordVisit, navigationFilter);
}

async function announceTabs() {
  const tabs = await chrome.tabs.query({ windowType: "normal" });
  send({ event: "tabs", count: tabs.length });
}

chrome.tabs.onCreated.addListener(announceTabs);
chrome.tabs.onRemoved.addListener(announceTabs);

async function rejectDownload(id) {
  downloads.delete(id);
  await chrome.downloads.cancel(id).catch(() => {});
  await chrome.downloads.removeFile(id).catch(() => {});
  await chrome.downloads.erase({ id }).catch(() => {});
}

chrome.downloads.onCreated.addListener((item) => {
  if (downloads.size >= 4 || item.totalBytes > fileLimit) {
    rejectDownload(item.id);
    return;
  }
  downloads.add(item.id);
});

chrome.downloads.onChanged.addListener(async (change) => {
  const state = change.state?.current;
  if ((state !== "interrupted" && state !== "complete") || !downloads.delete(change.id)) return;
  if (state === "interrupted") return;
  const [item] = await chrome.downloads.search({ id: change.id });
  if (!item || Math.max(item.totalBytes, item.fileSize, item.bytesReceived) > fileLimit) {
    await rejectDownload(change.id);
    return;
  }
  send({ event: "download", path: item.filename });
});

chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
