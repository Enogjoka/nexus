// The event feed's connection loop: catch up over REST, fetch a fresh one-time
// ticket, open the socket, and start over after any failure, with exponential
// backoff. A ticket is good for one connect and for 30 seconds, so every
// connect and reconnect gets its own, just before the socket opens. The access
// token never reaches a URL. No React and no browser globals, so the loop can
// be tested on its own (lib/eventStream.test.ts).

import { AuthError } from "./api";

/** The server's close code for a refused ticket. */
export const WS_UNAUTHORIZED = 4401;

export interface SocketLike {
  onopen: (() => void) | null;
  onmessage: ((message: { data: unknown }) => void) | null;
  onerror: (() => void) | null;
  onclose: ((event: { code?: number }) => void) | null;
  close(): void;
}

export interface StreamOptions {
  /** REST catch-up, run before each connect. Resolves to the event id to follow from. */
  catchUp: () => Promise<number>;
  /** A new ticket, fetched with the bearer header. */
  fetchTicket: () => Promise<string>;
  socketUrl: (ticket: string, sinceId: number) => string;
  openSocket: (url: string) => SocketLike;
  onState: (state: "open" | "retrying") => void;
  onMessage: (data: unknown) => void;
  onAuthFail: () => void;
  backoffStartMs: number;
  backoffMaxMs: number;
}

/** Start the loop. Returns the function that stops it. */
export function runEventStream(options: StreamOptions): () => void {
  let stopped = false;
  let ws: SocketLike | null = null;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let backoff = options.backoffStartMs;

  const scheduleRetry = () => {
    if (stopped) return;
    options.onState("retrying");
    retry = setTimeout(() => void connect(), backoff);
    backoff = Math.min(backoff * 2, options.backoffMaxMs);
  };

  const connect = async () => {
    if (stopped) return;
    let url: string;
    try {
      const sinceId = await options.catchUp();
      if (stopped) return;
      url = options.socketUrl(await options.fetchTicket(), sinceId);
    } catch (err) {
      if (err instanceof AuthError) {
        options.onAuthFail();
        return;
      }
      scheduleRetry();
      return;
    }
    if (stopped) return;

    const socket = options.openSocket(url);
    let opened = false;
    ws = socket;
    socket.onopen = () => {
      opened = true;
      options.onState("open");
    };
    socket.onmessage = (message) => options.onMessage(message.data);
    socket.onerror = () => socket.close();
    socket.onclose = (event) => {
      ws = null;
      // A refused socket opens and closes at once: it must not reset the
      // backoff, or a stream of refusals would retry at full speed for ever.
      if (opened && event.code !== WS_UNAUTHORIZED) backoff = options.backoffStartMs;
      scheduleRetry();
    };
  };

  void connect();
  return () => {
    stopped = true;
    clearTimeout(retry);
    if (ws) {
      ws.onclose = null;
      ws.close();
    }
  };
}
