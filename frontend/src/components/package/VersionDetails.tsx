import { FilesSection } from "@/components/package/FilesSection";
import { useResolvePackages } from "@/lib/queries";
import type { PackageVersion } from "@/lib/types";

/** Strip the leading package name from a conda match-spec.
 *
 *  Match-specs look like "numpy", "numpy >=1.0", "openssl >=3.5,<4.0a0",
 *  or occasionally with bracketed properties like
 *  "numpy[version='>=1.0']" (rare). The first non-space token up to a
 *  space, operator, or bracket is always the name; everything after is
 *  the version/build constraint we surface as a pill. If parsing fails
 *  we still render the original text so nothing is silently dropped.
 */
function parseDepSpec(spec: string): { name: string; constraint: string } {
  const match = spec.match(/^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(.*)$/);
  if (!match) return { name: spec, constraint: "" };
  return { name: match[1], constraint: match[2].trim() };
}

// Only used as the fallback target for *dependency* links: a dep this
// server doesn't host (python, orjson, …) really does live on conda-forge,
// so pointing there is useful. The package being viewed is by definition
// hosted here, so its own header never links out — see the header in PackageDetail.
const condaForgeUrl = (name: string) =>
  `https://anaconda.org/channels/conda-forge/packages/${encodeURIComponent(name)}/overview`;

export function VersionDetails({ v, channel }: { v: PackageVersion; channel: string }) {
  const depends = v.depends ?? [];
  const constrains = v.constrains ?? [];
  const built = v.timestamp ? new Date(v.timestamp).toLocaleString() : null;

  // Collect unique package names from both dep lists so the link logic
  // can prefer a locally-hosted channel over conda-forge. Names are the
  // leading token of a match-spec; see parseDepSpec.
  const depNames = Array.from(
    new Set(
      [...depends, ...constrains].map((spec) => parseDepSpec(spec).name),
    ),
  );
  const resolveQ = useResolvePackages(depNames);
  const resolved = resolveQ.data ?? {};

  return (
    <div className="border-t border-slate-200 bg-slate-50 px-5 py-5 text-sm dark:border-slate-800 dark:bg-slate-900/40">
      <div className="grid gap-6 md:grid-cols-2">
        <DepList
          title={`Depends (${depends.length})`}
          items={depends}
          resolved={resolved}
        />
        <DepList
          title={`Run constraints (${constrains.length})`}
          items={constrains}
          emptyText="—"
          resolved={resolved}
        />
      </div>
      <dl className="mt-4 grid grid-cols-1 gap-2 text-xs sm:grid-cols-2">
        {v.license && (
          <MetaRow label="License">
            <span>{v.license}</span>
          </MetaRow>
        )}
        {built && <MetaRow label="Built">{built}</MetaRow>}
        {v.sha256 && (
          <MetaRow label="sha256">
            <code className="break-all font-mono text-[11px]">{v.sha256}</code>
          </MetaRow>
        )}
        {v.md5 && (
          <MetaRow label="md5">
            <code className="break-all font-mono text-[11px]">{v.md5}</code>
          </MetaRow>
        )}
        {v.imported_from && (
          <MetaRow label="Imported">
            <a
              href={v.imported_from}
              target="_blank"
              rel="noreferrer"
              className="break-all text-brand-700 hover:underline dark:text-brand-400"
              title={v.imported_from}
            >
              from upstream ↗
            </a>
          </MetaRow>
        )}
      </dl>
      <FilesSection channel={channel} v={v} />
    </div>
  );
}

function DepList({
  title,
  items,
  emptyText = "No dependencies.",
  resolved,
}: {
  title: string;
  items: string[];
  emptyText?: string;
  resolved: Record<string, { channel: string }>;
}) {
  return (
    <div>
      <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
        {title}
      </h3>
      {items.length === 0 ? (
        <p className="text-xs text-slate-500 dark:text-slate-400">{emptyText}</p>
      ) : (
        <ul className="flex flex-wrap gap-x-4 gap-y-2">
          {items.map((spec) => {
            const { name, constraint } = parseDepSpec(spec);
            const local = resolved[name];
            const href = local
              ? `/channels/${encodeURIComponent(local.channel)}/packages/${encodeURIComponent(name)}`
              : condaForgeUrl(name);
            const isLocal = !!local;
            return (
              <li key={spec} className="flex items-baseline gap-1.5 text-xs">
                <a
                  href={href}
                  target={isLocal ? undefined : "_blank"}
                  rel={isLocal ? undefined : "noreferrer"}
                  className="font-mono text-brand-700 hover:underline dark:text-brand-400"
                  title={
                    isLocal
                      ? `Open in ${local.channel}`
                      : `View ${name} on conda-forge`
                  }
                >
                  {name}
                </a>
                {isLocal && (
                  <span
                    className="rounded bg-brand-100 px-1 py-0.5 text-[10px] font-medium uppercase tracking-wide text-brand-800 dark:bg-brand-500/15 dark:text-brand-200"
                    title={`Hosted locally in ${local.channel}`}
                  >
                    local
                  </span>
                )}
                {constraint && (
                  <code className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                    {constraint}
                  </code>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function MetaRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-[8ch_1fr] gap-2">
      <dt className="text-slate-500 dark:text-slate-400">{label}</dt>
      <dd className="text-slate-700 dark:text-slate-300">{children}</dd>
    </div>
  );
}
