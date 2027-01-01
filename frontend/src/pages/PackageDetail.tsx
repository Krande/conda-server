import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { EmptyState, ErrorState } from "@/components/ui/EmptyState";
import { PageSpinner } from "@/components/ui/Spinner";
import { InstallInstructions } from "@/components/InstallInstructions";
import { VersionTable } from "@/components/package/VersionTable";
import {
  useChannel,
  useDeletePackageVersion,
  usePackage,
} from "@/lib/queries";
import { INITIAL_DIR, type SortKey, type SortState } from "@/lib/versionSort";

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
          <VersionTable
            // Another package starts anew: its first rows, all platforms.
            key={`${channel}/${data.name}`}
            channel={channel}
            versions={data.versions}
            sort={sort}
            onSort={handleSort}
            expanded={expanded}
            onToggle={toggle}
            canDelete={canDelete}
            onDelete={handleDelete}
            deleting={del.isPending ? del.variables : undefined}
          />
        )}
      </section>
    </div>
  );
}
