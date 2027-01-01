import {
  SESSION_KEY,
  SIGNED_OUT_KEY,
  cognitoCalls,
  cognitoError,
  doc,
  flush,
  json,
  makeJwt,
  makeSession,
  onFetch,
  refreshOk,
  resetFetch,
  resetStorage,
  storeSession,
  storedSession,
  win,
} from "./setup";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import * as auth from "../lib/auth";

const NEAR_EXPIRY = () => Date.now() + 60_000; // inside the refresh margin
const EXPIRED = () => Date.now() - 60_000;

beforeEach(() => {
  resetStorage();
  resetFetch();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

describe("persistence", () => {
  test("sign-in stores the session in localStorage, not sessionStorage", async () => {
    onFetch(() =>
      json(200, {
        AuthenticationResult: {
          IdToken: makeJwt({ email: "owner@example.test" }),
          AccessToken: makeJwt(),
          RefreshToken: "refresh-signin",
          ExpiresIn: 3600,
        },
      }),
    );
    const result = await auth.signIn("owner@example.test", "correct horse");
    assert.equal(result.status, "signed_in");
    assert.equal(storedSession()?.refreshToken, "refresh-signin");
    assert.equal(storedSession()?.email, "owner@example.test");
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
    assert.equal(auth.loadSession()?.refreshToken, "refresh-signin");
  });

  test("a corrupted entry reads as signed out", () => {
    win.localStorage.setItem(SESSION_KEY, "{not json");
    assert.equal(auth.loadSession(), null);
    win.localStorage.setItem(SESSION_KEY, JSON.stringify({ email: "x", idToken: "", accessToken: "a" }));
    assert.equal(auth.loadSession(), null);
  });
});

describe("migration from sessionStorage", () => {
  test("a valid legacy session moves to localStorage and the old entry is removed", () => {
    const legacy = makeSession();
    storeSession(legacy, "sessionStorage");
    assert.deepEqual(auth.loadSession(), legacy);
    assert.deepEqual(storedSession(), legacy);
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
  });

  test("an invalid legacy entry is dropped and not migrated", () => {
    win.sessionStorage.setItem(SESSION_KEY, JSON.stringify({ email: "x" }));
    assert.equal(auth.loadSession(), null);
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
    assert.equal(storedSession(), null);
  });

  test("an existing persistent session wins over a legacy one", () => {
    const current = makeSession();
    storeSession(current);
    storeSession(makeSession(), "sessionStorage");
    assert.deepEqual(auth.loadSession(), current);
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
  });

  test("a legacy session authenticated before the last sign-out is never resurrected", async () => {
    const oldAuth = Math.floor(Date.now() / 1000) - 3600;
    const legacy = makeSession({ idToken: makeJwt({ auth_time: oldAuth, iat: oldAuth }) });
    storeSession(makeSession());
    onFetch(() => json(200, {})); // RevokeToken
    await auth.signOut();
    assert.ok(Number(win.localStorage.getItem(SIGNED_OUT_KEY)) > 0);
    storeSession(legacy, "sessionStorage"); // e.g. a tab opened before the sign-out
    assert.equal(auth.loadSession(), null);
    assert.equal(storedSession(), null);
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
  });

  test("a legacy session without auth_time / iat is not migrated after a sign-out", () => {
    win.localStorage.setItem(SIGNED_OUT_KEY, String(Date.now() - 1000));
    const claims = Buffer.from(JSON.stringify({ email: "a@example.test" })).toString("base64url");
    storeSession(makeSession({ idToken: `e30.${claims}.sig` }), "sessionStorage");
    assert.equal(auth.loadSession(), null);
  });

  test("a legacy session authenticated after the last sign-out is migrated", () => {
    win.localStorage.setItem(SIGNED_OUT_KEY, String(Date.now() - 10 * 60_000));
    const legacy = makeSession();
    storeSession(legacy, "sessionStorage");
    assert.deepEqual(auth.loadSession(), legacy);
  });
});

describe("refresh", () => {
  test("a fresh token is returned without calling Cognito", async () => {
    const session = makeSession();
    storeSession(session);
    assert.equal(await auth.getIdToken(), session.idToken);
    assert.equal(cognitoCalls().length, 0);
  });

  test("no session means no token", async () => {
    assert.equal(await auth.getIdToken(), null);
  });

  test("a token near expiry is refreshed and stored; the refresh token is kept", async () => {
    const session = makeSession({ expiresAt: NEAR_EXPIRY() });
    storeSession(session);
    onFetch(() => refreshOk());
    const token = await auth.getIdToken();
    assert.notEqual(token, session.idToken);
    const calls = cognitoCalls("InitiateAuth");
    assert.equal(calls.length, 1);
    assert.equal(calls[0]?.body?.AuthFlow, "REFRESH_TOKEN_AUTH");
    assert.deepEqual(calls[0]?.body?.AuthParameters, { REFRESH_TOKEN: session.refreshToken });
    const stored = storedSession();
    assert.equal(stored?.idToken, token);
    assert.equal(stored?.refreshToken, session.refreshToken);
    assert.ok((stored?.expiresAt ?? 0) > Date.now() + 50 * 60_000);
  });

  test("concurrent callers share a single refresh (single-flight)", async () => {
    storeSession(makeSession({ expiresAt: EXPIRED() }));
    const gate = deferred<void>();
    onFetch(async () => {
      await gate.promise;
      return refreshOk();
    });
    const pending = [auth.getIdToken(), auth.getIdToken(), auth.getFreshSession({ force: true }), auth.getIdToken()];
    await flush();
    gate.resolve();
    const results = await Promise.all(pending);
    assert.equal(cognitoCalls("InitiateAuth").length, 1);
    const tokens = new Set(results.map((r) => (typeof r === "string" ? r : r?.idToken)));
    assert.equal(tokens.size, 1);
  });

  const transient: Array<[string, () => Response | Promise<Response>]> = [
    ["network error", () => Promise.reject(new TypeError("Failed to fetch"))],
    ["HTTP 500", () => cognitoError(500, "InternalErrorException")],
    ["HTTP 503 without a body", () => new Response("", { status: 503 })],
    ["HTTP 429 throttling", () => cognitoError(429, "TooManyRequestsException")],
    ["HTTP 400 limit exceeded", () => cognitoError(400, "LimitExceededException")],
    ["HTTP 400 unknown error", () => cognitoError(400, "SomethingNewException")],
    ["HTTP 5xx NotAuthorizedException", () => cognitoError(502, "NotAuthorizedException")],
    ["200 without tokens", () => json(200, {})],
    ["200 with a non-JSON body", () => new Response("<html>", { status: 200 })],
  ];

  for (const [name, respond] of transient) {
    test(`transient failure keeps the session: ${name}`, async () => {
      const session = makeSession({ expiresAt: EXPIRED() });
      storeSession(session);
      onFetch(respond);
      await assert.rejects(auth.getIdToken(), (err: unknown) => {
        assert.ok(err instanceof auth.AuthError);
        assert.equal(err.code, "RefreshUnavailable");
        return true;
      });
      assert.deepEqual(storedSession(), session);
    });
  }

  test("a transient failure with a still-valid token hands out the current token", async () => {
    const session = makeSession({ expiresAt: NEAR_EXPIRY() });
    storeSession(session);
    onFetch(() => Promise.reject(new TypeError("offline")));
    assert.equal(await auth.getIdToken(), session.idToken);
    assert.deepEqual(storedSession(), session);
  });

  const definitive: Array<[string, Response]> = [
    ["revoked refresh token", cognitoError(400, "NotAuthorizedException", "Refresh Token has been revoked")],
    ["expired refresh token", cognitoError(400, "NotAuthorizedException", "Refresh Token has expired")],
    ["invalid refresh token", cognitoError(400, "NotAuthorizedException", "Invalid Refresh Token")],
    ["disabled user", cognitoError(400, "NotAuthorizedException", "User is disabled.")],
    ["deleted user", cognitoError(400, "com.amazonaws#UserNotFoundException", "User does not exist.")],
    ["password reset required", cognitoError(400, "PasswordResetRequiredException")],
  ];

  for (const [name, response] of definitive) {
    test(`definitive failure clears the session: ${name}`, async () => {
      storeSession(makeSession({ expiresAt: EXPIRED() }));
      onFetch(() => response.clone());
      assert.equal(await auth.getIdToken(), null);
      assert.equal(storedSession(), null);
    });
  }

  test("isDefinitiveSessionError only trusts 4xx (non-429) definitive codes", () => {
    assert.equal(auth.isDefinitiveSessionError(new auth.AuthError("x", "NotAuthorizedException", 400)), true);
    assert.equal(auth.isDefinitiveSessionError(new auth.AuthError("x", "NotAuthorizedException", 500)), false);
    assert.equal(auth.isDefinitiveSessionError(new auth.AuthError("x", "NotAuthorizedException", 429)), false);
    assert.equal(auth.isDefinitiveSessionError(new auth.AuthError("x", "Network", 0)), false);
    assert.equal(auth.isDefinitiveSessionError(new Error("x")), false);
  });
});

describe("race safety", () => {
  test("a refresh that completes after sign-out does not restore the session", async () => {
    storeSession(makeSession({ expiresAt: EXPIRED() }));
    const gate = deferred<void>();
    onFetch(async (call) => {
      if (call.target === "RevokeToken") return json(200, {});
      await gate.promise;
      return refreshOk();
    });
    const pending = auth.getIdToken();
    await flush();
    await auth.signOut();
    gate.resolve();
    assert.equal(await pending, null);
    assert.equal(storedSession(), null);
  });

  test("a failing refresh of an old session does not wipe a newer sign-in", async () => {
    storeSession(makeSession({ expiresAt: EXPIRED() }));
    const gate = deferred<void>();
    onFetch(async () => {
      await gate.promise;
      return cognitoError(400, "NotAuthorizedException", "Refresh Token has been revoked");
    });
    const pending = auth.getIdToken();
    await flush();
    const newer = makeSession();
    storeSession(newer); // e.g. signed in again in another tab
    gate.resolve();
    assert.equal(await pending, newer.idToken);
    assert.deepEqual(storedSession(), newer);
  });

  test("a successful refresh of an old session does not overwrite a newer sign-in", async () => {
    storeSession(makeSession({ expiresAt: EXPIRED() }));
    const gate = deferred<void>();
    onFetch(async () => {
      await gate.promise;
      return refreshOk();
    });
    const pending = auth.getIdToken();
    await flush();
    const newer = makeSession();
    storeSession(newer);
    gate.resolve();
    assert.equal(await pending, newer.idToken);
    assert.deepEqual(storedSession(), newer);
  });

  test("other tabs' changes reach subscribers through the storage event", () => {
    let count = 0;
    const unsubscribe = auth.subscribeToSession(() => (count += 1));
    win.dispatchEvent(Object.assign(new Event("storage"), { key: SESSION_KEY }));
    win.dispatchEvent(Object.assign(new Event("storage"), { key: null })); // localStorage.clear()
    win.dispatchEvent(Object.assign(new Event("storage"), { key: "unrelated" }));
    win.dispatchEvent(new Event(auth.SESSION_EVENT));
    unsubscribe();
    win.dispatchEvent(new Event(auth.SESSION_EVENT));
    assert.equal(count, 3);
  });
});

describe("sign-out", () => {
  test("revokes this device's refresh token and clears storage", async () => {
    const session = makeSession();
    storeSession(session);
    storeSession(makeSession(), "sessionStorage");
    onFetch(() => json(200, {}));
    await auth.signOut();
    assert.equal(storedSession(), null);
    assert.equal(win.sessionStorage.getItem(SESSION_KEY), null);
    const revoke = cognitoCalls("RevokeToken");
    assert.equal(revoke.length, 1);
    assert.deepEqual(revoke[0]?.body, { ClientId: "test-client-id", Token: session.refreshToken });
  });

  test("clears storage even when revocation fails", async () => {
    storeSession(makeSession());
    onFetch(() => Promise.reject(new TypeError("offline")));
    await auth.signOut();
    assert.equal(storedSession(), null);
  });
});

describe("sign out everywhere", () => {
  test("calls GlobalSignOut with the access token and clears the session", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch(() => json(200, {}));
    assert.equal(await auth.signOutEverywhere(), "signed_out");
    const global = cognitoCalls("GlobalSignOut");
    assert.equal(global.length, 1);
    assert.deepEqual(global[0]?.body, { AccessToken: session.accessToken });
    assert.equal(storedSession(), null);
  });

  test("refreshes a near-expiry access token first", async () => {
    storeSession(makeSession({ expiresAt: NEAR_EXPIRY() }));
    onFetch((call) => (call.target === "InitiateAuth" ? refreshOk() : json(200, {})));
    const before = cognitoCalls().length;
    assert.equal(await auth.signOutEverywhere(), "signed_out");
    const targets = cognitoCalls().slice(before).map((c) => c.target);
    assert.deepEqual(targets, ["InitiateAuth", "GlobalSignOut"]);
    assert.notEqual(cognitoCalls("GlobalSignOut")[0]?.body?.AccessToken, undefined);
    assert.equal(storedSession(), null);
  });

  test("a rejected access token is refreshed once and retried", async () => {
    const session = makeSession();
    storeSession(session);
    let globalCalls = 0;
    onFetch((call) => {
      if (call.target === "InitiateAuth") return refreshOk();
      globalCalls += 1;
      return globalCalls === 1 ? cognitoError(400, "NotAuthorizedException", "Access Token has expired") : json(200, {});
    });
    assert.equal(await auth.signOutEverywhere(), "signed_out");
    const global = cognitoCalls("GlobalSignOut");
    assert.equal(global.length, 2);
    assert.notEqual(global[1]?.body?.AccessToken, session.accessToken);
  });

  test("an already-invalid session is cleared gracefully", async () => {
    storeSession(makeSession());
    onFetch((call) =>
      call.target === "GlobalSignOut"
        ? cognitoError(400, "NotAuthorizedException", "Access Token has been revoked")
        : cognitoError(400, "NotAuthorizedException", "Refresh Token has been revoked"),
    );
    assert.equal(await auth.signOutEverywhere(), "already_signed_out");
    assert.equal(storedSession(), null);
  });

  test("a failure is reported and keeps the session", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch(() => cognitoError(500, "InternalErrorException", "boom"));
    await assert.rejects(auth.signOutEverywhere(), (err: unknown) => {
      assert.ok(err instanceof auth.AuthError);
      assert.equal(err.code, "GlobalSignOutFailed");
      return true;
    });
    assert.deepEqual(storedSession(), session);
  });

  test("with no session there is nothing to call", async () => {
    assert.equal(await auth.signOutEverywhere(), "already_signed_out");
    assert.equal(cognitoCalls().length, 0);
  });
});

describe("background keeper", () => {
  test("refreshes on start, and when the tab becomes visible or comes back online", async () => {
    storeSession(makeSession({ expiresAt: NEAR_EXPIRY() }));
    onFetch(() => refreshOk());
    const stop = auth.startSessionKeeper({ intervalMs: 60_000, minEventGapMs: 0 });
    try {
      await flush();
      assert.equal(cognitoCalls("InitiateAuth").length, 1);
      assert.ok((storedSession()?.expiresAt ?? 0) > Date.now() + 50 * 60_000);

      // After a sleep: the tokens are expired when the tab becomes visible again.
      const slept = storedSession()!;
      storeSession({ ...slept, expiresAt: EXPIRED() });
      doc.visibilityState = "visible";
      doc.dispatchEvent(new Event("visibilitychange"));
      await flush();
      assert.equal(cognitoCalls("InitiateAuth").length, 2);
    } finally {
      stop();
    }
  });

  test("does nothing while the tokens are fresh", async () => {
    storeSession(makeSession());
    const stop = auth.startSessionKeeper({ intervalMs: 60_000 });
    win.dispatchEvent(new Event("online"));
    win.dispatchEvent(new Event("focus"));
    await flush();
    stop();
    assert.equal(cognitoCalls().length, 0);
  });

  test("a transient failure in the background keeps the session", async () => {
    const session = makeSession({ expiresAt: EXPIRED() });
    storeSession(session);
    onFetch(() => cognitoError(503, "ServiceUnavailable"));
    const stop = auth.startSessionKeeper({ intervalMs: 60_000 });
    await flush();
    await flush();
    stop();
    assert.equal(cognitoCalls("InitiateAuth").length, 1);
    assert.deepEqual(storedSession(), session);
  });

  test("stop removes the listeners", async () => {
    storeSession(makeSession());
    const stop = auth.startSessionKeeper({ intervalMs: 60_000 });
    stop();
    storeSession(makeSession({ expiresAt: EXPIRED() }));
    win.dispatchEvent(new Event("online"));
    await flush();
    assert.equal(cognitoCalls().length, 0);
  });
});
