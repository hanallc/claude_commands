import type { Register } from "claude-code";
import { callsFor, createCourier } from "./courier";

const PROGRAM = "cargo-courier";

/** Sends each pending request of cargo-courier through this session. `hooks.json` does not name this file yet. */
export const register: Register = on => {
  const { followSession, endSession } = createCourier(PROGRAM);

  on("session.start", ($, e, next) => {
    void followSession(callsFor($));
    return next(e);
  });

  // A clear, a resume or a branch gives the process another session ID without a `session.start`.
  on("session.load", async ($, e, next) => {
    try { return await next(e); }
    finally { void followSession(callsFor($)); }
  });

  // Measured for a clear and a resume: the end comes in the `session.load`, and then the hook above starts a new listen.
  on("session.end", ($, e, next) => {
    endSession(e.sessionId);
    return next(e);
  });
};
