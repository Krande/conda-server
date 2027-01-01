import type { JobQuery } from "@/lib/queries";

/** Says that the status of a background job can't be read, and what follows. */
export function JobStatusError({
  query: { job, error, asksAgain },
}: {
  query: JobQuery<unknown>;
}) {
  if (!error) return null;
  return (
    <div
      role="alert"
      className="rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-800 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
    >
      <div>
        <strong className="font-medium">The status can't be read: </strong>
        {error.message}
      </div>
      <div>
        {asksAgain ? "Trying again every 10 seconds." : "The job may still be running on the server."}
        {job !== null && " The progress shown is the last known."}
      </div>
    </div>
  );
}
