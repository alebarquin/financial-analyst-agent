/**
 * Minimal Amazon Cognito user-pool client (pure fetch, no SDK).
 *
 * Flows: USER_PASSWORD_AUTH sign-in, the NEW_PASSWORD_REQUIRED challenge (first
 * login with an admin-created temporary password), the optional
 * SOFTWARE_TOKEN_MFA challenge (TOTP), REFRESH_TOKEN_AUTH, RevokeToken and
 * GlobalSignOut.
 *
 * Persistent login: the session lives in localStorage, so it survives closing
 * the browser. The refresh token is valid for 10 years (Terraform); the ID and
 * access tokens last 60 minutes and are renewed silently (before expiry, when the
 * tab wakes up, and after a 401 from the API). The session is only dropped on
 * sign-out or when Cognito definitively rejects the refresh token; transient
 * failures (offline, timeouts, throttling, 5xx) keep it and retry later. Tokens
 * are never sent anywhere except Cognito and the dashboard API.
 */

import { COGNITO_CLIENT_ID, COGNITO_REGION, isAuthConfigured } from "./config";

const STORAGE_KEY = "edgar-pulse.session";
/** Epoch ms of the last sign-out on this browser (blocks resurrecting older sessions). */
const SIGNED_OUT_KEY = "edgar-pulse.signed-out-at";
/** Renew the ID / access tokens this long before they expire. */
export const REFRESH_MARGIN_MS = 5 * 60_000;
/** A token with less than this left is not handed out after a failed refresh. */
const MIN_TOKEN_LIFETIME_MS = 15_000;
/** Cognito calls give up after this long (treated as a transient failure). */
const COGNITO_TIMEOUT_MS = 15_000;

export interface AuthSession {
  email: string;
  idToken: string;
  accessToken: string;
  refreshToken: string;
  /** Epoch milliseconds at which the ID / access tokens expire. */
  expiresAt: number;
}

export type ChallengeKind = "NEW_PASSWORD_REQUIRED" | "SOFTWARE_TOKEN_MFA";

export interface PendingChallenge {
  kind: ChallengeKind;
  email: string;
  /** Cognito USERNAME for the challenge response (may differ from the typed e-mail). */
  username: string;
  session: string;
}

export type SignInResult =
  | { status: "signed_in"; session: AuthSession }
  | { status: "challenge"; challenge: PendingChallenge };

export class AuthError extends Error {
  constructor(
    message: string,
    readonly code: string = "AuthError",
    /** HTTP status of the Cognito response; 0 for network errors and timeouts. */
    readonly status: number = 0,
  ) {
    super(message);
    this.name = "AuthError";
  }
}

interface CognitoAuthResult {
  IdToken?: string;
  AccessToken?: string;
  RefreshToken?: string;
  ExpiresIn?: number;
}

interface CognitoAuthResponse {
  AuthenticationResult?: CognitoAuthResult;
  ChallengeName?: string;
  Session?: string;
  ChallengeParameters?: Record<string, string>;
}

const FRIENDLY_ERRORS: Record<string, string> = {
  NotAuthorizedException: "Incorrect email or password.",
  UserNotFoundException: "Incorrect email or password.",
  PasswordResetRequiredException: "A password reset is required for this account.",
  UserNotConfirmedException: "This account is not confirmed yet.",
  InvalidPasswordException:
    "Password doesn't meet the policy: 12+ characters with upper, lower, number and symbol.",
  CodeMismatchException: "That code didn't match. Try again.",
  ExpiredCodeException: "That code has expired. Try a fresh one.",
  TooManyRequestsException: "Too many attempts. Wait a moment and try again.",
  LimitExceededException: "Too many attempts. Wait a moment and try again.",
};

/**
 * Cognito errors that definitively end a session: the refresh token is revoked,
 * expired or invalid, or the user is disabled / deleted / must reset the
 * password / is unconfirmed. Everything else is treated as transient.
 */
const DEFINITIVE_SESSION_ERRORS = new Set([
  "NotAuthorizedException",
  "UserNotFoundException",
  "PasswordResetRequiredException",
  "UserNotConfirmedException",
]);

/** True only when Cognito answered with a 4xx that definitively invalidates the session. */
export function isDefinitiveSessionError(err: unknown): boolean {
  return (
    err instanceof AuthError &&
    err.status >= 400 &&
    err.status < 500 &&
    err.status !== 429 &&
    DEFINITIVE_SESSION_ERRORS.has(err.code)
  );
}

async function cognito<T>(target: string, body: Record<string, unknown>): Promise<T> {
  if (!isAuthConfigured) {
    throw new AuthError("Sign-in is not configured for this deployment.", "NotConfigured");
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), COGNITO_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(`https://cognito-idp.${COGNITO_REGION}.amazonaws.com/`, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": `AWSCognitoIdentityProviderService.${target}`,
      },
      body: JSON.stringify(body),
      cache: "no-store",
      signal: controller.signal,
    });
  } catch {
    const timedOut = controller.signal.aborted;
    throw new AuthError(
      timedOut
        ? "The sign-in service took too long to answer. Try again."
        : "Can't reach the sign-in service. Check your connection.",
      timedOut ? "Timeout" : "Network",
    );
  } finally {
    clearTimeout(timer);
  }
  const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const rawType = String(payload.__type ?? payload.code ?? "AuthError");
    const code = rawType.includes("#") ? rawType.split("#").pop()! : rawType;
    const message =
      code === "NotAuthorizedException" && String(payload.message ?? "").includes("expired")
        ? "Your temporary password has expired. Ask an admin to reset it."
        : (FRIENDLY_ERRORS[code] ?? String(payload.message ?? `Sign-in service error (${response.status}).`));
    throw new AuthError(message, code, response.status);
  }
  return payload as T;
}

function sessionFrom(
  result: CognitoAuthResult,
  email: string,
  fallbackRefreshToken?: string,
): AuthSession {
  const refreshToken = result.RefreshToken ?? fallbackRefreshToken;
  if (!result.IdToken || !result.AccessToken || !refreshToken) {
    throw new AuthError("Unexpected response from the sign-in service.", "BadResponse");
  }
  const claims = idTokenClaims(result.IdToken);
  return {
    email: typeof claims?.email === "string" ? claims.email : email,
    idToken: result.IdToken,
    accessToken: result.AccessToken,
    refreshToken,
    expiresAt: Date.now() + (result.ExpiresIn ?? 3600) * 1000,
  };
}

function handleAuthResponse(resp: CognitoAuthResponse, email: string, username: string) {
  if (resp.AuthenticationResult) {
    const session = sessionFrom(resp.AuthenticationResult, email);
    saveSession(session);
    return { status: "signed_in", session } satisfies SignInResult;
  }
  const name = resp.ChallengeName;
  if ((name === "NEW_PASSWORD_REQUIRED" || name === "SOFTWARE_TOKEN_MFA") && resp.Session) {
    return {
      status: "challenge",
      challenge: {
        kind: name,
        email,
        username: resp.ChallengeParameters?.USER_ID_FOR_SRP ?? username,
        session: resp.Session,
      },
    } satisfies SignInResult;
  }
  throw new AuthError(
    name ? `This account needs a step the dashboard doesn't support (${name}).` : "Sign-in failed.",
    "UnsupportedChallenge",
  );
}

export async function signIn(email: string, password: string): Promise<SignInResult> {
  const username = email.trim();
  const resp = await cognito<CognitoAuthResponse>("InitiateAuth", {
    AuthFlow: "USER_PASSWORD_AUTH",
    ClientId: COGNITO_CLIENT_ID,
    AuthParameters: { USERNAME: username, PASSWORD: password },
  });
  return handleAuthResponse(resp, username, username);
}

/** Answers NEW_PASSWORD_REQUIRED (first login with a temporary password). */
export async function completeNewPassword(
  challenge: PendingChallenge,
  newPassword: string,
): Promise<SignInResult> {
  const resp = await cognito<CognitoAuthResponse>("RespondToAuthChallenge", {
    ChallengeName: "NEW_PASSWORD_REQUIRED",
    ClientId: COGNITO_CLIENT_ID,
    Session: challenge.session,
    ChallengeResponses: { USERNAME: challenge.username, NEW_PASSWORD: newPassword },
  });
  return handleAuthResponse(resp, challenge.email, challenge.username);
}

/** Answers SOFTWARE_TOKEN_MFA (users who enabled TOTP). */
export async function completeMfa(challenge: PendingChallenge, code: string): Promise<SignInResult> {
  const resp = await cognito<CognitoAuthResponse>("RespondToAuthChallenge", {
    ChallengeName: "SOFTWARE_TOKEN_MFA",
    ClientId: COGNITO_CLIENT_ID,
    Session: challenge.session,
    ChallengeResponses: { USERNAME: challenge.username, SOFTWARE_TOKEN_MFA_CODE: code.trim() },
  });
  return handleAuthResponse(resp, challenge.email, challenge.username);
}

// --- refresh -----------------------------------------------------------------

/**
 * One REFRESH_TOKEN_AUTH call. The result is only written back if the stored
 * session still carries the same refresh token: a refresh that completes after
 * a sign-out (in this or another tab) or after a newer sign-in is discarded, and
 * a definitive failure of an old session never wipes a newer one.
 *
 * Resolves to the session now stored (null when signed out). Throws an
 * AuthError on transient failures, leaving the stored session untouched.
 */
async function runRefresh(session: AuthSession): Promise<AuthSession | null> {
  let next: AuthSession;
  try {
    const resp = await cognito<CognitoAuthResponse>("InitiateAuth", {
      AuthFlow: "REFRESH_TOKEN_AUTH",
      ClientId: COGNITO_CLIENT_ID,
      AuthParameters: { REFRESH_TOKEN: session.refreshToken },
    });
    if (!resp.AuthenticationResult) {
      throw new AuthError("Unexpected response from the sign-in service.", "BadResponse");
    }
    next = sessionFrom(resp.AuthenticationResult, session.email, session.refreshToken);
  } catch (err) {
    if (isDefinitiveSessionError(err)) {
      clearSessionIfCurrent(session.refreshToken);
      return loadSession();
    }
    const reason = err instanceof Error ? err.message : String(err);
    throw new AuthError(
      `Couldn't renew your session (${reason.replace(/\.$/, "")}). You're still signed in; it will retry automatically.`,
      "RefreshUnavailable",
      err instanceof AuthError ? err.status : 0,
    );
  }
  const current = loadSession();
  if (current?.refreshToken !== session.refreshToken) return current;
  saveSession(next);
  return next;
}

let inflight: { refreshToken: string; promise: Promise<AuthSession | null> } | null = null;

/** Single-flight refresh per refresh token: concurrent callers share one Cognito call. */
function refreshSession(session: AuthSession): Promise<AuthSession | null> {
  if (inflight && inflight.refreshToken === session.refreshToken) return inflight.promise;
  const promise = runRefresh(session).finally(() => {
    if (inflight?.promise === promise) inflight = null;
  });
  inflight = { refreshToken: session.refreshToken, promise };
  return promise;
}

function needsRefresh(session: AuthSession): boolean {
  return session.expiresAt - Date.now() <= REFRESH_MARGIN_MS;
}

/**
 * The stored session with tokens that are not about to expire, refreshing when
 * needed (or always, with `force`). Null when signed out or when Cognito
 * definitively rejected the refresh token. On a transient failure, the current
 * tokens are returned while they are still usable; otherwise the AuthError
 * ("RefreshUnavailable") is thrown and the session is kept.
 */
export async function getFreshSession(options: { force?: boolean } = {}): Promise<AuthSession | null> {
  const session = loadSession();
  if (!session) return null;
  if (!options.force && !needsRefresh(session)) return session;
  try {
    return await refreshSession(session);
  } catch (err) {
    const current = loadSession();
    if (!options.force && current && current.expiresAt - Date.now() > MIN_TOKEN_LIFETIME_MS) return current;
    throw err;
  }
}

/** A valid ID token (refreshed when close to expiry), or null when signed out. */
export async function getIdToken(): Promise<string | null> {
  return (await getFreshSession())?.idToken ?? null;
}

/**
 * Called after the API answered 401 to `rejectedIdToken`: returns a token worth
 * one retry, or null when the session is gone. If the stored token already
 * differs (another tab or call refreshed it meanwhile) it is reused; otherwise a
 * refresh is forced. Throws AuthError on transient refresh failures.
 */
export async function tokenAfterUnauthorized(rejectedIdToken: string): Promise<string | null> {
  const session = loadSession();
  if (!session) return null;
  if (session.idToken !== rejectedIdToken && !needsRefresh(session)) return session.idToken;
  return (await refreshSession(session))?.idToken ?? null;
}

// --- sign-out ----------------------------------------------------------------

/** Signs out this browser: clears the stored session and revokes its refresh token. */
export async function signOut(): Promise<void> {
  const session = loadSession();
  clearSession();
  if (session && isAuthConfigured) {
    // Best effort (token revocation is enabled on the app client). Revoking the
    // refresh token also invalidates the access tokens issued from it.
    await cognito("RevokeToken", { ClientId: COGNITO_CLIENT_ID, Token: session.refreshToken }).catch(
      () => undefined,
    );
  }
}

export type SignOutEverywhereResult = "signed_out" | "already_signed_out";

/**
 * GlobalSignOut with the user's own access token: revokes every refresh token of
 * the user on every device (no IAM permission needed). Refreshes first when the
 * access token is near expiry, and once more if Cognito rejects it. On success
 * the local session is cleared. "already_signed_out" means the session was
 * already invalid (and is now cleared). Transient failures throw and keep the
 * session, so the UI never claims a success that did not happen.
 */
export async function signOutEverywhere(): Promise<SignOutEverywhereResult> {
  for (let attempt = 0; attempt < 2; attempt++) {
    const session = await getFreshSession({ force: attempt > 0 });
    if (!session) return "already_signed_out";
    try {
      await cognito("GlobalSignOut", { AccessToken: session.accessToken });
      clearSessionIfCurrent(session.refreshToken);
      return "signed_out";
    } catch (err) {
      const rejected = err instanceof AuthError && err.code === "NotAuthorizedException" && err.status === 400;
      if (rejected && attempt === 0) continue; // revoked / expired access token: refresh and retry once
      const reason =
        rejected
          ? "the sign-in service rejected this session"
          : err instanceof Error
            ? err.message.replace(/\.$/, "")
            : String(err);
      throw new AuthError(`Couldn't sign out everywhere (${reason}). Nothing was changed; try again.`, "GlobalSignOutFailed");
    }
  }
  return "already_signed_out";
}

// --- background keeper ---------------------------------------------------------

const KEEPER_INTERVAL_MS = 30_000;
const MIN_EVENT_GAP_MS = 5_000;
const MAX_BACKOFF_MS = 5 * 60_000;

/**
 * Keeps the tokens fresh while a page is open: a cheap local expiry check every
 * 30 s (robust to timers paused by sleep) plus an immediate check when the tab
 * becomes visible, regains focus or comes back online. Transient failures back
 * off exponentially (15 s up to 5 min). Returns a stop function.
 */
export function startSessionKeeper(options: { intervalMs?: number; minEventGapMs?: number } = {}): () => void {
  if (typeof window === "undefined") return () => undefined;
  let backoffMs = 0;
  let retryAt = 0;
  let lastAttempt = 0;
  let running = false;

  const check = async (fromEvent: boolean) => {
    const session = loadSession();
    if (!session || !needsRefresh(session) || running) return;
    const now = Date.now();
    if (!fromEvent && now < retryAt) return;
    if (fromEvent && now - lastAttempt < (options.minEventGapMs ?? MIN_EVENT_GAP_MS)) return;
    if (typeof navigator !== "undefined" && navigator.onLine === false) return;
    running = true;
    lastAttempt = now;
    try {
      await refreshSession(session);
      backoffMs = 0;
      retryAt = 0;
    } catch {
      backoffMs = Math.min(backoffMs ? backoffMs * 2 : 15_000, MAX_BACKOFF_MS);
      retryAt = Date.now() + backoffMs;
    } finally {
      running = false;
    }
  };

  const onTimer = () => void check(false);
  const onWake = () => void check(true);
  const onVisibility = () => {
    if (typeof document === "undefined" || document.visibilityState === "visible") onWake();
  };

  const interval = setInterval(onTimer, options.intervalMs ?? KEEPER_INTERVAL_MS);
  window.addEventListener("focus", onWake);
  window.addEventListener("online", onWake);
  window.addEventListener("pageshow", onWake);
  if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
  onTimer();

  return () => {
    clearInterval(interval);
    window.removeEventListener("focus", onWake);
    window.removeEventListener("online", onWake);
    window.removeEventListener("pageshow", onWake);
    if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
  };
}

/** True while a session is stored (an expired ID token can still be refreshed). */
export function isAuthenticated(): boolean {
  return loadSession() !== null;
}

// --- storage -----------------------------------------------------------------

function parseSession(raw: string | null): AuthSession | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<AuthSession> | null;
    if (
      parsed &&
      typeof parsed.email === "string" &&
      typeof parsed.idToken === "string" &&
      parsed.idToken.length > 0 &&
      typeof parsed.accessToken === "string" &&
      parsed.accessToken.length > 0 &&
      typeof parsed.refreshToken === "string" &&
      parsed.refreshToken.length > 0 &&
      typeof parsed.expiresAt === "number" &&
      Number.isFinite(parsed.expiresAt)
    ) {
      return {
        email: parsed.email,
        idToken: parsed.idToken,
        accessToken: parsed.accessToken,
        refreshToken: parsed.refreshToken,
        expiresAt: parsed.expiresAt,
      };
    }
  } catch {
    /* corrupted entry: treat as signed out */
  }
  return null;
}

function store(kind: "localStorage" | "sessionStorage"): Storage | null {
  try {
    return window[kind];
  } catch {
    return null; // storage disabled by the browser
  }
}

function read(storage: Storage | null, key: string): string | null {
  try {
    return storage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

function write(storage: Storage | null, key: string, value: string): void {
  try {
    storage?.setItem(key, value);
  } catch {
    /* quota / disabled storage: the session just won't persist */
  }
}

function remove(storage: Storage | null, key: string): void {
  try {
    storage?.removeItem(key);
  } catch {
    /* ignore */
  }
}

/** When the user first authenticated for this session (ID token `auth_time`, else `iat`). */
function authTimeMs(idToken: string): number | null {
  const claims = idTokenClaims(idToken);
  const value = claims?.auth_time ?? claims?.iat;
  return typeof value === "number" && Number.isFinite(value) ? value * 1000 : null;
}

/**
 * One-time move of a pre-persistence session (sessionStorage, per tab) into
 * localStorage. The legacy entry is always removed. It is only adopted when no
 * persistent session exists and it was not authenticated before the last
 * sign-out on this browser, so a tab opened before a sign-out elsewhere can
 * never resurrect the signed-out session.
 */
function migrateLegacySession(): void {
  const legacyStore = store("sessionStorage");
  const raw = read(legacyStore, STORAGE_KEY);
  if (raw === null) return;
  remove(legacyStore, STORAGE_KEY);
  const legacy = parseSession(raw);
  if (!legacy) return;
  const persistent = store("localStorage");
  if (read(persistent, STORAGE_KEY) !== null) return; // a newer persistent session wins
  const signedOutAt = Number(read(persistent, SIGNED_OUT_KEY) ?? 0);
  if (signedOutAt > 0) {
    const authTime = authTimeMs(legacy.idToken);
    if (authTime === null || authTime <= signedOutAt) return;
  }
  write(persistent, STORAGE_KEY, JSON.stringify(legacy));
}

export function loadSession(): AuthSession | null {
  if (typeof window === "undefined") return null;
  migrateLegacySession();
  return parseSession(read(store("localStorage"), STORAGE_KEY));
}

function saveSession(session: AuthSession): void {
  write(store("localStorage"), STORAGE_KEY, JSON.stringify(session));
  remove(store("sessionStorage"), STORAGE_KEY);
  window.dispatchEvent(new Event(SESSION_EVENT));
}

function clearSession(): void {
  if (typeof window === "undefined") return;
  const persistent = store("localStorage");
  remove(persistent, STORAGE_KEY);
  remove(store("sessionStorage"), STORAGE_KEY);
  write(persistent, SIGNED_OUT_KEY, String(Date.now()));
  inflight = null;
  window.dispatchEvent(new Event(SESSION_EVENT));
}

function clearSessionIfCurrent(refreshToken: string): void {
  if (loadSession()?.refreshToken === refreshToken) clearSession();
}

/** Fired on window whenever the stored session changes in this tab. */
export const SESSION_EVENT = "edgar-pulse:session";

/**
 * Calls `listener` whenever the session changes, in this tab (SESSION_EVENT) or
 * in another tab of the same browser (the `storage` event). Returns an
 * unsubscribe function.
 */
export function subscribeToSession(listener: () => void): () => void {
  if (typeof window === "undefined") return () => undefined;
  const onStorage = (event: Event) => {
    const key = (event as StorageEvent).key;
    if (key === null || key === undefined || key === STORAGE_KEY) listener();
  };
  window.addEventListener(SESSION_EVENT, listener);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(SESSION_EVENT, listener);
    window.removeEventListener("storage", onStorage);
  };
}

function idTokenClaims(idToken: string): Record<string, unknown> | null {
  try {
    const part = idToken.split(".")[1];
    if (!part) return null;
    const padded = part.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(part.length / 4) * 4, "=");
    const claims = JSON.parse(atob(padded)) as unknown;
    return claims && typeof claims === "object" ? (claims as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/**
 * Cognito groups of the signed-in user (the ID token's `cognito:groups` claim).
 * UI hint only: the API verifies the signed token on every /admin route.
 */
export function groupsFromIdToken(idToken: string | null | undefined): string[] {
  if (!idToken) return [];
  const raw = idTokenClaims(idToken)?.["cognito:groups"];
  return Array.isArray(raw) ? raw.map(String) : [];
}

export const ADMIN_GROUP = "admin";
