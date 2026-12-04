// Sign-in lockout, one per process: 5 failed verifications lock sign-in for 15 minutes. The approved wireframe sets
// the numbers; the web dashboard contract sets the scope, counted server-side in process, so the count is global and
// anyone on the LAN can lock sign-in for 15 minutes.
import { processState } from "./process-state";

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
