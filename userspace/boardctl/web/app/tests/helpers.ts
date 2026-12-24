// Test support: a fake bridge on an ephemeral loopback port, and a fake WebAuthn authenticator
// built from Node crypto (P-256 key, "none" attestation). Nothing here touches live paths.
import { createHash, generateKeyPairSync, randomBytes, sign, type KeyObject } from "node:crypto";
import { mkdtempSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { AuthenticationResponseJSON, RegistrationResponseJSON } from "@simplewebauthn/server";

export const DAEMON_OPS = [
  "status", "list", "get", "set", "clear", "plugin", "config_put", "journal",
  "config_schema", "config_check", "config_defaults", "config_versions", "config_version",
];
export const WRITE_OPS = ["set", "clear", "plugin", "config_put"];

export type Call = { method: string; path: string; body: unknown; authorized: boolean };

type Stored = { id: string; publicKey: string; counter: number; transports: string[]; created: number };

export class FakeBridge {
  /** When set, GET /auth/credentials answers 503, as the bridge does when the vault read fails. */
  credentialsDown = false;
  /** The status POST /auth/enroll-check answers with. The body is the same at any status. */
  enrollCheckStatus = 200;
  server!: Server;
  token = randomBytes(32).toString("hex");
  enroll: { sha256: string; expires: number } | null = null;
  creds: Stored[] = [];
  calls: Call[] = [];
  daemonCalls: { op: string; body: unknown }[] = [];
  credentialPosts: unknown[] = [];
  /** The status and body POST /history answers with. */
  historyReply: [number, unknown] = [200, { ok: true, rows: [] }];

  async start(): Promise<void> {
    this.server = createServer((req, res) => void this.handle(req, res));
    await new Promise<void>((resolve) => this.server.listen(0, "127.0.0.1", () => resolve()));
    const { port } = this.server.address() as { port: number };
    const dir = mkdtempSync(join(tmpdir(), "boardctl-web-test-"));
    const tokenFile = join(dir, "bridge-token");
    writeFileSync(tokenFile, this.token);
    process.env.BRIDGE_URL = `http://127.0.0.1:${port}`;
    process.env.BRIDGE_TOKEN_FILE = tokenFile;
    process.env.RP_ID = "board.shellware.com";
    process.env.ORIGIN = "https://board.shellware.com";
  }

  async stop(): Promise<void> {
    await new Promise<void>((resolve) => this.server.close(() => resolve()));
  }

  /** Mints an enrollment token the way `mint-link` does: only the sha256 is kept. */
  mint(now: number = Date.now()): string {
    const token = randomBytes(32).toString("base64url");
    this.enroll = { sha256: createHash("sha256").update(token).digest("hex"), expires: now + 900_000 };
    return token;
  }

  private tokenValid(token: unknown, now: number): boolean {
    if (typeof token !== "string" || !this.enroll) return false;
    const digest = createHash("sha256").update(token).digest("hex");
    return digest === this.enroll.sha256 && now < this.enroll.expires;
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const chunks: Buffer[] = [];
    for await (const c of req) chunks.push(c as Buffer);
    const raw = Buffer.concat(chunks).toString("utf8");
    const body = raw === "" ? null : (JSON.parse(raw) as unknown);
    const path = req.url ?? "";
    const authorized = req.headers.authorization === `Bearer ${this.token}`;
    this.calls.push({ method: req.method ?? "", path, body, authorized });
    const send = (status: number, payload: unknown) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(payload));
    };
    if (!authorized) return send(401, { ok: false, error: "unauthorized" });

    if (req.method === "POST" && path === "/api") {
      const op = (body as { op?: unknown } | null)?.op;
      if (typeof op !== "string" || !DAEMON_OPS.includes(op)) return send(400, { ok: false, error: "unknown op" });
      this.daemonCalls.push({ op, body });
      return send(200, { ok: true, op });
    }
    if (req.method === "GET" && path === "/config") return send(200, { doc: { budget_w: 400 }, expect: "sig" });
    if (req.method === "POST" && path === "/history") return send(this.historyReply[0], this.historyReply[1]);
    if (req.method === "GET" && path === "/auth/credentials") {
      return this.credentialsDown ? send(503, { ok: false, error: "store unavailable" }) : send(200, { credentials: this.creds });
    }
    if (req.method === "POST" && path === "/auth/enroll-check") {
      const token = (body as { enroll_token?: unknown } | null)?.enroll_token;
      return send(this.enrollCheckStatus, { valid: this.tokenValid(token, Date.now()) });
    }
    if (req.method === "POST" && path === "/auth/credentials") {
      const b = body as { enroll_token?: unknown; credential?: Omit<Stored, "created"> } | null;
      this.credentialPosts.push(b);
      if (!this.tokenValid(b?.enroll_token, Date.now()) || !b?.credential) return send(403, { ok: false });
      this.enroll = null;
      this.creds.push({ ...b.credential, created: Math.floor(Date.now() / 1000) });
      return send(200, { ok: true });
    }
    if (req.method === "POST" && path === "/auth/counter") {
      const b = body as { id?: string; counter?: number } | null;
      const cred = this.creds.find((c) => c.id === b?.id);
      if (!cred) return send(404, { ok: false });
      if (typeof b?.counter !== "number" || b.counter <= cred.counter) return send(409, { ok: false });
      cred.counter = b.counter;
      return send(200, { ok: true });
    }
    return send(404, { ok: false, error: "no route" });
  }
}

// ---- minimal CBOR encoder (only what attestation objects need) ----

function head(major: number, n: number): Buffer {
  if (n < 24) return Buffer.from([(major << 5) | n]);
  if (n < 256) return Buffer.from([(major << 5) | 24, n]);
  const b = Buffer.alloc(3);
  b[0] = (major << 5) | 25;
  b.writeUInt16BE(n, 1);
  return b;
}

export function cbor(v: unknown): Buffer {
  if (typeof v === "number") return v >= 0 ? head(0, v) : head(1, -1 - v);
  if (typeof v === "string") {
    const b = Buffer.from(v, "utf8");
    return Buffer.concat([head(3, b.length), b]);
  }
  if (v instanceof Uint8Array) return Buffer.concat([head(2, v.length), Buffer.from(v)]);
  if (v instanceof Map) {
    const parts: Buffer[] = [head(5, v.size)];
    for (const [k, val] of v) parts.push(cbor(k), cbor(val));
    return Buffer.concat(parts);
  }
  throw new Error("unsupported CBOR value");
}

// ---- fake authenticator ----

const b64u = (b: Buffer | Uint8Array) => Buffer.from(b).toString("base64url");
const sha256 = (b: Buffer | string) => createHash("sha256").update(b).digest();

export class FakeAuthenticator {
  private privateKey: KeyObject;
  private x: Buffer;
  private y: Buffer;
  credId = randomBytes(16);
  counter = 0;

  constructor(private rpId = "board.shellware.com", private origin = "https://board.shellware.com") {
    const pair = generateKeyPairSync("ec", { namedCurve: "P-256" });
    this.privateKey = pair.privateKey;
    const jwk = pair.publicKey.export({ format: "jwk" }) as { x: string; y: string };
    this.x = Buffer.from(jwk.x, "base64url");
    this.y = Buffer.from(jwk.y, "base64url");
  }

  /** `userVerified: false` clears the UV flag, to test requireUserVerification. */
  register(challenge: string, opts: { userVerified?: boolean } = {}): RegistrationResponseJSON {
    const cose = new Map<number, unknown>([
      [1, 2],
      [3, -7],
      [-1, 1],
      [-2, this.x],
      [-3, this.y],
    ]);
    const credIdLen = Buffer.alloc(2);
    credIdLen.writeUInt16BE(this.credId.length);
    const authData = Buffer.concat([
      sha256(this.rpId),
      Buffer.from([opts.userVerified === false ? 0x41 : 0x45]),
      Buffer.alloc(4),
      Buffer.alloc(16),
      credIdLen,
      this.credId,
      cbor(cose),
    ]);
    const attestationObject = cbor(new Map<string, unknown>([["fmt", "none"], ["attStmt", new Map()], ["authData", authData]]));
    const clientDataJSON = JSON.stringify({ type: "webauthn.create", challenge, origin: this.origin, crossOrigin: false });
    return {
      id: b64u(this.credId),
      rawId: b64u(this.credId),
      type: "public-key",
      response: {
        clientDataJSON: b64u(Buffer.from(clientDataJSON)),
        attestationObject: b64u(attestationObject),
        transports: ["internal"],
      },
      clientExtensionResults: {},
    };
  }

  /** Signs an assertion. `wrongKey` signs with a different key so verification must fail. */
  assert(challenge: string, opts: { wrongKey?: boolean } = {}): AuthenticationResponseJSON {
    this.counter += 1;
    const counter = Buffer.alloc(4);
    counter.writeUInt32BE(this.counter);
    const authData = Buffer.concat([sha256(this.rpId), Buffer.from([0x05]), counter]);
    const clientDataJSON = Buffer.from(
      JSON.stringify({ type: "webauthn.get", challenge, origin: this.origin, crossOrigin: false }),
    );
    const key = opts.wrongKey ? generateKeyPairSync("ec", { namedCurve: "P-256" }).privateKey : this.privateKey;
    const signature = sign("sha256", Buffer.concat([authData, sha256(clientDataJSON)]), key);
    return {
      id: b64u(this.credId),
      rawId: b64u(this.credId),
      type: "public-key",
      response: {
        clientDataJSON: b64u(clientDataJSON),
        authenticatorData: b64u(authData),
        signature: b64u(signature),
      },
      clientExtensionResults: {},
    };
  }
}
