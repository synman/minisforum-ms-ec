// Sign-in lockout, one per process: 5 failed verifications lock sign-in for 15 minutes. The web dashboard contract's
// rule reads "5 failed sign-in verifications refuse sign-in for 15 minutes, counted server-side in process" and names
// no client; this build reads it as one global count, so anyone on the LAN can lock sign-in for 15 minutes.
import { logger } from "./log";
import { processState } from "./process-state";

const log = logger("lockout");

export const MAX_FAILURES = 5;
export const LOCK_MS = 15 * 60 * 1000;

const state = processState("lockout", () => ({ failures: 0, lockedUntil: 0 }));

export function isLocked(now: number = Date.now()): boolean {
  return now < state.lockedUntil;
}

export function recordFailure(now: number = Date.now()): void {
  state.failures += 1;
  if (state.failures >= MAX_FAILURES) {
    state.failures = 0;
    state.lockedUntil = now + LOCK_MS;
    log.warning("sign-in locked", { failures: MAX_FAILURES, minutes: LOCK_MS / 60_000 });
  }
}

export function recordSuccess(): void {
  state.failures = 0;
}

/** Test seam: clears the in-process counters. */
export function resetLockout(): void {
  state.failures = 0;
  state.lockedUntil = 0;
}
