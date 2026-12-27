import { useState } from "react";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { packageDownloadUrl, type StorageBackend } from "@/lib/api";
import type { CondaFileEntry, CondaFilesResult } from "@/lib/condaFiles";
import { formatSize } from "@/lib/format";
import { useAbout } from "@/lib/queries";
import type { PackageVersion } from "@/lib/types";

type FilesPhase = "idle" | "loading" | "ready" | "error";

interface FilesState {
  phase: FilesPhase;
  result?: CondaFilesResult;
  error?: string;
  // True when the failure was a browser-level fetch error (network or,
  // most often, a cross-origin storage response blocked for want of a
  // CORS rule). Drives the actionable CORS hint below.
  networkError?: boolean;
}

export function FilesSection({ channel, v }: { channel: string; v: PackageVersion }) {
  const [state, setState] = useState<FilesState>({ phase: "idle" });
  const [filter, setFilter] = useState("");
  // Only fetch /about once we've actually hit an error — the backend
  // type only matters for tailoring the CORS hint, and the result is
  // cached (shared with the About page) so a retry costs nothing.
  const about = useAbout(state.phase === "error");
  const storageBackend = about.data?.storage_backend;

  // .tar.bz2 needs a different decompressor than zstd and the client-side
  // parser would bloat for a deprecated format. Hide the action there and
  // direct users back to the filename if they want to pull bytes.
  if (!v.filename.endsWith(".conda")) {
    return null;
  }

  const load = async () => {
    setState({ phase: "loading" });
    try {
      const mod = await import("@/lib/condaFiles");
      const url = packageDownloadUrl(channel, v.subdir, v.filename);
      const result = await mod.listCondaFiles(url);
      setState({ phase: "ready", result });
    } catch (err) {
      // Duck-typed rather than instanceof CondaFilesFetchError so we don't
      // pull the (lazy) condaFiles module into this error path, and so it
      // survives the dynamic-import boundary. Matches isNetworkFetchError
      // in condaFiles.ts.
      const networkError =
        typeof err === "object" &&
        err !== null &&
        (err as { kind?: unknown }).kind === "network";
      setState({
        phase: "error",
        error: err instanceof Error ? err.message : String(err),
        networkError,
      });
    }
  };

  const files = state.result?.files ?? [];
  const filtered = filter
    ? files.filter((f) => f.path.toLowerCase().includes(filter.toLowerCase()))
    : files;

  return (
    <div className="mt-4 border-t border-slate-200 pt-4 dark:border-slate-800">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          Files
        </h3>
        {state.phase === "idle" && (
          <Button variant="secondary" size="sm" onClick={load}>
            Show files
          </Button>
        )}
        {state.phase === "loading" && (
          <span className="text-xs text-slate-500 dark:text-slate-400">Fetching + unpacking…</span>
        )}
        {state.phase === "ready" && state.result && (
          <>
            <span className="text-xs text-slate-500 dark:text-slate-400">
              {state.result.files.length} entries ·{" "}
              {(state.result.totalBytes / (1024 * 1024)).toFixed(1)} MB downloaded
            </span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setState({ phase: "idle" });
                setFilter("");
              }}
            >
              Hide
            </Button>
          </>
        )}
      </div>

      {state.phase === "ready" && state.result && (
        <div className="mt-3 space-y-4">
          {state.result.runExports && (
            <RunExportsPanel exports={state.result.runExports} />
          )}
          <div>
            <h4 className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Paths ({state.result.files.length})
            </h4>
            <Input
              placeholder="Filter paths…"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              className="text-xs"
            />
            <div className="mt-2 max-h-96 overflow-y-auto rounded-md border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
              {filtered.length === 0 ? (
                <div className="px-3 py-4 text-center text-xs text-slate-500 dark:text-slate-400">
                  No paths match the filter.
                </div>
              ) : (
                <ul className="divide-y divide-slate-100 dark:divide-slate-800">
                  {filtered.map((f) => (
                    <FileRow key={f.path} f={f} />
                  ))}
                </ul>
              )}
            </div>
          </div>
        </div>
      )}

      {state.phase === "error" && (
        <FilesError
          message={state.error ?? "Unknown error"}
          networkError={!!state.networkError}
          backend={storageBackend}
          onRetry={load}
        />
      )}

      {state.phase === "idle" && (
        <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          Downloads and unpacks the <code>info/paths.json</code> manifest from
          the archive in your browser — the server isn't involved in the parse.
          Expect a few seconds for a ~100 MB package.
        </p>
      )}
    </div>
  );
}

// Deep-link into the operator docs' CORS troubleshooting section. Points
// at the canonical OSS repo (generic — no deployment-specific host).
const CORS_DOCS_URL =
  "https://github.com/Krande/conda-server/blob/main/docs/deploying.md#troubleshooting-browser-file-listing-cors";

/** Per-backend, one-line remedy for a blocked cross-origin storage fetch.
 *  Returns null when CORS can't be the cause (local backend serves the
 *  bytes same-origin) so the caller falls back to a plain network hint. */
function corsRemedy(backend: StorageBackend | undefined, origin: string): string | null {
  switch (backend) {
    case "local":
      // Local backend streams through the app itself — same origin, so a
      // failure here is a genuine network/server problem, not CORS.
      return null;
    case "s3":
      return `The storage backend is S3-compatible. Add a bucket CORS rule allowing GET/HEAD from ${origin} (PutBucketCors, e.g. \`aws s3api put-bucket-cors\`).`;
    case "azure":
      return `The storage backend is Azure Blob. Add an account-level CORS rule allowing GET/HEAD from ${origin} (e.g. \`az storage cors add --services b --methods GET HEAD --origins ${origin}\`).`;
    case "gcs":
      return `The storage backend is Google Cloud Storage. Set a bucket CORS rule allowing GET/HEAD from ${origin} (e.g. \`gcloud storage buckets update --cors-file\`).`;
    default:
      // Backend unknown (e.g. /about hasn't loaded) — stay storage-agnostic.
      return `If the server uses cloud object storage (S3 / Azure Blob / GCS), its bucket/account may need a CORS rule allowing this origin (${origin}).`;
  }
}

function FilesError({
  message,
  networkError,
  backend,
  onRetry,
}: {
  message: string;
  networkError: boolean;
  backend: StorageBackend | undefined;
  onRetry: () => void;
}) {
  const origin = typeof window !== "undefined" ? window.location.origin : "this site's origin";
  const remedy = networkError ? corsRemedy(backend, origin) : null;

  // A plain HTTP/parse error, or a local-backend network blip: show the
  // raw message, nothing to hint at.
  if (!networkError || remedy === null) {
    return (
      <div className="mt-3 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
        {networkError
          ? "Couldn't load files — the request to the server failed. Check your connection and retry."
          : message}
        {networkError && (
          <button
            type="button"
            onClick={onRetry}
            className="ml-2 underline hover:no-underline"
          >
            Retry
          </button>
        )}
      </div>
    );
  }

  return (
    <div className="mt-3 space-y-1.5 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
      <p className="font-medium">Couldn't load files — the download was blocked by the browser.</p>
      <p>
        The file list is unpacked in your browser, so it fetches the package
        directly from the server's object storage. That fetch failed the way a
        missing CORS rule looks (browsers hide the exact reason). {remedy}
      </p>
      <p>
        See the{" "}
        <a
          href={CORS_DOCS_URL}
          target="_blank"
          rel="noreferrer"
          className="font-medium underline hover:no-underline"
        >
          CORS troubleshooting docs ↗
        </a>{" "}
        for per-backend steps, then{" "}
        <button type="button" onClick={onRetry} className="underline hover:no-underline">
          retry
        </button>
        .
      </p>
      <p className="text-amber-700/80 dark:text-amber-300/70">
        <span className="font-mono">{message}</span>
      </p>
    </div>
  );
}

function FileRow({ f }: { f: CondaFileEntry }) {
  return (
    <li className="flex items-baseline justify-between gap-3 px-3 py-1.5 text-xs">
      <code className="truncate font-mono text-slate-800 dark:text-slate-200" title={f.path}>
        {f.path}
      </code>
      <span className="shrink-0 tabular-nums text-slate-500 dark:text-slate-400">
        {f.size != null ? formatSize(f.size) : "—"}
      </span>
    </li>
  );
}

function RunExportsPanel({ exports }: { exports: NonNullable<CondaFilesResult["runExports"]> }) {
  const groups: Array<[string, string[], string]> = [
    ["weak", exports.weak, "Baked into downstream run deps on build-time use."],
    ["strong", exports.strong, "Baked into downstream run deps on runtime use too."],
    [
      "weak_constrains",
      exports.weakConstrains,
      "Added to downstream constrains (soft pins) on build-time use.",
    ],
    [
      "strong_constrains",
      exports.strongConstrains,
      "Added to downstream constrains on runtime use too.",
    ],
    ["noarch", exports.noarch, "Applied only to noarch consumers."],
  ];
  const anyNonEmpty = groups.some(([, items]) => items.length > 0);
  if (!anyNonEmpty) {
    return null;
  }
  return (
    <div>
      <h4 className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
        Run exports
      </h4>
      <p className="mb-2 text-[11px] text-slate-500 dark:text-slate-400">
        Recipe-level pins propagated to packages that depend on this one at
        build- or runtime. Parsed locally from <code>info/run_exports.json</code>.
      </p>
      <div className="space-y-2 rounded-md border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900">
        {groups.map(([label, items, explainer]) =>
          items.length === 0 ? null : (
            <div key={label}>
              <div className="flex flex-wrap items-baseline gap-2">
                <span className="font-mono text-[11px] font-semibold text-brand-800 dark:text-brand-300">
                  {label}:
                </span>
                <span className="text-[11px] text-slate-500 dark:text-slate-400">{explainer}</span>
              </div>
              <ul className="mt-1 space-y-0.5 pl-4">
                {items.map((spec) => (
                  <li key={spec} className="font-mono text-[11px] text-slate-800 dark:text-slate-200">
                    - {spec}
                  </li>
                ))}
              </ul>
            </div>
          ),
        )}
      </div>
    </div>
  );
}
