import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { adminTargetFromUrl, tabForAnchor } from "../lib/adminNav";
import { remediationAdminHref, triageTraceHref } from "../lib/incidents";

function split(href: string): [string, string] {
  const url = new URL(href, "https://example.test");
  return [url.search, url.hash];
}

describe("tabForAnchor", () => {
  test("maps section anchors to their tab", () => {
    assert.equal(tabForAnchor("graph"), "analyst");
    assert.equal(tabForAnchor("triage"), "incidents");
    assert.equal(tabForAnchor("remediation"), "remediation");
    assert.equal(tabForAnchor("remediation-config"), "remediation");
    assert.equal(tabForAnchor("sessions"), "history");
    assert.equal(tabForAnchor("overview"), "overview");
  });

  test("unknown or empty anchors have no tab", () => {
    assert.equal(tabForAnchor("nope"), null);
    assert.equal(tabForAnchor(""), null);
    assert.equal(tabForAnchor(null), null);
  });
});

describe("adminTargetFromUrl", () => {
  test("no deep link", () => {
    assert.equal(adminTargetFromUrl("", ""), null);
    assert.equal(adminTargetFromUrl("?foo=1", "#unknown"), null);
  });

  test("hash anchors", () => {
    assert.deepEqual(adminTargetFromUrl("", "#triage"), { tab: "incidents", anchor: "triage" });
    assert.deepEqual(adminTargetFromUrl("", "#graph"), { tab: "analyst", anchor: "graph" });
    assert.deepEqual(adminTargetFromUrl("", "#remediation"), { tab: "remediation", anchor: "remediation" });
  });

  test("?tab=triage opens the incidents tab, or the graph with a run", () => {
    assert.deepEqual(adminTargetFromUrl("?tab=triage", ""), { tab: "incidents", anchor: "triage" });
    assert.deepEqual(adminTargetFromUrl("?tab=triage&run=r1", ""), { tab: "analyst", anchor: "graph" });
  });

  test("?tab=<tab id>", () => {
    assert.deepEqual(adminTargetFromUrl("?tab=history", ""), { tab: "history", anchor: null });
  });

  test("links built by lib/incidents land on the right tab", () => {
    assert.deepEqual(adminTargetFromUrl(...split(triageTraceHref("triage-x:1"))), { tab: "analyst", anchor: "graph" });
    assert.deepEqual(adminTargetFromUrl(...split(remediationAdminHref("rem-1"))), {
      tab: "remediation",
      anchor: "remediation",
    });
    assert.deepEqual(adminTargetFromUrl(...split(remediationAdminHref())), { tab: "remediation", anchor: "remediation" });
  });

  test("?run= and ?remediation= without a hash", () => {
    assert.deepEqual(adminTargetFromUrl("?run=r1", ""), { tab: "analyst", anchor: "graph" });
    assert.deepEqual(adminTargetFromUrl("?remediation=rem-1", ""), { tab: "remediation", anchor: "remediation" });
  });
});
