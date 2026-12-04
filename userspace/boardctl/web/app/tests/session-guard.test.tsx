// @vitest-environment jsdom
// W1 and W5: every page and every board route checks the session before anything else.
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { FakeBridge } from "./helpers";
import { signSession, SESSION_COOKIE } from "@/lib/session";

const jar = vi.hoisted(() => ({ cookie: undefined as string | undefined }));

vi.mock("next/headers", () => ({
  cookies: async () => ({ get: (name: string) => (jar.cookie && name === "boardctl_session" ? { value: jar.cookie } : undefined) }),
}));
vi.mock("next/navigation", () => ({
  redirect: (to: string) => {
    throw new Error(`REDIRECT ${to}`);
  },
  notFound: () => {
    throw new Error("NOT FOUND");
  },
  useRouter: () => ({ replace: () => undefined }),
}));

import Page from "@/app/[view]/page";
import HomePage from "@/app/page";
import { GET as configRoute } from "@/app/api/board/config/route";

const bridge = new FakeBridge();

beforeAll(async () => {
  await bridge.start();
});
afterAll(async () => {
  await bridge.stop();
});

describe("W1: pages redirect to sign-in without a session", () => {
  it("[view] redirects when no session cookie is present", async () => {
    jar.cookie = undefined;
    await expect(Page({ params: Promise.resolve({ view: "power" }) })).rejects.toThrow("REDIRECT /signin");
  });
  it("[view] redirects for a forged cookie", async () => {
    jar.cookie = "eyJ1c2VyIjoic2hlbGwifQ.AAAA";
    await expect(Page({ params: Promise.resolve({ view: "power" }) })).rejects.toThrow("REDIRECT /signin");
  });
  it("Overview redirects when no session cookie is present", async () => {
    jar.cookie = undefined;
    await expect(HomePage()).rejects.toThrow("REDIRECT /signin");
  });
  it("[view] renders with a valid session", async () => {
    jar.cookie = signSession("shell");
    const el = await Page({ params: Promise.resolve({ view: "power" }) });
    expect(el).toBeTruthy();
  });
});

describe("W5: the config route checks the session and never reaches the bridge without one", () => {
  it("answers 401 and does not call the bridge without a session", async () => {
    const before = bridge.calls.length;
    const res = await configRoute(new Request("https://board.shellware.com/api/board/config"));
    expect(res.status).toBe(401);
    expect(bridge.calls.length).toBe(before);
  });
  it("forwards a signed-in read to the bridge's GET /config", async () => {
    const res = await configRoute(
      new Request("https://board.shellware.com/api/board/config", {
        headers: { cookie: `${SESSION_COOKIE}=${signSession("shell")}` },
      }),
    );
    expect(res.status).toBe(200);
    expect(bridge.calls.some((c) => c.method === "GET" && c.path === "/config" && c.authorized)).toBe(true);
  });
});
