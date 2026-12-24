import { Button } from "@/components/ui/Button";
import type { ImportJob } from "@/lib/api";
import { formatSize } from "@/lib/format";

export function ImportJobProgressModal({
  job,
  loading,
  onClose,
}: {
  job: ImportJob | null;
  loading: boolean;
  onClose: () => void;
}) {
  const isTerminal = job
    ? job.status === "completed" || job.status === "failed"
    : false;
  const total = job?.total_count ?? 0;
  const done = (job?.completed_count ?? 0) + (job?.failed_count ?? 0);
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  const failedRows = (job?.results ?? []).filter((r) => r.status === "error");

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 dark:bg-black/70">
      <div className="flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-lg bg-white shadow-xl dark:bg-slate-900 dark:shadow-black/40">
        <div className="border-b border-slate-200 px-5 py-3 dark:border-slate-800">
          <h2 className="text-base font-semibold">
            {job?.status === "completed"
              ? "Import complete"
              : job?.status === "failed"
                ? "Import failed"
                : "Importing…"}
          </h2>
          {job && (
            <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
              From <code className="break-all">{job.upstream_url}</code>
            </p>
          )}
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5 text-sm">
          {!job && loading && (
            <p className="text-xs text-slate-500 dark:text-slate-400">Starting job…</p>
          )}

          {job && (
            <>
              <div className="space-y-1.5">
                <div className="flex items-baseline justify-between text-xs text-slate-600 dark:text-slate-400">
                  <span>
                    <strong className="text-slate-900 dark:text-slate-100">{done}</strong> of {total} ·{" "}
                    {formatSize(job.written_bytes)}
                  </span>
                  <span className="tabular-nums">{pct}%</span>
                </div>
                <div className="h-2 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                  <div
                    className={`h-full transition-[width] duration-300 ${
                      job.status === "failed"
                        ? "bg-red-500"
                        : isTerminal
                          ? "bg-brand-500"
                          : "bg-brand-400"
                    }`}
                    style={{ width: `${pct}%` }}
                  />
                </div>
                {!isTerminal && job.current_filename && (
                  <p
                    className="truncate text-[11px] text-slate-500 dark:text-slate-400"
                    title={job.current_filename}
                  >
                    Working on <code>{job.current_filename}</code>
                  </p>
                )}
              </div>

              {job.error && (
                <div className="rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-800 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
                  {job.error}
                </div>
              )}

              {failedRows.length > 0 && (
                <div className="space-y-1">
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-red-700 dark:text-red-400">
                    Failed ({failedRows.length})
                  </h3>
                  <ul className="divide-y divide-red-100 rounded-md border border-red-200 bg-red-50/50 dark:divide-red-900 dark:border-red-900 dark:bg-red-950/30">
                    {failedRows.map((r) => (
                      <li
                        key={`${r.subdir}/${r.filename}`}
                        className="flex items-baseline justify-between gap-3 px-3 py-1.5 text-xs"
                      >
                        <code className="truncate font-mono text-slate-800 dark:text-slate-200">
                          {r.subdir}/{r.filename}
                        </code>
                        <span
                          className="shrink-0 text-red-700 dark:text-red-400"
                          title={r.error}
                        >
                          {r.error ?? "error"}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-slate-200 bg-slate-50 px-5 py-3 text-xs dark:border-slate-800 dark:bg-slate-900/80">
          <Button
            variant={isTerminal ? "primary" : "secondary"}
            size="sm"
            onClick={onClose}
          >
            {isTerminal ? "Done" : "Hide"}
          </Button>
        </div>
      </div>
    </div>
  );
}
