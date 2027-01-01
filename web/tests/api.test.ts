import {
  API_BASE,
  calls,
  cognitoCalls,
  cognitoError,
  flush,
  json,
  makeSession,
  onFetch,
  refreshOk,
  resetFetch,
  resetStorage,
  storeSession,
  storedSession,
  type FetchCall,
} from "./setup";
import assert from "node:assert/strict";
import { beforeEach, describe, test } from "node:test";
import { adminApi, api, ApiRequestError } from "../lib/api";

beforeEach(() => {
  resetStorage();
  resetFetch();
});

function apiCalls(): FetchCall[] {
  return calls.filter((c) => c.url.startsWith(API_BASE));
}

/** The API accepts only the ID token currently stored (the one refreshOk() minted). */
function apiAcceptingStoredToken(call: FetchCall): Response {
  const current = storedSession()?.idToken;
  return call.authorization === `Bearer ${current}` ? json(200, { ok: true }) : json(401, { message: "Unauthorized" });
}

describe("401 handling", () => {
  test("a 401 refreshes the session and retries the request once", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) => (call.target === "InitiateAuth" ? refreshOk() : call.authorization === `Bearer ${session.idToken}` ? json(401, {}) : json(202, { ok: true })));
    const res = await api.addCompany({ ticker: "AAPL" }, session.idToken);
    assert.deepEqual(res, { ok: true });
    const sent = apiCalls();
    assert.equal(sent.length, 2);
    assert.equal(sent[0]?.authorization, `Bearer ${session.idToken}`);
    assert.equal(sent[1]?.authorization, `Bearer ${storedSession()?.idToken}`);
    assert.deepEqual(sent[1]?.body, { ticker: "AAPL" });
    assert.equal(cognitoCalls("InitiateAuth").length, 1);
  });

  test("a second 401 is not retried again and keeps the session", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) => (call.target === "InitiateAuth" ? refreshOk() : json(401, {})));
    await assert.rejects(adminApi.config(session.idToken), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 401);
      return true;
    });
    assert.equal(apiCalls().length, 2);
    assert.equal(storedSession()?.refreshToken, session.refreshToken);
  });

  test("a transient refresh failure surfaces a retryable error and keeps the session", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) => (call.url.startsWith(API_BASE) ? json(401, {}) : cognitoError(503, "ServiceUnavailable")));
    await assert.rejects(api.removeCompany("AAPL", session.idToken), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 0);
      return true;
    });
    assert.deepEqual(storedSession(), session);
    assert.equal(apiCalls().length, 1);
  });

  test("a definitive refresh failure ends the session", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) =>
      call.url.startsWith(API_BASE) ? json(401, {}) : cognitoError(400, "NotAuthorizedException", "Refresh Token has been revoked"),
    );
    await assert.rejects(api.triggerAnalysis("AAPL", session.idToken), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 401);
      return true;
    });
    assert.equal(storedSession(), null);
    assert.equal(apiCalls().length, 1);
  });

  test("a token already refreshed elsewhere is reused without calling Cognito", async () => {
    const stale = makeSession();
    const fresh = makeSession({ refreshToken: stale.refreshToken });
    storeSession(fresh); // another tab refreshed after the caller read the stale token
    onFetch(apiAcceptingStoredToken);
    assert.deepEqual(await adminApi.dryRun("dr-1", stale.idToken), { ok: true });
    assert.equal(cognitoCalls().length, 0);
    assert.equal(apiCalls()[1]?.authorization, `Bearer ${fresh.idToken}`);
  });

  test("concurrent 401s (e.g. polling + a click) share one refresh", async () => {
    const session = makeSession();
    storeSession(session);
    onFetch((call) =>
      call.target === "InitiateAuth"
        ? refreshOk()
        : call.authorization === `Bearer ${session.idToken}`
          ? json(401, {})
          : apiAcceptingStoredToken(call),
    );
    const results = await Promise.all([
      adminApi.run("run-1", session.idToken),
      adminApi.dryRun("dr-1", session.idToken),
      adminApi.config(session.idToken),
    ]);
    await flush();
    assert.deepEqual(results, [{ ok: true }, { ok: true }, { ok: true }]);
    assert.equal(cognitoCalls("InitiateAuth").length, 1);
    assert.equal(apiCalls().length, 6);
  });

  test("a public request's 401 triggers no refresh", async () => {
    storeSession(makeSession());
    onFetch(() => json(401, {}));
    await assert.rejects(api.companies(), ApiRequestError);
    assert.equal(cognitoCalls().length, 0);
    assert.equal(apiCalls().length, 1);
  });

  test("without a stored session a 401 asks to sign in", async () => {
    onFetch(() => json(401, {}));
    await assert.rejects(adminApi.config("orphan-token"), (err: unknown) => {
      assert.ok(err instanceof ApiRequestError);
      assert.equal(err.status, 401);
      return true;
    });
    assert.equal(apiCalls().length, 1);
  });
});
