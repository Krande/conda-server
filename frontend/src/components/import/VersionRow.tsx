import { formatSize } from "@/lib/format";
import type { UpstreamVersion } from "@/lib/types";

export function VersionRow({
  v,
  picked,
  onToggle,
}: {
  v: UpstreamVersion;
  picked: boolean;
  onToggle: () => void;
}) {
  return (
    <label
      className={`flex cursor-pointer items-center gap-3 px-3 py-2 text-xs hover:bg-slate-50 dark:hover:bg-slate-800/60 ${
        v.in_target_channel ? "opacity-60" : ""
      }`}
    >
      <input
        type="checkbox"
        checked={picked}
        disabled={v.in_target_channel}
        onChange={onToggle}
        className="cursor-pointer rounded border-slate-300 text-brand-600 focus:ring-brand-500 disabled:cursor-not-allowed dark:border-slate-600 dark:bg-slate-900"
      />
      <span className="min-w-0 flex-1">
        <span className="block font-mono text-slate-800 dark:text-slate-200">
          {v.version} <span className="text-slate-500 dark:text-slate-500">·</span>{" "}
          <span className="text-slate-600 dark:text-slate-400">{v.build}</span>
        </span>
        <span className="block truncate text-[11px] text-slate-500 dark:text-slate-400" title={v.filename}>
          {v.filename}
        </span>
      </span>
      <span className="shrink-0 tabular-nums text-slate-500 dark:text-slate-400">
        {formatSize(v.size)}
      </span>
      {v.in_target_channel && (
        <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-slate-600 dark:bg-slate-800 dark:text-slate-400">
          already here
        </span>
      )}
    </label>
  );
}
