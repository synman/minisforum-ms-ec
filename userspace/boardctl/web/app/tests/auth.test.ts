import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { FakeAuthenticator, FakeBridge } from "./helpers";
import { POST as registerOptions } from "@/app/api/auth/register/options/route";
import { POST as registerVerify } from "@/app/api/auth/register/verify/route";
import { POST as loginOptions } from "@/app/api/auth/login/options/route";
import { POST as loginVerify } from "@/app/api/auth/login/verify/route";
import { POST as logout } from "@/app/api/auth/logout/route";
import { SESSION_COOKIE, SESSION_TTL_MS, signSession, verifySession } from "@/lib/session";
import { resetLockout } from "@/lib/lockout";
import { clearChallenges, consumeChallenge, dropCredentialCache, listCredentials, liveChallenges, MAX_CHALLENGES } from "@/lib/webauthn";
import { resetAuthPace } from "@/lib/pace";
import { processState } from "@/lib/process-state";

// Spelled out, not imported from lib/, so a change to the production constants fails these tests.
const LOCK_MS = 15 * 60 * 1000;
const CHALLENGE_TTL_MS = 5 * 60 * 1000;

const bridge = new FakeBridge();

const jsonRequest = (body: unknown) =>
  new Request("https://board.shellware.com/api/auth", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

const cookieValue = (res: Response): string | null => {
  const header = res.headers.get("set-cookie") ?? "";
  const m = new RegExp(`${SESSION_COOKIE}=([^;]+)`).exec(header);
  return m ? m[1] : null;
};

async function challengeFromLoginOptions(): Promise<string> {
  const res = await loginOptions();
  return ((await res.json()) as { challenge: string }).challenge;
}

/** One full sign-in attempt: fetch options, sign the challenge, verify. */
async function attemptSignIn(auth: FakeAuthenticator, opts: { wrongKey?: boolean } = {}): Promise<Response> {
  const optsRes = await loginOptions();
  if (optsRes.status !== 200) return optsRes;
  const { challenge } = (await optsRes.json()) as { challenge: string };
  return loginVerify(jsonRequest({ response: auth.assert(challenge, opts) }));
}

beforeAll(async () => {
  await bridge.start();
});

afterAll(async () => {
  await bridge.stop();
});

beforeEach(() => {
  resetLockout();
  clearChallenges();
  resetAuthPace();
  dropCredentialCache();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("enrollment (W6)", () => {
  it("is refused without a valid enrollment token", async () => {
    expect((await registerOptions(jsonRequest({ t: "not-a-token" }))).status).toBe(403);
    expect((await registerOptions(jsonRequest({}))).status).toBe(403);
    expect((await registerVerify(jsonRequest({ response: {} }))).status).toBe(403);
    expect(bridge.credentialPosts).toHaveLength(0);
  });

  it("refuses a token when the bridge's check fails, whatever the body says", async () => {
    const real = bridge.mint();
    bridge.enrollCheckStatus = 503;
    try {
      expect((await registerOptions(jsonRequest({ t: real }))).status).toBe(403);
    } finally {
      bridge.enrollCheckStatus = 200;
    }
    expect((await registerOptions(jsonRequest({ t: real }))).status).toBe(200); // the same token, once the check answers
  });

  it("answers 502 to a valid token when the credential store is unavailable", async () => {
    const real = bridge.mint();
    expect(await listCredentials()).toEqual([]);
    bridge.credentialsDown = true;
    try {
      vi.useFakeTimers({ toFake: ["Date"] });
      vi.setSystemTime(Date.now() + 5100); // past the 5 s credential cache
      expect((await registerOptions(jsonRequest({ t: real }))).status).toBe(502);
    } finally {
      bridge.credentialsDown = false;
    }
  });

  it("does not forward a valid registration to the bridge when the token is wrong", async () => {
    const real = bridge.mint();
    const auth = new FakeAuthenticator();
    const options = (await (await registerOptions(jsonRequest({ t: real }))).json()) as { challenge: string };
    const res = await registerVerify(jsonRequest({ t: "bogus", response: auth.register(options.challenge) }));
    expect(res.status).toBe(403);
    expect(bridge.credentialPosts.some((p) => (p as { enroll_token?: string }).enroll_token === "bogus")).toBe(false);
  });

  it("stores exactly one credential per consumed token, and the token is then spent", async () => {
    const token = bridge.mint();
    const auth = new FakeAuthenticator();
    const optsRes = await registerOptions(jsonRequest({ t: token }));
    expect(optsRes.status).toBe(200);
    const options = (await optsRes.json()) as { challenge: string };
    const res = await registerVerify(jsonRequest({ t: token, response: auth.register(options.challenge) }));
    expect(res.status).toBe(200);
    const posts = bridge.credentialPosts.filter((p) => (p as { enroll_token?: string }).enroll_token === token);
    expect(posts).toHaveLength(1);
    expect((await registerOptions(jsonRequest({ t: token }))).status).toBe(403);
  });

  it("refuses a registration without user verification", async () => {
    const token = bridge.mint();
    const auth = new FakeAuthenticator();
    const options = (await (await registerOptions(jsonRequest({ t: token }))).json()) as { challenge: string };
    const res = await registerVerify(
      jsonRequest({ t: token, response: auth.register(options.challenge, { userVerified: false }) }),
    );
    expect(res.status).toBe(400);
    expect(bridge.credentialPosts.some((p) => (p as { enroll_token?: string }).enroll_token === token)).toBe(false);
  });
});

describe("passkey sign-in and sessions (W5)", () => {
  const auth = new FakeAuthenticator();

  beforeAll(async () => {
    const token = bridge.mint();
    const optsRes = await registerOptions(jsonRequest({ t: token }));
    const { challenge } = (await optsRes.json()) as { challenge: string };
    const res = await registerVerify(jsonRequest({ t: token, response: auth.register(challenge) }));
    expect(res.status).toBe(200);
  });

  it("signs in with a verified passkey, stores the new counter, and sets a 7-day signed cookie", async () => {
    const res = await attemptSignIn(auth);
    expect(res.status).toBe(200);
    const cookie = res.headers.get("set-cookie") ?? "";
    expect(cookie).toMatch(/HttpOnly/i);
    expect(cookie).toMatch(/Secure/i);
    expect(cookie).toMatch(/SameSite=Strict/i);
    expect(cookie).toContain(`Max-Age=${SESSION_TTL_MS / 1000}`);
    expect(verifySession(cookieValue(res) ?? undefined)).toBe("shell");
    const stored = bridge.creds.find((c) => c.id === auth.credId.toString("base64url"));
    expect(stored?.counter).toBe(auth.counter);
  });

  it("refuses a replayed challenge even with a fresh, valid, higher-counter assertion", async () => {
    const challenge = await challengeFromLoginOptions();
    expect((await loginVerify(jsonRequest({ response: auth.assert(challenge) }))).status).toBe(200);
    expect((await loginVerify(jsonRequest({ response: auth.assert(challenge) }))).status).toBe(401);
  });

  it("consumes a challenge exactly once", () => {
    const now = Date.now();
    clearChallenges();
    return loginOptions().then(async (res) => {
      const { challenge } = (await res.json()) as { challenge: string };
      expect(consumeChallenge(challenge, now)).toBe(true);
      expect(consumeChallenge(challenge, now)).toBe(false);
    });
  });

  it("refuses a challenge after its 5-minute expiry", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const start = new Date("2026-12-04T12:00:00Z");
    vi.setSystemTime(start);
    const challenge = await challengeFromLoginOptions();
    vi.setSystemTime(start.getTime() + CHALLENGE_TTL_MS + 1000);
    expect((await loginVerify(jsonRequest({ response: auth.assert(challenge) }))).status).toBe(401);
  });

  it("keeps at most 64 live challenges, dropping the oldest", async () => {
    clearChallenges();
    for (let i = 0; i < MAX_CHALLENGES + 30; i += 1) {
      resetAuthPace(); // the cap is under test here, not the pace
      await loginOptions();
    }
    expect(liveChallenges()).toBe(MAX_CHALLENGES);
  });

  it("refuses a tampered cookie and a cookie past 7 days", () => {
    const now = Date.now();
    const cookie = signSession("shell", now);
    expect(verifySession(cookie, now)).toBe("shell");
    expect(verifySession(`${cookie.slice(0, -2)}xx`, now)).toBeNull();
    const [, sig] = cookie.split(".");
    const forged = Buffer.from(JSON.stringify({ user: "shell", exp: now + 1e12 })).toString("base64url");
    expect(verifySession(`${forged}.${sig}`, now)).toBeNull();
    expect(verifySession(signSession("shell", now - SESSION_TTL_MS - 1000), now)).toBeNull();
    expect(verifySession(signSession("shell", now - 6 * 24 * 3600 * 1000), now)).toBe("shell");
  });

  it("locks sign-in for 15 minutes after five failed verifications, on a fake clock", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const start = new Date("2026-12-04T12:00:00Z");
    vi.setSystemTime(start);
    for (let i = 0; i < 5; i += 1) {
      expect((await attemptSignIn(auth, { wrongKey: true })).status).toBe(401);
    }
    expect((await loginOptions()).status).toBe(429);
    expect((await attemptSignIn(auth)).status).toBe(429);

    vi.setSystemTime(start.getTime() + LOCK_MS - 1000);
    expect((await loginOptions()).status).toBe(429);

    vi.setSystemTime(start.getTime() + LOCK_MS + 1000);
    expect((await attemptSignIn(auth)).status).toBe(200);
  });

  it("clears the session cookie on logout", async () => {
    const res = await logout();
    expect(res.headers.get("set-cookie") ?? "").toMatch(/Max-Age=0/);
  });
});

describe("auth route pacing and the credential cache", () => {
  it("refuses the 21st auth call in a minute with 429 and no bridge call", async () => {
    for (let i = 0; i < 20; i++) expect((await loginOptions()).status).not.toBe(429);
    const before = bridge.calls.length;
    expect((await loginOptions()).status).toBe(429);
    expect((await loginVerify(jsonRequest({ response: {} }))).status).toBe(429);
    expect((await registerOptions(jsonRequest({ t: "x" }))).status).toBe(429);
    expect((await registerVerify(jsonRequest({ t: "x", response: {} }))).status).toBe(429);
    expect(bridge.calls.length).toBe(before);
  });

  it("reads the credential list from the bridge at most once per 5 s", async () => {
    const reads = () => bridge.calls.filter((c) => c.path === "/auth/credentials" && c.method === "GET").length;
    const before = reads();
    await listCredentials(1_000_000);
    await listCredentials(1_000_000 + 4_999);
    expect(reads()).toBe(before + 1);
    await listCredentials(1_000_000 + 5_000);
    expect(reads()).toBe(before + 2);
  });

  it("drops the cached list when a counter is stored, so verify never checks a stale counter", async () => {
    const reads = () => bridge.calls.filter((c) => c.path === "/auth/credentials" && c.method === "GET").length;
    const auth = new FakeAuthenticator();
    const token = bridge.mint();
    const { challenge } = (await (await registerOptions(jsonRequest({ t: token }))).json()) as { challenge: string };
    expect((await registerVerify(jsonRequest({ t: token, response: auth.register(challenge) }))).status).toBe(200);
    expect((await attemptSignIn(auth)).status).toBe(200);
    const before = reads();
    expect((await attemptSignIn(auth)).status).toBe(200);
    expect(reads()).toBe(before + 1);
  });

  it("keeps one copy of process state per process, whichever module bundle asks", () => {
    const a = processState("test-shared", () => ({ n: 1 }));
    const b = processState("test-shared", () => ({ n: 2 }));
    expect(b).toBe(a);
    expect((globalThis as unknown as Record<symbol, unknown>)[Symbol.for("boardctl-web.test-shared")]).toBe(a);
  });
});
