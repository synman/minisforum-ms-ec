// WebAuthn wrappers: the single-use challenge store, the bridge's credential calls, and the
// simplewebauthn option and verify calls. Server-side only.
import { randomBytes } from "node:crypto";
import {
  generateAuthenticationOptions,
  generateRegistrationOptions,
  verifyAuthenticationResponse,
  verifyRegistrationResponse,
  type AuthenticationResponseJSON,
  type RegistrationResponseJSON,
} from "@simplewebauthn/server";
import { isoBase64URL } from "@simplewebauthn/server/helpers";
import { bridgeCall } from "./bridge";

export const CHALLENGE_TTL_MS = 5 * 60 * 1000;
export const RP_NAME = "Board Center";
export const USER_NAME = "shell";

export type StoredCredential = {
  id: string;
  publicKey: string;
  counter: number;
  transports: string[];
  created: number;
};

export function rpConfig(): { rpID: string; origin: string } {
  return {
    rpID: process.env.RP_ID ?? "board.shellware.com",
    origin: process.env.ORIGIN ?? "https://board.shellware.com",
  };
}

// Challenges are single-use and expire after 5 minutes. Held in process memory.
const challenges = new Map<string, number>();

function issueChallenge(now: number = Date.now()): string {
  for (const [key, expiry] of challenges) {
    if (expiry <= now) challenges.delete(key);
  }
  const challenge = randomBytes(32).toString("base64url");
  challenges.set(challenge, now + CHALLENGE_TTL_MS);
  return challenge;
}

/** True once for a live challenge; the challenge is gone after this call either way. */
export function consumeChallenge(challenge: string, now: number = Date.now()): boolean {
  const expiry = challenges.get(challenge);
  challenges.delete(challenge);
  return expiry !== undefined && expiry > now;
}

/** Test seam. */
export function clearChallenges(): void {
  challenges.clear();
}

export async function listCredentials(): Promise<StoredCredential[] | null> {
  const reply = await bridgeCall("/auth/credentials", { method: "GET" });
  if (reply.status !== 200) return null;
  const list = (reply.body as { credentials?: unknown } | null)?.credentials;
  return Array.isArray(list) ? (list as StoredCredential[]) : null;
}

export async function enrollTokenValid(token: string): Promise<boolean> {
  const reply = await bridgeCall("/auth/enroll-check", { json: { enroll_token: token } });
  return reply.status === 200 && (reply.body as { valid?: unknown } | null)?.valid === true;
}

export async function storeCredential(token: string, credential: StoredCredential): Promise<boolean> {
  const reply = await bridgeCall("/auth/credentials", {
    json: {
      enroll_token: token,
      credential: {
        id: credential.id,
        publicKey: credential.publicKey,
        counter: credential.counter,
        transports: credential.transports,
      },
    },
  });
  return reply.status === 200;
}

export async function storeCounter(id: string, counter: number): Promise<boolean> {
  const reply = await bridgeCall("/auth/counter", { json: { id, counter } });
  return reply.status === 200;
}

export async function registrationOptions(existing: StoredCredential[], now: number = Date.now()) {
  const { rpID } = rpConfig();
  const options = await generateRegistrationOptions({
    rpName: RP_NAME,
    rpID,
    userName: USER_NAME,
    userID: new TextEncoder().encode(USER_NAME),
    attestationType: "none",
    authenticatorSelection: { residentKey: "preferred", userVerification: "required" },
    excludeCredentials: existing.map((c) => ({ id: c.id, transports: c.transports as never[] })),
  });
  challenges.set(options.challenge, now + CHALLENGE_TTL_MS);
  return options;
}

/** Verifies a registration; returns the credential to store, or null when verification fails. */
export async function verifyRegistration(response: RegistrationResponseJSON): Promise<StoredCredential | null> {
  const { rpID, origin } = rpConfig();
  try {
    const result = await verifyRegistrationResponse({
      response,
      expectedChallenge: (challenge: string) => consumeChallenge(challenge),
      expectedOrigin: origin,
      expectedRPID: rpID,
      requireUserVerification: true,
    });
    if (!result.verified) return null;
    const { credential } = result.registrationInfo;
    return {
      id: credential.id,
      publicKey: isoBase64URL.fromBuffer(credential.publicKey),
      counter: credential.counter,
      transports: credential.transports ?? [],
      created: Math.floor(Date.now() / 1000),
    };
  } catch {
    return null;
  }
}

export async function authenticationOptions(creds: StoredCredential[], now: number = Date.now()) {
  const { rpID } = rpConfig();
  const options = await generateAuthenticationOptions({
    rpID,
    userVerification: "required",
    allowCredentials: creds.map((c) => ({ id: c.id, transports: c.transports as never[] })),
  });
  challenges.set(options.challenge, now + CHALLENGE_TTL_MS);
  return options;
}

/** Verifies an assertion against the stored credential. Returns the new counter when verified. */
export async function verifyAuthentication(
  response: AuthenticationResponseJSON,
  creds: StoredCredential[],
): Promise<{ id: string; newCounter: number } | null> {
  const stored = creds.find((c) => c.id === response.id);
  if (!stored) return null;
  const { rpID, origin } = rpConfig();
  try {
    const result = await verifyAuthenticationResponse({
      response,
      expectedChallenge: (challenge: string) => consumeChallenge(challenge),
      expectedOrigin: origin,
      expectedRPID: rpID,
      credential: {
        id: stored.id,
        publicKey: isoBase64URL.toBuffer(stored.publicKey),
        counter: stored.counter,
        transports: stored.transports as never[],
      },
      requireUserVerification: true,
    });
    if (!result.verified) return null;
    return { id: stored.id, newCounter: result.authenticationInfo.newCounter };
  } catch {
    return null;
  }
}
