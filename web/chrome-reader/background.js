async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true, windowType: "normal" });
  return tab;
}

// Runs in Chrome's isolated world, in the selected main document only.
// Return a bounded text snapshot. Never send the DOM, form state or link targets.
function extractArticle() {
  const excluded = 'nav, aside, footer, form, input, textarea, select, button, dialog, ' +
    'script, style, template, noscript, svg, canvas, video, audio, iframe, ' +
    '[hidden], [inert], [aria-hidden="true"], [role="navigation"], [role="textbox"], ' +
    '[contenteditable]:not([contenteditable="false"])';
  const visible = el => !el.closest(excluded) && el.checkVisibility({
    checkOpacity: true, checkVisibilityCSS: true, contentVisibilityAuto: false,
  });
  const root = ["[itemprop=articleBody]", "article", "main", "[role=main]"]
    .map(selector => document.querySelector(selector))
    .find(el => el && visible(el)) || document.body;
  if (!root || !visible(root)) return null;

  const blocks = [];
  let title = "";
  let usedBytes = 0;
  let bodyLength = 0;
  let truncated = false;
  const encoder = new TextEncoder();
  // Chromium also escapes '<' and line separators when serialising native messages.
  const bytes = value => encoder.encode(JSON.stringify(value).replace(/[<\u2028\u2029]/gu, "\\u0000")).byteLength;
  const tags = {
    H1: "heading", H2: "heading", H3: "heading",
    H4: "heading", H5: "heading", H6: "heading",
    LI: "item", BLOCKQUOTE: "quote", PRE: "code",
  };
  let group;
  let parts = [];

  function flush() {
    const kind = tags[group?.tagName] || "paragraph";
    let text = parts.join("");
    parts = [];
    if (kind !== "code") text = text.replace(/\s+/gu, " ");
    text = text.trim();
    if (!text) return;
    if (!title && group.tagName === "H1" && !blocks.length) {
      title = text.slice(0, 256);
      return;
    }
    // Leave room in the 64 KiB native message for title, host and framing.
    const remainingBytes = 48000 - usedBytes - 40;
    if (remainingBytes < 128 || blocks.length >= 480) {
      truncated = true;
      return;
    }
    if (bytes(text) > remainingBytes) {
      let low = 0;
      let high = text.length;
      while (low + 1 < high) {
        const mid = (low + high) >> 1;
        if (bytes(text.slice(0, mid)) <= remainingBytes) low = mid;
        else high = mid;
      }
      text = text.slice(0, low).replace(/[\uD800-\uDBFF]$/, "");
      truncated = true;
    }
    usedBytes += bytes(text) + 40;
    if (kind !== "heading") bodyLength += text.length;
    blocks.push({ kind, text });
  }

  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      if (node.nodeType === Node.TEXT_NODE) return NodeFilter.FILTER_ACCEPT;
      if (node.matches(excluded)) return NodeFilter.FILTER_REJECT;
      if (node.tagName === "BR") {
        return NodeFilter.FILTER_ACCEPT;
      }
      return NodeFilter.FILTER_SKIP;
    },
  });
  let visited = 0;
  let buffered = 0;
  while (!truncated && walker.nextNode()) {
    if (++visited > 12000) {
      truncated = true;
      break;
    }
    const node = walker.currentNode;
    if (node.nodeType !== Node.TEXT_NODE) {
      parts.push("\n");
      continue;
    }
    if (!node.data.trim()) {
      if (parts.length) parts.push(" ");
      continue;
    }
    const el = node.parentElement;
    if (!el || !visible(el)) continue;
    const block = el.closest("pre, blockquote, li") ||
      el.closest("h1, h2, h3, h4, h5, h6, p, div, section, figcaption, tr, dd, dt") || root;
    if (block !== group) {
      flush();
      if (truncated) break;
      group = block;
      buffered = 0;
    }
    const raw = node.data.slice(0, 50000 - buffered);
    parts.push(raw);
    buffered += raw.length;
    if (buffered >= 50000) {
      flush();
      truncated = true;
    }
  }
  if (parts.length) flush();
  if (bodyLength < 80) return null;
  title = (title || document.title.trim().slice(0, 256)).replace(/[\uD800-\uDBFF]$/, "");
  return { title, blocks, truncated };
}

async function readArticle() {
  const tab = await activeTab();
  if (!tab?.url || tab.pendingUrl) return null;
  const url = new URL(tab.url);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return null;
  const frame = () => chrome.webNavigation.getFrame({ tabId: tab.id, frameId: 0 });
  const before = await frame();
  if (!before?.documentId || before.url !== tab.url) return null;
  const [reply] = await chrome.scripting.executeScript({
    target: { tabId: tab.id, documentIds: [before.documentId] },
    world: "ISOLATED",
    func: extractArticle,
  });
  if (!reply?.result || reply.frameId !== 0 || reply.documentId !== before.documentId) return null;
  const current = await activeTab();
  if (
    current?.id !== tab.id || current.pendingUrl || current.url !== tab.url ||
    (await frame())?.documentId !== before.documentId
  ) return null;
  return { host: url.host, ...reply.result };
}

let port;

function connect() {
  if (port) return;
  const connection = chrome.runtime.connectNative("com.avenlurio.reader");
  port = connection;
  connection.onMessage.addListener(async ({ id, action }) => {
    if (action !== "reader") return;
    const result = await readArticle().catch(() => null);
    if (port === connection) connection.postMessage({ id, ok: true, result });
  });
  connection.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    if (port !== connection) return;
    port = undefined;
    setTimeout(connect, 1000);
  });
  connection.postMessage({ event: "reader-ready" });
}

chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
