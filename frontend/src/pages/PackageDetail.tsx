import { Fragment, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";
import { EmptyState, ErrorState } from "@/components/ui/EmptyState";
import { PageSpinner } from "@/components/ui/Spinner";
import { InstallInstructions } from "@/components/InstallInstructions";
import { VersionDetails } from "@/components/package/VersionDetails";
import { packageDownloadUrl } from "@/lib/api";
import { formatDate, formatSize } from "@/lib/format";
import {
  useChannel,
  useDeletePackageVersion,
  usePackage,
} from "@/lib/queries";
import { compareAsc, INITIAL_DIR, type SortKey, type SortState } from "@/lib/versionSort";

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

export default function PackageDetail() {
  const { channel, name } = useParams<{ channel: string; name: string }>();
  const { data, isLoading, error } = usePackage(channel, name);
  const channelQ = useChannel(channel);
  const del = useDeletePackageVersion(channel ?? "", name ?? "");
  // Per-row expansion state. Identified by the synthetic key the rows
  // already use (subdir + filename is unique within a package).
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  // Default matches what the server already sends — newest version
  // first — so the first paint needs no reordering.
  const [sort, setSort] = useState<SortState>({ key: "version", dir: "desc" });

  const versions = data?.versions;
  const sortedVersions = useMemo(() => {
    if (!versions) return [];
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

  if (isLoading) return <PageSpinner />;
  if (error) return <ErrorState error={error} />;
  if (!data || !channel) return <EmptyState title="Package not found" />;

  const myRole = channelQ.data?.my_role;
  const canDelete =
    (myRole === "writer" || myRole === "owner" || myRole === "admin") &&
    !channelQ.data?.mirror_url;

  const toggle = (key: string) =>
    setExpanded((prev) => ({ ...prev, [key]: !prev[key] }));

  // about.json splits the prose in two: a one-line `summary` and a
  // free-form `description` that can run to a whole README. Lead with
  // whichever short one exists, and only repeat the long form below when
  // it actually says something the summary didn't.
  const lead = data.summary ?? data.description;
  const longDescription =
    data.description && data.description !== lead ? data.description : null;

  // Recipes fill in whichever of these they care about and leave the rest
  // out, so the list is built from what's actually present — a package
  // with no doc_url renders no Documentation button at all rather than a
  // disabled one or a link to nowhere.
  const metaLinks = [
    { label: "Documentation", href: data.doc_url },
    { label: "Homepage", href: data.home },
    { label: "Repository", href: data.dev_url },
  ].filter((link): link is { label: string; href: string } => Boolean(link.href));

  // Clicking the active column reverses it; clicking a new one starts
  // from that column's natural direction.
  const handleSort = (key: SortKey) =>
    setSort((prev) =>
      prev.key === key
        ? { key, dir: prev.dir === "asc" ? "desc" : "asc" }
        : { key, dir: INITIAL_DIR[key] },
    );

  const handleDelete = (subdir: string, filename: string) => {
    if (!window.confirm(`Delete ${filename}? The bytes and row go now; repodata updates after the background reindex.`)) {
      return;
    }
    del.mutate({ subdir, filename });
  };

  return (
    <div className="space-y-8">
      <div>
        <Link to={`/channels/${channel}`} className="text-sm text-brand-700 hover:underline dark:text-brand-400">
          ← Back to {channel}
        </Link>
        <h1 className="mt-2 text-2xl font-semibold tracking-tight">{data.name}</h1>
      </div>

      {lead && (
        <p className="max-w-3xl text-sm leading-relaxed text-slate-600 dark:text-slate-400">
          {lead}
        </p>
      )}

      {longDescription && (
        <p className="max-w-3xl whitespace-pre-line text-sm leading-relaxed text-slate-600 dark:text-slate-400">
          {longDescription}
        </p>
      )}

      {metaLinks.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {metaLinks.map((link) => (
            <a
              key={link.label}
              href={link.href}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex items-center gap-1.5 rounded-md border border-slate-300 bg-slate-100 px-3 py-1.5 text-sm font-medium text-slate-900 transition-colors hover:bg-slate-200 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100 dark:hover:bg-slate-700"
            >
              {link.label}
              <span aria-hidden="true">&#8599;</span>
            </a>
          ))}
        </div>
      )}

      <section>
        <h2 className="mb-3 text-lg font-semibold">Install</h2>
        <InstallInstructions channel={channel} packageName={data.name} />
      </section>

      <section>
        <h2 className="mb-3 text-lg font-semibold">
          Versions
          <span className="ml-2 text-sm font-normal text-slate-500 dark:text-slate-400">
            ({data.versions.length})
          </span>
        </h2>
        {del.error && <ErrorState error={del.error} />}
        {data.versions.length === 0 ? (
          <EmptyState title="No versions indexed yet" />
        ) : (
          <Card className="overflow-hidden">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[760px] border-collapse text-sm">
                <thead>
                  <tr className="border-b border-slate-200 text-left text-xs uppercase tracking-wide text-slate-500 dark:border-slate-800 dark:text-slate-400">
                    <SortHeader label="Version" sortKey="version" sort={sort} onSort={handleSort} />
                    <SortHeader label="Build" sortKey="build" sort={sort} onSort={handleSort} />
                    <SortHeader label="Subdir" sortKey="subdir" sort={sort} onSort={handleSort} />
                    <SortHeader
                      label="Size"
                      sortKey="size"
                      sort={sort}
                      onSort={handleSort}
                      align="right"
                    />
                    <SortHeader label="Added" sortKey="added" sort={sort} onSort={handleSort} />
                    <th className="px-5 py-3 font-medium">Download</th>
                    {canDelete && <th className="px-5 py-3 text-right font-medium">Action</th>}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                  {sortedVersions.map((v) => {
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
                              onClick={() => toggle(key)}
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
                                onClick={() => handleDelete(v.subdir, v.filename)}
                                loading={
                                  del.isPending &&
                                  del.variables?.subdir === v.subdir &&
                                  del.variables?.filename === v.filename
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
          </Card>
        )}
      </section>
    </div>
  );
}
