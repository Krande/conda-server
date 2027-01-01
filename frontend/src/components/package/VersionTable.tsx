import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";
import { packageDownloadUrl } from "@/lib/api";
import { formatDate, formatSize } from "@/lib/format";
import type { PackageVersion } from "@/lib/types";
import { compareAsc, type SortKey, type SortState } from "@/lib/versionSort";
import { VersionDetails } from "./VersionDetails";

/** Rows drawn at first, and added by each "Show more". */
const ROWS = 100;

function SortHeader({
  label,
  sortKey,
  sort,
  onSort,
  align = "left",
}: {
  label: string;
  sortKey: SortKey;
  sort: SortState;
  onSort: (key: SortKey) => void;
  align?: "left" | "right";
}) {
  const active = sort.key === sortKey;
  return (
    <th
      className={`px-5 py-3 font-medium ${align === "right" ? "text-right" : ""}`}
      aria-sort={active ? (sort.dir === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        onClick={() => onSort(sortKey)}
        className={`group inline-flex cursor-pointer items-center gap-1 uppercase tracking-wide transition-colors hover:text-slate-900 dark:hover:text-slate-100 ${
          active ? "text-slate-900 dark:text-slate-100" : ""
        }`}
        title={`Sort by ${label.toLowerCase()}`}
      >
        {label}
        <span
          aria-hidden
          className={`text-[9px] leading-none transition-opacity ${
            active
              ? "text-brand-700 dark:text-brand-400"
              : "text-slate-400 opacity-0 group-hover:opacity-100 dark:text-slate-500"
          }`}
        >
          {active && sort.dir === "asc" ? "▲" : "▼"}
        </span>
      </button>
    </th>
  );
}

/**
 * The files of a package, one row each. A long list is drawn in parts and can
 * be narrowed to one platform; sorting and filtering always work on all of it.
 */
export function VersionTable({
  channel,
  versions,
  sort,
  onSort,
  expanded,
  onToggle,
  canDelete,
  onDelete,
  deleting,
}: {
  channel: string;
  versions: PackageVersion[];
  sort: SortState;
  onSort: (key: SortKey) => void;
  // Which rows show their details, by subdir and filename.
  expanded: Record<string, boolean>;
  onToggle: (key: string) => void;
  canDelete: boolean;
  onDelete: (subdir: string, filename: string) => void;
  deleting: { subdir: string; filename: string } | undefined;
}) {
  const [limit, setLimit] = useState(ROWS);
  const [chosenPlatform, setChosenPlatform] = useState("");

  const sortedVersions = useMemo(() => {
    // Decorate with the server's index so ties always fall back to the
    // canonical order (build number descending, then subdir/build)
    // instead of flipping when the direction flips.
    const rows = versions.map((v, i) => ({ v, i }));
    const mul = sort.dir === "asc" ? 1 : -1;
    rows.sort((x, y) => {
      const primary = compareAsc(sort.key, x.v, y.v) * mul;
      return primary !== 0 ? primary : x.i - y.i;
    });
    return rows.map((r) => r.v);
  }, [versions, sort]);

  const countBySubdir = useMemo(() => {
    const counts = new Map<string, number>();
    for (const v of versions) counts.set(v.subdir, (counts.get(v.subdir) ?? 0) + 1);
    return counts;
  }, [versions]);
  // Deleting the last file of the chosen platform brings back all others.
  const platform = countBySubdir.has(chosenPlatform) ? chosenPlatform : "";
  const matching = platform
    ? sortedVersions.filter((v) => v.subdir === platform)
    : sortedVersions;
  const shown = matching.slice(0, limit);
  const rest = matching.length - shown.length;
  const isLong = versions.length > ROWS;

  // The rows that "Show more" adds come before the button, which may be gone
  // by then: the keyboard goes on at the first of them.
  const firstAdded = useRef<HTMLButtonElement>(null);
  const [firstAddedRow, setFirstAddedRow] = useState<number | null>(null);
  useEffect(() => {
    if (firstAddedRow !== null) firstAdded.current?.focus();
  }, [firstAddedRow]);
  const showMore = (count: number) => {
    setFirstAddedRow(shown.length);
    setLimit(shown.length + count);
  };

  return (
    <div className="space-y-3">
      {(isLong || platform) && countBySubdir.size > 1 && (
        <label className="flex items-center gap-2 text-sm text-slate-600 dark:text-slate-400">
          Platform
          <select
            value={platform}
            onChange={(e) => {
              setChosenPlatform(e.target.value);
              setLimit(ROWS);
              setFirstAddedRow(null);
            }}
            className="cursor-pointer rounded-md border border-slate-300 bg-white px-2 py-1.5 text-sm text-slate-900 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
          >
            <option value="">All ({versions.length})</option>
            {[...countBySubdir.keys()].sort().map((subdir) => (
              <option key={subdir} value={subdir}>
                {subdir} ({countBySubdir.get(subdir)})
              </option>
            ))}
          </select>
        </label>
      )}
      <Card className="overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[760px] border-collapse text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-left text-xs uppercase tracking-wide text-slate-500 dark:border-slate-800 dark:text-slate-400">
                <SortHeader label="Version" sortKey="version" sort={sort} onSort={onSort} />
                <SortHeader label="Build" sortKey="build" sort={sort} onSort={onSort} />
                <SortHeader label="Subdir" sortKey="subdir" sort={sort} onSort={onSort} />
                <SortHeader
                  label="Size"
                  sortKey="size"
                  sort={sort}
                  onSort={onSort}
                  align="right"
                />
                <SortHeader label="Added" sortKey="added" sort={sort} onSort={onSort} />
                <th className="px-5 py-3 font-medium">Download</th>
                {canDelete && <th className="px-5 py-3 text-right font-medium">Action</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
              {shown.map((v, row) => {
                const key = `${v.subdir}-${v.filename}`;
                const isOpen = !!expanded[key];
                const colSpan = canDelete ? 7 : 6;
                return (
                  <Fragment key={key}>
                    <tr
                      className={`transition-colors ${
                        isOpen
                          ? "bg-slate-50 dark:bg-slate-800/40"
                          : "hover:bg-slate-50 dark:hover:bg-slate-800/40"
                      }`}
                    >
                      <td className="px-5 py-3 align-baseline">
                        <button
                          type="button"
                          ref={row === firstAddedRow ? firstAdded : undefined}
                          onClick={() => onToggle(key)}
                          className="flex cursor-pointer items-baseline gap-2 font-mono font-medium text-slate-900 hover:text-brand-700 dark:text-slate-100 dark:hover:text-brand-400"
                          aria-expanded={isOpen}
                          aria-label={`${isOpen ? "Collapse" : "Expand"} details for ${v.version}`}
                        >
                          <span
                            aria-hidden
                            className={`inline-block text-xs text-slate-400 transition-transform dark:text-slate-500 ${
                              isOpen ? "rotate-90" : ""
                            }`}
                          >
                            ▸
                          </span>
                          {v.version}
                        </button>
                      </td>
                      <td className="px-5 py-3 align-baseline font-mono text-xs text-slate-600 dark:text-slate-400">
                        {v.build}
                      </td>
                      <td className="px-5 py-3 align-baseline text-slate-700 dark:text-slate-300">
                        {v.subdir}
                      </td>
                      <td className="px-5 py-3 align-baseline text-right tabular-nums text-slate-600 dark:text-slate-400">
                        {formatSize(v.size)}
                      </td>
                      <td
                        className="whitespace-nowrap px-5 py-3 align-baseline tabular-nums text-slate-600 dark:text-slate-400"
                        title={v.created_at ? new Date(v.created_at).toLocaleString() : undefined}
                      >
                        {formatDate(v.created_at)}
                      </td>
                      <td className="px-5 py-3 align-baseline">
                        <a
                          href={packageDownloadUrl(channel, v.subdir, v.filename)}
                          className="inline-block max-w-[260px] truncate align-bottom font-mono text-xs text-brand-700 hover:underline dark:text-brand-400"
                          title={v.filename}
                        >
                          {v.filename}
                        </a>
                      </td>
                      {canDelete && (
                        <td className="px-5 py-3 text-right align-baseline">
                          <Button
                            variant="danger"
                            size="sm"
                            onClick={() => onDelete(v.subdir, v.filename)}
                            loading={
                              deleting?.subdir === v.subdir &&
                              deleting?.filename === v.filename
                            }
                          >
                            Delete
                          </Button>
                        </td>
                      )}
                    </tr>
                    {isOpen && (
                      <tr>
                        <td colSpan={colSpan} className="p-0">
                          <VersionDetails v={v} channel={channel} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
        {(isLong || platform) && (
          <div className="flex flex-wrap items-center gap-3 border-t border-slate-200 px-5 py-2 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
            <span role="status">
              Showing {shown.length} of {matching.length}
              {platform && ` for ${platform}, ${versions.length} in total`}
            </span>
            {rest > 0 && (
              <Button variant="secondary" size="sm" onClick={() => showMore(ROWS)}>
                Show {Math.min(ROWS, rest)} more
              </Button>
            )}
            {rest > ROWS && (
              <Button variant="secondary" size="sm" onClick={() => showMore(rest)}>
                Show all {matching.length}
              </Button>
            )}
          </div>
        )}
      </Card>
    </div>
  );
}
