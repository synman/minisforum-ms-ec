"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { Alert, Button, Stack, TextField, Typography } from "@mui/material";
import { startAuthentication, startRegistration } from "@simplewebauthn/browser";

const JSON_HEADERS = { "Content-Type": "application/json" };

async function failure(res: Response): Promise<string> {
  if (res.status === 429) return "Sign-in is locked for 15 minutes.";
  if (res.status === 403) return "This enrollment link is invalid, expired or used.";
  const body = (await res.json().catch(() => null)) as { error?: unknown } | null;
  return typeof body?.error === "string" ? body.error : `Failed (${res.status}).`;
}

export function SignIn() {
  const router = useRouter();
  const [message, setMessage] = useState<string | null>(null);
  const usePasskey = async () => {
    setMessage(null);
    const opts = await fetch("/api/auth/login/options", { method: "POST", cache: "no-store" });
    if (!opts.ok) return setMessage(await failure(opts));
    let response;
    try {
      response = await startAuthentication({ optionsJSON: await opts.json() });
    } catch {
      return setMessage("Passkey was cancelled or is unavailable.");
    }
    const ver = await fetch("/api/auth/login/verify", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ response }) });
    if (!ver.ok) return setMessage(await failure(ver));
    router.replace("/");
  };
  return (
    <Stack spacing={2} sx={{ maxWidth: 360, mx: "auto", mt: 10, p: 3 }}>
      <Typography variant="h6">Board Center · ms-02-ultra</Typography>
      <Typography variant="body2" color="text.secondary">Sign in with your passkey. There is no password.</Typography>
      <TextField label="Username" value="shell" disabled />
      <Button variant="contained" onClick={usePasskey}>Use passkey</Button>
      {message && <Alert severity="error">{message}</Alert>}
      <Typography variant="caption" color="text.secondary">
        Five failed tries lock sign-in for 15 minutes. Sessions end after 7 days.
      </Typography>
    </Stack>
  );
}

export function Enroll({ token }: { token: string }) {
  const [message, setMessage] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  const addPasskey = async () => {
    setMessage(null);
    const opts = await fetch("/api/auth/register/options", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ t: token }), cache: "no-store" });
    if (!opts.ok) return setMessage(await failure(opts));
    let response;
    try {
      response = await startRegistration({ optionsJSON: await opts.json() });
    } catch {
      return setMessage("Passkey was cancelled or is unavailable.");
    }
    const ver = await fetch("/api/auth/register/verify", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ t: token, response }) });
    if (!ver.ok) return setMessage(await failure(ver));
    setDone(true);
  };
  return (
    <Stack spacing={2} sx={{ maxWidth: 360, mx: "auto", mt: 10, p: 3 }}>
      <Typography variant="h6">Add a passkey</Typography>
      {!token && <Alert severity="error">This link is missing its token.</Alert>}
      {token && !done && <Button variant="contained" onClick={addPasskey}>Add passkey</Button>}
      {done && <Alert severity="success">Passkey added. <a href="/signin">Sign in</a></Alert>}
      {message && <Alert severity="error">{message}</Alert>}
    </Stack>
  );
}
