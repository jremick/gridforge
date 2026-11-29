import assert from "node:assert/strict";
import test from "node:test";

import {
  elapsedSecondsSince,
  fetchWaitState,
  jobTerminalNotices,
  shouldFetchJobsAfterSessionRefresh,
} from "../src/jobProgress.ts";

test("session refresh failure still polls jobs once a session is loaded", () => {
  assert.equal(shouldFetchJobsAfterSessionRefresh(true, false), true);
  assert.equal(shouldFetchJobsAfterSessionRefresh(false, false), false);
  assert.equal(shouldFetchJobsAfterSessionRefresh(false, true), true);
});

test("terminal job notices announce success and failure without replaying history", () => {
  const previous = [
    { job_id: "abcdef123456", status: "running", error: null },
    { job_id: "olddone999999", status: "succeeded", error: null },
  ];
  const next = [
    { job_id: "abcdef123456", status: "succeeded", error: null },
    { job_id: "olddone999999", status: "succeeded", error: null },
    { job_id: "failfail111111", status: "failed", error: "DEM missing" },
  ];
  const notices = jobTerminalNotices(previous, next);
  assert.deepEqual(
    notices.map((item) => item.message),
    ["Sheet job #abcdef12 is ready"]
  );
  assert.equal(notices[0].openDrawer, true);

  const failed = jobTerminalNotices(
    [{ job_id: "failfail111111", status: "running", error: null }],
    [{ job_id: "failfail111111", status: "failed", error: "DEM missing" }]
  );
  assert.equal(failed[0].message, "DEM missing");
  assert.equal(failed[0].kind, "error");
});

test("elapsed time catches up from the start timestamp", () => {
  const started = "2026-11-28T01:10:00.000Z";
  const startMs = Date.parse(started);
  assert.equal(elapsedSecondsSince(started, startMs + 30_000), 30);
  assert.equal(elapsedSecondsSince("not-a-date", startMs), null);
});

test("fetch wait hint covers the long download stages and the overdue line", () => {
  const started = "2026-11-28T01:00:00.000Z";
  const startMs = Date.parse(started);
  assert.deepEqual(fetchWaitState("running", "fetching_osm", started, startMs + 60_000), {
    show: true,
    overdue: false,
  });
  assert.equal(
    fetchWaitState("running", "fetching_data", started, startMs + 8 * 60 * 1000).overdue,
    true
  );
  assert.equal(fetchWaitState("running", "rendering_pdf", started, startMs).show, false);
  assert.equal(fetchWaitState("succeeded", "fetching_data", started, startMs).show, false);
});
