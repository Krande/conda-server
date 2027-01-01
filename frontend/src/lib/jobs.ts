// What the background jobs of the server have in common: a status, and how
// many items went well or failed.

interface JobCounts {
  status: "pending" | "running" | "completed" | "failed";
  completed_count: number;
  failed_count: number;
}

export type JobOutcome = "running" | "succeeded" | "partial" | "failed";

/**
 * How a job went. The server calls a job "completed" when it reached its end,
 * even if every item failed, so the counts have a say too.
 */
export function jobOutcome(job: JobCounts): JobOutcome {
  if (job.status === "pending" || job.status === "running") return "running";
  if (job.status === "failed") return "failed";
  if (job.failed_count === 0) return "succeeded";
  return job.completed_count > 0 ? "partial" : "failed";
}

/** Shown for a failed job that was stored without a reason. */
export const NO_REASON = "The server gave no reason.";
