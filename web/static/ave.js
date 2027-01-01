import { StreamRoutes } from "./routes.js";
import {
  t, fileSize, browserLanguage, initialiseLanguage, changeLanguage, serverMessage,
} from "./language.js";
import { RemoteAudio } from "./audio.js";
import { RemoteMicrophone } from "./microphone.js";
import { createReader } from "./reader.js";
import { displayProfile, reducedPixels, watchDisplay, watchVideo } from "./stream.js";

initialiseLanguage();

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
const soundButton = byId("sound");
const videoButton = byId("video-mode");
const microphoneButton = byId("microphone");
const toolsButton = byId("toolbar-tools");
const toolbarActions = byId("toolbar-actions");
const compactViewport = matchMedia("(max-width: 600px), (max-width: 1020px) and (pointer: coarse)");
const audioElement = byId("remote-audio");
const viewerModule = byId("viewer-module")?.getAttribute("href") || "/novnc/core/rfb.js";
const serverIds = { de: 1, uk: 2, jp: 4 };
const availabilityUrl = "/api/server-availability";
const availabilityInterval = 5000;
const availabilityLabels = {
  idle: "Available",
  busy: "In use",
  unavailable: "Unavailable",
  checking: "Checking",
  unknown: "Unknown status",
};
const reconnectDelays = [300, 750, 1600, 3000, 5000, 7500];
const deviceViews = typeof BroadcastChannel === "function" ? new BroadcastChannel("ave-device-views") : null;

let rfb;
let videoMode = false;
let serverId;
let sessionNode;
let dataView;

// Recovery can keep the same workspace through several display connections.
let displayAttempt;
let recoveryController;
let switchingServer = false;
let endingSession = false;
let workspaceActive = false;
let displayConnected = false;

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
const audioRetryNotice = () => t("Audio disconnected. Reconnecting…");
const videoRetryNotice = () => t("Video interrupted. Returning to standard mode.");
const routes = new StreamRoutes({
  selected: savedServer,
  current: () => sessionNode,
  fresh: () => request("/api/stream-tickets", {}, AbortSignal.timeout(3500)),
  fallback: socketUrl,
  changed: renderServer,
});
let displayRoute;
let tabAttempt;
const audio = new RemoteAudio(audioElement, () => routes.socket("audio"), (reason) => {
  clearTimeout(audioStableTimer);
  if (reason) {
    setSound(false);
    showNotice(reason === "blocked" ? t("Select “Enable audio” to resume playback.") : t("This browser cannot play Ave audio."));
    return;
  }
  if (!displayConnected || !soundWanted) return;
  showNotice(audioRetryNotice());
  const delay = Math.min(650 * 2 ** audioRetries, 8000);
  audioRetries = Math.min(audioRetries + 1, 4);
  audioRetryTimer = setTimeout(() => {
    if (displayConnected && soundWanted) audio.start();
  }, delay);
});
if (microphoneButton && toolsButton) toolsButton.before(microphoneButton);

function renderMicrophone(state) {
  audio.setDuplex(state !== "off");
  if (!microphoneButton) return;
  const action = {
    off: t("Enable microphone"),
    starting: t("Cancel microphone setup"),
    retrying: t("Cancel microphone reconnection"),
    active: t("Mute microphone"),
  }[state];
  microphoneButton.textContent = {
    starting: t("Starting"),
    retrying: t("Reconnecting"),
  }[state] ?? t("Microphone");
  microphoneButton.setAttribute("aria-label", action);
  microphoneButton.setAttribute("aria-pressed", String(state === "active"));
  microphoneButton.title = action;
}

renderMicrophone("off");
const microphone = new RemoteMicrophone(() => routes.socket("microphone"), renderMicrophone, showNotice);
const reader = createReader({
  load: signal => request("/api/session/reader", {}, signal),
  pause() {
    rfb.setReading(true);
    clearTimeout(audioRetryTimer);
    clearTimeout(audioStableTimer);
    audio.stop();
    microphone.stop();
  },
  resume() {
    if (!displayConnected || !rfb) return;
    rfb.setReading(false);
    rfb.focus();
    if (soundWanted) audio.start();
  },
});
audioElement.addEventListener("playing", () => {
  if (byId("page-notice").textContent === audioRetryNotice()) showNotice("");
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
  // A workspace stays on the site-selected node, including after a reconnect.
  const url = workspaceUrl(`/api/session/${action}`);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url;
}

async function request(path, data, signal) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  };
  const unscoped = path === "/api/status" || path === "/api/login" || path === availabilityUrl;
  const url = unscoped ? path : workspaceUrl(path);
  const response = await fetch(url, { ...options, signal });
  const json = response.headers.get("content-type")?.startsWith("application/json")
    ? await response.json() : {};
  if (!response.ok) {
    const error = new Error(
      serverMessage(json.error) || (response.status >= 500
        ? t("All servers are unavailable")
        : t("The operation could not be completed"))
    );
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
  const id = document.cookie.match(/(?:^|;\s*)__Host-zh-node=([124])(?:;|$)/)?.[1];
  return Object.keys(serverIds).find(key => serverIds[key] === Number(id)) || "";
}

function pinServer(node) {
  if (node && !Object.hasOwn(serverIds, node)) return false;
  document.cookie = "__Host-zh-node=" + (serverIds[node] || "") +
    "; Path=/; Secure; SameSite=Lax; Max-Age=" + (node ? 31536000 : 0);
  return savedServer() === node;
}

async function localServer() {
  const result = await fetch("/healthz", { cache: "no-store", signal: AbortSignal.timeout(6000) });
  const node = (await result.text()).trim();
  if (!result.ok || !Object.hasOwn(serverIds, node)) throw new Error("No active host");
  return node;
}

function showServerAvailability(servers, fallback = "unknown") {
  for (const [node, id] of Object.entries(serverIds)) {
    const reported = servers?.[node];
    const state = Object.hasOwn(availabilityLabels, reported) ? reported : fallback;
    const label = t(availabilityLabels[state]);
    const option = loginServer?.querySelector(`option[value="${node}"]`);
    const optionText = t("Server {0} ({1})", id, label);
    if (option && option.textContent !== optionText) option.textContent = optionText;
    const detail = serverDialog?.querySelector(`[data-node="${node}"] .server-availability`);
    if (detail && (detail.dataset.state !== state || detail.textContent !== label)) {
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

function streamPath() {
  const names = { display: t("Display"), audio: t("Audio"), microphone: t("Microphone"), tabs: t("Tabs") };
  const direct = [], gateway = [];
  for (const name of Object.keys(names)) {
    const choice = routes.opened[name];
    if (choice) (choice.direct ? direct : gateway).push(names[name]);
  }
  const city = { de: t("Frankfurt"), uk: t("London"), jp: t("Tokyo") }[sessionNode];
  return [
    direct.length ? t("Direct to {0}", city) + " · " + direct.join(" / ") : "",
    gateway.length ? t("Via website") + " · " + gateway.join(" / ") : "",
  ].filter(Boolean).join("  |  ");
}

function renderServer() {
  const badge = byId("node");
  const confirmed = displayConnected && Number.isInteger(serverId);
  const waiting = retryButton.hidden;
  const compactLabel = confirmed
    ? t("Server {0}", serverId)
    : waiting ? t("Connecting") : t("Temporarily unavailable");
  const label = confirmed
    ? t("Connected to {0}", compactLabel)
    : waiting ? t("Connecting to server") : t("Server unavailable");
  const visibleLabel = compactViewport.matches ? compactLabel : label;
  if (badge.textContent !== visibleLabel) badge.textContent = visibleLabel;
  serverSwitch?.setAttribute("aria-label", t("Switch server. {0}", label));
  const detail = byId("stream-path");
  const path = confirmed ? streamPath() : "";
  if (detail) {
    detail.hidden = !path;
    detail.textContent = path;
  }
  if (confirmed) {
    badge.dataset.serverId = String(serverId);
    badge.dataset.route = routes.opened.display?.direct ? "direct" : "gateway";
    badge.title = path;
  } else {
    delete badge.dataset.serverId;
    delete badge.dataset.route;
    badge.removeAttribute("title");
  }
}

function setNode(node) {
  if (node !== sessionNode) {
    routes.reset();
    microphone.stop();
    closeData();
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
  soundButton.textContent = wanted ? t("Disable audio") : t("Enable audio");
  soundButton.setAttribute("aria-pressed", String(wanted === true));
  if (wanted && displayConnected) audio.start();
  else audio.stop();
}

function enableSoundOnInteraction() {
  if (displayConnected && soundWanted === null) setSound(true);
}

function showTabCount(count = null) {
  if (!restoreWindowButton || !tabCount) return;
  tabCount.hidden = count === null;
  tabCount.textContent = count ?? "";
  restoreWindowButton.setAttribute("aria-label", count === null ? t("Restore window") : t("Restore window ({0} tabs)", count));
}

async function connectTabCount() {
  if (!tabCount || !displayConnected || tabCountSocket) return;
  const attempt = tabAttempt = {};
  const open = await routes.socket("tabs");
  if (!open || !displayConnected || tabAttempt !== attempt || tabCountSocket) return;
  const socket = open();
  if (!socket) return;
  tabCountSocket = socket;
  socket.binaryType = "arraybuffer";
  socket.addEventListener("message", (event) => {
    if (tabCountSocket !== socket || !(event.data instanceof ArrayBuffer)) return;
    const text = new TextDecoder().decode(event.data);
    if (text.startsWith("{")) {
      const message = JSON.parse(text);
      if (message.pickerError && dataView?.choice) {
        dataView.submitted = false;
        syncUploads().then(() => {
          if (dataView?.choice) uploadStatus.textContent = t("File unavailable. Check your selection.");
        });
      } else if (message.picker) {
        openData(message.picker);
      } else if (dataView?.choice) {
        closeData();
        rfb?.focus();
      }
      return;
    }
    const count = Number(text);
    if (!Number.isSafeInteger(count) || count < 0) return;
    showTabCount(count);
  });
  socket.addEventListener("close", () => {
    if (tabCountSocket !== socket) return;
    tabCountSocket = undefined;
    if (dataView?.choice) closeData();
    showTabCount();
    if (displayConnected) tabCountRetry = setTimeout(connectTabCount, 2000);
  });
}

function disconnectTabCount() {
  tabAttempt = undefined;
  clearTimeout(tabCountRetry);
  const socket = tabCountSocket;
  tabCountSocket = undefined;
  socket?.close();
  showTabCount();
}

function setDisplayConnected(value) {
  displayConnected = value;
  reader.setAvailable(value && typeof rfb?.setReading === "function", videoMode);
  renderServer();
  soundButton.disabled = !value;
  videoButton.disabled = !value || !rfb?.videoSupported;
  videoButton.textContent = videoMode ? t("Exit video") : t("Video mode");
  videoButton.setAttribute("aria-pressed", String(videoMode));
  videoButton.title = value && !rfb?.videoSupported
    ? t("This browser cannot decode the video.")
    : videoMode ? t("Return to standard browsing mode") : t("Prioritise smooth playback over image quality");
  if (microphoneButton) microphoneButton.disabled = !value;
  if (restoreWindowButton) restoreWindowButton.disabled = !value;
  dataButton.disabled = !value || endingSession;
  if (value) {
    connectTabCount();
    microphone.resumeConnection();
  }
  if (!value) {
    closeData();
    stopDisplayWatch?.();
    stopDisplayWatch = undefined;
    disconnectTabCount();
    clearTimeout(audioRetryTimer);
    clearTimeout(audioStableTimer);
    audioRetries = 0;
    audio.stop();
  }
}

function scheduleRecovery(message = t("Browser disconnected")) {
  clearTimeout(reconnectTimer);
  if (!workspaceActive || switchingServer || endingSession) return;
  const delay = reconnectDelays[retries];
  if (delay !== undefined) retries += 1;
  const isServerNotice = /^(?:Server |All servers|服务器)/.test(message);
  showStatus(isServerNotice ? message : t("Disconnected. Reconnecting…"), delay === undefined);
  reconnectTimer = setTimeout(recover, delay ?? 15000);
}

function fallbackVideo() {
  if (!videoMode) return;
  videoMode = false;
  showNotice(videoRetryNotice());
}

function displayLost(current) {
  if (rfb !== current || !workspaceActive) return;
  if (displayRoute?.direct && !displayConnected) routes.failed(displayRoute);
  else if (videoMode) fallbackVideo();
  routes.closed(displayRoute);
  displayRoute = undefined;
  clearTimeout(handshakeTimer);
  clearTimeout(stableTimer);
  microphone.pauseConnection();
  setDisplayConnected(false);
  rfb = undefined;
  scheduleRecovery();
}

async function connect(released) {
  if (!workspaceActive || rfb || displayAttempt || switchingServer) return;
  const attempt = {};
  displayAttempt = attempt;
  showStatus(t("Connecting to the browser…"));
  try {
    const [{ default: RFB }, link] = await Promise.all([
      import(viewerModule),
      routes.route("display", videoMode ? "ave-video-v1" : "binary"),
      released,
    ]);
    if (!link) return;
    // Closing the display invalidates this attempt even if the workspace stays active.
    if (!workspaceActive || displayAttempt !== attempt || switchingServer || endingSession) return;
    const profile = displayProfile(sessionNode, videoMode, displayChoice);
    const { limited } = profile;
    displayRoute = link.choice;
    const current = new RFB(display, link.url, {
      wsProtocols: link.protocols,
      videoMode,
      requestOnly: limited,
      maxRemotePixels: limited ? reducedPixels(display.clientWidth, display.clientHeight) : profile.pixels,
      // A desktop Chrome window stays at least 500 pixels wide after a device switch.
      minRemoteWidth: 500,
    });
    rfb = current;
    current.qualityLevel = profile.quality;
    current.compressionLevel = 2;
    current.scaleViewport = true;
    current.resizeSession = !videoMode;
    current.showDotCursor = videoMode;
    handshakeTimer = setTimeout(() => {
      if (rfb !== current || displayConnected) return;
      displayLost(current);
      current.disconnect();
    }, link.choice.direct ? 5000 : 12000);
    current.addEventListener("connect", () => {
      if (rfb !== current) return;
      clearTimeout(handshakeTimer);
      routes.openedChannel(link.choice);
      setDisplayConnected(true);
      const label = byId("display-latency");
      if (videoMode) {
        stopDisplayWatch = watchVideo(current, label, () => {
          displayLost(current);
          current.disconnect();
        });
      } else {
        stopDisplayWatch = watchDisplay(current, display, label, limited, profile);
      }
      showStatus("");
      if (byId("page-notice").textContent === videoRetryNotice()) showNotice("");
      if (soundWanted) audio.start();
      stableTimer = setTimeout(() => { retries = 0; }, 5000);
    });
    current.addEventListener("disconnect", () => displayLost(current));
  } catch {
    if (workspaceActive && displayAttempt === attempt) {
      if (displayRoute?.direct) routes.failed(displayRoute);
      else fallbackVideo();
      closeDisplay(true);
      scheduleRecovery(t("Could not connect to the browser"));
    }
  } finally {
    if (displayAttempt === attempt) displayAttempt = undefined;
  }
}

function enter(node) {
  workspaceActive = true;
  entrance.hidden = true;
  workspace.hidden = false;
  setNode(node);
  refreshServerAvailability();
}

function cancelRecovery() {
  clearTimeout(reconnectTimer);
  recoveryController?.abort();
  recoveryController = undefined;
}

function closeDisplay(keepMicrophone = false) {
  displayAttempt = undefined;
  clearTimeout(handshakeTimer);
  clearTimeout(stableTimer);
  routes.closed(displayRoute);
  displayRoute = undefined;
  const previous = rfb;
  rfb = undefined;
  if (keepMicrophone) microphone.pauseConnection();
  else microphone.stop();
  setDisplayConnected(false);
  previous?.disconnect();
  display.replaceChildren();
}

function reset(message = "") {
  workspaceActive = false;
  videoMode = false;
  sessionNode = undefined;
  routes.reset();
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
  if (loginLanguage) loginLanguage.value = browserLanguage();
  byId("login-notice").textContent = message;
  byId("password").focus();
  refreshServerAvailability();
}

async function recover() {
  if (
    !workspaceActive || rfb || displayAttempt || recoveryController ||
    switchingServer || endingSession
  ) return;
  clearTimeout(reconnectTimer);
  const attempt = new AbortController();
  recoveryController = attempt;
  const deadline = setTimeout(() => attempt.abort(), 55000);
  showStatus(t("Connecting to the browser…"));
  try {
    const session = await request("/api/recover", {}, attempt.signal);
    if (!workspaceActive || recoveryController !== attempt) return;
    setNode(session.node);
    routes.seed(session.streams);
    await connect();
  } catch (error) {
    if (!workspaceActive || recoveryController !== attempt) return;
    if (error.status === 401) reset(t("Your session has ended. Enter your password again."));
    else scheduleRecovery(error.status ? error.message : t("Network interrupted. Please try again."));
  } finally {
    clearTimeout(deadline);
    if (recoveryController === attempt) recoveryController = undefined;
  }
}

function switchServer(node) {
  if (!workspaceActive || switchingServer || endingSession) return;
  serverDialog.close();
  const previous = savedServer();
  if (!pinServer(node)) return showNotice(t("Allow cookies to choose a server."));
  // Locking the current automatic choice also changes the transport.
  // Re-selecting a relayed connection retries the direct route immediately.
  const alreadyDirect = node && node === previous && node === sessionNode &&
    routes.opened.display?.direct && Object.values(routes.opened).every(link => link.direct);
  if (alreadyDirect) return;
  switchingServer = true;
  microphone.stop();
  closeDisplay();
  const next = new URL(location.href);
  next.searchParams.delete("node");
  location.replace(next.href);
}

let audioStatusTimer;
function showAudioStatus() {
  const input = microphone.stats();
  const panel = byId("mic-status");
  panel.hidden = !input;
  if (input) {
    byId("mic-timing").textContent = input.roundTrip === null
      ? t("Waiting for microphone receipt…")
      : t("Microphone round trip {0} ms", input.roundTrip);
    byId("mic-backlog").textContent = t("Local queue {0} ms · Dropped locally {1} ms", input.queuedMs, input.droppedMs);
    panel.title = t("Time from sending a microphone packet to receiving Ave’s acknowledgement. Excludes speech recognition.");
  }
  const label = byId("audio-status");
  const status = audio.stats();
  label.hidden = !status;
  if (status) {
    label.textContent = t("Audio buffer {0} ms · Stalls {1}", status.bufferMs, status.stalls);
    label.title = t("Buffered sound and playback interruptions on this audio connection");
  }
}

serverSwitch?.addEventListener("click", () => {
  const selected = savedServer();
  for (const button of serverDialog.querySelectorAll("[data-node]")) {
    button.setAttribute("aria-pressed", String(button.dataset.node === selected));
  }
  showDisplayChoices();
  serverDialog.showModal();
  showAudioStatus();
  audioStatusTimer = setInterval(showAudioStatus, 500);
  refreshServerAvailability();
});
serverDialog?.addEventListener("close", () => {
  clearInterval(audioStatusTimer);
  refreshServerAvailability();
});
serverDialog?.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-node]");
  if (button) switchServer(button.dataset.node);
});

retryButton.addEventListener("click", () => {
  retries = 0;
  recover();
});
document.addEventListener("visibilitychange", refreshServerAvailability);
window.addEventListener("pagehide", () => {
  reader.close();
  microphone.stop();
});
window.addEventListener("online", () => {
  refreshServerAvailability();
  if (!workspaceActive || rfb || displayAttempt || recoveryController || switchingServer) return;
  retries = 0;
  recover();
});

byId("signin").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("password");
  const button = byId("enter");
  const notice = byId("login-notice");
  button.disabled = true;
  button.textContent = t("Connecting…");
  notice.textContent = "";
  try {
    const selected = loginServer?.value ?? savedServer();
    if (!pinServer(selected)) {
      notice.textContent = t("Allow cookies to choose a server.");
      return;
    }
    const node = selected || await localServer();
    const login = request("/api/login", {
      password: input.value,
      node: node || null,
      language: loginLanguage?.value,
    }, AbortSignal.timeout(55000));
    input.value = "";
    const session = await login;
    enter(session.node);
    await recover();
  } catch (error) {
    notice.textContent = error.status ? error.message : t("The connection timed out or was interrupted. Please try again.");
    input.focus();
  } finally {
    button.disabled = false;
    button.textContent = t("Sign in");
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
    if (workspaceActive && !switchingServer && rfb === view) await restoreWindow();
  } catch (error) {
    if (workspaceActive && !switchingServer && rfb === view) {
      showNotice(error.status ? error.message : t("The page request timed out or was interrupted. Please try again."));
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
  ["Google Maps", "https://maps.google.com/"],
  ["Wikipedia", "https://www.wikipedia.org/"],
];
const quickSites = Object.assign(document.createElement("details"), { id: "quick-sites" });
const quickSitesSummary = Object.assign(document.createElement("summary"), { textContent: t("Quick links") });
const quickSitesList = document.createElement("ul");
for (const [name, url] of shortcutSites) {
  const item = document.createElement("li");
  const button = Object.assign(document.createElement("button"), { type: "button", textContent: t(name) });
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
    showNotice(t("Enter a valid URL."));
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
  if (!displayConnected || switchingServer) return;
  showNotice("");
  try {
    await restoreWindow();
  } catch (error) {
    showNotice(error.message);
  }
});
let displayChoice = "auto";
try {
  const saved = sessionStorage.getItem("ave.jp.display");
  if (["sharp", "smooth"].includes(saved)) displayChoice = saved;
} catch {}

function showDisplayChoices() {
  byId("display-settings")?.remove();
  if (sessionNode !== "jp" || videoMode || !displayConnected) return;
  const field = document.createElement("label");
  field.id = "display-settings";
  field.textContent = t("Display quality");
  const select = document.createElement("select");
  select.id = "display-quality";
  for (const [key, name] of [["auto", "Adaptive"], ["sharp", "Sharp text"], ["smooth", "Smoother scrolling"]]) {
    select.add(new Option(t(name), key));
  }
  select.value = displayChoice;
  select.addEventListener("change", () => {
    if (
      !displayConnected || !rfb || switchingServer || endingSession ||
      videoMode || sessionNode !== "jp"
    ) return;
    displayChoice = select.value;
    try { sessionStorage.setItem("ave.jp.display", displayChoice); } catch {}
    serverDialog.close();
    reconnectDisplay(false);
  });
  field.append(select);
  byId("display-latency").after(field);
}

function reconnectDisplay(nextVideoMode) {
  showNotice("");
  // The worker only allows one viewer. Give the old connection time to
  // release its slot before reconnecting to the same desktop.
  const released = new Promise(resolve => {
    const timer = setTimeout(resolve, 1200);
    rfb.addEventListener("disconnect", () => {
      clearTimeout(timer);
      setTimeout(resolve, 100);
    }, { once: true });
  });
  videoMode = nextVideoMode;
  closeDisplay(true);
  connect(released);
}
videoButton.addEventListener("click", () => {
  if (!displayConnected || !rfb?.videoSupported || switchingServer || endingSession) return;
  reconnectDisplay(!videoMode);
});
soundButton.addEventListener("click", () => {
  showNotice("");
  setSound(!soundWanted);
  rfb?.focus();
});
microphoneButton?.addEventListener("click", () => {
  if (!displayConnected || switchingServer || endingSession) return;
  showNotice("");
  enableSoundOnInteraction();
  microphone.toggle();
});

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

const uploadTarget = byId("upload-target");
const picker = byId("upload-files");
const uploadStatus = byId("uploads-status");
const progress = byId("upload-progress");
const uploadLimit = 2 * 1024 ** 3;
const limitMessage = "These files exceed the 2 GB storage limit. Delete saved files or choose smaller files.";
const storageFilter = byId("storage-filter");
const storageMore = byId("storage-more");
const storedBytes = files => files.reduce((sum, file) => sum + file.size, 0);

function renderStorage(view, reset = false) {
  if (reset) {
    storageFilter.value = "";
    view.pageSize = 50;
  }
  const used = storedBytes(view.uploads);
  byId("storage-usage").hidden = false;
  byId("storage-used").textContent = t("{0} of {1} used", fileSize(used), fileSize(uploadLimit));
  byId("storage-free").textContent = t("{0} free", fileSize(Math.max(0, uploadLimit - used)));
  byId("storage-meter").value = Math.min(1, used / uploadLimit);
  storageFilter.hidden = view.uploads.length < 8;
  const filter = storageFilter.value.trim().toLowerCase();
  const results = view.uploads.filter(file => file.name.toLowerCase().includes(filter)).reverse();
  byId("uploads").replaceChildren(...results.slice(0, view.pageSize).map(uploadRow));
  storageMore.hidden = results.length <= view.pageSize;
}

storageFilter.addEventListener("input", () => {
  if (!dataView || dataView.uploading) return;
  dataView.pageSize = 50;
  renderStorage(dataView);
});
storageMore.addEventListener("click", () => {
  if (!dataView || dataView.uploading) return;
  dataView.pageSize += 50;
  renderStorage(dataView);
});

const attachFiles = byId("attach-files");

function fileSizeLabel(bytes) {
  const label = document.createElement("small");
  label.textContent = fileSize(bytes);
  if (Number.isSafeInteger(bytes)) {
    label.title = t("{0} bytes", bytes.toLocaleString(browserLanguage()));
    label.setAttribute("aria-label", label.title);
  }
  return label;
}

function updateSelection() {
  const view = dataView;
  const count = view?.selected.size || 0;
  attachFiles.disabled = !count || view.uploading || view.submitted;
  attachFiles.textContent = t("Attach") + (count ? " (" + count + ")" : "");
}

function submitChoice(view, files) {
  if (!view?.choice || view.submitted || tabCountSocket?.readyState !== WebSocket.OPEN) return;
  view.submitted = true;
  updateSelection();
  tabCountSocket.send(new TextEncoder().encode(JSON.stringify({ id: view.choice.id, files })));
}

attachFiles.addEventListener("click", () => {
  if (dataView?.choice && !attachFiles.disabled) submitChoice(dataView, [...dataView.selected]);
});

function uploadRow(file) {
  const row = document.createElement("li");
  const name = document.createElement("span");
  name.textContent = file.name;
  name.dir = "auto";
  const size = fileSizeLabel(file.size);
  const view = dataView;
  if (view.choice) {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = view.choice.multiple ? "checkbox" : "radio";
    input.name = "attachment";
    input.checked = view.selected.has(file.id);
    input.addEventListener("change", () => {
      if (!view.choice.multiple) view.selected.clear();
      if (input.checked) view.selected.add(file.id);
      else view.selected.delete(file.id);
      updateSelection();
    });
    label.append(input, name, size);
    row.append(label);
    return row;
  }
  const remove = Object.assign(document.createElement("button"), { type: "button", textContent: t("Delete") });
  remove.setAttribute("aria-label", t("Delete {0}", file.name));
  remove.addEventListener("click", () => {
    if (view === dataView && confirm(t("Permanently delete {0} from server {1}?", file.name, view.server))) {
      syncUploads(file.id);
    }
  });
  row.append(name, size, remove);
  return row;
}

// Pipeline at most 1 MiB. Progress counts bytes acknowledged by the storage host.
function sendFile(file, view, report) {
  const url = workspaceUrl("/api/session/upload");
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(url, "binary");
    socket.binaryType = "arraybuffer";
    const signal = view.controller.signal;
    const abort = () => finish("Upload cancelled.");
    const chunk = 256 * 1024;
    let offset = 0;
    let confirmed = 0;
    let timer;
    let ended = false;

    function finish(error) {
      if (ended) return;
      ended = true;
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
      view.abortUpload = undefined;
      socket.close();
      if (error) reject(new Error(t(error)));
      else resolve();
    }
    const failed = () => finish("Upload interrupted. Try again.");
    function resetTimeout() {
      clearTimeout(timer);
      timer = setTimeout(failed, 65000);
    }
    resetTimeout();
    signal.addEventListener("abort", abort, { once: true });
    view.abortUpload = abort;
    socket.onclose = socket.onerror = failed;
    socket.onopen = () => {
      if (!ended) socket.send(new TextEncoder().encode(JSON.stringify({ name: file.name, size: file.size })));
    };
    socket.onmessage = ({ data }) => {
      if (ended) return;
      resetTimeout();
      const ack = new TextDecoder().decode(data);
      if (ack === "done") {
        if (offset !== file.size) return failed();
        report(file.size);
        return finish();
      }
      if (ack === "full") return finish(limitMessage);
      if (ack === "disk") return finish("The server is low on disk space.");
      if (ack === "invalid") return finish("Check the filename and size. Avoid slashes and control characters.");
      if (ack === "next") confirmed += chunk;
      else if (ack !== "ready") return failed();
      report(confirmed);
      while (offset < file.size && offset - confirmed < 4 * chunk) {
        const end = Math.min(offset + chunk, file.size);
        socket.send(file.slice(offset, end));
        offset = end;
      }
    };
  });
}

async function syncUploads(deleteId, files = []) {
  const view = dataView;
  if (
    !view || view.uploading || view.submitted ||
    !displayConnected || switchingServer || endingSession
  ) return;
  view.uploading = true;
  updateSelection();
  const list = byId("uploads");
  const signal = view.controller.signal;
  const buttons = () => [
    storageFilter,
    storageMore,
    byId("uploads-clear"),
    byId("upload-pick"),
    ...list.querySelectorAll("button, input"),
  ];
  buttons().forEach(button => { button.disabled = true; });
  updateClearWorkspaceButton();
  uploadStatus.textContent = "";
  try {
    if (files.length) {
      const total = storedBytes(files);
      if (storedBytes(view.uploads) + total > uploadLimit) throw Error(t(limitMessage));
      progress.hidden = false;
      const bar = progress.querySelector("progress");
      bar.value = 0;
      let completed = 0;
      for (const [i, file] of files.entries()) {
        if (signal.aborted) return;
        let lastReport = -Infinity;
        await sendFile(file, view, bytes => {
          const now = performance.now();
          if (now - lastReport < 150 && bytes < file.size) return;
          lastReport = now;
          const count = completed + bytes;
          const percent = total ? Math.floor(count * 100 / total) : 100;
          bar.value = percent;
          uploadStatus.textContent = t("Uploading {0} of {1} · {2}%", i + 1, files.length, percent)
            + " · " + fileSize(count) + " / " + fileSize(total);
        });
        completed += file.size;
      }
      if (dataView === view) uploadStatus.textContent = t(view.choice ? "Ready to attach." : "Saved on this server.");
    } else if (deleteId !== undefined) {
      await request("/api/session/delete-uploads", { server: view.server, id: deleteId }, signal);
    }
  } catch (error) {
    if (dataView === view) uploadStatus.textContent = error.message;
  } finally {
    if (dataView === view) {
      progress.hidden = true;
      try {
        const previous = view.uploads;
        view.uploads = await request("/api/session/uploads", undefined, signal);
        const available = new Set(view.uploads.map(file => file.id));
        view.selected = new Set([...view.selected].filter(id => available.has(id)));
        if (view.choice && files.length) {
          const oldIds = new Set(previous.map(file => file.id));
          const added = view.uploads.filter(file => !oldIds.has(file.id));
          if (view.choice.multiple) added.forEach(file => view.selected.add(file.id));
          else if (added.length === 1) view.selected = new Set([added[0].id]);
        }
        if (dataView === view) renderStorage(view, true);
      } catch (error) {
        if (dataView === view) uploadStatus.textContent = error.message;
      }
      if (dataView === view) {
        view.uploading = false;
        updateSelection();
        buttons().forEach(button => { button.disabled = false; });
        byId("uploads-clear").disabled = !view.uploads.length;
        updateClearWorkspaceButton();
      }
    }
  }
}
byId("upload-pick").addEventListener("click", () => picker.click());
picker.addEventListener("change", () => {
  const files = [...picker.files];
  picker.value = "";
  if (files.length) syncUploads(undefined, files);
});
byId("upload-cancel").addEventListener("click", () => dataView?.abortUpload?.());
byId("uploads-clear").addEventListener("click", () => {
  if (dataView && confirm(t("Permanently delete all saved uploads on server {0}?", dataView.server))) syncUploads(null);
});
uploadTarget.addEventListener("dragover", (event) => {
  event.preventDefault();
  uploadTarget.classList.add("drag");
});
uploadTarget.addEventListener("dragleave", () => uploadTarget.classList.remove("drag"));
uploadTarget.addEventListener("drop", (event) => {
  event.preventDefault();
  uploadTarget.classList.remove("drag");
  syncUploads(undefined, [...event.dataTransfer.files]);
});

function downloadRow(file) {
  const row = document.createElement("li");
  const link = document.createElement("a");
  link.textContent = file.name;
  link.href = workspaceUrl(`/api/session/${encodeURIComponent(file.id)}`).href;
  link.download = "";
  const remove = Object.assign(document.createElement("button"), { type: "button", textContent: t("Delete") });
  remove.setAttribute("aria-label", t("Delete download {0}", file.name));
  remove.addEventListener("click", () => {
    if (
      dataView && !dataView.downloadsPending &&
      confirm(t("Delete “{1}” from server {0}?", dataView.server, file.name))
    ) {
      updateDownloads(file.id);
    }
  });
  row.append(link, fileSizeLabel(file.size), remove);
  return row;
}

function updateClearWorkspaceButton() {
  clearWorkspaceButton.disabled = !dataView ||
    dataView.historyPending || dataView.downloadsPending || dataView.uploading;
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
  status.textContent = deleteId === undefined ? t("Loading…") : t("Deleting…");
  const signal = view.controller.signal;
  try {
    if (deleteId !== undefined) {
      await request("/api/session/delete-downloads", { server: view.server, id: deleteId }, signal);
    }
    const files = await request("/api/session/downloads", undefined, signal);
    if (dataView !== view) return;
    list.replaceChildren(...files.map(downloadRow));
    status.textContent = files.length ? "" : t("No downloads.");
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
  dataDialog.removeAttribute("data-choosing");
  dataView = undefined;
  byId("uploads").replaceChildren();
  byId("uploads-status").textContent = "";
  byId("storage-usage").hidden = storageFilter.hidden = storageMore.hidden = true;
  storageFilter.value = "";
  byId("upload-files").value = "";
  byId("upload-progress").hidden = true;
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
  const remove = Object.assign(document.createElement("button"), { type: "button", textContent: t("Delete") });
  remove.setAttribute("aria-label", t("Delete {0}", entry.url));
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
  status.textContent = deleteId === undefined ? t("Loading…") : t("Deleting…");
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
    status.textContent = list.childElementCount ? "" : t("No browsing history.");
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

function openData(choice = null) {
  if (!displayConnected || switchingServer || endingSession) return;
  if (dataView?.choice?.id && dataView.choice.id === choice?.id) return;
  const wasOpen = dataDialog.open;
  if (dataView?.uploading && choice) {
    dataView.choice = choice;
  } else {
    dataView?.controller.abort();
    dataView = {
      controller: new AbortController(),
      server: serverId,
      uploads: [],
      before: null,
      historyPending: false,
      downloadsPending: false,
      choice,
      selected: new Set(),
    };
    byId("uploads").replaceChildren();
  }
  dataDialog.toggleAttribute("data-choosing", !!choice);
  byId("data-title").textContent = t(choice ? "Attach files · Server {0}" : "Files & data · Server {0}", serverId);
  byId("data-close").textContent = t(choice ? "Cancel" : "Close");
  byId("picker-hint").hidden = !choice;
  if (choice) byId("picker-hint").textContent = t(choice.multiple ?
    "Choose files or upload them from this device. The requesting site can read the files you attach." :
    "Choose one file or upload it from this device. The requesting site can read it when you attach it.");
  attachFiles.hidden = !choice;
  picker.multiple = !choice || choice.multiple;
  updateSelection();
  byId("history-more").hidden = true;
  closeTools();
  if (!wasOpen) dataDialog.showModal();
  syncUploads();
  if (!choice) {
    updateDownloads();
    updateHistory();
  }
}
dataButton.addEventListener("click", () => openData());
dataDialog.addEventListener("close", () => {
  if (dataDialog.open) return;
  submitChoice(dataView, []);
  closeData();
});
byId("downloads-clear").addEventListener("click", () => {
  if (
    dataView && !dataView.downloadsPending &&
    confirm(t("Clear all downloads on server {0}?", dataView.server))
  ) {
    updateDownloads(null);
  }
});
byId("history-more").addEventListener("click", () => updateHistory({ more: true }));
byId("history-clear").addEventListener("click", () => {
  if (
    dataView && !dataView.historyPending &&
    confirm(t("Clear all browsing history on server {0}?", dataView.server))
  ) {
    updateHistory({ deleteId: null });
  }
});
clearWorkspaceButton.addEventListener("click", () => {
  const view = dataView;
  if (
    !view || !workspaceActive || switchingServer || endingSession || clearWorkspaceButton.disabled
  ) return;
  const server = view.server;
  const confirmed = confirm(
    t("Clear the browser workspace on server {0}?\n\n", server)
    + t("This clears history, downloads, tabs, website logins and caches, then disconnects. Files in server storage are kept.")
  );
  if (!confirmed) return;
  closeData();
  leaveWorkspace(
    "/api/clear-workspace",
    { server },
    t("The workspace on server {0} has been cleared.", server),
    t("Could not confirm that the workspace was cleared. Please try again.")
  );
});

async function leaveWorkspace(path, data, message, failure) {
  if (!workspaceActive || switchingServer || endingSession) return;
  const node = sessionNode;
  endingSession = true;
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
    if (error.status === 401) reset(t("Your session has ended. Enter your password again."));
    else showNotice(error.status === 409 ? error.message : failure);
  } finally {
    endingSession = false;
    logoutButton.disabled = false;
    serverSwitch.disabled = false;
    dataButton.disabled = !displayConnected;
    if (workspaceActive && !displayConnected) scheduleRecovery();
  }
}

deviceViews?.addEventListener("message", ({ data }) => {
  if (workspaceActive && data?.node === sessionNode) reset(data.message);
});

logoutButton.addEventListener("click", () => {
  leaveWorkspace("/api/logout", {}, t("Signed out on this device."), t("Could not sign out. Please try again."));
});

async function showWorkspaceSummary(node) {
  entrance.hidden = true;
  byId("workspace-summary").hidden = false;
  const status = byId("summary-status");
  if (!node) {
    status.textContent = t("Select a server to view its workspace.");
    return;
  }
  byId("summary-title").textContent = node === "jp" ? t("Tokyo workspace") : node === "de" ? t("Frankfurt workspace") : t("London workspace");
  const open = byId("summary-open");
  open.href = "/?node=" + node;
  try {
    const data = await request("/api/session/summary?node=" + node, undefined, AbortSignal.timeout(5000));
    const labels = {
      idle: t("Workspace available"),
      busy: t("Workspace in use"),
      sleeping: t("Workspace asleep"),
      unavailable: t("Workspace temporarily unavailable"),
    };
    status.textContent = Object.hasOwn(labels, data.state) ? labels[data.state] : labels.unavailable;
    if (data.state === "idle" && Number.isSafeInteger(data.tabs) && data.tabs >= 0) {
      byId("summary-details").hidden = false;
      byId("summary-tabs").textContent = String(data.tabs);
      byId("summary-page").textContent = typeof data.page === "string" ? data.page : t("Page URL not yet available");
    }
  } catch (error) {
    status.textContent = error.status === 401 || error.status === 404
      ? t("Sign in to this workspace first.")
      : t("The workspace is temporarily unavailable.");
    if (error.status === 401 || error.status === 404) open.textContent = t("Sign in and open workspace");
  }
}

const entry = new URLSearchParams(location.search);
const entryNode = entry.get("node");
const selectedNode = savedServer() || (Object.hasOwn(serverIds, entryNode) ? entryNode : null);
if (entry.get("view") === "summary") {
  await showWorkspaceSummary(selectedNode);
} else {
  if (loginServer) loginServer.value = selectedNode ?? savedServer();
  if (loginLanguage) {
    loginLanguage.value = browserLanguage();
    loginLanguage.addEventListener("change", () => {
      changeLanguage(loginLanguage.value);
      byId("login-notice").textContent = "";
      quickSitesSummary.textContent = t("Quick links");
      quickSitesList.querySelectorAll("button").forEach((button, index) => {
        button.textContent = t(shortcutSites[index][0]);
      });
      showServerAvailability(Object.fromEntries(Object.keys(serverIds).map(node => [
        node, serverDialog.querySelector(`[data-node="${node}"] .server-availability`)?.dataset.state,
      ])));
      refreshServerAvailability();
    });
    loginLanguage.hidden = false;
    for (const label of loginLanguage.labels) label.hidden = false;
  }
  refreshServerAvailability();
  try {
    const session = await request("/api/status?node=" + await localServer());
    enter(session.node);
    routes.seed(session.streams);
    if (session.active) await connect();
    else await recover();
  } catch (error) {
    if (error.status !== 401) byId("login-notice").textContent = t("Cannot connect to the gateway. Reload and try again.");
  } finally {
    byId("enter").disabled = false;
  }
}
