import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { JobStatusError } from "./JobStatusError";
import { Button } from "./ui/Button";
import { Card, CardBody, CardHeader } from "./ui/Card";
import { ErrorState } from "./ui/EmptyState";
import { Input } from "./ui/Input";
import type { MaintenanceJob } from "@/lib/api";
import { NO_REASON, jobOutcome, type JobOutcome } from "@/lib/jobs";
import {
  useBackfillAbout,
  useBackfillJob,
  useDeleteChannel,
  useReindexChannel,
  useSetMirrorRetention,
} from "@/lib/queries";
import type { Channel } from "@/lib/types";

/**
 * Card shown on the ChannelDetail page for owners + server-admins.
 * Writers can upload via the upload card but need owner+ to trigger a
 * manual reindex or delete the channel entirely. A mirror offers
 * its retention in place of the reindex and the backfill.
 */
export function ChannelAdminCard({ channel }: { channel: Channel }) {
  const reindex = useReindexChannel();
  const del = useDeleteChannel();
  const navigate = useNavigate();

  const [confirmName, setConfirmName] = useState("");
  const [reindexTriggered, setReindexTriggered] = useState(false);

  const canManage = channel.my_role === "owner" || channel.my_role === "admin";
  if (!canManage) return null;

  const mirror = Boolean(channel.mirror_url);

  const handleReindex = async () => {
    setReindexTriggered(false);
    await reindex.mutateAsync(channel.name);
    setReindexTriggered(true);
    setTimeout(() => setReindexTriggered(false), 5000);
  };

  const handleDelete = async () => {
    await del.mutateAsync(channel.name);
    navigate("/channels", { replace: true });
  };

  return (
    <Card className="border-amber-200 bg-amber-50/40 dark:border-amber-900/60 dark:bg-amber-950/20">
      <CardHeader>
        <h2 className="text-sm font-semibold text-amber-900 dark:text-amber-200">Admin actions</h2>
      </CardHeader>
      <CardBody className="space-y-5">
        {/* A mirror's index is its upstream's; the server refuses to rebuild it. */}
        {!mirror && (
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-4">
              <div>
                <div className="text-sm font-medium text-slate-900 dark:text-slate-100">Reindex</div>
                <p className="text-xs text-slate-600 dark:text-slate-400">
                  Scan object storage and regenerate <code>repodata.json</code>. Runs in the background.
                </p>
              </div>
              <Button variant="secondary" onClick={handleReindex} loading={reindex.isPending}>
                Reindex
              </Button>
            </div>
            {reindexTriggered && (
              <div className="rounded border border-brand-300 bg-brand-50 px-3 py-2 text-xs text-brand-900 dark:border-brand-700/60 dark:bg-brand-500/10 dark:text-brand-200">
                Reindex queued. Check the server logs or refresh package list to see progress.
              </div>
            )}
            {reindex.error && <ErrorState error={reindex.error} />}
          </div>
        )}

        {mirror && <MirrorRetentionSection channel={channel} />}

        <BackfillAboutSection channelName={channel.name} mirror={mirror} />

        <div className="space-y-2 border-t border-amber-200 pt-4 dark:border-amber-900/60">
          <div>
            <div className="text-sm font-medium text-red-800 dark:text-red-300">Delete channel</div>
            <p className="text-xs text-slate-600 dark:text-slate-400">
              Removes the <code>{channel.name}</code> row, all package metadata,
              and the channel&apos;s object-storage blobs (wiped in the background).
            </p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            <Input
              placeholder={`Type "${channel.name}" to confirm`}
              value={confirmName}
              onChange={(e) => setConfirmName(e.target.value)}
              className="sm:max-w-xs"
            />
            <Button
              variant="danger"
              disabled={confirmName !== channel.name}
              loading={del.isPending}
              onClick={handleDelete}
            >
              Delete channel
            </Button>
          </div>
          {del.error && <ErrorState error={del.error} />}
        </div>
      </CardBody>
    </Card>
  );
}

/**
 * Fills in documentation / homepage / repository links for versions
 * that were indexed before the server read `info/about.json`.
 *
 * Unlike the reindex button next to it, this one reports real progress:
 * the work is one object-storage download per version, so it can run
 * for minutes and a fire-and-forget "queued, check the logs" would be
 * useless. A run is capped server-side, and says so when it stops at
 * that cap rather than pretending to be finished — pressing the button
 * again picks up where it left off, because every version it inspects
 * is stamped as inspected.
 */
function BackfillAboutSection({
  channelName,
  mirror,
}: {
  channelName: string;
  mirror: boolean;
}) {
  const start = useBackfillAbout();
  const [jobId, setJobId] = useState<number | null>(null);
  const query = useBackfillJob(channelName, jobId);
  const { job, asksAgain } = query;

  // Mirror channels proxy an upstream and never store version rows, so
  // there is nothing local to read metadata out of.
  if (mirror) return null;

  // Once the status is refused, a new start is the way to go on: the server
  // itself refuses a second one while the first runs.
  const running = job !== null && jobOutcome(job) === "running" && asksAgain;
  const upToDate = start.data?.status === "up-to-date";

  const handleStart = async () => {
    const res = await start.mutateAsync(channelName);
    setJobId(res.job_id);
  };

  return (
    <div className="space-y-2 border-t border-amber-200 pt-4 dark:border-amber-900/60">
      <div className="flex items-center justify-between gap-4">
        <div>
          <div className="text-sm font-medium text-slate-900 dark:text-slate-100">
            Backfill package metadata
          </div>
          <p className="text-xs text-slate-600 dark:text-slate-400">
            Read <code>info/about.json</code> from archives already in storage so
            package pages can show documentation, homepage and repository links.
            Downloads one archive per version, so it can take a while.
          </p>
        </div>
        <Button
          variant="secondary"
          onClick={handleStart}
          loading={start.isPending || running}
          disabled={running}
        >
          Backfill
        </Button>
      </div>

      {upToDate && (
        <div className="rounded border border-slate-300 bg-slate-50 px-3 py-2 text-xs text-slate-700 dark:border-slate-700 dark:bg-slate-800/40 dark:text-slate-300">
          Every version in this channel has already been inspected.
        </div>
      )}

      {job && <BackfillResult job={job} asksAgain={asksAgain} />}

      {start.error && <ErrorState error={start.error} />}
      <JobStatusError query={query} />
    </div>
  );
}

const BOX_NEUTRAL =
  "border-brand-300 bg-brand-50 text-brand-900 dark:border-brand-700/60 dark:bg-brand-500/10 dark:text-brand-200";

const BACKFILL_BOX: Record<JobOutcome, string> = {
  running: BOX_NEUTRAL,
  succeeded: BOX_NEUTRAL,
  partial:
    "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200",
  failed:
    "border-red-200 bg-red-50 text-red-800 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300",
};

const BACKFILL_LABEL: Record<JobOutcome, string> = {
  running: "Reading archives",
  succeeded: "Finished",
  partial: "Finished with unreadable archives",
  failed: "Failed",
};

/** How far a backfill is, or how it went. */
function BackfillResult({ job, asksAgain }: { job: MaintenanceJob; asksAgain: boolean }) {
  const outcome = jobOutcome(job);
  return (
    <div className={`space-y-1 rounded border px-3 py-2 text-xs ${BACKFILL_BOX[outcome]}`}>
      <div>
        {asksAgain ? BACKFILL_LABEL[outcome] : "Last known"}:{" "}
        <strong>
          {job.completed_count}
          {job.total_count > 0 && ` / ${job.total_count}`}
        </strong>{" "}
        inspected, <strong>{job.with_metadata_count}</strong> with metadata
        {job.failed_count > 0 && (
          <>
            , <strong>{job.failed_count}</strong> unreadable
          </>
        )}
        .
      </div>
      {outcome === "failed" && job.status === "completed" && (
        <div>No archive could be read.</div>
      )}
      {(job.error || job.status === "failed") && <div>{job.error || NO_REASON}</div>}
    </div>
  );
}

/**
 * How long a mirror keeps the packages it has fetched. The first section of
 * a mirror's card, so it has no line above it.
 */
function MirrorRetentionSection({ channel }: { channel: Channel }) {
  const save = useSetMirrorRetention();
  const saved = channel.mirror_retention_days?.toString() ?? "";
  const [days, setDays] = useState(saved);

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    save.mutate({ name: channel.name, days: days ? Number(days) : null });
  };

  return (
    <form onSubmit={handleSave} className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <label htmlFor="mirror-retention" className="min-w-0 flex-1">
          <span className="block text-sm font-medium text-slate-900 dark:text-slate-100">
            Delete fetched packages after (days)
          </span>
          <span className="block text-xs text-slate-600 dark:text-slate-400">
            Counted from when a package was fetched, checked once a day. It is fetched again when
            needed, unless the upstream has removed it. Leave empty to keep packages for good.
          </span>
        </label>
        <div className="flex items-center gap-2">
          <div className="w-28">
            <Input
              id="mirror-retention"
              type="number"
              min="1"
              max="3650"
              placeholder="for good"
              value={days}
              onChange={(e) => setDays(e.target.value)}
            />
          </div>
          <Button type="submit" variant="secondary" loading={save.isPending} disabled={days === saved}>
            Save
          </Button>
        </div>
      </div>
      {save.error && <ErrorState error={save.error} />}
    </form>
  );
}
