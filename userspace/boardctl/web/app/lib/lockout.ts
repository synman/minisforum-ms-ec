// In-process sign-in lockout: 5 failed verifications lock sign-in for 15 minutes.
export const MAX_FAILURES = 5;
export const LOCK_MS = 15 * 60 * 1000;

let failures = 0;
let lockedUntil = 0;

export function isLocked(now: number = Date.now()): boolean {
  return now < lockedUntil;
}

export function recordFailure(now: number = Date.now()): void {
  failures += 1;
  if (failures >= MAX_FAILURES) {
    failures = 0;
    lockedUntil = now + LOCK_MS;
  }
}

export function recordSuccess(): void {
  failures = 0;
}

/** Test seam: clears the in-process counters. */
export function resetLockout(): void {
  failures = 0;
  lockedUntil = 0;
}
