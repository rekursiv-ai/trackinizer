import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import {
  afterEach,
  beforeAll,
  beforeEach,
  expect,
  onTestFinished,
  test,
  vi,
} from "vitest";
import { type Sent, stubFetch } from "../api/testing";
import { openEarlyStream } from "../live/earlyStream";
import { FakeEventSource } from "../live/testing";
import { currentRoute } from "../router/addressBar";
import { DetailView, GraphView } from "../router/views";
import { App } from "./App";
import { prefetch, prefetched, takeReadAt } from "./prefetch";
import { loginUrl } from "./session";
import { readAs, SIGNED_IN_KEY, switched } from "../api/signedIn";
import { must } from "../must";

// The graph draws on a canvas, which jsdom lacks: a renderer that draws nothing stands in.
vi.mock("../graph/renderer", async () => ({
  forceGraphRenderer: new (await import("../graph/testing")).FakeRenderer().create,
}));

const ID = "00000000-0000-4000-8000-000000000007";
const BOOT = [
  "/api/me/profile",
  "/api/meta/edges",
  "/api/meta/enums",
  "/api/meta/fields",
];
/** Reads the shell sends once it renders, beside its view's: never started early. */
const SHELL: string[] = [];
const PROFILE = {
  user_id: "u1",
  email: "ada@example.com",
  name: "Ada",
  role: "writer",
  last_login: null,
};

const BODIES: { [path: string]: unknown } = {
  "/api/meta/enums": {
    inquiry_kind_all: ["Issue", "Paper", "Belief"],
    status: ["active", "complete"],
  },
  "/api/meta/fields": {
    priority: "issue",
    authors: "paper",
    judgement: "belief",
    confidence: "belief",
  },
  "/api/meta/edges": {},
  "/api/me/profile": PROFILE,
  "/api/inquiries/Issue/7": { id: ID, kind: "Issue", seq: 7 },
  [`/api/web/get/${ID}`]: {
    self: {
      id: ID,
      kind: "Issue",
      seq: 7,
      title: "Issue seven",
      status: "active",
      created: "2026-09-20T00:00:00+00:00",
      modified: "2026-09-20T00:00:00+00:00",
    },
    edges: {},
    backlinks: {},
    changes: [],
  },
  "/api/web/graph": {
    nodes: [
      {
        id: ID,
        kind: "Issue",
        seq: 7,
        title: "Issue seven",
        status: "active",
        created: "2026-09-20T00:00:00+00:00",
      },
    ],
    edges: [],
  },
};

/** How a test answers one path in place of `BODIES`. */
type Answer = (request: Request) => Response | Promise<Response>;

/** Answer as the server would: a list read with one row of its kind, the rest from `BODIES`. */
function serve(answer: { [path: string]: Answer } = {}): Sent[] {
  return stubFetch((request) => {
    const url = new URL(request.url);
    const custom = answer[url.pathname];
    if (custom) return custom(request);
    if (url.pathname !== "/api/inquiries") return Response.json(BODIES[url.pathname]);
    const kind = must(url.searchParams.get("kind"));
    return Response.json([
      {
        id: "00000000-0000-4000-8000-000000000001",
        kind,
        seq: 1,
        title: `${kind} from the started read`,
        status: "active",
        owner: null,
        labels: null,
        marginal_cost: { agent_usd: 0, resource_usd: 0 },
        created: "2026-09-20T00:00:00+00:00",
        modified: "2026-09-20T00:00:00+00:00",
      },
    ]);
  });
}

/** Each request as path, and for a list read its filters, sorted. */
function reads(sent: readonly Sent[]): string[] {
  return sent
    .map(({ path, query }) =>
      path === "/api/inquiries"
        ? `${path} ${new URLSearchParams(query).getAll("filter").join(" ")}`.trim()
        : path,
    )
    .sort();
}

const ACTIVE = '/api/inquiries {"field":"status","op":"is","value":"active"}';

// The detail and the graph are chunks of their own; loaded first, each shows at
// once, as it does once main.tsx has awaited it.
beforeAll(() => Promise.all([DetailView.preload(), GraphView.preload()]));

beforeEach(() => {
  history.replaceState(null, "", "/");
  sessionStorage.clear();
  // A page an earlier test read named its account here; each test says which, if any, it starts with.
  localStorage.removeItem(SIGNED_IN_KEY);
  // The bar starts pinned, and an open bar reads Hosts; these tests count the reads of the page.
  localStorage.setItem("trackinizer.topbar.pinned", "0");
  vi.stubGlobal("EventSource", FakeEventSource);
  // jsdom has none; a list scrolls its focused row into view.
  Element.prototype.scrollIntoView = () => {};
  // As in production, where the agent canvas is off by default: in development
  // it wraps every list and detail, with reads of its own.
  vi.stubEnv("DEV", false);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

/**
 * Open the app on `hash` as main.tsx does: start the first reads, see `started`
 * go out before the app renders, then render it. Returns the requests sent.
 */
async function open(
  hash: string,
  started: readonly string[],
  {
    answer = {},
    assign = vi.fn(),
  }: {
    answer?: { [path: string]: Answer };
    assign?: (url: string) => void;
  } = {},
): Promise<Sent[]> {
  history.replaceState(null, "", hash || "/");
  const sent = serve(answer);
  prefetch(currentRoute());
  await waitFor(() => expect(reads(sent)).toEqual([...started].sort()), {
    interval: 1,
  });
  render(<App assign={assign} />);
  return sent;
}

test.each(["#/list/Issue", "#/list/issue", "#/list"])(
  "a link to a list (%j) starts its reads before the app, which shows them: none goes out twice",
  async (hash) => {
    const sent = await open(hash, [...BOOT, ACTIVE]);
    expect(await screen.findByText("Issue from the started read")).toBeTruthy();
    expect(currentRoute()).toBe("#/list/Issue");
    await waitFor(() =>
      expect(reads(sent)).toEqual([...BOOT, ...SHELL, ACTIVE].sort()),
    );
  },
);

test.each([
  ["", []],
  ["#/graph", []],
  // Opened on a focus, the graph selects it, and Peek reads its detail.
  ["#/graph?focus=Issue/7&hops=2", ["/api/inquiries/Issue/7", `/api/web/get/${ID}`]],
])(
  "a link to the graph (%j), the empty hash too, starts its read before the app, which shows it: none goes out twice",
  async (hash, peeked) => {
    const sent = await open(hash, [...BOOT, "/api/web/graph"]);
    expect(await screen.findByText("1 node")).toBeTruthy();
    expect(sent.find(({ path }) => path === "/api/web/graph")?.query).toBe(
      "?limit=1000",
    );
    await waitFor(() =>
      expect(reads(sent)).toEqual(
        [...BOOT, ...SHELL, "/api/web/graph", ...peeked].sort(),
      ),
    );
  },
);

test("a graph this tab has kept reads as kept: nothing is started for it", async () => {
  const kept = {
    limit: 100,
    hiddenKinds: [],
    hiddenStatuses: [],
    skipEdges: [],
    only: false,
    key: true,
    roots: true,
  };
  sessionStorage.setItem("trackinizer.v2.graph", JSON.stringify(kept));
  const sent = await open("#/graph", BOOT);
  expect(await screen.findByText("1 node")).toBeTruthy();
  expect(
    sent.filter(({ path }) => path === "/api/web/graph").map(({ query }) => query),
  ).toEqual(["?limit=100"]);
});

test("a Paper list opens on All, so the read started for it asks for every status", async () => {
  const sent = await open("#/list/Paper", [...BOOT, "/api/inquiries"]);
  expect(await screen.findByText("Paper from the started read")).toBeTruthy();
  await waitFor(() =>
    expect(reads(sent)).toEqual([...BOOT, ...SHELL, "/api/inquiries"].sort()),
  );
});

test("a list this tab has kept reads as kept: nothing is started for it", async () => {
  const kept = {
    tab: "closed",
    choices: [],
    grouping: "none",
    ordering: "created",
    pages: {},
    collapsed: [],
    focus: null,
  };
  sessionStorage.setItem("trackinizer.v2.list.Issue", JSON.stringify(kept));
  const sent = await open("#/list/Issue", BOOT);
  expect(await screen.findByText("Issue from the started read")).toBeTruthy();
  await waitFor(() =>
    expect(reads(sent)).toEqual(
      [
        ...BOOT,
        ...SHELL,
        '/api/inquiries {"field":"status","op":"ne","value":"active"}',
      ].sort(),
    ),
  );
});

test("the started list read asks exactly what the list asks for itself", async () => {
  // The list's own first read: a tab that kept the default state starts none.
  const kept = {
    tab: "active",
    choices: [],
    grouping: "none",
    ordering: "created",
    pages: {},
    collapsed: [],
    focus: null,
  };
  sessionStorage.setItem("trackinizer.v2.list.Issue", JSON.stringify(kept));
  const own = await open("#/list/Issue", BOOT);
  await screen.findByText("Issue from the started read");
  cleanup();
  sessionStorage.clear();
  const started = await open("#/list/Issue", [...BOOT, ACTIVE]);
  const query = (sent: readonly Sent[]) =>
    sent.find(({ path }) => path === "/api/inquiries")?.query;
  expect(query(started)).toBe(query(own));
});

test.each([
  ["#/ref/Issue/7", ["/api/inquiries/Issue/7", `/api/web/get/${ID}`]],
  [`#/lookup/${ID}`, [`/api/web/get/${ID}`]],
])(
  "a link to a detail (%s) starts its reads before the app, which shows them: none goes out twice",
  async (hash, detail) => {
    const sent = await open(hash, [...BOOT, ...detail]);
    expect(await screen.findByRole("heading", { name: "Issue seven" })).toBeTruthy();
    await waitFor(() =>
      expect(reads(sent)).toEqual([...BOOT, ...SHELL, ...detail].sort()),
    );
  },
);

test("a 401 on a started read sends the browser to sign in, as any read's does", async () => {
  localStorage.setItem(SIGNED_IN_KEY, PROFILE.email);
  const assign = vi.fn();
  const answer = {
    "/api/me/profile": () =>
      Response.json({ detail: "not signed in" }, { status: 401 }),
  };
  const sent = await open("#/list/Issue", [...BOOT, ACTIVE], { answer, assign });
  await waitFor(
    () => expect(assign).toHaveBeenCalledWith(loginUrl("/trax/list/Issue")),
    { interval: 1 },
  );
  expect(assign).toHaveBeenCalledTimes(1);
  expect(reads(sent).filter((path) => path === "/api/me/profile")).toHaveLength(1);
});

test("the view's reads started early name the account this browser signed in as last; the profile and the vocabulary name none", async () => {
  // Fresh modules: a page read by an earlier test names its account in every request.
  vi.resetModules();
  const fresh = await import("./prefetch");
  localStorage.setItem(SIGNED_IN_KEY, PROFILE.email);
  for (const [hash, view] of [
    ["#/list/Issue", "/api/inquiries"],
    ["#/graph", "/api/web/graph"],
    ["#/ref/Issue/7", `/api/web/get/${ID}`],
  ] as const) {
    history.replaceState(null, "", hash);
    const sent = serve();
    fresh.prefetch(currentRoute());
    await waitFor(() => expect(sent.map(({ path }) => path)).toContain(view), {
      interval: 1,
    });
    expect(
      Object.fromEntries(
        sent.map(({ path, headers }) => [path, headers["x-page-account"]]),
      ),
      hash,
    ).toEqual({
      "/api/me/profile": undefined,
      "/api/meta/edges": undefined,
      "/api/meta/enums": undefined,
      "/api/meta/fields": undefined,
      ...(hash === "#/ref/Issue/7" && { "/api/inquiries/Issue/7": PROFILE.email }),
      [view]: PROFILE.email,
    });
  }
});

test("a detail read early as another account than the profile's is dropped and read again as the profile's", async () => {
  localStorage.setItem(SIGNED_IN_KEY, "sam@example.com");
  const read = `/api/web/get/${ID}`;
  const sent = await open(`#/lookup/${ID}`, [...BOOT, read], {
    answer: {
      // As Trackinizer refuses a page read as another account than its session's, Ada's (`auth.py`).
      [read]: (request) =>
        request.headers.get("X-Page-Account") === PROFILE.email
          ? Response.json(BODIES[read])
          : Response.json(
              {
                detail: { code: "other_account", message: "Read as sam@example.com." },
              },
              { status: 409 },
            ),
    },
  });
  expect(await screen.findByRole("heading", { name: "Issue seven" })).toBeTruthy();
  expect(
    sent
      .filter(({ path }) => path === read)
      .map(({ headers }) => headers["x-page-account"]),
  ).toEqual(["sam@example.com", PROFILE.email]);
  expect(switched()).toBeNull();
});

test("with no account saved, the view's reads wait for the profile and name its account", async () => {
  let answer: (response: Response) => void = () => {};
  const profile = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  history.replaceState(null, "", `#/lookup/${ID}`);
  const sent = serve({ "/api/me/profile": () => profile });
  prefetch(currentRoute());
  await waitFor(() => expect(reads(sent)).toEqual(BOOT), { interval: 1 });
  await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
  expect(reads(sent)).toEqual(BOOT);
  answer(Response.json(PROFILE));
  await waitFor(
    () => expect(reads(sent)).toEqual([...BOOT, `/api/web/get/${ID}`].sort()),
    {
      interval: 1,
    },
  );
  expect(sent.at(-1)?.headers["x-page-account"]).toBe(PROFILE.email);
});

test("kinds the router cannot read show the app's crash screen, and a hash's wait for them rejects nothing", async () => {
  const unhandled: unknown[] = [];
  const record = (reason: unknown) => void unhandled.push(reason);
  process.on("unhandledRejection", record);
  const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
  onTestFinished(() => {
    process.off("unhandledRejection", record);
    quiet.mockRestore();
  });
  // Server drift: a kind list that is not a list, which a kind in another case waits for to name its view.
  await open("#/list/issue", BOOT, {
    answer: { "/api/meta/enums": () => Response.json({ inquiry_kind_all: 5 }) },
  });
  expect((await screen.findByRole("alert")).textContent).toBe(
    "kinds.find is not a function",
  );
  expect(unhandled).toEqual([]);
});

test("a started read is its query's first fetch only: the next reads afresh", async () => {
  serve();
  history.replaceState(null, "", "#/activity");
  prefetch(currentRoute());
  const read = vi.fn(async () => ({ ...PROFILE, name: "Fresh" }));
  for (const key of [
    ["meta", "enums"],
    ["meta", "fields"],
    ["meta", "edges"],
  ])
    await prefetched(key, read);
  expect(await prefetched(["me", "profile"], read)).toEqual(PROFILE);
  expect(read).not.toHaveBeenCalled();
  expect(await prefetched(["me", "profile"], read)).toEqual({
    ...PROFILE,
    name: "Fresh",
  });
  expect(read).toHaveBeenCalledTimes(1);
});

test("a started read no query has taken 10 s after load is dropped: a later query reads afresh", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  serve();
  history.replaceState(null, "", "#/activity");
  prefetch(currentRoute());
  vi.advanceTimersByTime(10_000);
  const read = vi.fn(async () => ({ ...PROFILE, name: "Fresh" }));
  expect(await prefetched(["me", "profile"], read)).toEqual({
    ...PROFILE,
    name: "Fresh",
  });
  for (const key of [
    ["meta", "enums"],
    ["meta", "fields"],
    ["meta", "edges"],
  ])
    await prefetched(key, read);
  expect(read).toHaveBeenCalledTimes(4);
});

test("a read started after the load, once the profile came, keeps 10 s of its own: the load's do not end it", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  let answer: (response: Response) => void = () => {};
  const profile = new Promise<Response>((resolve) => {
    answer = resolve;
  });
  history.replaceState(null, "", `#/lookup/${ID}`);
  const sent = serve({ "/api/me/profile": () => profile });
  prefetch(currentRoute());
  await vi.advanceTimersByTimeAsync(9_000);
  answer(Response.json(PROFILE));
  await vi.waitFor(() =>
    expect(sent.map(({ path }) => path)).toContain(`/api/web/get/${ID}`),
  );
  await vi.advanceTimersByTimeAsync(1_500);
  readAs(PROFILE.email, PROFILE.user_id);
  const read = vi.fn(async () => ({}));
  await prefetched(["detail", ID], read);
  expect(read).not.toHaveBeenCalled();
  // The profile's read started with the load, 10.5 s ago.
  await prefetched(["me", "profile"], read);
  expect(read).toHaveBeenCalledOnce();
  for (const key of [
    ["meta", "enums"],
    ["meta", "fields"],
    ["meta", "edges"],
  ])
    await prefetched(key, read);
});

test("a query that took a started read can learn once when it started, for the stream layer's gap recovery", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  // The earlier tests' lists and details took reads too, and nothing asked.
  takeReadAt(() => true);
  serve();
  history.replaceState(null, "", "#/activity");
  vi.setSystemTime(1_000);
  prefetch(currentRoute());
  vi.setSystemTime(2_000);
  const read = vi.fn(async () => PROFILE);
  await prefetched(["me", "profile"], read);
  const isProfile = (key: readonly unknown[]) => key[0] === "me";
  expect(takeReadAt((key) => key[0] === "inquiries")).toBeUndefined();
  expect(takeReadAt(isProfile)).toBe(1_000);
  expect(takeReadAt(isProfile)).toBeUndefined();
  for (const key of [
    ["meta", "enums"],
    ["meta", "fields"],
    ["meta", "edges"],
  ])
    await prefetched(key, read);
});

/** Open every stream the page made that is not open yet: the app's, wherever it opened it. */
function openStreams() {
  for (const source of FakeEventSource.made) if (source.readyState !== 1) source.open();
}

/** The list and detail reads among `sent`, after the live layer has had 1 s to catch up. */
async function caughtUp(sent: readonly Sent[]): Promise<string[]> {
  await act(() => vi.advanceTimersByTimeAsync(1_000));
  return sent
    .map(({ path }) => path)
    .filter((path) => !BOOT.includes(path) && !SHELL.includes(path));
}

test("a view that reads once the stream is open needs no catching up when it opens", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true, advanceTimeDelta: 2 });
  FakeEventSource.reset();
  const sent = serve();
  history.replaceState(null, "", "#/list/Issue");
  openEarlyStream();
  openStreams();
  render(<App assign={vi.fn()} />);
  await screen.findByText("Issue from the started read");
  openStreams();
  expect(await caughtUp(sent)).toEqual(["/api/inquiries"]);
});

test.each([
  ["#/list/Issue", "Issue from the started read", "/api/inquiries"],
  ["#/ref/Issue/7", "Issue seven", `/api/web/get/${ID}`],
  ["#/graph", "1 node", "/api/web/graph"],
])(
  "a view on %s whose read started before the stream opened catches up when it opens",
  async (hash, shown, read) => {
    vi.useFakeTimers({ shouldAdvanceTime: true, advanceTimeDelta: 2 });
    FakeEventSource.reset();
    const sent = serve();
    history.replaceState(null, "", hash);
    openEarlyStream();
    prefetch(currentRoute());
    await waitFor(() => expect(sent.map(({ path }) => path)).toContain(read), {
      interval: 1,
    });
    await act(() => vi.advanceTimersByTimeAsync(5));
    openStreams();
    render(<App assign={vi.fn()} />);
    await screen.findByText(shown);
    openStreams();
    expect((await caughtUp(sent)).filter((path) => path === read)).toEqual([
      read,
      read,
    ]);
  },
);
