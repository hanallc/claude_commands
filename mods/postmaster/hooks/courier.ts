import type { ChildPiece, EngineInterface, HttpResponse, Timer, TimerCall } from "claude-code";
import { errorText, reportOutboxError } from "./outbox";

export const FIRST_WAIT_MS = 1_000;
export const LONGEST_WAIT_MS = 60_000;
/** A listen that runs for this time is good: the next wait is short, and the next error is new. */
export const GOOD_RUN_MS = 60_000;
export const REQUEST_TIMEOUT_MS = 5_000;
/** At this number of reported texts, the module forgets them all. */
export const MOST_REPORTED_TEXTS = 100;
const REQUEST_URL = "http://courier/request";
const REQUEST_VERSION = 1;

export type ListenProcess = { read(): Promise<ChildPiece>; close(): Promise<void> };
export type CourierCalls = {
  session: Pick<EngineInterface["session"], "id" | "send">;
  http: Pick<EngineInterface["http"], "fetch">;
  process: { open(argv: readonly string[]): Promise<ListenProcess> };
  after: TimerCall;
  now(): number;
  /** Starts the write of one report and does not wait for it. */
  report(text: string): void;
};

type OpenRequest = { request_socket: string };
type PendingRequest = { v: typeof REQUEST_VERSION; delivery: string; to: string; message: string; summary: string };
type ListenState =
  | { status: "opening" }
  | { status: "running"; child: ListenProcess }
  | { status: "waiting"; timer: Timer }
  | { status: "stopped" };
type Listen = { session: string; start(): Promise<void>; stop(): Promise<void> };

const NO_LISTEN: Listen = { session: "", start: async () => {}, stop: async () => {} };

function isOpenRequest(value: unknown): value is OpenRequest {
  return typeof value === "object" && value !== null
    && "request_socket" in value && typeof value.request_socket === "string" && value.request_socket.startsWith("/");
}

function isPendingRequest(value: unknown): value is PendingRequest {
  return typeof value === "object" && value !== null
    && "v" in value && value.v === REQUEST_VERSION
    && "delivery" in value && typeof value.delivery === "string" && value.delivery !== ""
    && "to" in value && typeof value.to === "string" && value.to.startsWith("uds:/")
    && "message" in value && typeof value.message === "string" && value.message !== ""
    && "summary" in value && typeof value.summary === "string";
}

/** Text that is not JSON gives `undefined`, because the error of the parser can quote the text. */
function parseJson(text: string): unknown {
  try { return JSON.parse(text); }
  catch { return undefined; }
}

/** Joins the pieces of one stream to lines. An empty line is not taken. */
function joinLines(take: (line: string) => void) {
  let rest = "";
  const add = (text: string): void => {
    const lines = (rest + text).split("\n");
    rest = lines.pop() ?? "";
    for (const line of lines) if (line !== "") take(line);
  };
  return { add, end: () => { add("\n"); } };
}

/** The end of a process that ended before gives an error, and that error has no use. */
async function close(child: ListenProcess): Promise<void> {
  await child.close().catch(() => {});
}

/**
 * Fetches and sends the request of one line, one time. The sender decides the result.
 * A report after the fetch has fixed text, because an error can quote the message.
 */
async function deliver(calls: CourierCalls, line: string): Promise<void> {
  const open = parseJson(line);
  if (!isOpenRequest(open)) return calls.report("listen wrote a line that names no request");
  const socketPath = open.request_socket;
  const fail = (problem: string): void => { calls.report(`request ${socketPath}: ${problem}`); };
  let answer: HttpResponse;
  try { answer = await calls.http.fetch(REQUEST_URL, { method: "GET", socketPath, timeoutMs: REQUEST_TIMEOUT_MS }); }
  catch (error) { return fail(`the fetch failed: ${errorText(error)}`); }
  if (!answer.ok) return fail(`the fetch got status ${answer.status}`);
  const request = parseJson(answer.text);
  if (!isPendingRequest(request)) return fail("the body has a wrong form");
  try {
    const { isDelivered } = await calls.session.send({ to: request.to, text: request.message });
    if (!isDelivered) fail("Claude did not deliver the message");
  } catch { fail("the send failed"); }
}

/** Keeps one listen process for `session` until the stop. */
function listenFor(calls: CourierCalls, program: string, session: string): Listen {
  const argv = [program, "listen", "--session", session];
  let state: ListenState = { status: "opening" };
  let waitMs = FIRST_WAIT_MS;
  const reported = new Set<string>();
  let goodAtMs = Infinity;

  const isStopped = (): boolean => state.status === "stopped";
  const noteGoodRun = (): void => {
    if (calls.now() < goodAtMs) return;
    goodAtMs = Infinity;
    waitMs = FIRST_WAIT_MS;
    reported.clear();
  };
  const reportNew = (text: string): void => {
    noteGoodRun();
    if (isStopped() || reported.has(text)) return;
    if (reported.size === MOST_REPORTED_TEXTS) reported.clear();
    reported.add(text);
    calls.report(text);
  };
  const readToExit = async (child: ListenProcess): Promise<void> => {
    const requests = joinLines(line => { void deliver(calls, line); });
    const errors = joinLines(reportNew);
    for (;;) {
      const piece = await child.read();
      if ("exit" in piece) {
        requests.end();
        errors.end();
        reportNew(`listen ended with ${piece.exit.signal ?? `code ${piece.exit.code}`}`);
        return;
      }
      if (!("text" in piece)) throw new Error("the output is not text");
      (piece.stream === "stdout" ? requests : errors).add(piece.text);
    }
  };
  const run = async (): Promise<void> => {
    const child = await calls.process.open(argv);
    if (isStopped()) return close(child);
    state = { status: "running", child };
    goodAtMs = calls.now() + GOOD_RUN_MS;
    try { await readToExit(child); }
    catch (error) {
      await close(child);
      throw error;
    }
  };
  const start = async (): Promise<void> => {
    if (isStopped()) return;
    state = { status: "opening" };
    let failure: string | undefined;
    try { await run(); }
    catch (error) { failure = `listen failed: ${errorText(error)}`; }
    if (isStopped()) return;
    noteGoodRun();
    goodAtMs = Infinity;
    // The end of Claude aborts the calls before `session.end`, so a failed call gives its report only after the wait.
    const startAgain = (): void => {
      if (failure !== undefined) reportNew(failure);
      void start();
    };
    state = { status: "waiting", timer: calls.after(waitMs, startAgain) };
    waitMs = Math.min(waitMs * 2, LONGEST_WAIT_MS);
  };
  const stop = async (): Promise<void> => {
    const last = state;
    state = { status: "stopped" };
    if (last.status === "waiting") last.timer.cancel();
    if (last.status === "running") await close(last.child);
  };
  return { session, start, stop };
}

/** Holds the one listen of this module. `program` is cargo-courier. */
export function createCourier(program: string) {
  let listen = NO_LISTEN;
  /**
   * Never rejects. A running listen closes before the new one opens.
   * After quick changes, an older listen can close later. The retry covers that.
   */
  const followSession = async (calls: CourierCalls): Promise<void> => {
    try {
      const session = await calls.session.id();
      if (session === "") throw new Error("no session ID is available");
      if (session === listen.session) return;
      const old = listen;
      const current = listenFor(calls, program, session);
      listen = current;
      await old.stop();
      await current.start();
    } catch (error) { calls.report(`listen did not start: ${errorText(error)}`); }
  };
  /**
   * Stops the listen of `session`. A late end of an older session does not stop the present listen.
   * The close can take time, and the next listen waits for it, also for the same session.
   */
  const endSession = (session: string): void => {
    if (session !== listen.session) return;
    const closed = listen.stop();
    listen = { ...NO_LISTEN, stop: () => closed };
  };
  return { followSession, endSession };
}

/** Gives the engine calls of this module. */
export function callsFor($: EngineInterface): CourierCalls {
  const errorCalls = {
    env: { get: (name: string) => {
      if (name === "HOME") return $.env.get("HOME");
      if (name === "XDG_STATE_HOME") return $.env.get("XDG_STATE_HOME");
      return Promise.reject(new Error(`Unsupported environment name: ${name}`));
    } },
    fs: { write: (path: string, text: string) => $.fs.write(path, text) },
    now: Date.now,
  };
  return {
    session: { id: () => $.session.id(), send: message => $.session.send(message) },
    http: { fetch: (url, init) => $.http.fetch(url, init) },
    process: {
      // The input of `$.process.open` ends with Claude, and then listen ends. `$.process.spawn` gives `/dev/null`.
      open: async argv => {
        const { token } = await $.process.open({ argv });
        return { read: () => $.process.read({ token }), close: () => $.process.close({ token }) };
      },
    },
    after: (ms, fn) => $.clock.after(ms, fn),
    now: Date.now,
    report: text => { void reportOutboxError(errorCalls, `courier: ${text}`); },
  };
}
