import { RemoteAudio } from "./audio.js";
import { RemoteMicrophone } from "./microphone.js";
import { normalPixels, reducedPixels, watchDisplay, watchVideo } from "./stream.js";

const byId = (id) => document.getElementById(id);
const entrance = byId("entrance");
const workspace = byId("workspace");
const display = byId("display");
const statusPanel = byId("connection");
const retryButton = byId("retry");
const textDialog = byId("text-dialog");
const serverDialog = byId("server-dialog");
const dataDialog = byId("data-dialog");
const dataButton = byId("data-button");
const clearWorkspaceButton = byId("clear-workspace");
const serverSwitch = byId("server-switch");
const restoreWindowButton = byId("restore-window");
const tabCount = byId("tab-count");
const loginServer = byId("login-server");
const loginLanguage = byId("login-language");
const logoutButton = byId("logout");
const imeButton = byId("ime");
const soundButton = byId("sound");
const videoButton = byId("video-mode");
const microphoneButton = byId("microphone");
const toolsButton = byId("toolbar-tools");
const toolbarActions = byId("toolbar-actions");
const compactViewport = matchMedia("(max-width: 600px), (max-width: 1020px) and (pointer: coarse)");
const audioElement = byId("remote-audio");
const viewerModule = byId("viewer-module")?.getAttribute("href") || "/novnc/core/rfb.js";
const serverIds = { de: 1, uk: 2 };
const availabilityUrl = "/api/server-availability";
const availabilityInterval = 5000;
const availabilityLabels = {
  idle: "空闲",
  busy: "正在使用",
  unavailable: "不可用",
  checking: "查询中",
  unknown: "状态未知",
};
const reconnectDelays = [300, 750, 1600, 3000, 5000, 7500];
const directConnectTimeout = 6500;
const routeProbeTimeout = 4500;
const routeProbeBytes = 80 * 1024;
const fastDirectProbe = 850;
const relayAdvantage = 225;
const routeRetryDelay = 60000;
const retryRouteAfter = new Map();
const deviceViews = typeof BroadcastChannel === "function" ? new BroadcastChannel("ave-device-views") : null;
let rfb;
let videoMode = false;
let serverId;
let sessionNode;
let streamRoute;
let dataView;
let connecting;
let recovering;
let switching = false;
let ending = false;
let active = false;
let connected = false;
let tabCountSocket;
let tabCountRetry;
let soundWanted = null;
let retries = 0;
let reconnectTimer;
let handshakeTimer;
let stableTimer;
let stopDisplayWatch;
let audioRetries = 0;
let audioRetryTimer;
let audioStableTimer;
let availabilityTimer;
let availabilityRequest;
let availabilityUpdatedAt = -Infinity;
const composing = new Set();
const audioRetryNotice = "声音连接中断，正在重新连接…";
const videoRetryNotice = "视频传输中断，正在恢复普通模式。";
const audio = new RemoteAudio(audioElement, () => socketUrl("audio"), (reason) => {
  clearTimeout(audioStableTimer);
  if (reason) {
    setSound(false);
    showNotice(reason === "blocked" ? "请点「开启声音」以恢复播放。" : "当前浏览器无法播放 Ave 声音。");
    return;
  }
  if (!connected || !soundWanted) return;
  showNotice(audioRetryNotice);
  const delay = Math.min(650 * 2 ** audioRetries, 8000);
  audioRetries = Math.min(audioRetries + 1, 4);
  audioRetryTimer = setTimeout(() => {
    if (connected && soundWanted) audio.start();
  }, delay);
});
if (microphoneButton && toolsButton) toolsButton.before(microphoneButton);

function renderMicrophone(state) {
  if (!microphoneButton) return;
  const action = { off: "开启麦克风", starting: "取消开启麦克风", retrying: "取消麦克风重连", active: "关闭麦克风" }[state];
  microphoneButton.textContent = { starting: "开启中", retrying: "重连中" }[state] ?? "麦克风";
  microphoneButton.setAttribute("aria-label", action);
  microphoneButton.setAttribute("aria-pressed", String(state === "active"));
  microphoneButton.title = action;
}

renderMicrophone("off");
const microphone = new RemoteMicrophone(() => socketUrl("microphone"), renderMicrophone, showNotice);
audioElement.addEventListener("playing", () => {
  if (byId("page-notice").textContent === audioRetryNotice) showNotice("");
  clearTimeout(audioStableTimer);
  audioStableTimer = setTimeout(() => { audioRetries = 0; }, 4000);
});

for (const input of [byId("url"), byId("text")]) {
  input.addEventListener("compositionstart", () => composing.add(input));
  input.addEventListener("compositionend", () => composing.delete(input));
  input.addEventListener("blur", () => composing.delete(input));
}

function workspaceUrl(path) {
  const url = new URL(path, location.href);
  if (sessionNode) url.searchParams.set("node", sessionNode);
  return url;
}

function socketUrl(action) {
  const url = streamRoute
    ? new URL(`${streamRoute.prefix}/${action}`, streamRoute.origin)
    : workspaceUrl(`/api/session/${action}`);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url;
}

async function prepareRoute(config, kind, measure, attempt) {
  const prefix = kind === "relay" ? "/api/relay" : "/api/session";
  const signal = AbortSignal.timeout(measure ? routeProbeTimeout : directConnectTimeout);
  const options = { credentials: "include", redirect: "error", signal };
  let response;
  try {
    response = await fetch(new URL(`${prefix}/attach`, config.origin), {
      ...options, method: "POST", body: config.ticket,
    });
  } catch {
    // The other route or the main Ave entrance can still connect.
  }
  if (response?.status !== 204) {
    if (connecting === attempt) retryRouteAfter.set(kind, performance.now() + routeRetryDelay);
    return;
  }
  let probeMs;
  if (measure) {
    probeMs = Infinity;
    const start = performance.now();
    try {
      const probe = await fetch(new URL(`${prefix}/probe`, config.origin), options);
      if (probe.ok && (await probe.arrayBuffer()).byteLength === routeProbeBytes) {
        probeMs = performance.now() - start;
      }
    } catch {
      // The attached route may still be usable when the probe times out.
    }
  }
  return { origin: config.origin, kind, prefix, probeMs };
}

async function chooseStreamRoute(session, attempt) {
  const now = performance.now();
  const direct = session.direct && now >= (retryRouteAfter.get("direct") ?? 0);
  const relay = session.relay && now >= (retryRouteAfter.get("relay") ?? 0);
  const measure = Boolean(direct && relay);
  const backup = relay ? prepareRoute(session.relay, "relay", measure, attempt) : undefined;
  const primary = direct ? await prepareRoute(session.direct, "direct", measure, attempt) : undefined;
  if (primary && (!measure || primary.probeMs <= fastDirectProbe)) return primary;
  const alternate = await backup;
  return alternate && (!primary || alternate.probeMs + relayAdvantage < primary.probeMs)
    ? alternate : primary;
}

async function request(path, data, signal) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  };
  const url = path === "/api/status" || path === "/api/login" || path === availabilityUrl ? path : workspaceUrl(path);
  const response = await fetch(url, { ...options, signal });
  const json = response.headers.get("content-type")?.startsWith("application/json")
    ? await response.json() : {};
  if (!response.ok) {
    const error = new Error(json.error || (response.status >= 500 ? "服务器均不可用" : "操作未完成"));
    error.status = response.status;
    throw error;
  }
  return json;
}

function showStatus(text, canRetry = false) {
  byId("connection-status").textContent = text;
  retryButton.hidden = !canRetry;
  statusPanel.hidden = !text;
  renderServer();
}

function showNotice(text) {
  const notice = byId("page-notice");
  notice.textContent = text;
  notice.hidden = !text;
}

function savedServer() {
  const name = "__Host-ave-server=";
  const cookie = document.cookie.split(";").map((value) => value.trim()).find((value) => value.startsWith(name));
  const node = cookie?.slice(name.length);
  return Object.hasOwn(serverIds, node) ? node : "";
}

function showServerAvailability(servers, fallback = "unknown") {
  for (const [node, id] of Object.entries(serverIds)) {
    const reported = servers?.[node];
    const state = Object.hasOwn(availabilityLabels, reported) ? reported : fallback;
    const label = availabilityLabels[state];
    const option = loginServer?.querySelector(`option[value="${node}"]`);
    const optionText = `服务器 ${id}（${label}）`;
    if (option && option.textContent !== optionText) option.textContent = optionText;
    const detail = serverDialog?.querySelector(`[data-node="${node}"] .server-availability`);
    if (detail && detail.dataset.state !== state) {
      detail.dataset.state = state;
      detail.textContent = label;
    }
  }
}

function isChoosingServer() {
  return !document.hidden && (!entrance.hidden || serverDialog?.open);
}

async function refreshServerAvailability() {
  clearTimeout(availabilityTimer);
  if (!isChoosingServer()) {
    availabilityRequest?.abort();
    availabilityRequest = undefined;
    return;
  }
  if (availabilityRequest) return;
  if (performance.now() - availabilityUpdatedAt > 2 * availabilityInterval) {
    showServerAvailability({}, "checking");
  }
  const attempt = new AbortController();
  availabilityRequest = attempt;
  const deadline = setTimeout(() => attempt.abort(), 6000);
  try {
    const { servers } = await request(availabilityUrl, undefined, attempt.signal);
    if (availabilityRequest === attempt) showServerAvailability(servers);
  } catch {
    if (availabilityRequest === attempt) showServerAvailability({});
  } finally {
    clearTimeout(deadline);
    if (availabilityRequest === attempt) {
      availabilityRequest = undefined;
      availabilityUpdatedAt = performance.now();
      if (isChoosingServer()) availabilityTimer = setTimeout(refreshServerAvailability, availabilityInterval);
    }
  }
}

function renderServer() {
  const badge = byId("node");
  const confirmed = connected && Number.isInteger(serverId);
  const waiting = retryButton.hidden;
  const compactLabel = confirmed ? `服务器 ${serverId}` : waiting ? "连接中" : "暂不可用";
  const label = confirmed ? `当前连接${compactLabel}` : waiting ? "正在连接服务器" : "服务器暂不可用";
  const visibleLabel = compactViewport.matches ? compactLabel : label;
  if (badge.textContent !== visibleLabel) badge.textContent = visibleLabel;
  serverSwitch?.setAttribute("aria-label", `切换服务器。${label}`);
  if (confirmed) {
    badge.dataset.serverId = String(serverId);
    const route = streamRoute?.kind ?? "gateway";
    badge.dataset.route = route;
    badge.title = { direct: "画面和语音已直连", relay: "画面和语音使用备用线路",
      gateway: "画面和语音走统一入口" }[route];
  } else {
    delete badge.dataset.serverId;
    delete badge.dataset.route;
    badge.removeAttribute("title");
  }
}

function setNode(node) {
  if (node !== sessionNode) {
    microphone.stop();
    closeData();
    retryRouteAfter.clear();
  }
  sessionNode = node;
  serverId = serverIds[node];
  renderServer();
}

function setSound(wanted) {
  clearTimeout(audioRetryTimer);
  clearTimeout(audioStableTimer);
  audioRetries = 0;
  soundWanted = wanted;
  soundButton.textContent = wanted ? "关闭声音" : "开启声音";
  soundButton.setAttribute("aria-pressed", String(wanted === true));
  if (wanted && connected) audio.start();
  else audio.stop();
}

function enableSoundOnInteraction() {
  if (connected && soundWanted === null) setSound(true);
}

async function updatePinyin(toggle = false) {
  const view = rfb;
  imeButton.disabled = true;
  try {
    const { enabled } = await request("/api/session/input-method", { toggle });
    if (rfb !== view || !connected) return;
    imeButton.setAttribute("aria-pressed", String(enabled));
    if (toggle) rfb?.focus();
  } catch (error) {
    if (toggle && rfb === view && connected) showNotice(error.message);
  } finally {
    if (rfb === view && connected) imeButton.disabled = false;
  }
}

function showTabCount(count = null) {
  if (!restoreWindowButton || !tabCount) return;
  tabCount.hidden = count === null;
  tabCount.textContent = count ?? "";
  restoreWindowButton.setAttribute("aria-label", count === null ? "恢复窗口" : `恢复窗口，${count} 个标签页`);
}

function connectTabCount() {
  if (!tabCount || !connected || tabCountSocket) return;
  const socket = new WebSocket(socketUrl("tabs"), "binary");
  tabCountSocket = socket;
  socket.binaryType = "arraybuffer";
  socket.addEventListener("message", (event) => {
    if (tabCountSocket !== socket || !(event.data instanceof ArrayBuffer)) return;
    const count = Number(new TextDecoder().decode(event.data));
    if (!Number.isSafeInteger(count) || count < 0) return;
    showTabCount(count);
  });
  socket.addEventListener("close", () => {
    if (tabCountSocket !== socket) return;
    tabCountSocket = undefined;
    showTabCount();
    if (connected) tabCountRetry = setTimeout(connectTabCount, 2000);
  });
}

function disconnectTabCount() {
  clearTimeout(tabCountRetry);
  const socket = tabCountSocket;
  tabCountSocket = undefined;
  socket?.close();
  showTabCount();
}

function setConnected(value) {
  connected = value;
  renderServer();
  soundButton.disabled = !value;
  videoButton.disabled = !value || !rfb?.videoSupported;
  videoButton.textContent = videoMode ? "退出视频" : "视频模式";
  videoButton.setAttribute("aria-pressed", String(videoMode));
  videoButton.title = value && !rfb?.videoSupported ? "当前浏览器无法解码视频画面" :
    videoMode ? "返回普通网页模式" : "降低画质，优先保持视频流畅";
  if (microphoneButton) microphoneButton.disabled = !value;
  imeButton.disabled = !value;
  if (restoreWindowButton) restoreWindowButton.disabled = !value;
  dataButton.disabled = !value || ending;
  if (value) {
    connectTabCount();
    microphone.resumeConnection();
  }
  if (!value) {
    stopDisplayWatch?.();
    stopDisplayWatch = undefined;
    disconnectTabCount();
    imeButton.setAttribute("aria-pressed", "false");
    clearTimeout(audioRetryTimer);
    clearTimeout(audioStableTimer);
    audioRetries = 0;
    audio.stop();
  }
}

function scheduleRecovery(message = "浏览连接中断") {
  clearTimeout(reconnectTimer);
  if (!active || switching || ending) return;
  const delay = reconnectDelays[retries];
  if (delay !== undefined) retries += 1;
  showStatus(message.startsWith("服务器") ? message : "连接中断，正在重新连接…", delay === undefined);
  reconnectTimer = setTimeout(recover, delay ?? 15000);
}

function fallbackVideo() {
  if (!videoMode) return;
  videoMode = false;
  showNotice(videoRetryNotice);
}

function displayLost(current) {
  if (rfb !== current || !active) return;
  if (videoMode) fallbackVideo();
  else if (streamRoute && !connected) retryRouteAfter.set(streamRoute.kind, performance.now() + routeRetryDelay);
  clearTimeout(handshakeTimer);
  clearTimeout(stableTimer);
  microphone.pauseConnection();
  setConnected(false);
  rfb = undefined;
  streamRoute = undefined;
  scheduleRecovery();
}

async function connect(session, reuseRoute) {
  if (!active || rfb || connecting || switching) return;
  const attempt = {};
  connecting = attempt;
  showStatus("正在连接浏览器…");
  try {
    const [{ default: RFB }, route] = await Promise.all([
      import(viewerModule),
      reuseRoute ?? chooseStreamRoute(session, attempt),
    ]);
    if (!active || connecting !== attempt || switching || ending) return;
    streamRoute = route;
    const limited = !videoMode && route?.probeMs >= 1500;
    const current = new RFB(display, socketUrl("display").href, {
      wsProtocols: [videoMode ? "ave-video-v1" : "binary"],
      videoMode,
      requestOnly: limited,
      maxRemotePixels: limited ? reducedPixels(display.clientWidth, display.clientHeight) : normalPixels,
      // A desktop Chrome window stays at least 500 pixels wide after a device switch.
      minRemoteWidth: 500,
    });
    rfb = current;
    current.qualityLevel = limited ? 0 : 1;
    current.compressionLevel = 2;
    current.scaleViewport = true;
    current.resizeSession = !videoMode;
    current.showDotCursor = videoMode;
    handshakeTimer = setTimeout(() => {
      if (rfb !== current || connected) return;
      displayLost(current);
      current.disconnect();
    }, route ? directConnectTimeout : 12000);
    current.addEventListener("connect", () => {
      if (rfb !== current) return;
      clearTimeout(handshakeTimer);
      setConnected(true);
      const label = byId("display-latency");
      stopDisplayWatch = videoMode ? watchVideo(current, label, () => {
        displayLost(current);
        current.disconnect();
      }) : watchDisplay(current, display, label, limited);
      showStatus("");
      if (byId("page-notice").textContent === videoRetryNotice) showNotice("");
      updatePinyin();
      if (soundWanted) audio.start();
      stableTimer = setTimeout(() => { retries = 0; }, 5000);
    });
    current.addEventListener("disconnect", () => displayLost(current));
  } catch {
    if (active && connecting === attempt) {
      fallbackVideo();
      scheduleRecovery("浏览器未能连接");
    }
  } finally {
    if (connecting === attempt) connecting = undefined;
  }
}

function enter(node) {
  active = true;
  entrance.hidden = true;
  workspace.hidden = false;
  setNode(node);
  refreshServerAvailability();
}

function cancelRecovery() {
  clearTimeout(reconnectTimer);
  recovering?.abort();
  recovering = undefined;
}

function closeDisplay(keepMicrophone = false) {
  connecting = undefined;
  clearTimeout(handshakeTimer);
  clearTimeout(stableTimer);
  const previous = rfb;
  rfb = undefined;
  if (keepMicrophone) microphone.pauseConnection();
  else microphone.stop();
  setConnected(false);
  streamRoute = undefined;
  previous?.disconnect();
  display.replaceChildren();
}

function reset(message = "") {
  active = false;
  videoMode = false;
  sessionNode = undefined;
  cancelRecovery();
  closeDisplay();
  setSound(null);
  retries = 0;
  byId("url").value = "";
  closeTools();
  closeData();
  if (serverDialog?.open) serverDialog.close();
  showNotice("");
  workspace.hidden = true;
  entrance.hidden = false;
  if (loginServer) loginServer.value = savedServer();
  if (loginLanguage) loginLanguage.selectedIndex = 0;
  byId("login-notice").textContent = message;
  byId("password").focus();
  refreshServerAvailability();
}

async function recover() {
  if (!active || rfb || connecting || recovering || switching || ending) return;
  clearTimeout(reconnectTimer);
  const attempt = new AbortController();
  recovering = attempt;
  const deadline = setTimeout(() => attempt.abort(), 55000);
  showStatus("正在连接浏览器…");
  try {
    const session = await request("/api/recover", {}, attempt.signal);
    if (!active || recovering !== attempt) return;
    setNode(session.node);
    await connect(session);
  } catch (error) {
    if (!active || recovering !== attempt) return;
    if (error.status === 401) reset("会话已结束，请重新输入密码。");
    else scheduleRecovery(error.status ? error.message : "网络连接中断，请重试");
  } finally {
    clearTimeout(deadline);
    if (recovering === attempt) recovering = undefined;
  }
}

async function switchServer(node) {
  if (!active || switching || ending) return;
  serverDialog.close();
  closeData();
  switching = true;
  microphone.stop();
  serverSwitch.disabled = true;
  logoutButton.disabled = true;
  cancelRecovery();
  showNotice("");
  showStatus(node ? `正在切换到服务器 ${serverIds[node]}…` : "正在应用服务器设置…");
  let failure;
  try {
    const session = await request("/api/switch", { node: node || null }, AbortSignal.timeout(55000));
    if (!active) return;
    const changedNode = serverIds[session.node] !== serverId;
    if (changedNode) {
      videoMode = false;
      byId("url").value = "";
    }
    if (changedNode || !connected) closeDisplay();
    setNode(session.node);
    retries = 0;
    if (session.pageOpened === false) showNotice("刚才的网页暂时未能载入。");
  } catch (error) {
    if (error.status === 401) reset("会话已结束，请重新输入密码。");
    else {
      failure = error.status ? error.message : "切换服务器未完成，请重试。";
      showNotice(failure);
    }
  } finally {
    switching = false;
    serverSwitch.disabled = false;
    logoutButton.disabled = false;
  }
  if (!active) return;
  if (connected) showStatus("");
  else if (failure) scheduleRecovery();
  else await recover();
}

serverSwitch?.addEventListener("click", () => {
  const selected = savedServer();
  for (const button of serverDialog.querySelectorAll("[data-node]")) {
    button.setAttribute("aria-pressed", String(button.dataset.node === selected));
  }
  serverDialog.showModal();
  refreshServerAvailability();
});
serverDialog?.addEventListener("close", refreshServerAvailability);
serverDialog?.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-node]");
  if (button) switchServer(button.dataset.node);
});

retryButton.addEventListener("click", () => {
  retries = 0;
  retryRouteAfter.clear();
  recover();
});
document.addEventListener("visibilitychange", refreshServerAvailability);
window.addEventListener("pagehide", () => microphone.stop());
window.addEventListener("online", () => {
  refreshServerAvailability();
  if (!active || rfb || connecting || recovering || switching) return;
  retries = 0;
  recover();
});

byId("signin").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("password");
  const button = byId("enter");
  const notice = byId("login-notice");
  button.disabled = true;
  button.textContent = "正在连接…";
  notice.textContent = "";
  try {
    const node = loginServer?.value ?? savedServer();
    const login = request("/api/login", { password: input.value, node: node || null,
      language: loginLanguage?.value }, AbortSignal.timeout(55000));
    input.value = "";
    const session = await login;
    enter(session.node);
    await recover();
  } catch (error) {
    notice.textContent = error.status ? error.message : "连接服务器超时或中断，请重试。";
    input.focus();
  } finally {
    button.disabled = false;
    button.textContent = "进入";
  }
});

function targetFor(value) {
  const explicit = /^[a-z][a-z0-9+.-]*:\/\//i.test(value);
  let url;
  try {
    url = new URL(explicit ? value : `https://${value}`);
  } catch (error) {
    if (explicit) throw error;
  }
  if (url && (explicit || url.hostname.includes(".") || url.hostname.startsWith("["))) {
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) throw Error();
    return url;
  }
  const search = new URL("https://www.google.com/search");
  search.searchParams.set("q", value);
  return search;
}

async function restoreWindow() {
  const view = rfb;
  await request("/api/session/restore-window", {});
  if (rfb === view) view?.focus();
}

async function navigate(url) {
  const view = rfb;
  showNotice("");
  enableSoundOnInteraction();
  try {
    await request("/api/session/navigate", { url }, AbortSignal.timeout(10000));
    if (active && !switching && rfb === view) await restoreWindow();
  } catch (error) {
    if (active && !switching && rfb === view) {
      showNotice(error.status ? error.message : "打开网页超时或中断，请重试。");
    }
  }
}

const shortcutSites = [
  ["ChatGPT", "https://chatgpt.com/"],
  ["Claude", "https://claude.ai/"],
  ["Gemini", "https://gemini.google.com/"],
  ["YouTube", "https://www.youtube.com/"],
  ["Instagram", "https://www.instagram.com/"],
  ["Google", "https://www.google.com/"],
  ["Gmail", "https://mail.google.com/"],
  ["Google 地图", "https://maps.google.com/"],
  ["维基百科", "https://www.wikipedia.org/"],
];
const quickSites = Object.assign(document.createElement("details"), { id: "quick-sites" });
const quickSitesSummary = Object.assign(document.createElement("summary"), { textContent: "快捷网址" });
const quickSitesList = document.createElement("ul");
for (const [name, url] of shortcutSites) {
  const item = document.createElement("li");
  const button = Object.assign(document.createElement("button"), { type: "button", textContent: name });
  button.addEventListener("click", () => {
    quickSites.open = false;
    byId("url").value = url;
    navigate(url);
  });
  item.append(button);
  quickSitesList.append(item);
}
quickSites.append(quickSitesSummary, quickSitesList);
byId("address").append(quickSites);
quickSites.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && quickSites.open) {
    event.preventDefault();
    quickSites.open = false;
    quickSitesSummary.focus();
  }
});
document.addEventListener("click", (event) => {
  if (quickSites.open && !quickSites.contains(event.target)) quickSites.open = false;
  if (!toolsButton?.contains(event.target) &&
      (!toolbarActions?.contains(event.target) || event.target.closest(".actions > button"))) closeTools();
});

function closeTools() {
  if (toolsButton?.getAttribute("aria-expanded") !== "true") return;
  toolsButton.setAttribute("aria-expanded", "false");
}

toolsButton?.addEventListener("click", () => {
  if (toolsButton.getAttribute("aria-expanded") === "true") closeTools();
  else toolsButton.setAttribute("aria-expanded", "true");
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || toolsButton?.getAttribute("aria-expanded") !== "true") return;
  event.preventDefault();
  closeTools();
  toolsButton.focus();
});
compactViewport.addEventListener("change", () => {
  closeTools();
  renderServer();
});

byId("address").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = byId("url");
  if (composing.has(input) || !input.value.trim()) return;
  let target;
  try {
    target = targetFor(input.value.trim());
  } catch {
    showNotice("请输入有效的网址。");
    return;
  }
  navigate(target.href);
});

// noVNC listens on the canvas and sends pinch gestures as Ctrl+wheel.
display.addEventListener("gesturemove", (event) => {
  if (event.detail?.type === "pinch") event.stopPropagation();
}, { capture: true });
display.addEventListener("wheel", (event) => {
  if (!event.ctrlKey) return;
  event.preventDefault();
  event.stopPropagation();
}, { capture: true, passive: false });
display.addEventListener("keydown", (event) => {
  const minus = event.key === "-" || event.code === "Minus" || event.code === "NumpadSubtract";
  if (!minus || !event.ctrlKey || event.altKey || event.metaKey) return;
  event.preventDefault();
  event.stopPropagation();
}, { capture: true });
display.addEventListener("focusout", ({ target }) => {
  // Release Ctrl on the canvas before its physical keyup can go to the toolbar.
  for (const code of ["ControlLeft", "ControlRight"]) {
    target.dispatchEvent(new KeyboardEvent("keyup", { key: "Control", code }));
  }
});
display.addEventListener("click", enableSoundOnInteraction, { capture: true });
restoreWindowButton?.addEventListener("click", async () => {
  if (!connected || switching) return;
  showNotice("");
  try {
    await restoreWindow();
  } catch (error) {
    showNotice(error.message);
  }
});
videoButton.addEventListener("click", () => {
  if (!connected || !rfb?.videoSupported || switching || ending) return;
  showNotice("");
  // The worker only allows one viewer. Give the old connection time to
  // release its slot, then reuse the same authorized route and desktop.
  const route = streamRoute;
  const released = new Promise(resolve => {
    const timer = setTimeout(() => resolve(route), 1200);
    rfb.addEventListener("disconnect", () => {
      clearTimeout(timer);
      setTimeout(() => resolve(route), 100);
    }, { once: true });
  });
  videoMode = !videoMode;
  closeDisplay(true);
  connect({}, released);
});
soundButton.addEventListener("click", () => {
  showNotice("");
  setSound(!soundWanted);
  rfb?.focus();
});
microphoneButton?.addEventListener("click", () => {
  if (!connected || switching || ending) return;
  showNotice("");
  enableSoundOnInteraction();
  microphone.toggle();
});
imeButton.addEventListener("click", () => updatePinyin(true));

byId("text-button").addEventListener("click", () => {
  textDialog.showModal();
  byId("text").focus();
});
byId("cancel-text").addEventListener("click", () => textDialog.close());
byId("text-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("text");
  if (composing.has(input)) return;
  const text = input.value;
  input.value = "";
  textDialog.close();
  try {
    await request("/api/session/text", { text, submit: event.submitter?.value === "enter" });
    rfb?.focus();
  } catch (error) {
    showNotice(error.message);
  }
});

function downloadRow(file) {
  const row = document.createElement("li");
  const link = document.createElement("a");
  link.textContent = file.name;
  link.href = workspaceUrl(`/api/session/${encodeURIComponent(file.id)}`).href;
  link.download = "";
  const remove = Object.assign(document.createElement("button"), { type: "button", textContent: "删除" });
  remove.setAttribute("aria-label", `删除下载 ${file.name}`);
  remove.addEventListener("click", () => {
    if (dataView && !dataView.downloadsPending && confirm(`删除服务器 ${dataView.server} 上的「${file.name}」？`)) {
      updateDownloads(file.id);
    }
  });
  row.append(link, remove);
  return row;
}

function updateClearWorkspaceButton() {
  clearWorkspaceButton.disabled = !dataView || dataView.historyPending || dataView.downloadsPending;
}

async function updateDownloads(deleteId) {
  const view = dataView;
  if (!view || view.downloadsPending) return;
  const list = byId("files");
  const status = byId("downloads-status");
  const clearButton = byId("downloads-clear");
  view.downloadsPending = true;
  clearButton.disabled = true;
  updateClearWorkspaceButton();
  status.textContent = deleteId === undefined ? "正在载入…" : "正在删除…";
  const signal = view.controller.signal;
  try {
    if (deleteId !== undefined) {
      await request("/api/session/delete-downloads", { server: view.server, id: deleteId }, signal);
    }
    const files = await request("/api/session/downloads", undefined, signal);
    if (dataView !== view) return;
    list.replaceChildren(...files.map(downloadRow));
    status.textContent = files.length ? "" : "暂无下载。";
  } catch (error) {
    if (dataView === view) status.textContent = error.message;
  } finally {
    if (dataView === view) {
      view.downloadsPending = false;
      clearButton.disabled = !list.childElementCount;
      updateClearWorkspaceButton();
    }
  }
}

function closeData() {
  dataView?.controller.abort();
  dataView = undefined;
  byId("files").replaceChildren();
  byId("history-entries").replaceChildren();
  if (dataDialog.open) dataDialog.close();
}

const visitTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });

function historyRow(entry) {
  const row = document.createElement("li");
  const details = document.createElement("div");
  const open = Object.assign(document.createElement("button"), {
    className: "history-url", type: "button", textContent: entry.url,
  });
  open.addEventListener("click", () => {
    closeData();
    navigate(entry.url);
  });
  const date = new Date(entry.visitedAt);
  const time = Object.assign(document.createElement("time"), {
    dateTime: date.toISOString(), textContent: visitTime.format(date),
  });
  details.append(open, time);
  const remove = Object.assign(document.createElement("button"), { type: "button", textContent: "删除" });
  remove.setAttribute("aria-label", `删除 ${entry.url}`);
  remove.addEventListener("click", () => updateHistory({ deleteId: entry.id }));
  row.dataset.visitId = String(entry.id);
  row.append(details, remove);
  return row;
}

async function updateHistory({ more = false, deleteId } = {}) {
  const view = dataView;
  if (!view || view.historyPending) return;
  const list = byId("history-entries");
  const status = byId("history-status");
  const moreButton = byId("history-more");
  const clearButton = byId("history-clear");
  view.historyPending = true;
  moreButton.disabled = clearButton.disabled = true;
  updateClearWorkspaceButton();
  status.textContent = deleteId === undefined ? "正在载入…" : "正在删除…";
  const signal = view.controller.signal;
  try {
    if (deleteId !== undefined) {
      await request("/api/session/delete-history", { server: view.server, id: deleteId }, signal);
      if (dataView !== view) return;
      if (deleteId === null) {
        list.replaceChildren();
        moreButton.hidden = true;
      } else {
        list.querySelector(`[data-visit-id="${deleteId}"]`)?.remove();
      }
    }
    const { entries, nextBefore } = await request("/api/session/history", {
      server: view.server, before: more ? view.before : null,
    }, signal);
    if (dataView !== view) return;
    if (!more) list.replaceChildren();
    list.append(...entries.map(historyRow));
    view.before = nextBefore;
    moreButton.hidden = nextBefore === null;
    status.textContent = list.childElementCount ? "" : "暂无浏览历史。";
  } catch (error) {
    if (dataView === view) status.textContent = error.message;
  } finally {
    if (dataView === view) {
      view.historyPending = false;
      moreButton.disabled = false;
      clearButton.disabled = !list.childElementCount;
      updateClearWorkspaceButton();
    }
  }
}

dataButton.addEventListener("click", () => {
  if (!connected || switching || ending) return;
  dataView = {
    controller: new AbortController(), server: serverId, before: null, historyPending: false, downloadsPending: false,
  };
  byId("data-title").textContent = `管理服务器 ${serverId} 的数据`;
  byId("history-more").hidden = true;
  closeTools();
  dataDialog.showModal();
  updateDownloads();
  updateHistory();
});
dataDialog.addEventListener("close", () => {
  if (!dataDialog.open) closeData();
});
byId("downloads-clear").addEventListener("click", () => {
  if (dataView && !dataView.downloadsPending && confirm(`清空服务器 ${dataView.server} 的已下载文件？`)) {
    updateDownloads(null);
  }
});
byId("history-more").addEventListener("click", () => updateHistory({ more: true }));
byId("history-clear").addEventListener("click", () => {
  if (dataView && !dataView.historyPending && confirm(`清空服务器 ${dataView.server} 的全部浏览历史？`)) {
    updateHistory({ deleteId: null });
  }
});
clearWorkspaceButton.addEventListener("click", () => {
  const view = dataView;
  if (!view || !active || switching || ending || clearWorkspaceButton.disabled) return;
  const server = view.server;
  if (!confirm(`永久清空服务器 ${server} 的整个工作区？\n\n`
      + "将删除浏览历史、下载、Chrome 标签页、网站登录和缓存，并断开这台服务器的连接。")) return;
  closeData();
  leaveWorkspace("/api/clear-workspace", { server }, `服务器 ${server} 的工作区已清空。`, "未能确认工作区已清空，请重试。");
});

async function leaveWorkspace(path, data, message, failure) {
  if (!active || switching || ending) return;
  const node = sessionNode;
  ending = true;
  microphone.stop();
  logoutButton.disabled = true;
  serverSwitch.disabled = true;
  dataButton.disabled = true;
  cancelRecovery();
  try {
    await request(path, data, AbortSignal.timeout(55000));
    deviceViews?.postMessage({ node, message });
    reset(message);
  } catch (error) {
    if (error.status === 401) reset("会话已结束，请重新输入密码。");
    else showNotice(error.status === 409 ? error.message : failure);
  } finally {
    ending = false;
    logoutButton.disabled = false;
    serverSwitch.disabled = false;
    dataButton.disabled = !connected;
    if (active && !connected) scheduleRecovery();
  }
}

deviceViews?.addEventListener("message", ({ data }) => {
  if (active && data?.node === sessionNode) reset(data.message);
});

logoutButton.addEventListener("click", () => {
  leaveWorkspace("/api/logout", {}, "已退出当前设备。", "未能退出，请重试。");
});

async function showWorkspaceSummary(node) {
  entrance.hidden = true;
  byId("workspace-summary").hidden = false;
  const status = byId("summary-status");
  if (!node) {
    status.textContent = "请选择要查看的服务器。";
    return;
  }
  byId("summary-title").textContent = node === "de" ? "法兰克福工作区" : "伦敦工作区";
  const open = byId("summary-open");
  open.href = "/?node=" + node;
  try {
    const data = await request("/api/session/summary?node=" + node, undefined, AbortSignal.timeout(5000));
    const labels = {
      idle: "工作区可用",
      busy: "工作区正在使用",
      sleeping: "工作区已休眠",
      unavailable: "工作区暂不可用",
    };
    status.textContent = Object.hasOwn(labels, data.state) ? labels[data.state] : labels.unavailable;
    if (data.state === "idle" && Number.isSafeInteger(data.tabs) && data.tabs >= 0) {
      byId("summary-details").hidden = false;
      byId("summary-tabs").textContent = String(data.tabs);
      byId("summary-page").textContent = typeof data.page === "string" ? data.page : "暂未读取到网页地址";
    }
  } catch (error) {
    status.textContent = error.status === 401 || error.status === 404
      ? "请先登录这个工作区。"
      : "暂时无法读取工作区。";
    if (error.status === 401 || error.status === 404) open.textContent = "登录并打开工作区";
  }
}

const entry = new URLSearchParams(location.search);
const entryNode = entry.get("node");
const selectedNode = Object.hasOwn(serverIds, entryNode) ? entryNode : null;
if (entry.get("view") === "summary") {
  await showWorkspaceSummary(selectedNode);
} else {
  if (loginServer) loginServer.value = selectedNode ?? savedServer();
  if (loginLanguage) {
    loginLanguage.hidden = false;
    for (const label of loginLanguage.labels) label.hidden = false;
  }
  refreshServerAvailability();
  try {
    const session = await request(selectedNode ? `/api/status?node=${selectedNode}` : "/api/status");
    enter(session.node);
    if (session.active) await connect(session);
    else await recover();
  } catch (error) {
    if (error.status !== 401) byId("login-notice").textContent = "无法连接浏览入口，请刷新重试。";
  } finally {
    byId("enter").disabled = false;
  }
}
