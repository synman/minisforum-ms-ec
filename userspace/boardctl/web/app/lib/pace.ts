// Pacing for the unauthenticated auth routes: each call reaches the bridge, and through it a vault decrypt, so a
// flood is refused here. A fixed budget of AUTH_CALLS_PER_WINDOW calls per AUTH_WINDOW_MS, shared by every auth route
// in the process; a refused call reaches nothing.
import { processState } from "./process-state";

export const AUTH_CALLS_PER_WINDOW = 20;
export const AUTH_WINDOW_MS = 60 * 1000;

const calls = processState<number[]>("auth-pace", () => []);

/** True when the call may proceed, and counts it; false when the window's budget is spent. */
export function takeAuthCall(now: number = Date.now()): boolean {
  while (calls.length > 0 && calls[0] <= now - AUTH_WINDOW_MS) calls.shift();
  if (calls.length >= AUTH_CALLS_PER_WINDOW) return false;
  calls.push(now);
  return true;
}

/** Test seam. */
export function resetAuthPace(): void {
  calls.length = 0;
}
