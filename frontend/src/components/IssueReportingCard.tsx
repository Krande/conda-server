import { useEffect, useState } from "react";
import { Button } from "./ui/Button";
import { Card, CardBody, CardHeader } from "./ui/Card";
import { ErrorState } from "./ui/EmptyState";
import { Input } from "./ui/Input";
import {
  useIssueReporting,
  useIssueReportingActivity,
  useSaveIssueReporting,
  useTestIssueReporting,
} from "@/lib/queries";
import type { IssueForge, IssueReportingSettings } from "@/lib/types";

function FieldLabel({ children }: { children: React.ReactNode }) {
  return (
    <span className="mb-1 block text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-slate-400">
      {children}
    </span>
  );
}

const hintCls = "mt-1 block text-xs text-slate-500 dark:text-slate-400";
const checkboxCls =
  "rounded border-slate-300 text-brand-600 focus:ring-brand-500 dark:border-slate-600 dark:bg-slate-900";

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

/**
 * Admin card for posting server failures to a GitHub or Forgejo tracker.
 * The token is deliberately absent: it comes from the server's environment,
 * and this card only shows whether one is set.
 */
export function IssueReportingCard() {
  const status = useIssueReporting();
  const save = useSaveIssueReporting();
  const test = useTestIssueReporting();
  const activity = useIssueReportingActivity(status.data !== undefined);

  const [form, setForm] = useState<IssueReportingSettings | null>(null);

  useEffect(() => {
    if (status.data && form === null) {
      const { enabled, forge, base_url, repo, max_new_issues_per_hour } = status.data;
      setForm({ enabled, forge, base_url, repo, max_new_issues_per_hour });
    }
  }, [status.data, form]);

  if (status.error) return <ErrorState error={status.error} />;
  if (!status.data || form === null) return null;
  const s = status.data;

  const body = (): IssueReportingSettings => ({
    ...form,
    base_url: form.forge === "forgejo" ? form.base_url?.trim() || null : null,
    repo: form.repo?.trim() || null,
  });

  const onSave = async (e: React.FormEvent) => {
    e.preventDefault();
    test.reset();
    await save.mutateAsync(body());
  };

  return (
    <Card>
      <CardHeader>
        <h2 className="text-sm font-semibold">Issue reporting</h2>
        <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          Post server failures (unhandled errors, failed uploads, imports, mirror fetches,
          reindexes and other jobs) as issues. Each root cause is one issue; repeats are added as
          comments at most once an hour. Reports are scrubbed of credentials, user details and
          private names before posting.
        </p>
      </CardHeader>
      <CardBody>
        <form onSubmit={onSave} className="space-y-4">
          <label className="flex items-center gap-2 text-sm font-medium">
            <input
              type="checkbox"
              checked={form.enabled}
              onChange={(e) => setForm({ ...form, enabled: e.target.checked })}
              className={checkboxCls}
            />
            Report failures to the issue tracker
          </label>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-[160px_1fr]">
            <label className="block">
              <FieldLabel>Forge</FieldLabel>
              <select
                value={form.forge}
                onChange={(e) => setForm({ ...form, forge: e.target.value as IssueForge })}
                className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm dark:border-slate-700 dark:bg-slate-900"
              >
                <option value="github">GitHub</option>
                <option value="forgejo">Forgejo</option>
              </select>
            </label>
            <label className="block">
              <FieldLabel>Repository</FieldLabel>
              <Input
                placeholder="owner/name"
                pattern="[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+"
                value={form.repo ?? ""}
                onChange={(e) => setForm({ ...form, repo: e.target.value })}
              />
            </label>
          </div>

          {form.forge === "forgejo" && (
            <label className="block">
              <FieldLabel>Forgejo URL</FieldLabel>
              <Input
                placeholder="https://git.example.com"
                pattern="https://.+"
                value={form.base_url ?? ""}
                onChange={(e) => setForm({ ...form, base_url: e.target.value })}
              />
              <span className={hintCls}>
                HTTPS only. The host must be listed in <code>{s.allowed_hosts_env}</code> on the
                server
                {s.allowed_hosts.length > 0
                  ? ` (currently: ${s.allowed_hosts.join(", ")})`
                  : " (currently empty)"}
                .
              </span>
            </label>
          )}

          <label className="block max-w-[220px]">
            <FieldLabel>New issues per hour, at most</FieldLabel>
            <Input
              type="number"
              min="1"
              max="100"
              value={form.max_new_issues_per_hour}
              onChange={(e) =>
                setForm({ ...form, max_new_issues_per_hour: Number(e.target.value) })
              }
            />
          </label>

          <p className="text-sm">
            Token:{" "}
            {s.token_configured ? (
              <span className="text-emerald-700 dark:text-emerald-400">
                set in the server environment
              </span>
            ) : (
              <span className="text-red-700 dark:text-red-400">
                not set — define <code>{s.token_env}</code> in the server environment
              </span>
            )}
          </p>
          {s.problem && s.enabled && (
            <p className="text-sm text-red-700 dark:text-red-400">Not posting: {s.problem}</p>
          )}
          {s.dropped > 0 && (
            <p className="text-sm text-amber-700 dark:text-amber-400">
              {s.dropped} failure{s.dropped === 1 ? "" : "s"} dropped since this server started:
              the report queue was full.
            </p>
          )}

          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" loading={save.isPending}>
              Save
            </Button>
            <Button
              type="button"
              variant="secondary"
              loading={test.isPending}
              onClick={() => test.mutate(body())}
            >
              Test connection
            </Button>
            {save.isSuccess && !save.isPending && (
              <span className="text-sm text-slate-500">Saved.</span>
            )}
          </div>
          {save.error && <ErrorState error={save.error} />}
          {test.error && <ErrorState error={test.error} />}
          {test.data && (
            <ul className="space-y-1 text-sm">
              {test.data.checks.map((c) => (
                <li key={c.name}>
                  <span
                    className={
                      c.ok
                        ? "text-emerald-700 dark:text-emerald-400"
                        : "text-red-700 dark:text-red-400"
                    }
                  >
                    {c.ok ? "✓" : "✗"}
                  </span>{" "}
                  {c.name}
                  {c.detail && (
                    <span className="text-slate-500 dark:text-slate-400"> — {c.detail}</span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </form>

        {activity.data && (
          <div className="mt-6 space-y-4">
            <div>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
                Last posts
              </h3>
              {activity.data.posts.length === 0 ? (
                <p className="text-sm text-slate-500">Nothing posted yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm">
                    <thead className="text-xs text-slate-500">
                      <tr>
                        <th className="py-1 pr-3">When</th>
                        <th className="py-1 pr-3">Action</th>
                        <th className="py-1 pr-3">Outcome</th>
                        <th className="py-1 pr-3">Issue</th>
                        <th className="py-1">Error</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activity.data.posts.map((p) => (
                        <tr key={p.id} className="border-t border-slate-100 dark:border-slate-800">
                          <td className="py-1 pr-3 whitespace-nowrap">{when(p.created_at)}</td>
                          <td className="py-1 pr-3">{p.action}</td>
                          <td
                            className={
                              p.outcome === "ok"
                                ? "py-1 pr-3"
                                : "py-1 pr-3 text-red-700 dark:text-red-400"
                            }
                          >
                            {p.outcome}
                          </td>
                          <td className="py-1 pr-3">
                            {p.issue_url ? (
                              <a
                                href={p.issue_url}
                                target="_blank"
                                rel="noreferrer"
                                className="underline"
                              >
                                #{p.issue_number}
                              </a>
                            ) : (
                              "—"
                            )}
                          </td>
                          <td className="py-1 break-all text-slate-500">{p.error ?? ""}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
            {activity.data.fingerprints.length > 0 && (
              <div>
                <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500">
                  Failures
                </h3>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm">
                    <thead className="text-xs text-slate-500">
                      <tr>
                        <th className="py-1 pr-3">Last seen</th>
                        <th className="py-1 pr-3">Where</th>
                        <th className="py-1 pr-3">Error</th>
                        <th className="py-1 pr-3">Count</th>
                        <th className="py-1">Issue</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activity.data.fingerprints.map((f) => (
                        <tr
                          key={f.fingerprint}
                          className="border-t border-slate-100 dark:border-slate-800"
                        >
                          <td className="py-1 pr-3 whitespace-nowrap">{when(f.last_seen)}</td>
                          <td className="py-1 pr-3">{f.where}</td>
                          <td className="py-1 pr-3">{f.error_type}</td>
                          <td className="py-1 pr-3">
                            {f.total_count}
                            {f.unreported_count > 0 && (
                              <span className="text-slate-500"> ({f.unreported_count} pending)</span>
                            )}
                          </td>
                          <td className="py-1">
                            {f.issue_url ? (
                              <a
                                href={f.issue_url}
                                target="_blank"
                                rel="noreferrer"
                                className="underline"
                              >
                                #{f.issue_number}
                              </a>
                            ) : (
                              "—"
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  );
}
