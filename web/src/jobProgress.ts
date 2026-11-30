/** Pure helpers for Studio render-queue progress, notices, and elapsed time. */

export interface JobPollSnapshot {
  job_id: string;
  status: string;
  error?: string | null;
}

export interface JobNotice {
  message: string;
  kind: "success" | "error" | "info";
  openDrawer: boolean;
}

const FETCH_STAGES = new Set([
  "fetching_data",
  "fetching_dem",
  "fetching_osm",
  "preparing",
]);

export function shouldFetchJobsAfterSessionRefresh(
  sessionLoaded: boolean,
  refreshReturnedSession: boolean
): boolean {
  return refreshReturnedSession || sessionLoaded;
}

export function elapsedSecondsSince(startedAtIso: string, nowMs: number): number | null {
  const startMs = Date.parse(startedAtIso);
  if (Number.isNaN(startMs)) return null;
  return Math.max(0, (nowMs - startMs) / 1000);
}

export function fetchWaitState(
  status: string,
  stage: string,
  startedAt: string | null | undefined,
  nowMs: number
): { show: boolean; overdue: boolean } {
  const isFetch = status === "running" && FETCH_STAGES.has(stage.toLowerCase());
  if (!isFetch) return { show: false, overdue: false };
  const startMs = startedAt ? Date.parse(startedAt) : Number.NaN;
  const overdue = !Number.isNaN(startMs) && nowMs - startMs >= 8 * 60 * 1000;
  return { show: true, overdue };
}

export function jobTerminalNotices(
  previous: readonly JobPollSnapshot[],
  next: readonly JobPollSnapshot[]
): JobNotice[] {
  const before = new Map(previous.map((job) => [job.job_id, job]));
  const notices: JobNotice[] = [];
  for (const job of next) {
    const prior = before.get(job.job_id);
    // First paint of the queue must not toast historical completed jobs.
    if (!prior || prior.status === job.status) continue;
    const shortId = job.job_id.slice(0, 8);
    if (job.status === "succeeded") {
      notices.push({
        message: `Sheet job #${shortId} is ready`,
        kind: "success",
        openDrawer: true,
      });
    } else if (job.status === "failed") {
      notices.push({
        message: job.error?.trim() || `Sheet job #${shortId} failed`,
        kind: "error",
        openDrawer: true,
      });
    } else if (job.status === "cancelled") {
      notices.push({
        message: `Cancelled job #${shortId}`,
        kind: "info",
        openDrawer: false,
      });
    }
  }
  const vanishedActive = previous.filter(
    (job) =>
      (job.status === "queued" || job.status === "running") &&
      !next.some((other) => other.job_id === job.job_id)
  );
  if (vanishedActive.length > 0) {
    notices.push({
      message:
        "A running sheet job is no longer in the queue. Refresh if you expected a download.",
      kind: "error",
      openDrawer: true,
    });
  }
  return notices;
}
