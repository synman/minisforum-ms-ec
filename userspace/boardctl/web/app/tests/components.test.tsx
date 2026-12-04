// @vitest-environment jsdom
// Component rules the round 8 sweep found with no test: PreviewConfirm sends once, the sign-in and enroll forms
// name a lockout and a bad link, and the Journal filter hides rows that do not match.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import PreviewConfirm from "@/components/PreviewConfirm";
import { Enroll, SignIn } from "@/components/AuthForms";
import Journal from "@/components/views/Journal";
import Frame from "@/components/Frame";
import EnrollPage from "@/app/enroll/page";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
const webauthn = vi.hoisted(() => ({ startAuthentication: vi.fn(), startRegistration: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace }) }));
vi.mock("@simplewebauthn/browser", () => webauthn);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  nav.replace.mockReset();
  webauthn.startAuthentication.mockReset();
  webauthn.startRegistration.mockReset();
});

const sequence = (...replies: [number, unknown][]) => {
  const queue = [...replies];
  vi.stubGlobal("fetch", vi.fn(async () => {
    const [status, body] = queue.shift() ?? [500, {}];
    return new Response(JSON.stringify(body), { status });
  }));
};

const answer = (status: number, body: unknown = {}) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));

describe("PreviewConfirm", () => {
  it("calls onConfirm once however often Confirm is clicked", () => {
    const onConfirm = vi.fn();
    render(<PreviewConfirm open title="t" body="{}" onConfirm={onConfirm} onCancel={() => undefined} />);
    const confirm = screen.getByRole("button", { name: "Confirm" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("arms again each time it reopens, so the next preview can be confirmed", () => {
    const onConfirm = vi.fn();
    const props = { title: "t", body: "{}", onConfirm, onCancel: () => undefined };
    const view = render(<PreviewConfirm open {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    view.rerender(<PreviewConfirm open={false} {...props} />);
    view.rerender(<PreviewConfirm open {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(onConfirm).toHaveBeenCalledTimes(2);
  });
});

describe("AuthForms failure text", () => {
  it("sign-in names the 15-minute lockout on a 429", async () => {
    answer(429, { error: "locked" });
    render(<SignIn />);
    fireEvent.click(screen.getByRole("button", { name: "Use passkey" }));
    expect(await screen.findByText("Sign-in is locked for 15 minutes.")).toBeTruthy();
  });

  it("enroll names a bad link on a 403", async () => {
    answer(403, { error: "forbidden" });
    render(<Enroll token="tok" />);
    fireEvent.click(screen.getByRole("button", { name: "Add passkey" }));
    expect(await screen.findByText("This enrollment link is invalid, expired or used.")).toBeTruthy();
  });
});

describe("AuthForms other paths", () => {
  it("shows the bridge's error text, or the status when there is none", async () => {
    answer(500, { error: "bridge down" });
    render(<SignIn />);
    fireEvent.click(screen.getByRole("button", { name: "Use passkey" }));
    expect(await screen.findByText("bridge down")).toBeTruthy();
    cleanup();
    answer(500, {});
    render(<SignIn />);
    fireEvent.click(screen.getByRole("button", { name: "Use passkey" }));
    expect(await screen.findByText("Failed (500).")).toBeTruthy();
  });

  it("names a cancelled passkey and sends no verify", async () => {
    sequence([200, { challenge: "c" }]);
    webauthn.startAuthentication.mockRejectedValue(new Error("cancelled"));
    render(<SignIn />);
    fireEvent.click(screen.getByRole("button", { name: "Use passkey" }));
    expect(await screen.findByText("Passkey was cancelled or is unavailable.")).toBeTruthy();
    expect((fetch as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(1);
  });

  it("goes to / after a verified sign-in", async () => {
    sequence([200, { challenge: "c" }], [200, { ok: true }]);
    webauthn.startAuthentication.mockResolvedValue({ id: "x" });
    render(<SignIn />);
    fireEvent.click(screen.getByRole("button", { name: "Use passkey" }));
    await vi.waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/"));
  });

  it("says the passkey was added after a verified enroll", async () => {
    sequence([200, { challenge: "c" }], [200, { ok: true }]);
    webauthn.startRegistration.mockResolvedValue({ id: "x" });
    render(<Enroll token="tok" />);
    fireEvent.click(screen.getByRole("button", { name: "Add passkey" }));
    expect(await screen.findByText(/Passkey added\./)).toBeTruthy();
  });
});

describe("Journal", () => {
  it("shows only the rows the filter matches", async () => {
    answer(200, { journal: [{ key: "ec/pwm1", value: 120 }, { key: "nvml/fan0", value: 40 }] });
    render(<Journal />);
    fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "nvml" } });
    const pre = await screen.findByText(/nvml\/fan0/);
    expect(pre.textContent).not.toContain("ec/pwm1");
  });
});

describe("Frame", () => {
  it("Sign out posts the logout, then goes to /signin", async () => {
    answer(200, { ok: true });
    render(<Frame user="shell" active="overview">x</Frame>);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    await vi.waitFor(() => expect(nav.replace).toHaveBeenCalledWith("/signin"));
    const calls = (fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls;
    expect(calls.map(([u, i]) => `${i?.method} ${u}`)).toEqual(["POST /api/auth/logout"]);
  });
});

describe("enroll page", () => {
  it("hands the link's token to the form, and a missing or repeated t to none", async () => {
    render(await EnrollPage({ searchParams: Promise.resolve({ t: "tok" }) }));
    expect(screen.getByRole("button", { name: "Add passkey" })).toBeTruthy();
    cleanup();
    render(await EnrollPage({ searchParams: Promise.resolve({ t: ["a", "b"] }) }));
    expect(screen.getByText("This link is missing its token.")).toBeTruthy();
  });
});
