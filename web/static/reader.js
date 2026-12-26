import { t } from "./language.js";

const tags = new Map([
  ["heading", "h2"], ["paragraph", "p"], ["item", "li"], ["quote", "blockquote"], ["code", "pre"],
]);

export function createReader({ load, pause, resume }) {
  const get = name => document.getElementById("reader-" + name);
  const dialog = document.getElementById("reader");
  const button = get("mode");
  const article = get("article");
  const status = get("status");
  const scroll = get("scroll");
  let attempt;
  let size = 1;

  function progress() {
    const range = scroll.scrollHeight - scroll.clientHeight;
    const percent = range > 0 ? Math.min(100, Math.max(0, Math.round(scroll.scrollTop * 100 / range))) : 100;
    get("progress").value = article.hidden ? 0 : percent;
    get("percent").textContent = article.hidden ? "" : percent + "%";
  }

  function resize(change) {
    const fraction = scroll.scrollTop / Math.max(1, scroll.scrollHeight - scroll.clientHeight);
    size = Math.min(4, Math.max(0, size + change));
    article.dataset.size = size;
    get("smaller").disabled = size === 0;
    get("larger").disabled = size === 4;
    scroll.scrollTop = fraction * (scroll.scrollHeight - scroll.clientHeight);
    progress();
  }

  function render({ host, title, blocks, truncated }) {
    const content = document.createDocumentFragment();
    let list;
    for (const { kind, text } of blocks) {
      const tag = tags.get(kind);
      if (!tag) continue;
      const block = document.createElement(tag);
      block.dir = "auto";
      block.textContent = text;
      if (tag === "li") {
        if (!list) {
          list = document.createElement("ul");
          content.append(list);
        }
        list.append(block);
      } else {
        list = null;
        content.append(block);
      }
    }
    get("host").textContent = host;
    get("title").textContent = title || host;
    get("body").replaceChildren(content);
    get("limit").hidden = !truncated;
    status.textContent = "";
    article.hidden = false;
    scroll.scrollTop = 0;
    progress();
  }

  function close() {
    if (!attempt) return;
    clearTimeout(attempt.timer);
    attempt.abort();
    attempt = null;
    dialog.close();
    article.hidden = true;
    get("body").replaceChildren();
    get("host").textContent = get("title").textContent = status.textContent = "";
    resume();
  }

  button.addEventListener("click", async () => {
    if (attempt || button.disabled) return;
    const current = attempt = new AbortController();
    current.timer = setTimeout(() => current.abort(), 10000);
    status.textContent = t("Preparing the article…");
    dialog.showModal();
    pause();
    progress();
    try {
      const snapshot = await load(current.signal);
      if (attempt === current) render(snapshot);
    } catch (error) {
      if (attempt === current) {
        status.textContent = error.status ? error.message : t("Could not load the article. Please try again.");
      }
    } finally {
      clearTimeout(current.timer);
    }
  });
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  get("back").addEventListener("click", close);
  get("night").addEventListener("click", () => {
    get("night").setAttribute("aria-pressed", String(dialog.classList.toggle("night")));
  });
  get("smaller").addEventListener("click", () => resize(-1));
  get("larger").addEventListener("click", () => resize(1));
  scroll.addEventListener("scroll", progress, { passive: true });
  new ResizeObserver(progress).observe(scroll);
  return {
    close,
    setAvailable(connected, video) {
      button.disabled = !connected || video;
      button.title = video ? t("Exit video to read this page") : t("Reading mode");
      if (button.disabled) close();
    },
  };
}
