// Task O2c: a fresh one-time ticket before every connect and reconnect, and the
// access token never in a socket URL.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, AuthError, eventsSocketUrl, fetchWsTicket } from "./api";
import { WS_UNAUTHORIZED, runEventStream, type SocketLike, type StreamOptions } from "./eventStream";

const TOKEN = "the-access-token";

class FakeSocket implements SocketLike {
  onopen: SocketLike["onopen"] = null;
  onmessage: SocketLike["onmessage"] = null;
  onerror: SocketLike["onerror"] = null;
  onclose: SocketLike["onclose"] = null;
  closed = false;
  constructor(readonly url: string) {}
  close() {
    this.closed = true;
  }
}

function harness(over: Partial<StreamOptions> = {}) {
  const sockets: FakeSocket[] = [];
  let issued = 0;
  const fetchTicket = vi.fn(async () => `ticket-${++issued}`);
  const onAuthFail = vi.fn();
  const onState = vi.fn();
  const stop = runEventStream({
    catchUp: async () => 7,
    fetchTicket,
    socketUrl: (ticket, sinceId) => `ws://host/ws/events?since_id=${sinceId}&ticket=${ticket}`,
    openSocket: (url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket;
    },
    onState,
    onMessage: () => {},
    onAuthFail,
    backoffStartMs: 1000,
    backoffMaxMs: 30_000,
    ...over,
  });
  return { sockets, fetchTicket, onAuthFail, onState, stop };
}

const settle = () => vi.advanceTimersByTimeAsync(0);

describe("the event stream's connection loop", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("fetches a new ticket for the first connect and for every reconnect", async () => {
    const { sockets, fetchTicket, stop } = harness();
    await settle();
    expect(fetchTicket).toHaveBeenCalledTimes(1);
    expect(sockets.map((s) => s.url)).toEqual(["ws://host/ws/events?since_id=7&ticket=ticket-1"]);

    for (const round of [2, 3, 4]) {
      sockets[sockets.length - 1].onopen?.();
      sockets[sockets.length - 1].onclose?.({ code: 1006 });
      await vi.advanceTimersByTimeAsync(1000); // the socket was open, so the backoff restarted
      expect(fetchTicket).toHaveBeenCalledTimes(round);
      expect(sockets[sockets.length - 1].url).toContain(`ticket=ticket-${round}`);
    }
    // No ticket is ever used twice, and the token is in no URL.
    expect(new Set(sockets.map((s) => s.url)).size).toBe(sockets.length);
    expect(sockets.every((s) => !s.url.includes("token"))).toBe(true);
    stop();
  });

  it("opens no socket when the ticket cannot be fetched, and tries again with a new one", async () => {
    let calls = 0;
    const fetchTicket = vi.fn(async () => {
      if (++calls === 1) throw new ApiError("API unreachable", null);
      return `ticket-${calls}`;
    });
    const { sockets, stop, onState } = harness({ fetchTicket });
    await settle();
    expect(sockets).toEqual([]);
    expect(onState).toHaveBeenCalledWith("retrying");

    await vi.advanceTimersByTimeAsync(1000);
    expect(fetchTicket).toHaveBeenCalledTimes(2);
    expect(sockets.map((s) => s.url)).toEqual(["ws://host/ws/events?since_id=7&ticket=ticket-2"]);
    stop();
  });

  it("asks for the token again when the ticket endpoint rejects it, and stops", async () => {
    const fetchTicket = vi.fn(async () => {
      throw new AuthError();
    });
    const { sockets, onAuthFail } = harness({ fetchTicket });
    await settle();
    expect(onAuthFail).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchTicket).toHaveBeenCalledTimes(1);
    expect(sockets).toEqual([]);
  });

  it("backs off when the server keeps refusing, though each refused socket opened first", async () => {
    const { sockets, fetchTicket, stop } = harness();
    await settle();
    const refuse = () => {
      sockets[sockets.length - 1].onopen?.();
      sockets[sockets.length - 1].onclose?.({ code: WS_UNAUTHORIZED });
    };
    refuse();
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetchTicket).toHaveBeenCalledTimes(2);

    refuse(); // the wait has doubled to 2 s
    await vi.advanceTimersByTimeAsync(1999);
    expect(fetchTicket).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchTicket).toHaveBeenCalledTimes(3);
    stop();
  });

  it("opens nothing after being stopped mid-fetch, and closes an open socket on stop", async () => {
    let release: (ticket: string) => void = () => {};
    const fetchTicket = vi.fn(() => new Promise<string>((resolve) => (release = resolve)));
    const early = harness({ fetchTicket });
    await settle();
    early.stop();
    release("late-ticket");
    await settle();
    expect(early.sockets).toEqual([]);

    const running = harness();
    await settle();
    running.stop();
    expect(running.sockets[0].closed).toBe(true);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(running.fetchTicket).toHaveBeenCalledTimes(1);
  });

  it("gets its ticket with the bearer header, and builds a URL with no token in it", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ticket: "abc-123", expires_in: 30 })));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("window", { location: { protocol: "https:", host: "desk.example" } });

    await expect(fetchWsTicket(TOKEN)).resolves.toBe("abc-123");
    const [path, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(path).toBe("/api/v1/ws-ticket");
    expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
    expect(init.cache).toBe("no-store");

    expect(eventsSocketUrl("abc-123", 42)).toBe("wss://desk.example/ws/events?since_id=42&ticket=abc-123");
  });
});
