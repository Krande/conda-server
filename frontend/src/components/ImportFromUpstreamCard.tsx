import { useState } from "react";
import { Button } from "./ui/Button";
import { Card, CardBody, CardHeader } from "./ui/Card";
import { ErrorState } from "./ui/EmptyState";
import { Input } from "./ui/Input";
import { ImportJobProgressModal } from "./import/ImportJobProgressModal";
import { PreviewModal } from "./import/PreviewModal";
import { VersionRow } from "./import/VersionRow";
import { useQueryClient } from "@tanstack/react-query";
import {
  queryKeys,
  useImportFromUpstream,
  useImportJob,
  useImportPreview,
  useUpstreamSearch,
  useUpstreamVersions,
} from "@/lib/queries";
import { formatSize } from "@/lib/format";
import { useDebounced } from "@/lib/useDebounced";
import type { Channel } from "@/lib/types";

const SUBDIRS = [
  "noarch",
  "linux-64",
  "linux-aarch64",
  "linux-ppc64le",
  "osx-64",
  "osx-arm64",
  "win-64",
] as const;

type Subdir = (typeof SUBDIRS)[number];

// Platforms that can serve as target environments for noarch deps.
// Excludes noarch itself — that doesn't carry platform-specific builds.
const TARGET_PLATFORMS: Subdir[] = SUBDIRS.filter((s) => s !== "noarch");

const DEFAULT_UPSTREAM = "https://conda.anaconda.org/conda-forge";

/**
 * Curated import: search an upstream channel by package name, pick
 * specific versions, fetch them server-side, store them in this
 * channel. Each imported file's PackageVersion row records its
 * upstream URL via the imported_from column.
 *
 * Hidden for mirror channels — those proxy upstream wholesale and
 * don't need a separate curation surface — and for callers without
 * writer+ access on the channel.
 */
export function ImportFromUpstreamCard({ channel }: { channel: Channel }) {
  const canWrite =
    channel.my_role === "writer" ||
    channel.my_role === "owner" ||
    channel.my_role === "admin";

  const [url, setUrl] = useState(DEFAULT_UPSTREAM);
  const [subdir, setSubdir] = useState<Subdir>("linux-64");
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounced(search, 300);
  const [pickedName, setPickedName] = useState<string | null>(null);
  const [pickedFiles, setPickedFiles] = useState<Set<string>>(new Set());
  // Extra platforms whose repodata the solver should pull in to find
  // transitive deps for noarch picks. Defaults to linux-64 (the most
  // common server target). Only exposed in the UI when the selection
  // includes a noarch package.
  const [targetPlatforms, setTargetPlatforms] = useState<Set<Subdir>>(
    () => new Set<Subdir>(["linux-64"]),
  );

  const searchQ = useUpstreamSearch(url, subdir, debouncedSearch);
  const versionsQ = useUpstreamVersions(
    url,
    subdir,
    pickedName ?? "",
    channel.name,
    !!pickedName,
  );
  const importer = useImportFromUpstream(channel.name);
  const preview = useImportPreview(channel.name);
  const [previewOpen, setPreviewOpen] = useState(false);
  // Active job — drives the polling progress modal until the job lands
  // in a terminal state (completed | failed). Cleared by the modal's
  // "Done" button so the user can start another import.
  const [activeJobId, setActiveJobId] = useState<number | null>(null);
  const jobQ = useImportJob(channel.name, activeJobId);
  const qc = useQueryClient();

  if (!canWrite || channel.mirror_url) return null;

  const togglePicked = (filename: string) => {
    setPickedFiles((prev) => {
      const next = new Set(prev);
      if (next.has(filename)) next.delete(filename);
      else next.add(filename);
      return next;
    });
  };

  const totalPickedBytes = (versionsQ.data?.versions ?? [])
    .filter((v) => pickedFiles.has(v.filename))
    .reduce((acc, v) => acc + (v.size ?? 0), 0);

  const pickedHasNoarch = (versionsQ.data?.versions ?? []).some(
    (v) => pickedFiles.has(v.filename) && v.subdir === "noarch",
  );

  const buildSelectionPayload = () => {
    const versions = versionsQ.data?.versions ?? [];
    return versions
      .filter((v) => pickedFiles.has(v.filename))
      .map((v) => ({ subdir: v.subdir, filename: v.filename }));
  };

  const toggleTargetPlatform = (p: Subdir) => {
    setTargetPlatforms((prev) => {
      const next = new Set(prev);
      if (next.has(p)) next.delete(p);
      else next.add(p);
      return next;
    });
  };

  const handleStartImport = async () => {
    if (!pickedName || pickedFiles.size === 0) return;
    const packages = buildSelectionPayload();
    await preview.mutateAsync({
      upstream_url: url.trim().replace(/\/$/, ""),
      packages,
      // Only meaningful for noarch picks — the backend will already
      // load the repodata for each picked package's own subdir.
      target_platforms: pickedHasNoarch ? Array.from(targetPlatforms) : [],
    });
    setPreviewOpen(true);
  };

  const handleConfirmImport = async (chosen: { subdir: string; filename: string }[]) => {
    const res = await importer.mutateAsync({
      upstream_url: url.trim().replace(/\/$/, ""),
      packages: chosen,
    });
    setActiveJobId(res.job_id);
    setPreviewOpen(false);
    setPickedFiles(new Set());
    preview.reset();
  };

  const handleCloseJob = () => {
    setActiveJobId(null);
    importer.reset();
    versionsQ.refetch();
    qc.invalidateQueries({ queryKey: queryKeys.packages(channel.name) });
  };

  const handleCancelPreview = () => {
    setPreviewOpen(false);
    preview.reset();
  };

  return (
    <Card>
      <CardHeader>
        <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Import from upstream</h2>
        <p className="mt-0.5 text-xs text-slate-600 dark:text-slate-400">
          Pick specific package versions from another conda channel and pull
          them into <code>{channel.name}</code>. Server fetches the bytes once;
          dependencies are <strong>not</strong> auto-resolved (Phase 1) — you'll
          need to import them too if your other channels don't already supply
          them.
        </p>
      </CardHeader>
      <CardBody className="space-y-4">
        {/* Upstream config */}
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_140px]">
          <label className="block">
            <span className="mb-1 block text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Upstream URL
            </span>
            <Input
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder={DEFAULT_UPSTREAM}
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Subdir
            </span>
            <select
              value={subdir}
              onChange={(e) => {
                setSubdir(e.target.value as Subdir);
                setPickedName(null);
                setPickedFiles(new Set());
              }}
              className="block w-full cursor-pointer rounded-md border border-slate-300 bg-white px-2 py-1.5 text-sm text-slate-900 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            >
              {SUBDIRS.map((s) => (
                <option key={s} value={s}>{s}</option>
              ))}
            </select>
          </label>
        </div>

        {/* Search */}
        <Input
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            setPickedName(null);
            setPickedFiles(new Set());
          }}
          placeholder="Search package name (min 2 chars)…"
        />

        {searchQ.error && <ErrorState error={searchQ.error} />}

        {searchQ.data && debouncedSearch.length >= 2 && (
          <div className="rounded-md border border-slate-200 dark:border-slate-800">
            <div className="border-b border-slate-100 px-3 py-1.5 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {searchQ.data.matched === 0
                ? "No matches."
                : `${searchQ.data.matched} match${searchQ.data.matched === 1 ? "" : "es"}` +
                  (searchQ.data.truncated
                    ? ` (showing first ${searchQ.data.packages.length} — refine to narrow)`
                    : "")}
            </div>
            <ul className="max-h-48 divide-y divide-slate-100 overflow-y-auto dark:divide-slate-800">
              {searchQ.data.packages.map((p) => (
                <li key={p.name}>
                  <button
                    type="button"
                    onClick={() => {
                      setPickedName(p.name);
                      setPickedFiles(new Set());
                    }}
                    className={`flex w-full cursor-pointer items-center justify-between gap-3 px-3 py-1.5 text-left text-xs hover:bg-slate-50 dark:hover:bg-slate-800/60 ${
                      pickedName === p.name ? "bg-brand-50 dark:bg-brand-500/15" : ""
                    }`}
                  >
                    <span className="font-mono text-slate-900 dark:text-slate-100">{p.name}</span>
                    {p.in_channels.length > 0 && (
                      <span className="shrink-0 rounded bg-brand-100 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-brand-800 dark:bg-brand-500/15 dark:text-brand-200">
                        in {p.in_channels.join(", ")}
                      </span>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}

        {versionsQ.error && <ErrorState error={versionsQ.error} />}

        {pickedName && versionsQ.data && (
          <div className="space-y-2 rounded-md border border-slate-200 p-3 dark:border-slate-800">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                Versions of <code className="font-mono text-slate-700 dark:text-slate-300">{pickedName}</code>
              </h3>
              <span className="text-xs text-slate-500 dark:text-slate-400">
                {versionsQ.data.versions.length} entries
                {versionsQ.data.truncated && " (truncated)"}
              </span>
            </div>
            <div className="max-h-72 divide-y divide-slate-100 overflow-y-auto dark:divide-slate-800">
              {versionsQ.data.versions.map((v) => (
                <VersionRow
                  key={v.filename}
                  v={v}
                  picked={pickedFiles.has(v.filename)}
                  onToggle={() => togglePicked(v.filename)}
                />
              ))}
            </div>
          </div>
        )}

        {pickedFiles.size > 0 && pickedHasNoarch && (
          <div className="space-y-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs dark:border-amber-900/60 dark:bg-amber-950/20">
            <div>
              <strong className="text-amber-900 dark:text-amber-200">noarch deps need a target platform.</strong>{" "}
              <span className="text-amber-800 dark:text-amber-300">
                Pick which platforms' transitive deps to resolve and import.
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {TARGET_PLATFORMS.map((p) => {
                const on = targetPlatforms.has(p);
                return (
                  <button
                    key={p}
                    type="button"
                    onClick={() => toggleTargetPlatform(p)}
                    className={`cursor-pointer rounded-full border px-2.5 py-0.5 font-mono text-[11px] ${
                      on
                        ? "border-amber-400 bg-amber-200 text-amber-900 dark:border-amber-700 dark:bg-amber-500/20 dark:text-amber-200"
                        : "border-slate-300 bg-white text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-400 dark:hover:bg-slate-800"
                    }`}
                  >
                    {p}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {pickedFiles.size > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-brand-200 bg-brand-50 px-3 py-2 text-xs dark:border-brand-700/60 dark:bg-brand-500/10">
            <span className="text-brand-900 dark:text-brand-200">
              <strong>{pickedFiles.size}</strong> selected · {formatSize(totalPickedBytes)} total
            </span>
            <div className="flex gap-2">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => setPickedFiles(new Set())}
                disabled={importer.isPending}
              >
                Clear
              </Button>
              <Button
                variant="primary"
                size="sm"
                onClick={handleStartImport}
                loading={preview.isPending || importer.isPending}
                disabled={pickedHasNoarch && targetPlatforms.size === 0}
              >
                Import {pickedFiles.size}…
              </Button>
            </div>
          </div>
        )}

        {preview.error && <ErrorState error={preview.error} />}
        {importer.error && <ErrorState error={importer.error} />}

        {previewOpen && preview.data && (
          <PreviewModal
            data={preview.data}
            importing={importer.isPending}
            error={importer.error}
            onCancel={handleCancelPreview}
            onConfirm={handleConfirmImport}
          />
        )}

        {activeJobId !== null && (
          <ImportJobProgressModal
            job={jobQ.data ?? null}
            loading={jobQ.isLoading}
            onClose={handleCloseJob}
          />
        )}
      </CardBody>
    </Card>
  );
}
