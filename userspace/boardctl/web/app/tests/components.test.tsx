// @vitest-environment jsdom
// Component rules the round 8 sweep found with no test: PreviewConfirm sends once, the sign-in and enroll forms
// name a lockout and a bad link, and the Journal filter hides rows that do not match.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import PreviewConfirm from "@/components/PreviewConfirm";
import { Enroll, SignIn } from "@/components/AuthForms";
import Journal from "@/components/views/Journal";

vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: () => undefined }) }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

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

describe("Journal", () => {
  it("shows only the rows the filter matches", async () => {
    answer(200, { journal: [{ key: "ec/pwm1", value: 120 }, { key: "nvml/fan0", value: 40 }] });
    render(<Journal />);
    fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "nvml" } });
    const pre = await screen.findByText(/nvml\/fan0/);
    expect(pre.textContent).not.toContain("ec/pwm1");
  });
});
