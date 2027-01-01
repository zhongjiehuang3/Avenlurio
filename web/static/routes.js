// Only these public IPs can receive one-time capabilities. No credentials in URLs.
const addresses = Object.freeze({ de: "8.211.120.109", uk: "13.42.147.134", jp: "85.92.155.89" });
const channels = ["display", "audio", "tabs", "microphone"];

export class StreamRoutes {
  constructor({ selected, current, fresh, fallback, changed }) {
    Object.assign(this, { selected, current, fresh, fallback, changed });
    this.reset();
  }

  reset() {
    // A pending grant request can outlive the workspace that started it.
    this.epoch = (this.epoch || 0) + 1;
    this.pending = null;
    this.grants = {};
    this.backoff = {};
    this.opened = {};
    this.attempts = {};
    this.expires = 0;
  }

  eligible(node) {
    return Object.hasOwn(addresses, node) && node === this.current() && node === this.selected();
  }

  seed(data) {
    if (!data || !this.eligible(data.node) || !data.tickets) return;
    this.grants = { ...data.tickets };
    this.expires = performance.now() + 45000;
  }

  async route(action, protocol = "binary") {
    if (!channels.includes(action)) throw Error("Unknown channel");
    const node = this.current();
    const epoch = this.epoch;
    const canTryDirect = () =>
      this.epoch === epoch &&
      this.eligible(node) &&
      performance.now() >= (this.backoff[action] || 0);

    if (canTryDirect() && (!this.grants[action] || performance.now() >= this.expires)) {
      // A late microphone start or a video-mode switch needs a new one-use grant.
      this.pending ??= (async () => {
        try {
          const data = await this.fresh();
          if (this.epoch === epoch && this.eligible(node)) this.seed(data);
        } catch {
          // A gateway connection still requires the original host-only session.
        } finally {
          if (this.epoch === epoch) this.pending = null;
        }
      })();
      await this.pending;
    }

    if (this.epoch !== epoch || node !== this.current()) return null;
    const token = canTryDirect() && performance.now() < this.expires && this.grants[action];
    delete this.grants[action];
    const direct = typeof token === "string" && /^[A-Za-z0-9_-]{43}$/.test(token);
    const choice = { direct, node, action, epoch };
    this.attempts[action] = choice;
    return {
      choice,
      url: direct ? `wss://${addresses[node]}/ave-stream/${action}` : this.fallback(action).href,
      protocols: direct ? [protocol, "ave-ticket." + token] : [protocol],
    };
  }

  openedChannel(choice) {
    if (this.attempts[choice.action] !== choice) return;
    this.opened[choice.action] = choice;
    this.changed();
  }

  failed(choice) {
    if (choice?.direct && this.attempts[choice.action] === choice) {
      this.backoff[choice.action] = performance.now() + 60000;
    }
  }

  closed(choice) {
    if (choice && this.opened[choice.action] === choice) {
      delete this.opened[choice.action];
      this.changed();
    }
  }

  async socket(action) {
    const spec = await this.route(action);
    if (!spec) return null;
    return () => {
      const { choice, url, protocols } = spec;
      if (this.attempts[action] !== choice) return null;

      let socket;
      try {
        socket = new WebSocket(url, protocols);
      } catch (error) {
        this.failed(choice);
        if (!choice.direct) throw error;
        choice.direct = false;
        socket = new WebSocket(this.fallback(action), "binary");
      }

      let deadline = null;
      if (choice.direct) {
        deadline = setTimeout(() => {
          if (socket.readyState === WebSocket.CONNECTING) {
            this.failed(choice);
            socket.close();
          }
        }, 4000);
      }
      socket.addEventListener("open", () => {
        clearTimeout(deadline);
        this.openedChannel(choice);
      });
      socket.addEventListener("error", () => this.failed(choice));
      socket.addEventListener("close", () => {
        clearTimeout(deadline);
        this.closed(choice);
      });
      return socket;
    };
  }
}
