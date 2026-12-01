// Resilient WebSocket client for /ws/session.
// - Exponential backoff with jitter; reconnects immediately when the device
//   comes back online or the tab becomes visible (phones suspend sockets).
// - JSON control messages are queued while offline; audio frames are dropped
//   (stale audio is worse than none).
// - Close code 4401 means "not signed in": no retry, the UI shows sign-in.

export type ServerEvent = { type: string; [key: string]: unknown };
export type ConnectionStatus = "connecting" | "open" | "reconnecting" | "unauthorized" | "closed";

type Listener<T> = (value: T) => void;

const MAX_QUEUE = 50;
const PING_MS = 20_000;

export class WsClient {
  private ws?: WebSocket;
  private retries = 0;
  private stopped = false;
  private retryTimer?: ReturnType<typeof setTimeout>;
  private pingTimer?: ReturnType<typeof setInterval>;
  private queue: string[] = [];
  private eventListeners = new Set<Listener<ServerEvent>>();
  private binaryListeners = new Set<Listener<ArrayBuffer>>();
  private statusListeners = new Set<Listener<ConnectionStatus>>();
  status: ConnectionStatus = "connecting";

  constructor(private readonly url: string) {}

  connect(): void {
    this.stopped = false;
    window.addEventListener("online", this.wake);
    document.addEventListener("visibilitychange", this.wake);
    this.open();
  }

  close(): void {
    this.stopped = true;
    window.removeEventListener("online", this.wake);
    document.removeEventListener("visibilitychange", this.wake);
    clearTimeout(this.retryTimer);
    clearInterval(this.pingTimer);
    this.ws?.close(1000, "client closed");
    this.setStatus("closed");
  }

  send(message: Record<string, unknown>, { queue = true } = {}): boolean {
    const text = JSON.stringify(message);
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(text);
      return true;
    }
    if (queue && this.queue.length < MAX_QUEUE) this.queue.push(text);
    return false;
  }

  sendBinary(data: ArrayBufferLike | ArrayBufferView): boolean {
    if (this.ws?.readyState !== WebSocket.OPEN) return false;
    this.ws.send(data as ArrayBuffer);
    return true;
  }

  onEvent(fn: Listener<ServerEvent>): () => void {
    this.eventListeners.add(fn);
    return () => this.eventListeners.delete(fn);
  }

  onBinary(fn: Listener<ArrayBuffer>): () => void {
    this.binaryListeners.add(fn);
    return () => this.binaryListeners.delete(fn);
  }

  onStatus(fn: Listener<ConnectionStatus>): () => void {
    this.statusListeners.add(fn);
    fn(this.status);
    return () => this.statusListeners.delete(fn);
  }

  private open(): void {
    clearTimeout(this.retryTimer);
    this.setStatus(this.retries === 0 ? "connecting" : "reconnecting");
    const ws = new WebSocket(this.url);
    ws.binaryType = "arraybuffer";
    this.ws = ws;

    ws.onopen = () => {
      this.retries = 0;
      this.setStatus("open");
      for (const text of this.queue.splice(0)) ws.send(text);
      clearInterval(this.pingTimer);
      this.pingTimer = setInterval(() => this.send({ type: "ping", t: Date.now() }, { queue: false }), PING_MS);
    };

    ws.onmessage = (msg) => {
      if (typeof msg.data === "string") {
        let event: ServerEvent;
        try {
          event = JSON.parse(msg.data);
        } catch {
          return;
        }
        this.eventListeners.forEach((fn) => fn(event));
      } else {
        this.binaryListeners.forEach((fn) => fn(msg.data as ArrayBuffer));
      }
    };

    ws.onclose = (ev) => {
      clearInterval(this.pingTimer);
      if (this.ws !== ws) return; // superseded by a newer socket
      if (ev.code === 4401) {
        this.stopped = true;
        this.setStatus("unauthorized");
        return;
      }
      if (this.stopped) return;
      this.scheduleReconnect();
    };
  }

  private scheduleReconnect(): void {
    const base = Math.min(15_000, 500 * 2 ** this.retries);
    const delay = base * (0.5 + Math.random() / 2);
    this.retries += 1;
    this.setStatus("reconnecting");
    this.retryTimer = setTimeout(() => this.open(), delay);
  }

  private wake = (): void => {
    if (this.stopped || document.visibilityState === "hidden") return;
    const state = this.ws?.readyState;
    if (state === WebSocket.OPEN || state === WebSocket.CONNECTING) return;
    this.retries = 0;
    this.open();
  };

  private setStatus(status: ConnectionStatus): void {
    this.status = status;
    this.statusListeners.forEach((fn) => fn(status));
  }
}
