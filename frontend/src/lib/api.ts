// Typed wrappers around the backend REST API.
// Use these via the useQuery / useMutation hooks in queries.ts rather than
// calling them directly from components.

import { ApiError, api, uploadForm, type UploadOptions } from "./http";
import type {
  ApiToken,
  ApiTokenCreated,
  AuditEntry,
  Channel,
  ChannelMember,
  IssueReportingActivity,
  IssueReportingSettings,
  IssueReportingStatus,
  IssueReportingTestResult,
  Package,
  PackageSummary,
  UpstreamSearchResult,
  UpstreamVersionsResult,
} from "./types";

export interface CreateChannelBody {
  name: string;
  description?: string;
  private?: boolean;
  mirror_url?: string;
  mirror_cache_seconds?: number;
  mirror_retention_days?: number | null;
}

export const channels = {
  list: (signal?: AbortSignal) =>
    api<Channel[]>("/channels", { signal }),
  get: (name: string, signal?: AbortSignal) =>
    api<Channel>(`/channels/${encodeURIComponent(name)}`, { signal }),
  create: (body: CreateChannelBody) =>
    api<Channel>("/channels", { method: "POST", body }),
  setRetention: (name: string, days: number | null) =>
    api<Channel>(`/channels/${encodeURIComponent(name)}`, {
      method: "PATCH",
      body: { mirror_retention_days: days },
    }),
  remove: (name: string) =>
    api<void>(`/channels/${encodeURIComponent(name)}`, { method: "DELETE" }),
  reindex: (name: string) =>
    api<{ status: string; channel: string }>(
      `/channels/${encodeURIComponent(name)}/reindex`,
      { method: "POST" },
    ),
  listMembers: (name: string, signal?: AbortSignal) =>
    api<ChannelMember[]>(
      `/channels/${encodeURIComponent(name)}/members`,
      { signal },
    ),
  addMember: (name: string, body: { email: string; role: ChannelMember["role"] }) =>
    api<ChannelMember>(
      `/channels/${encodeURIComponent(name)}/members`,
      { method: "POST", body },
    ),
  updateMember: (name: string, userId: number, role: ChannelMember["role"]) =>
    api<ChannelMember>(
      `/channels/${encodeURIComponent(name)}/members/${userId}`,
      { method: "PATCH", body: { role } },
    ),
  removeMember: (name: string, userId: number) =>
    api<void>(
      `/channels/${encodeURIComponent(name)}/members/${userId}`,
      { method: "DELETE" },
    ),
  importPreview: (
    name: string,
    body: {
      upstream_url: string;
      packages: { subdir: string; filename: string }[];
      target_platforms?: string[];
    },
  ) =>
    api<{
      upstream_url: string;
      direct_requested: PreviewItem[];
      transitive_new: PreviewItem[];
      transitive_satisfied_locally: PreviewItem[];
      total_new_bytes: number;
    }>(`/channels/${encodeURIComponent(name)}/import/preview`, {
      method: "POST",
      body,
    }),
  importFromUpstream: (
    name: string,
    body: {
      upstream_url: string;
      packages: { subdir: string; filename: string }[];
    },
  ) =>
    api<{
      job_id: number;
      channel: string;
      upstream_url: string;
      status_url: string;
    }>(`/channels/${encodeURIComponent(name)}/import`, {
      method: "POST",
      body,
    }),
  getImportJob: (name: string, jobId: number, signal?: AbortSignal) =>
    api<ImportJob>(
      `/channels/${encodeURIComponent(name)}/import/jobs/${jobId}`,
      { signal },
    ),
  backfillAbout: (name: string) =>
    api<BackfillAboutStart>(
      `/channels/${encodeURIComponent(name)}/backfill-about`,
      { method: "POST" },
    ),
  getBackfillJob: (name: string, jobId: number, signal?: AbortSignal) =>
    api<MaintenanceJob>(
      `/channels/${encodeURIComponent(name)}/backfill-about/jobs/${jobId}`,
      { signal },
    ),
};

/**
 * Response to starting a metadata backfill. `job_id` is null when there
 * was nothing to do — the channel's versions have all been inspected
 * already, so no job is created and the UI just says so.
 */
export interface BackfillAboutStart {
  status: "accepted" | "up-to-date";
  job_id: number | null;
  channel: string;
  pending: number;
  status_url?: string;
}

/** Progress row for a long-running housekeeping pass. */
export interface MaintenanceJob {
  id: number;
  kind: string;
  channel: string | null;
  status: "pending" | "running" | "completed" | "failed";
  total_count: number;
  completed_count: number;
  failed_count: number;
  /**
   * Subset of `completed_count` that actually yielded metadata. Most
   * archives legitimately carry none, so showing only the completed
   * count would overstate what the run achieved.
   */
  with_metadata_count: number;
  current_target: string | null;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface ImportJobResultEntry {
  filename: string;
  subdir: string;
  status?: "stored" | "error";
  size?: number;
  name?: string;
  version?: string;
  build?: string;
  imported_from?: string;
  error?: string;
}

export interface ImportJob {
  id: number;
  channel: string;
  upstream_url: string;
  status: "pending" | "running" | "completed" | "failed";
  total_count: number;
  completed_count: number;
  failed_count: number;
  written_bytes: number;
  current_filename: string | null;
  error: string | null;
  results: ImportJobResultEntry[];
  created_at: string;
  finished_at: string | null;
}

export const upstream = {
  search: (
    params: { url: string; subdir: string; name: string },
    signal?: AbortSignal,
  ) => {
    const qs = new URLSearchParams({
      url: params.url,
      subdir: params.subdir,
      name: params.name,
    }).toString();
    return api<UpstreamSearchResult>(`/upstream/search?${qs}`, { signal });
  },
  versions: (
    params: {
      url: string;
      subdir: string;
      name: string;
      target_channel?: string;
    },
    signal?: AbortSignal,
  ) => {
    const qs = new URLSearchParams({
      url: params.url,
      subdir: params.subdir,
      name: params.name,
      ...(params.target_channel ? { target_channel: params.target_channel } : {}),
    }).toString();
    return api<UpstreamVersionsResult>(`/upstream/versions?${qs}`, { signal });
  },
};

/** What became of one uploaded file. Some can be stored while others fail. */
export interface UploadResult {
  filename: string;
  status?: "stored" | "error";
  subdir?: string;
  size?: number;
  name?: string;
  version?: string;
  build?: string;
  error?: string;
}

export const packages = {
  summaries: (channel: string, signal?: AbortSignal) =>
    api<PackageSummary[]>(
      `/channels/${encodeURIComponent(channel)}/package-summaries`,
      { signal },
    ),
  get: (channel: string, name: string, signal?: AbortSignal) =>
    api<Package>(
      `/channels/${encodeURIComponent(channel)}/packages/${encodeURIComponent(name)}`,
      { signal },
    ),
  upload: async (
    channel: string,
    files: File[],
    options?: UploadOptions,
  ): Promise<UploadResult[]> => {
    const form = new FormData();
    for (const f of files) form.append("files", f, f.name);
    const { status, body } = await uploadForm(
      `/channels/${encodeURIComponent(channel)}/packages`,
      form,
      options,
    );
    const results = (body as { results?: UploadResult[] } | null | undefined)?.results;
    if (!Array.isArray(results) || results.length === 0) {
      throw new ApiError(
        status,
        "the server didn't say what became of the files. Check the package list before uploading them again.",
      );
    }
    return results;
  },
  deleteVersion: (channel: string, subdir: string, filename: string) =>
    api<void>(
      `/channels/${encodeURIComponent(channel)}/packages/${encodeURIComponent(subdir)}/${encodeURIComponent(filename)}`,
      { method: "DELETE" },
    ),
};

export interface SearchResults {
  packages: { name: string; channel: string }[];
  channels: {
    name: string;
    description: string | null;
    private: boolean;
    mirror_url: string | null;
  }[];
}

export interface ResolveResult {
  [name: string]: { channel: string };
}

export interface RecentUpload {
  name: string;
  channel: string;
  version: string;
  subdir: string;
  // Server-side upload time (ISO 8601); null for legacy rows without one.
  created_at: string | null;
}

export interface PreviewItem {
  name: string;
  version: string;
  build: string;
  subdir: string;
  filename: string;
  size: number | null;
  depends: string[];
}

export const search = {
  query: (q: string, signal?: AbortSignal) =>
    api<SearchResults>(
      `/search?q=${encodeURIComponent(q)}&limit=20`,
      { signal },
    ),
  resolve: (names: string[], signal?: AbortSignal) => {
    const joined = names.join(",");
    if (!joined) return Promise.resolve<ResolveResult>({});
    return api<ResolveResult>(
      `/search/resolve?names=${encodeURIComponent(joined)}`,
      { signal },
    );
  },
  recent: (limit = 5, signal?: AbortSignal) =>
    api<RecentUpload[]>(`/search/recent?limit=${limit}`, { signal }),
};

export interface AuditQuery {
  action?: string;
  channel?: string;
  actor?: string;
  limit?: number;
  offset?: number;
}

export const audit = {
  list: (query: AuditQuery = {}, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (query.action) params.set("action", query.action);
    if (query.channel) params.set("channel", query.channel);
    if (query.actor) params.set("actor", query.actor);
    if (query.limit !== undefined) params.set("limit", String(query.limit));
    if (query.offset !== undefined) params.set("offset", String(query.offset));
    const qs = params.toString();
    return api<AuditEntry[]>(`/admin/audit${qs ? `?${qs}` : ""}`, { signal });
  },
  actions: (signal?: AbortSignal) =>
    api<string[]>("/admin/audit/actions", { signal }),
};

export const issueReporting = {
  get: (signal?: AbortSignal) =>
    api<IssueReportingStatus>("/admin/issue-reporting", { signal }),
  save: (body: IssueReportingSettings) =>
    api<IssueReportingStatus>("/admin/issue-reporting", { method: "PUT", body }),
  // Checks the given (possibly unsaved) settings; posts nothing.
  test: (body: IssueReportingSettings) =>
    api<IssueReportingTestResult>("/admin/issue-reporting/test", { method: "POST", body }),
  activity: (signal?: AbortSignal) =>
    api<IssueReportingActivity>("/admin/issue-reporting/activity", { signal }),
};

export const tokens = {
  list: (signal?: AbortSignal) => api<ApiToken[]>("/auth/tokens", { signal }),
  create: (body: { description?: string; expires_in_days?: number }) =>
    api<ApiTokenCreated>("/auth/tokens", { method: "POST", body }),
  revoke: (id: number) =>
    api<void>(`/auth/tokens/${id}`, { method: "DELETE" }),
};

export interface AboutBuild {
  version: string;
  git_sha: string;
  build_date: string;
  python_version: string;
  rattler_version: string;
  platform: string;
}

export interface AboutStats {
  channels: number;
  packages: number;
  package_versions: number;
  total_storage_bytes: number;
  import_jobs_total: number;
  import_jobs_running: number;
}

// Storage backends the server can be configured with. Mirrors
// StorageBackend in src/conda_server/config.py.
export type StorageBackend = "local" | "s3" | "azure" | "gcs";

export interface AboutResponse {
  build: AboutBuild;
  stats: AboutStats;
  // Object-storage backend the deployment runs on. Used to tailor the
  // "Show files" CORS hint. Optional so an older/cached server that
  // predates the field doesn't break the type.
  storage_backend?: StorageBackend;
}

export const about = {
  get: (signal?: AbortSignal) =>
    api<AboutResponse>("/about", { signal }),
};

// Build a package-download URL. The backend issues a 302 to a presigned URL
// (S3/Azure) or streams the bytes (local dev). Follow redirects, so
// <a href=packageDownloadUrl> works directly in browsers.
export function packageDownloadUrl(
  channel: string,
  subdir: string,
  filename: string,
): string {
  return `/${encodeURIComponent(channel)}/${encodeURIComponent(subdir)}/${encodeURIComponent(filename)}`;
}
