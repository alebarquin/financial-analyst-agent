/**
 * Test environment for lib/auth.ts and lib/api.ts under Node's built-in test
 * runner: fake build-time config, an in-memory window with localStorage /
 * sessionStorage, a document for visibility events and a scripted fetch.
 * Import this module FIRST in every test file (config is read at import time).
 */

process.env.NEXT_PUBLIC_COGNITO_REGION = "us-east-1";
process.env.NEXT_PUBLIC_COGNITO_CLIENT_ID = "test-client-id";
process.env.NEXT_PUBLIC_API_URL = "https://api.example.test";

export const COGNITO_URL = "https://cognito-idp.us-east-1.amazonaws.com/";
export const API_BASE = "https://api.example.test";
export const SESSION_KEY = "edgar-pulse.session";
export const SIGNED_OUT_KEY = "edgar-pulse.signed-out-at";

class MemoryStorage {
  private data = new Map<string, string>();
  get length(): number {
    return this.data.size;
  }
  clear(): void {
    this.data.clear();
  }
  getItem(key: string): string | null {
    return this.data.get(key) ?? null;
  }
  key(index: number): string | null {
    return [...this.data.keys()][index] ?? null;
  }
  removeItem(key: string): void {
    this.data.delete(key);
  }
  setItem(key: string, value: string): void {
    this.data.set(key, String(value));
  }
}

type FakeWindow = EventTarget & { localStorage: MemoryStorage; sessionStorage: MemoryStorage };
type FakeDocument = EventTarget & { visibilityState: "visible" | "hidden" };

const fakeWindow = Object.assign(new EventTarget(), {
  localStorage: new MemoryStorage(),
  sessionStorage: new MemoryStorage(),
}) as FakeWindow;
const fakeDocument = Object.assign(new EventTarget(), { visibilityState: "visible" }) as FakeDocument;

const g = globalThis as unknown as Record<string, unknown>;
g.window = fakeWindow;
g.document = fakeDocument;

export const win = fakeWindow;
export const doc = fakeDocument;

// --- tokens --------------------------------------------------------------------

function b64url(value: unknown): string {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

let serial = 0;

/** An unsigned JWT-shaped token (the client only decodes claims, never verifies). */
export function makeJwt(claims: Record<string, unknown> = {}): string {
  serial += 1;
  const now = Math.floor(Date.now() / 1000);
  return `${b64url({ alg: "none" })}.${b64url({
    email: "admin@example.test",
    auth_time: now,
    iat: now,
    jti: `t${serial}`,
    ...claims,
  })}.sig`;
}

export interface StoredSession {
  email: string;
  idToken: string;
  accessToken: string;
  refreshToken: string;
  expiresAt: number;
}

export function makeSession(overrides: Partial<StoredSession> = {}): StoredSession {
  return {
    email: "admin@example.test",
    idToken: makeJwt({ "cognito:groups": ["admin"] }),
    accessToken: makeJwt({ token_use: "access" }),
    refreshToken: `refresh-${(serial += 1)}`,
    expiresAt: Date.now() + 60 * 60_000,
    ...overrides,
  };
}

export function storeSession(session: StoredSession, area: "localStorage" | "sessionStorage" = "localStorage"): void {
  win[area].setItem(SESSION_KEY, JSON.stringify(session));
}

export function storedSession(): StoredSession | null {
  const raw = win.localStorage.getItem(SESSION_KEY);
  return raw ? (JSON.parse(raw) as StoredSession) : null;
}

export function resetStorage(): void {
  win.localStorage.clear();
  win.sessionStorage.clear();
}

// --- fetch -----------------------------------------------------------------------

export interface FetchCall {
  url: string;
  method: string;
  target: string | null;
  body: Record<string, unknown> | null;
  authorization: string | null;
}

type Responder = (call: FetchCall) => Response | Promise<Response>;

export const calls: FetchCall[] = [];
let responder: Responder = () => {
  throw new Error("unexpected fetch");
};

export function onFetch(fn: Responder): void {
  responder = fn;
}

export function resetFetch(): void {
  calls.length = 0;
  responder = () => {
    throw new Error("unexpected fetch");
  };
}

g.fetch = async (input: string | URL, init: RequestInit = {}) => {
  const headers = new Headers(init.headers);
  const target = headers.get("X-Amz-Target");
  const call: FetchCall = {
    url: String(input),
    method: init.method ?? "GET",
    target: target ? target.split(".").pop()! : null,
    body: typeof init.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : null,
    authorization: headers.get("Authorization"),
  };
  calls.push(call);
  return responder(call);
};

export function json(status: number, payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export function cognitoError(status: number, type: string, message = type): Response {
  return json(status, { __type: type, message });
}

export function refreshOk(): Response {
  return json(200, {
    AuthenticationResult: {
      IdToken: makeJwt({ "cognito:groups": ["admin"] }),
      AccessToken: makeJwt({ token_use: "access" }),
      ExpiresIn: 3600,
    },
  });
}

export function cognitoCalls(target?: string): FetchCall[] {
  return calls.filter((c) => c.url === COGNITO_URL && (target === undefined || c.target === target));
}

/** Resolves after pending promise callbacks and timers scheduled "now" have run. */
export function flush(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}
