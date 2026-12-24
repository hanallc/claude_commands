import { describe, expect, test } from "claude-code/testing";
import type {
  Args, ChildPiece, EngineInterface, HttpInit, HttpResponse, On, SessionSendArgs, SessionSendResult,
} from "claude-code";
import type { CourierCalls } from "../hooks/courier";
import {
  FIRST_WAIT_MS, GOOD_RUN_MS, LONGEST_WAIT_MS, MOST_REPORTED_TEXTS, REQUEST_TIMEOUT_MS, createCourier,
} from "../hooks/courier";
import { register } from "../hooks/courier_register";

const program = "/test-bin/cargo-courier";
const held = "cargo-courier listen: another process listens for this generation";
const secret = "Grüße, 世界 🚀\n\n  second line\ttab\n";
const firstSocket = "/test-run/send/one/request.sock";
const secondSocket = "/test-run/send/two/request.sock";

function wake(socket: string): string {
  return `${JSON.stringify({ request_socket: socket })}\n`;
}
function address(socket: string): string {
  return `uds:${socket.replace("request.sock", "deliver.sock")}`;
}
function body(socket: string, changes: Record<string, unknown> = {}): string {
  return JSON.stringify({ v: 1, delivery: "delivery-1", to: address(socket), message: secret, summary: "Grüße", ...changes });
}
function response(status: number, text: string): HttpResponse {
  return { status, ok: status >= 200 && status < 300, headers: {}, text };
}
/** Lets the work under way run. Each fake answers without a real timer. */
async function settle(turns = 200): Promise<void> {
  for (let turn = 0; turn < turns; turn++) await Promise.resolve();
}

/** A listen process that gives the pieces of the test. Its close is slow. */
function fakeProcess(argv: readonly string[], closed: () => void) {
  const pieces: ChildPiece[] = [];
  let wakeReader = (): void => {};
  let isClosed = false;
  let isAborted = false;
  const give = async (piece: ChildPiece): Promise<void> => {
    pieces.push(piece);
    wakeReader();
    await settle();
  };
  return {
    argv,
    isClosed: () => isClosed,
    /** The engine aborts the call that waits. */
    abort: async (): Promise<void> => {
      isAborted = true;
      wakeReader();
      await settle();
    },
    stdout: (text: string) => give({ stream: "stdout", text }),
    stderr: (text: string) => give({ stream: "stderr", text }),
    exit: (code: number) => give({ exit: { code, signal: null } }),
    killed: (signal: string) => give({ exit: { code: null, signal } }),
    read: async (): Promise<ChildPiece> => {
      for (;;) {
        if (isAborted) throw new Error("the call was aborted");
        if (isClosed) throw new Error("the token ended");
        const piece = pieces.shift();
        if (piece !== undefined) return piece;
        await new Promise<void>(resolve => { wakeReader = resolve; });
      }
    },
    close: async (): Promise<void> => {
      if (isClosed) return;
      isClosed = true;
      wakeReader();
      await settle(20);
      closed();
    },
  };
}
type FakeProcess = ReturnType<typeof fakeProcess>;

function fakeCourier() {
  const processes: FakeProcess[] = [];
  const fetched: { url: string; init: HttpInit | undefined }[] = [];
  const sent: SessionSendArgs[] = [];
  const reports: string[] = [];
  const order: string[] = [];
  const waits: number[] = [];
  const timers = new Set<{ dueMs: number; fn: () => void }>();
  let now = 1_000;
  let session = "session-1";
  let beforeOpen = async (): Promise<void> => {};
  let answerFetch = async (socket: string): Promise<HttpResponse> => response(200, body(socket));
  let answerSend = async (): Promise<SessionSendResult> => ({ isDelivered: true });
  const calls: CourierCalls = {
    session: {
      id: async () => session,
      send: async message => { sent.push(message); return answerSend(); },
    },
    http: { fetch: async (url, init) => { fetched.push({ url, init }); return answerFetch(init?.socketPath ?? ""); } },
    process: {
      open: async argv => {
        await beforeOpen();
        const id = argv[3] ?? "";
        order.push(`open ${id}`);
        const process = fakeProcess(argv, () => { order.push(`closed ${id}`); });
        processes.push(process);
        return process;
      },
    },
    after: (ms, fn) => {
      const timer = { dueMs: now + ms, fn };
      waits.push(ms);
      timers.add(timer);
      return { cancel: () => { timers.delete(timer); } };
    },
    now: () => now,
    report: text => { reports.push(text); },
  };
  const courier = createCourier(program);
  return {
    processes, fetched, sent, reports, order, waits, timers,
    /** The hook does not wait for the listen, so the test does not wait for it. */
    startSession: async (id = session): Promise<void> => {
      session = id;
      void courier.followSession(calls);
      await settle();
    },
    endSession: courier.endSession,
    advance: async (ms: number): Promise<void> => {
      now += ms;
      for (const timer of [...timers]) {
        if (timer.dueMs > now) continue;
        timers.delete(timer);
        timer.fn();
      }
      await settle();
    },
    /** The listen process that started last. */
    listen: (): FakeProcess => {
      const process = processes.at(-1);
      if (process === undefined) throw new Error("No listen process started");
      return process;
    },
    onBeforeOpen: (action: typeof beforeOpen) => { beforeOpen = action; },
    onFetch: (answer: typeof answerFetch) => { answerFetch = answer; },
    onSend: (answer: typeof answerSend) => { answerSend = answer; },
  };
}

async function startedCourier() {
  const fake = fakeCourier();
  await fake.startSession();
  return fake;
}

describe("courier requests", () => {
  test("listen starts with the session", async () => {
    const fake = await startedCourier();
    expect(fake.processes.map(process => process.argv))
      .toEqual([[program, "listen", "--session", "session-1"]]);
    expect(fake.reports).toEqual([]);
  });

  test("a line gives one fetch and one send with the exact address and text", async () => {
    const fake = await startedCourier();
    await fake.listen().stdout(wake(firstSocket));
    expect(fake.fetched).toEqual([{ url: "http://courier/request",
      init: { method: "GET", socketPath: firstSocket, timeoutMs: REQUEST_TIMEOUT_MS } }]);
    expect(fake.sent).toEqual([{ to: address(firstSocket), text: secret }]);
    expect(fake.reports).toEqual([]);
  });

  test("a line in two pieces gives one request, also with stderr between them", async () => {
    const fake = await startedCourier();
    const line = wake(firstSocket);
    await fake.listen().stdout(line.slice(0, 12));
    await fake.listen().stderr("a warning\n");
    expect(fake.fetched).toEqual([]);
    await fake.listen().stdout(line.slice(12));
    expect(fake.sent.map(message => message.to)).toEqual([address(firstSocket)]);
    expect(fake.reports).toEqual(["a warning"]);
  });

  test("two lines in one piece give two requests", async () => {
    const fake = await startedCourier();
    await fake.listen().stdout(wake(firstSocket) + wake(secondSocket));
    expect(fake.fetched.map(({ init }) => init?.socketPath)).toEqual([firstSocket, secondSocket]);
    expect(fake.sent.map(message => message.to)).toEqual([address(firstSocket), address(secondSocket)]);
  });

  test("a last line without a newline counts at the end of the process", async () => {
    const fake = await startedCourier();
    await fake.listen().stdout(wake(firstSocket).trimEnd());
    expect(fake.fetched).toEqual([]);
    await fake.listen().exit(0);
    expect(fake.sent.map(message => message.to)).toEqual([address(firstSocket)]);
  });

  test("a slow request does not stop the next one", async () => {
    const fake = await startedCourier();
    let release = (): void => {};
    const gate = new Promise<void>(resolve => { release = resolve; });
    fake.onFetch(async socket => {
      if (socket === firstSocket) await gate;
      return response(200, body(socket));
    });
    await fake.listen().stdout(wake(firstSocket));
    await fake.listen().stdout(wake(secondSocket));
    expect(fake.sent.map(message => message.to)).toEqual([address(secondSocket)]);
    release();
    await settle();
    expect(fake.sent.map(message => message.to)).toEqual([address(secondSocket), address(firstSocket)]);
    expect(fake.fetched.length).toBe(2);
  });

  test("a wrong line gives one report and no fetch", async () => {
    for (const line of ["no JSON", "null", "{}", '{"request_socket": 1}', '{"request_socket": "relative.sock"}']) {
      const fake = await startedCourier();
      await fake.listen().stdout(`${line}\n`);
      expect(fake.fetched).toEqual([]);
      expect(fake.reports).toEqual(["listen wrote a line that names no request"]);
    }
  });

  test("a wrong version or body gives one report without the message and no send", async () => {
    for (const text of [
      secret, "null", body(firstSocket, { v: 2 }), body(firstSocket, { to: "another-session" }),
      body(firstSocket, { message: 1 }), body(firstSocket, { message: "" }),
      body(firstSocket, { delivery: undefined }), body(firstSocket, { summary: undefined }),
    ]) {
      const fake = await startedCourier();
      fake.onFetch(async () => response(200, text));
      await fake.listen().stdout(wake(firstSocket));
      expect(fake.fetched.length).toBe(1);
      expect(fake.sent).toEqual([]);
      expect(fake.reports).toEqual([`request ${firstSocket}: the body has a wrong form`]);
    }
  });

  test("a failed fetch gives one report and no second fetch", async () => {
    const answers: [() => Promise<HttpResponse>, string][] = [
      [async () => response(409, ""), "the fetch got status 409"],
      [async () => { throw new Error("no socket"); }, "the fetch failed: no socket"],
    ];
    for (const [answer, problem] of answers) {
      const fake = await startedCourier();
      fake.onFetch(answer);
      await fake.listen().stdout(wake(firstSocket));
      await fake.advance(LONGEST_WAIT_MS);
      expect(fake.fetched.length).toBe(1);
      expect(fake.sent).toEqual([]);
      expect(fake.reports).toEqual([`request ${firstSocket}: ${problem}`]);
    }
  });

  test("a failed send gives one report without the message and no second send", async () => {
    const answers: [() => Promise<SessionSendResult>, string][] = [
      [async () => ({ isDelivered: false, reason: `refused: ${secret}` }), "Claude did not deliver the message"],
      [async () => { throw new Error(`refused: ${secret}`); }, "the send failed"],
    ];
    for (const [answer, problem] of answers) {
      const fake = await startedCourier();
      fake.onSend(answer);
      await fake.listen().stdout(wake(firstSocket));
      await fake.advance(LONGEST_WAIT_MS);
      expect(fake.fetched.length).toBe(1);
      expect(fake.sent.length).toBe(1);
      expect(fake.reports).toEqual([`request ${firstSocket}: ${problem}`]);
    }
  });
});

describe("courier listen process", () => {
  test("a held generation gives its text and the end one time, and a start after 1 s", async () => {
    const fake = await startedCourier();
    await fake.listen().stderr(`${held}\n`);
    await fake.listen().exit(1);
    await fake.advance(FIRST_WAIT_MS - 1);
    expect(fake.processes.length).toBe(1);
    await fake.advance(1);
    expect(fake.processes.length).toBe(2);
    expect(fake.reports).toEqual([held, "listen ended with code 1"]);
    await fake.listen().stdout(wake(firstSocket));
    expect(fake.sent.length).toBe(1);
  });

  test("the wait doubles to its limit and starts again after a good run", async () => {
    const fake = await startedCourier();
    for (let end = 0; end < 8; end++) {
      await fake.listen().exit(1);
      await fake.advance(fake.waits.at(-1) ?? 0);
    }
    expect(fake.waits).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, 32_000, 60_000, 60_000]);
    expect(fake.reports).toEqual(["listen ended with code 1"]);
    await fake.advance(GOOD_RUN_MS - 1);
    await fake.listen().exit(1);
    expect(fake.waits.at(-1)).toBe(LONGEST_WAIT_MS);
    await fake.advance(LONGEST_WAIT_MS);
    await fake.advance(GOOD_RUN_MS);
    await fake.listen().exit(1);
    expect(fake.waits.at(-1)).toBe(FIRST_WAIT_MS);
  });

  test("each text gives one report until a good run, also with other texts between", async () => {
    const fake = await startedCourier();
    const endWith = async (...lines: string[]): Promise<void> => {
      await fake.listen().stderr(lines.map(line => `${line}\n`).join(""));
      await fake.listen().exit(1);
      await fake.advance(LONGEST_WAIT_MS);
    };
    const each = ["a setting is wrong", held, "listen ended with code 1"];
    await endWith("a setting is wrong", held);
    await endWith("a setting is wrong", held);
    expect(fake.reports).toEqual(each);
    await endWith("another error");
    await endWith("a setting is wrong", held);
    expect(fake.reports).toEqual([...each, "another error"]);
    await fake.advance(GOOD_RUN_MS);
    await endWith("a setting is wrong", held);
    expect(fake.reports).toEqual([...each, "another error", ...each]);
  });

  test("the reported texts have a limit", async () => {
    const fake = await startedCourier();
    for (let line = 0; line < MOST_REPORTED_TEXTS; line++) await fake.listen().stderr(`error ${line}\n`);
    await fake.listen().stderr("error 0\n");
    expect(fake.reports.length).toBe(MOST_REPORTED_TEXTS);
    await fake.listen().stderr("one more\nerror 0\n");
    expect(fake.reports.slice(MOST_REPORTED_TEXTS)).toEqual(["one more", "error 0"]);
  });

  test("a warning does not hide the end of the run", async () => {
    const fake = await startedCourier();
    await fake.listen().stderr("a warning\n");
    await fake.advance(2 * GOOD_RUN_MS);
    await fake.listen().killed("SIGKILL");
    expect(fake.reports).toEqual(["a warning", "listen ended with SIGKILL"]);
  });

  test("a failed open follows the same rule", async () => {
    const fake = fakeCourier();
    fake.onBeforeOpen(async () => { throw new Error("no program"); });
    await fake.startSession();
    expect(fake.reports).toEqual([]);
    await fake.advance(FIRST_WAIT_MS);
    expect(fake.waits).toEqual([FIRST_WAIT_MS, 2 * FIRST_WAIT_MS]);
    expect(fake.reports).toEqual(["listen failed: no program"]);
    fake.onBeforeOpen(async () => {});
    await fake.advance(2 * FIRST_WAIT_MS);
    expect(fake.processes.length).toBe(1);
  });

  test("a start with the same session starts nothing more", async () => {
    const fake = await startedCourier();
    await fake.startSession();
    expect(fake.processes.length).toBe(1);
    expect(fake.listen().isClosed()).toBe(false);
  });

  test("a new session closes a running listen before the new one opens, without a report or a wait", async () => {
    const fake = await startedCourier();
    const old = fake.listen();
    await fake.startSession("session-2");
    expect(old.isClosed()).toBe(true);
    expect(fake.order).toEqual(["open session-1", "closed session-1", "open session-2"]);
    expect(fake.listen().isClosed()).toBe(false);
    expect(fake.timers.size).toBe(0);
    expect(fake.reports).toEqual([]);
  });

  test("a new session cancels the wait of the old listen", async () => {
    const fake = await startedCourier();
    await fake.listen().exit(1);
    expect(fake.timers.size).toBe(1);
    await fake.startSession("session-2");
    expect(fake.timers.size).toBe(0);
    await fake.advance(LONGEST_WAIT_MS);
    expect(fake.processes.map(process => process.argv[3])).toEqual(["session-1", "session-2"]);
  });

  test("a listen that ends after a change of session starts again with the new session", async () => {
    const fake = await startedCourier();
    await fake.startSession("session-2");
    await fake.listen().exit(1);
    await fake.advance(FIRST_WAIT_MS);
    expect(fake.processes.map(process => process.argv.slice(2)))
      .toEqual([["--session", "session-1"], ["--session", "session-2"], ["--session", "session-2"]]);
  });

  test("a new session closes an old listen that opens late", async () => {
    const fake = fakeCourier();
    let release = (): void => {};
    const gate = new Promise<void>(resolve => { release = resolve; });
    fake.onBeforeOpen(() => gate);
    await fake.startSession();
    await fake.startSession("session-2");
    release();
    await settle();
    expect(fake.processes.map(process => [process.argv[3], process.isClosed()]))
      .toEqual([["session-1", true], ["session-2", false]]);
    expect(fake.timers.size).toBe(0);
  });

  test("the end of the session gives no report, also when it aborts the read first", async () => {
    const fake = await startedCourier();
    await fake.listen().abort();
    expect(fake.reports).toEqual([]);
    fake.endSession("session-1");
    await fake.advance(LONGEST_WAIT_MS);
    expect(fake.reports).toEqual([]);
    expect(fake.processes.length).toBe(1);
  });

  test("an aborted read during the session gives its report with the next start", async () => {
    const fake = await startedCourier();
    await fake.listen().abort();
    await fake.advance(FIRST_WAIT_MS);
    expect(fake.reports).toEqual(["listen failed: the call was aborted"]);
    expect(fake.processes.length).toBe(2);
  });

  test("a start after an end opens a new listen for the same session when the old one is closed", async () => {
    const fake = await startedCourier();
    fake.endSession("session-1");
    await fake.startSession();
    expect(fake.order).toEqual(["open session-1", "closed session-1", "open session-1"]);
    expect(fake.listen().isClosed()).toBe(false);
    expect(fake.reports).toEqual([]);
  });

  test("a late end of an old session leaves the listen of the new session", async () => {
    const fake = await startedCourier();
    await fake.startSession("session-2");
    fake.endSession("session-1");
    await settle();
    expect(fake.listen().argv).toEqual([program, "listen", "--session", "session-2"]);
    expect(fake.listen().isClosed()).toBe(false);
    await fake.startSession();
    expect(fake.processes.length).toBe(2);
  });
});

type HookEvent = "session.start" | "session.load" | "session.end";

/**
 * Runs the hooks of the module with an engine of the test. The kit loads only the modules that `hooks.json` names,
 * and it puts the hooks that a test registers in one plugin with the fakes.
 */
function fakeHooks() {
  const hooks = new Map<string, unknown>();
  const on: On = (event: string, hook: unknown) => {
    hooks.set(event, hook);
    return { catch: () => {} };
  };
  register(on, {});
  const opened: (readonly string[])[] = [];
  let session = "session-1";
  const engine = {
    session: { id: async () => session },
    process: {
      /** The open of listen never ends. */
      open: ({ argv }) => {
        opened.push(argv);
        return new Promise<never>(() => {});
      },
    },
  } satisfies { session: Pick<EngineInterface["session"], "id">; process: Pick<EngineInterface["process"], "open"> };
  return {
    opened,
    changeSession: (id: string): void => { session = id; },
    /** Gives the results of the hook so far. A hook that waits for the open of listen gives none. */
    run: async <E extends HookEvent>(event: E, input: Args<E>, next: (e: unknown) => Promise<unknown>): Promise<unknown[]> => {
      const hook = hooks.get(event);
      if (typeof hook !== "function") throw new Error(`The module has no hook for ${event}`);
      const results: unknown[] = [];
      const take = (result: unknown): void => { results.push(result); };
      void Promise.resolve(hook(engine, input, next)).then(take, take);
      await settle();
      return results;
    },
  };
}

describe("courier hooks", () => {
  const startInput: Args<"session.start"> = { cwd: "/test-home", surface: null, isInteractive: false };
  const loadInput: Args<"session.load"> = { id: "session-2" };
  const endInput: Args<"session.end"> = { reason: "resume", sessionId: "session-1", resume: { id: "session-1" } };
  const listenOf = (session: string): string[] => ["cargo-courier", "listen", "--session", session];

  test("session.start passes to next and does not wait for the open of listen", async () => {
    const fake = fakeHooks();
    const passed: unknown[] = [];
    const results = await fake.run("session.start", startInput, async e => { passed.push(e); return { cwd: "/next-answer" }; });
    expect(passed).toEqual([startInput]);
    expect(results).toEqual([{ cwd: "/next-answer" }]);
    expect(fake.opened).toEqual([listenOf("session-1")]);
  });

  test("session.load passes to next, and then listen gets the new session ID", async () => {
    const fake = fakeHooks();
    const passed: unknown[] = [];
    let openedBeforeAnswer = -1;
    const results = await fake.run("session.load", loadInput, async e => {
      passed.push(e);
      await settle(20);
      openedBeforeAnswer = fake.opened.length;
      fake.changeSession("session-2");
      return { id: "session-2" };
    });
    expect(passed).toEqual([loadInput]);
    expect(openedBeforeAnswer).toBe(0);
    expect(results).toEqual([{ id: "session-2" }]);
    expect(fake.opened).toEqual([listenOf("session-2")]);
  });

  test("session.start and session.load with the same session ID open one listen", async () => {
    const fake = fakeHooks();
    await fake.run("session.start", startInput, async () => ({ cwd: "/test-home" }));
    await fake.run("session.load", { id: "session-1" }, async () => ({ id: "session-1" }));
    expect(fake.opened).toEqual([listenOf("session-1")]);
  });

  test("a session.load that fails gives its error, and listen follows the present session ID", async () => {
    const fake = fakeHooks();
    const error = new Error("the load failed");
    const results = await fake.run("session.load", loadInput, () => Promise.reject(error));
    expect(results).toEqual([error]);
    expect(fake.opened).toEqual([listenOf("session-1")]);
  });

  test("session.end passes to next, and the session.load around it opens a listen for the same session ID", async () => {
    const fake = fakeHooks();
    await fake.run("session.start", startInput, async () => ({ cwd: "/test-home" }));
    const passed: unknown[] = [];
    let ended: unknown[] = [];
    await fake.run("session.load", { id: "session-1" }, async () => {
      ended = await fake.run("session.end", endInput, async e => { passed.push(e); return { sessionId: "session-1" }; });
      return { id: "session-1" };
    });
    await settle();
    expect(passed).toEqual([endInput]);
    expect(ended).toEqual([{ sessionId: "session-1" }]);
    expect(fake.opened).toEqual([listenOf("session-1"), listenOf("session-1")]);
  });

  test("a late session.end of the old session leaves the listen of the new session", async () => {
    const fake = fakeHooks();
    await fake.run("session.start", startInput, async () => ({ cwd: "/test-home" }));
    const load = async (): Promise<unknown[]> => fake.run("session.load", loadInput, async () => {
      fake.changeSession("session-2");
      return { id: "session-2" };
    });
    await load();
    await fake.run("session.end", endInput, async () => ({ sessionId: "session-1" }));
    await load();
    expect(fake.opened).toEqual([listenOf("session-1"), listenOf("session-2")]);
  });
});
