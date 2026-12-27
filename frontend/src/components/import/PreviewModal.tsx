import { useState } from "react";
import { Button } from "@/components/ui/Button";
import type { PreviewItem } from "@/lib/api";
import { formatSize } from "@/lib/format";

interface PreviewData {
  upstream_url: string;
  direct_requested: PreviewItem[];
  transitive_new: PreviewItem[];
  transitive_satisfied_locally: PreviewItem[];
  total_new_bytes: number;
}

export function PreviewModal({
  data,
  importing,
  error,
  onCancel,
  onConfirm,
}: {
  data: PreviewData;
  importing: boolean;
  error: Error | null;
  onCancel: () => void;
  onConfirm: (chosen: { subdir: string; filename: string }[]) => void | Promise<void>;
}) {
  // Operator can opt-out of individual transitive deps before confirming
  // — they may already have them from another channel and not want a
  // duplicate copy in this one.
  const [skip, setSkip] = useState<Set<string>>(new Set());
  const toggleSkip = (filename: string) =>
    setSkip((prev) => {
      const next = new Set(prev);
      if (next.has(filename)) next.delete(filename);
      else next.add(filename);
      return next;
    });

  const directCount = data.direct_requested.length;
  const directBytes = data.direct_requested.reduce(
    (acc, p) => acc + (p.size ?? 0), 0,
  );
  const newKept = data.transitive_new.filter((p) => !skip.has(p.filename));
  const newSkipped = data.transitive_new.length - newKept.length;
  const newBytes = newKept.reduce((acc, p) => acc + (p.size ?? 0), 0);
  const totalDownloadBytes = directBytes + newBytes;
  const localCount = data.transitive_satisfied_locally.length;

  const submit = () => {
    const chosen = [
      ...data.direct_requested,
      ...newKept,
    ].map((p) => ({ subdir: p.subdir, filename: p.filename }));
    onConfirm(chosen);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 dark:bg-black/70">
      <div className="flex max-h-[90vh] w-full max-w-3xl flex-col overflow-hidden rounded-lg bg-white shadow-xl dark:bg-slate-900 dark:shadow-black/40">
        <div className="border-b border-slate-200 px-5 py-3 dark:border-slate-800">
          <h2 className="text-base font-semibold">Confirm import</h2>
          <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
            Resolved against <code className="break-all">{data.upstream_url}</code>
          </p>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto p-5 text-sm">
          <PreviewSection
            title={`Direct picks (${directCount})`}
            description="The packages you selected. These will always be imported."
            items={data.direct_requested}
            badge="picked"
          />

          <PreviewSection
            title={`Transitive deps to import (${data.transitive_new.length})`}
            description={
              data.transitive_new.length === 0
                ? "Every dep is already in this channel — no extras to fetch."
                : "Dependencies the solver pulled in that aren't in this channel yet. Uncheck any you'd rather supply from elsewhere."
            }
            items={data.transitive_new}
            checkable
            skip={skip}
            onToggleSkip={toggleSkip}
          />

          {localCount > 0 && (
            <PreviewSection
              title={`Already in this channel (${localCount})`}
              description="The solver picked these versions; they're already imported. Skipping them automatically."
              items={data.transitive_satisfied_locally}
              muted
            />
          )}
        </div>

        <div className="space-y-2 border-t border-slate-200 bg-slate-50 px-5 py-3 text-xs dark:border-slate-800 dark:bg-slate-900/80">
          {error && (
            <div className="rounded border border-red-200 bg-red-50 px-3 py-2 text-red-800 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
              {error.message}
            </div>
          )}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="text-slate-600 dark:text-slate-400">
              <strong>{directCount + newKept.length}</strong> packages will be fetched
              {" · "}
              <strong>{formatSize(totalDownloadBytes)}</strong>
              {newSkipped > 0 && ` (${newSkipped} skipped)`}
            </div>
            <div className="flex gap-2">
              <Button
                variant="secondary"
                size="sm"
                onClick={onCancel}
                disabled={importing}
              >
                Cancel
              </Button>
              <Button
                variant="primary"
                size="sm"
                onClick={submit}
                loading={importing}
              >
                Import {directCount + newKept.length}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function PreviewSection({
  title,
  description,
  items,
  badge,
  checkable = false,
  skip,
  onToggleSkip,
  muted = false,
}: {
  title: string;
  description: string;
  items: PreviewItem[];
  badge?: string;
  checkable?: boolean;
  skip?: Set<string>;
  onToggleSkip?: (filename: string) => void;
  muted?: boolean;
}) {
  return (
    <div>
      <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
        {title}
      </h3>
      <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">{description}</p>
      {items.length > 0 && (
        <ul
          className={`mt-2 max-h-56 divide-y divide-slate-100 overflow-y-auto rounded-md border border-slate-200 dark:divide-slate-800 dark:border-slate-800 ${
            muted ? "opacity-70" : ""
          }`}
        >
          {items.map((p) => {
            const isSkipped = skip?.has(p.filename) ?? false;
            return (
              <li
                key={`${p.subdir}/${p.filename}`}
                className="flex items-center gap-3 px-3 py-1.5 text-xs"
              >
                {checkable && onToggleSkip && (
                  <input
                    type="checkbox"
                    checked={!isSkipped}
                    onChange={() => onToggleSkip(p.filename)}
                    className="cursor-pointer rounded border-slate-300 text-brand-600 focus:ring-brand-500 dark:border-slate-600 dark:bg-slate-900"
                  />
                )}
                <div className="min-w-0 flex-1">
                  <div className="font-mono text-slate-800 dark:text-slate-200">
                    {p.name} <span className="text-slate-500">·</span>{" "}
                    {p.version}{" "}
                    <span className="text-slate-500">·</span>{" "}
                    <span className="text-slate-600 dark:text-slate-400">{p.build}</span>
                  </div>
                  <div className="truncate text-[11px] text-slate-500 dark:text-slate-400" title={p.filename}>
                    {p.subdir}/{p.filename}
                  </div>
                </div>
                <span className="shrink-0 tabular-nums text-slate-500 dark:text-slate-400">
                  {p.size != null ? formatSize(p.size) : "—"}
                </span>
                {badge && (
                  <span className="shrink-0 rounded bg-brand-100 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-brand-800 dark:bg-brand-500/15 dark:text-brand-200">
                    {badge}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
