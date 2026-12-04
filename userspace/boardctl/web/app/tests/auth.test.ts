import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { FakeAuthenticator, FakeBridge } from "./helpers";
import { POST as registerOptions } from "@/app/api/auth/register/options/route";
import { POST as registerVerify } from "@/app/api/auth/register/verify/route";
import { POST as loginOptions } from "@/app/api/auth/login/options/route";
import { POST as loginVerify } from "@/app/api/auth/login/verify/route";
import { POST as logout } from "@/app/api/auth/logout/route";
import { SESSION_COOKIE, SESSION_TTL_MS, signSession, verifySession } from "@/lib/session";
import { LOCK_MS, resetLockout } from "@/lib/lockout";
import { clearChallenges } from "@/lib/webauthn";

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

  it("refuses a replayed challenge", async () => {
    const optsRes = await loginOptions();
    const { challenge } = (await optsRes.json()) as { challenge: string };
    const response = auth.assert(challenge);
    expect((await loginVerify(jsonRequest({ response }))).status).toBe(200);
    expect((await loginVerify(jsonRequest({ response }))).status).toBe(401);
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
