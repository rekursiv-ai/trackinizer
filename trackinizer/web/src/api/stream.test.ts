import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { FakeEventSource } from "../live/testing";
import { PAGE_USER_PARAM } from "./signedIn";
import { openStream, type StreamListener } from "./stream";
import { must } from "../must";

beforeEach(() => {
  FakeEventSource.reset();
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** A listener that records what it hears, in order. */
function recorder(): { heard: string[]; listener: StreamListener } {
  const heard: string[] = [];
  return {
    heard,
    listener: {
      change: (id) => heard.push(id),
      open: () => heard.push("open"),
      drop: () => heard.push("drop"),
      refuse: () => heard.push("refuse"),
    },
  };
}

const connect = (url: string) => new FakeEventSource(url);

test("the stream listens on /api/web/subscribe and passes on each frame's id", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  expect(new URL(source.url).pathname).toBe("/api/web/subscribe");
  source.open();
  source.send("a");
  source.send("a");
  source.send("b");
  expect(heard).toEqual(["open", "a", "a", "b"]);
});

test("a frame without a string id is logged and skipped, and the stream goes on", () => {
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.send("", "not json");
  source.send("", JSON.stringify({ id: 7 }));
  source.send("", JSON.stringify(null));
  source.send("c");
  expect(heard).toEqual(["c"]);
  expect(warn).toHaveBeenCalledTimes(3);
});

test("a dropped connection is left to reconnect by itself, never closed", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.open();
  source.drop();
  source.drop();
  source.open();
  expect(heard).toEqual(["open", "drop", "drop", "open"]);
  expect(source.readyState).toBe(1);
  expect(FakeEventSource.made).toHaveLength(1);
});

test("a refused stream opens again after 1 s, 3 s, 10 s, then every 30 s, until it connects", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const waits: number[] = [];
  for (let attempt = 0; attempt < 5; attempt++) {
    const made = FakeEventSource.made.length;
    FakeEventSource.last.refuse();
    const started = Date.now();
    while (FakeEventSource.made.length === made) vi.advanceTimersByTime(500);
    waits.push(Date.now() - started);
  }
  expect(waits).toEqual([1_000, 3_000, 10_000, 30_000, 30_000]);
  expect(heard.filter((event) => event === "refuse")).toHaveLength(5);
  // Connecting resets the wait.
  FakeEventSource.last.open();
  FakeEventSource.last.refuse();
  vi.advanceTimersByTime(1_000);
  expect(FakeEventSource.made).toHaveLength(7);
});

test("a refused connection that errs again is still one refusal and one new try", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.refuse();
  source.refuse();
  vi.advanceTimersByTime(1_000);
  expect(FakeEventSource.made).toHaveLength(2);
  expect(heard).toEqual(["drop", "refuse"]);
  // The next wait is the second one, 3 s, not a third.
  FakeEventSource.last.refuse();
  vi.advanceTimersByTime(2_999);
  expect(FakeEventSource.made).toHaveLength(2);
  vi.advanceTimersByTime(1);
  expect(FakeEventSource.made).toHaveLength(3);
});

test("closing stops the stream and any reopening", () => {
  const { heard, listener } = recorder();
  const close = openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.refuse();
  close();
  vi.advanceTimersByTime(60_000);
  expect(FakeEventSource.made).toHaveLength(1);
  expect(source.readyState).toBe(2);
  source.drop();
  expect(heard).toEqual(["drop", "refuse"]);
});

test("a stream that hears nothing for 62.5 s is dead: it is closed and opened again, and the listener sees a drop", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const dead = FakeEventSource.last;
  dead.open();
  vi.advanceTimersByTime(62_499);
  expect(FakeEventSource.made).toHaveLength(1);
  vi.advanceTimersByTime(1);
  expect(dead.readyState).toBe(2);
  expect(heard).toEqual(["open", "drop"]);
  vi.advanceTimersByTime(1_000);
  expect(FakeEventSource.made).toHaveLength(2);
  FakeEventSource.last.open();
  expect(heard).toEqual(["open", "drop", "open"]);
});

test("the server's ping event keeps a quiet stream alive", () => {
  const { heard, listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.open();
  for (let beat = 0; beat < 10; beat++) {
    vi.advanceTimersByTime(25_000);
    source.ping();
  }
  expect(FakeEventSource.made).toHaveLength(1);
  expect(heard).toEqual(["open"]);
});

test("a hosts event calls hosts, never change, and keeps the stream alive", () => {
  const { heard, listener } = recorder();
  openStream({ ...listener, hosts: () => heard.push("hosts") }, { connect });
  const source = FakeEventSource.last;
  source.open();
  for (let beat = 0; beat < 3; beat++) {
    vi.advanceTimersByTime(60_000);
    source.hosts();
  }
  expect(FakeEventSource.made).toHaveLength(1);
  expect(heard).toEqual(["open", "hosts", "hosts", "hosts"]);
});

test("a frame keeps the stream alive as a ping does", () => {
  const { listener } = recorder();
  openStream(listener, { connect });
  const source = FakeEventSource.last;
  source.open();
  vi.advanceTimersByTime(60_000);
  source.send("a");
  vi.advanceTimersByTime(60_000);
  expect(FakeEventSource.made).toHaveLength(1);
  vi.advanceTimersByTime(2_500);
  expect(source.readyState).toBe(2);
});

test("a stream that never opens is also opened again after the silence", () => {
  const { listener } = recorder();
  openStream(listener, { connect });
  vi.advanceTimersByTime(62_500 + 1_000);
  expect(FakeEventSource.made).toHaveLength(2);
});

test("closing for good stops the silence watch", () => {
  const { heard, listener } = recorder();
  const close = openStream(listener, { connect });
  FakeEventSource.last.open();
  close();
  vi.advanceTimersByTime(300_000);
  expect(FakeEventSource.made).toHaveLength(1);
  expect(heard).toEqual(["open"]);
});

test("a stream opened before the profile was read reconnects naming the page's user, not to the URL it was made with", async () => {
  // Fresh modules: `readAs` binds a page for good, so this test's page is its own, whatever runs before or after it.
  vi.resetModules();
  const signedIn = await import("./signedIn");
  const stream = await import("./stream");
  const { heard, listener } = recorder();
  // This stream's own sources: the earlier tests' streams, left open, are not this test's.
  const made: FakeEventSource[] = [];
  stream.openStream(listener, {
    connect: (url) => {
      const source = new FakeEventSource(url);
      made.push(source);
      return source;
    },
  });
  const early = must(made[0]);
  early.open();
  expect(new URL(early.url).searchParams.has(PAGE_USER_PARAM)).toBe(false);
  // Read as Ada, the open stream is left as it is: the server took it as hers as it connected.
  signedIn.readAs("ada@example.com", "00000000-0000-4000-8000-000000000001");
  expect(made).toHaveLength(1);
  // The browser would reconnect to the early URL by itself; it is made anew instead.
  early.drop();
  expect(early.readyState).toBe(2);
  expect(made).toHaveLength(2);
  const again = must(made[1]);
  const url = new URL(again.url);
  expect(url.pathname).toBe("/api/web/subscribe");
  expect(url.searchParams.get(PAGE_USER_PARAM)).toBe(
    "00000000-0000-4000-8000-000000000001",
  );
  expect(url.search).not.toContain("ada");
  again.open();
  expect(heard).toEqual(["open", "drop", "open"]);
  // A drop of a source that already names her is left to the browser.
  again.drop();
  expect(made).toHaveLength(2);
  expect(again.readyState).toBe(0);
});
