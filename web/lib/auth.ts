/**
 * Minimal Amazon Cognito user-pool client (pure fetch, no SDK).
 *
 * Flows: USER_PASSWORD_AUTH sign-in, the NEW_PASSWORD_REQUIRED challenge (first
 * login with an admin-created temporary password), the optional
 * SOFTWARE_TOKEN_MFA challenge (TOTP), REFRESH_TOKEN_AUTH and RevokeToken.
 *
 * Tokens live in sessionStorage only: they are dropped when the tab closes and
 * are never sent anywhere except Cognito and the dashboard API.
 */

import { COGNITO_CLIENT_ID, COGNITO_REGION, isAuthConfigured } from "./config";

const STORAGE_KEY = "edgar-pulse.session";
/** Refresh this long before the ID token expires. */
const REFRESH_MARGIN_MS = 60_000;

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

async function cognito<T>(target: string, body: Record<string, unknown>): Promise<T> {
  if (!isAuthConfigured) {
    throw new AuthError("Sign-in is not configured for this deployment.", "NotConfigured");
  }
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
    });
  } catch {
    throw new AuthError("Can't reach the sign-in service. Check your connection.", "Network");
  }
  const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const rawType = String(payload.__type ?? payload.code ?? "AuthError");
    const code = rawType.includes("#") ? rawType.split("#").pop()! : rawType;
    const message =
      code === "NotAuthorizedException" && String(payload.message ?? "").includes("expired")
        ? "Your temporary password has expired. Ask an admin to reset it."
        : (FRIENDLY_ERRORS[code] ?? String(payload.message ?? "Sign-in failed."));
    throw new AuthError(message, code);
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
    throw new AuthError("Unexpected sign-in response.", "BadResponse");
  }
  return {
    email: emailFromIdToken(result.IdToken) ?? email,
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

async function refresh(session: AuthSession): Promise<AuthSession> {
  const resp = await cognito<CognitoAuthResponse>("InitiateAuth", {
    AuthFlow: "REFRESH_TOKEN_AUTH",
    ClientId: COGNITO_CLIENT_ID,
    AuthParameters: { REFRESH_TOKEN: session.refreshToken },
  });
  if (!resp.AuthenticationResult) throw new AuthError("Session expired.", "SessionExpired");
  const next = sessionFrom(resp.AuthenticationResult, session.email, session.refreshToken);
  saveSession(next);
  return next;
}

export async function signOut(): Promise<void> {
  const session = loadSession();
  clearSession();
  if (session && isAuthConfigured) {
    // Best effort: revoke the refresh token server-side (token revocation is enabled).
    await cognito("RevokeToken", { ClientId: COGNITO_CLIENT_ID, Token: session.refreshToken }).catch(
      () => undefined,
    );
  }
}

let inflightRefresh: Promise<AuthSession> | null = null;

/** A valid ID token (refreshed when close to expiry), or null when signed out. */
export async function getIdToken(): Promise<string | null> {
  const session = loadSession();
  if (!session) return null;
  if (session.expiresAt - Date.now() > REFRESH_MARGIN_MS) return session.idToken;
  try {
    inflightRefresh ??= refresh(session).finally(() => {
      inflightRefresh = null;
    });
    return (await inflightRefresh).idToken;
  } catch {
    clearSession();
    return null;
  }
}

export function isAuthenticated(): boolean {
  const session = loadSession();
  return session !== null && session.expiresAt > Date.now();
}

// --- storage -----------------------------------------------------------------
export function loadSession(): AuthSession | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<AuthSession>;
    if (
      typeof parsed.email === "string" &&
      typeof parsed.idToken === "string" &&
      typeof parsed.accessToken === "string" &&
      typeof parsed.refreshToken === "string" &&
      typeof parsed.expiresAt === "number"
    ) {
      return parsed as AuthSession;
    }
  } catch {
    /* corrupted entry: treat as signed out */
  }
  return null;
}

function saveSession(session: AuthSession): void {
  window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  window.dispatchEvent(new Event(SESSION_EVENT));
}

function clearSession(): void {
  if (typeof window === "undefined") return;
  window.sessionStorage.removeItem(STORAGE_KEY);
  window.dispatchEvent(new Event(SESSION_EVENT));
}

/** Fired on window whenever the stored session changes. */
export const SESSION_EVENT = "edgar-pulse:session";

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

function emailFromIdToken(idToken: string): string | null {
  try {
    const part = idToken.split(".")[1];
    if (!part) return null;
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
    const claims = JSON.parse(json) as { email?: unknown };
    return typeof claims.email === "string" ? claims.email : null;
  } catch {
    return null;
  }
}
