import { useRef, useState } from "react";
import { Button } from "./ui/Button";
import { Card, CardBody, CardHeader } from "./ui/Card";
import { ApiError, type UploadProgress } from "@/lib/http";
import { useUploadPackages } from "@/lib/queries";
import type { Channel } from "@/lib/types";

/**
 * Multi-file uploader for a non-mirror channel, for those who may write to
 * it. Sends every selected file under the same ``files`` form field; the
 * backend extracts each archive's subdir via rattler and files them into
 * storage accordingly — the user doesn't pick a subdir.
 *
 * Progress is aggregate across the whole request (XHR only exposes a
 * single ProgressEvent stream per upload). Per-file outcomes come back in
 * the JSON response and render as a status list below the dropzone.
 *
 * Leaving the page doesn't stop an upload; its outcome is then not shown.
 */
export function UploadPackageCard({ channel }: { channel: Channel }) {
  const [files, setFiles] = useState<File[]>([]);
  const [dragging, setDragging] = useState(false);
  const [progress, setProgress] = useState<UploadProgress>({ loaded: 0, total: 0 });
  const upload = useUploadPackages(channel.name);
  const uploading = upload.isPending;
  const inputRef = useRef<HTMLInputElement>(null);

  const canWrite =
    channel.my_role === "writer" ||
    channel.my_role === "owner" ||
    channel.my_role === "admin";
  if (!canWrite || channel.mirror_url) return null;

  const reset = () => {
    setFiles([]);
    upload.reset();
    if (inputRef.current) inputRef.current.value = "";
  };

  const addFiles = (incoming: FileList | File[] | null) => {
    // A drop still arrives while the file input is disabled.
    if (!incoming || uploading) return;
    const arr = Array.from(incoming);
    // One file per name. The last one chosen counts: its content may have
    // changed since.
    setFiles((prev) => [
      ...new Map([...prev, ...arr].map((f) => [f.name, f])).values(),
    ]);
    upload.reset();
  };

  const removeFile = (name: string) => {
    setFiles((prev) => prev.filter((f) => f.name !== name));
  };

  const totalBytes = files.reduce((acc, f) => acc + f.size, 0);

  const start = () => {
    if (files.length === 0) return;
    setProgress({ loaded: 0, total: totalBytes });
    upload.mutate({ files, onProgress: setProgress });
  };

  const results = upload.data;
  const message = upload.error
    ? upload.error instanceof ApiError
      ? `${upload.error.status}: ${upload.error.detail}`
      : upload.error.message
    : results && !results.some((r) => r.status === "stored")
      ? "All uploads failed."
      : undefined;

  const pct = progress.total > 0 ? Math.min(100, Math.round((progress.loaded / progress.total) * 100)) : 0;

  return (
    <Card>
      <CardHeader>
        <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Upload packages</h2>
        <p className="mt-0.5 text-xs text-slate-600 dark:text-slate-400">
          For writers, owners and admins. Drop one or more <code>.conda</code> /{" "}
          <code>.tar.bz2</code> files — the subdir is read from each archive&apos;s{" "}
          <code>info/index.json</code>. Stored packages are listed right away.
        </p>
      </CardHeader>
      <CardBody className="space-y-4">
        <label
          onDragEnter={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            addFiles(e.dataTransfer.files);
          }}
          className={`flex cursor-pointer flex-col items-center justify-center rounded-lg border-2 border-dashed p-6 text-center text-sm transition ${
            dragging
              ? "border-brand-500 bg-brand-50 text-brand-900 dark:border-brand-400 dark:bg-brand-500/10 dark:text-brand-200"
              : "border-slate-300 bg-slate-50 text-slate-600 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-900/40 dark:text-slate-400 dark:hover:border-slate-600"
          }`}
        >
          <input
            ref={inputRef}
            type="file"
            multiple
            disabled={uploading}
            accept=".conda,.tar.bz2"
            className="hidden"
            onChange={(e) => {
              addFiles(e.target.files);
              // Otherwise choosing the same file again raises no event.
              e.target.value = "";
            }}
          />
          <span className="font-medium">Drop packages here</span>
          <span className="mt-1 text-xs">or click to choose files</span>
        </label>

        {files.length > 0 && (
          <div className="space-y-1 rounded-md border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/40">
            {files.map((f) => (
              <div
                key={f.name}
                className="flex items-center justify-between gap-3 px-3 py-1.5 text-xs"
              >
                <span className="truncate font-mono text-slate-800 dark:text-slate-200">{f.name}</span>
                <span className="shrink-0 text-slate-500 dark:text-slate-400">
                  {(f.size / (1024 * 1024)).toFixed(2)} MB
                </span>
                <button
                  type="button"
                  onClick={() => removeFile(f.name)}
                  disabled={uploading}
                  className="shrink-0 cursor-pointer text-slate-400 hover:text-red-600 disabled:cursor-not-allowed disabled:opacity-40 dark:text-slate-500 dark:hover:text-red-400"
                  aria-label={`Remove ${f.name}`}
                >
                  ✕
                </button>
              </div>
            ))}
            <div className="border-t border-slate-100 px-3 py-1.5 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {files.length} file{files.length === 1 ? "" : "s"} · {(totalBytes / (1024 * 1024)).toFixed(2)} MB
            </div>
          </div>
        )}

        <div className="flex gap-2">
          <Button
            variant="primary"
            disabled={files.length === 0 || uploading}
            loading={uploading}
            onClick={start}
          >
            Upload {files.length > 0 ? `(${files.length})` : ""}
          </Button>
          {(files.length > 0 || !upload.isIdle) && (
            <Button
              variant="secondary"
              onClick={reset}
              disabled={uploading}
            >
              Clear
            </Button>
          )}
        </div>

        {uploading && (
          <div>
            <div className="h-2 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
              <div
                className="h-full bg-brand-500 transition-all"
                style={{ width: `${pct}%` }}
              />
            </div>
            <div className="mt-1 text-xs text-slate-600 dark:text-slate-400">
              {pct}% — {(progress.loaded / (1024 * 1024)).toFixed(1)} / {(progress.total / (1024 * 1024)).toFixed(1)} MB
            </div>
          </div>
        )}

        {results && (
          <div className="divide-y divide-slate-100 rounded-md border border-slate-200 dark:divide-slate-800 dark:border-slate-800">
            {results.map((r) => (
              <div key={r.filename} className="flex items-start justify-between gap-3 px-3 py-2 text-xs">
                <div className="min-w-0">
                  <div className="truncate font-mono text-slate-800 dark:text-slate-200">{r.filename}</div>
                  {r.status === "stored" ? (
                    <div className="text-slate-500 dark:text-slate-400">
                      → <code>{r.subdir}</code> · {r.name} {r.version}
                    </div>
                  ) : (
                    <div className="text-red-700 dark:text-red-400">{r.error ?? "The server gave no reason."}</div>
                  )}
                </div>
                <span
                  className={
                    r.status === "stored"
                      ? "shrink-0 rounded bg-brand-100 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-brand-800 dark:bg-brand-500/15 dark:text-brand-200"
                      : "shrink-0 rounded bg-red-100 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-red-800 dark:bg-red-500/15 dark:text-red-300"
                  }
                >
                  {r.status ?? "error"}
                </span>
              </div>
            ))}
          </div>
        )}

        {message && (
          <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
            {message}
          </div>
        )}
      </CardBody>
    </Card>
  );
}
