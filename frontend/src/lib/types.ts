// Response shapes mirroring the backend's Pydantic models.
// Kept here (not in each service file) so components can import types freely.

export interface User {
  id: number;
  subject: string;
  email: string | null;
  username: string | null;
  role: "user" | "admin";
}

export type ChannelRole = "reader" | "writer" | "owner" | "admin";

export interface Channel {
  id: number;
  name: string;
  description: string | null;
  private: boolean;
  storage_prefix: string;
  mirror_url: string | null;
  mirror_cache_seconds: number;
  // Days a mirror keeps a fetched package; null keeps it for good.
  mirror_retention_days: number | null;
  // Caller's effective permission on the channel. null = no access
  // (shouldn't appear in responses — we filter listings first, and
  // visible_channel_or_404 returns 404 rather than a null-role row).
  my_role: ChannelRole | null;
}

export interface ChannelMember {
  user_id: number;
  email: string | null;
  username: string | null;
  role: "reader" | "writer" | "owner";
}

export interface PackageVersion {
  version: string;
  build: string;
  build_number: number;
  subdir: string;
  filename: string;
  size: number | null;
  sha256: string | null;
  md5?: string | null;
  // Match-specs from repodata. Entries look like "numpy >=1.20",
  // "openssl >=3.5.5,<4.0a0", "ucrt". The UI parses the leading name
  // for upstream links and shows the rest as a constraint.
  depends?: string[];
  constrains?: string[];
  license?: string | null;
  // Upstream-set millisecond epoch.
  timestamp?: number | null;
  // Set when this version landed via the import-from-upstream flow;
  // null for plain admin uploads.
  imported_from?: string | null;
  // ISO timestamp for when the artifact landed on this server — not
  // when it was built (that's `timestamp`). For mirror channels it's
  // the storage object's last-modified. Null when neither is known.
  created_at?: string | null;
  // Dense rank of this version within the package, 0 = newest, shared
  // by every build of the same version. The server computes it with
  // conda's real ordering rules (epochs, .post/.dev, 2.31 == 2.31.0),
  // so sorting the table by version is a numeric compare on this rather
  // than a reimplementation of those rules in the browser.
  version_order?: number;
}

export interface UpstreamPackageHit {
  name: string;
  in_channels: string[];
}

export interface UpstreamSearchResult {
  upstream_url: string;
  subdir: string;
  matched: number;
  truncated: boolean;
  packages: UpstreamPackageHit[];
}

export interface UpstreamVersion {
  name: string;
  version: string;
  build: string;
  build_number: number;
  subdir: string;
  filename: string;
  size: number | null;
  sha256: string | null;
  md5: string | null;
  depends: string[];
  constrains: string[];
  in_target_channel: boolean;
}

export interface UpstreamVersionsResult {
  upstream_url: string;
  subdir: string;
  name: string;
  versions: UpstreamVersion[];
  truncated: boolean;
}

export interface Package {
  name: string;
  // All five come from the newest metadata-bearing version's
  // info/about.json; see _about_source in the packages API. Any of them
  // may be null — about.json is optional in a conda archive and often
  // only half filled in — so every consumer has to degrade gracefully.
  description: string | null;
  summary: string | null;
  doc_url: string | null;
  home: string | null;
  dev_url: string | null;
  versions: PackageVersion[];
}

/** What the channel page shows of a package. */
export interface PackageSummary {
  name: string;
  // Null for a package without versions.
  latest_version: string | null;
  // The platform with the newest file first.
  subdirs: string[];
  version_count: number;
}

export interface ApiToken {
  id: number;
  // First few characters of the raw token (e.g. "cs_AbC12xY"), so a token
  // held locally can be matched to its row. Null for tokens minted
  // before the prefix was recorded.
  token_prefix: string | null;
  description: string | null;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
}

export interface ApiTokenCreated extends ApiToken {
  token: string;
}

export interface AuditEntry {
  id: number;
  actor_id: number | null;
  actor_email: string | null;
  action: string;
  channel_name: string | null;
  target: string | null;
  meta: Record<string, unknown>;
  created_at: string;
}

export type IssueForge = "github" | "forgejo";

// What an admin may edit. The tracker token is not part of it: it lives in
// the server's environment and the API only says whether it is set.
export interface IssueReportingSettings {
  enabled: boolean;
  forge: IssueForge;
  base_url: string | null;
  repo: string | null;
  max_new_issues_per_hour: number;
}

export interface IssueReportingStatus extends IssueReportingSettings {
  token_configured: boolean;
  token_env: string;
  allowed_hosts: string[];
  allowed_hosts_env: string;
  problem: string | null;
  dropped: number;
}

export interface IssueReportingCheck {
  name: string;
  ok: boolean;
  detail: string | null;
}

export interface IssueReportingTestResult {
  ok: boolean;
  checks: IssueReportingCheck[];
}

export interface IssueReportPost {
  id: number;
  fingerprint: string;
  action: "open" | "comment" | "reopen";
  outcome: "ok" | "error" | "rate_limited";
  issue_number: number | null;
  issue_url: string | null;
  error: string | null;
  created_at: string;
}

export interface FailureFingerprint {
  fingerprint: string;
  kind: string;
  where: string;
  error_type: string;
  first_seen: string;
  last_seen: string;
  total_count: number;
  unreported_count: number;
  issue_number: number | null;
  issue_url: string | null;
  last_posted_at: string | null;
  next_attempt_at: string | null;
}

export interface IssueReportingActivity {
  posts: IssueReportPost[];
  fingerprints: FailureFingerprint[];
}
