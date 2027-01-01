# Deploying conda-server in production

This is a walk-through for operators standing up conda-server at an
organisation. It covers the moving parts beyond the dev quick-start in
the README — the things that bit me running it in production,
documented so the next person doesn't have to rediscover them.

This walk-through targets a Kubernetes deployment (GitOps-friendly,
S3-compatible storage, standalone Postgres). A packaged Helm chart ships
in [`deploy/helm/conda-server/`](../deploy/helm/conda-server/) — see the
[Helm chart](#helm-chart) section below.

## Architecture at a glance

```
                                          ┌─ OIDC provider (Authentik / Keycloak / …)
                                          ▼
client (pixi/conda/mamba) ──▶ reverse proxy (Traefik / nginx / …)
                                          │
                                          ▼
                                    conda-server pod
                                     ├─▶ Postgres (metadata: users, channels, packages)
                                     └─▶ Object storage (package bytes: S3 / Azure / GCS / local)
                                              │
                                              ▼
                                        presigned URL 302
                                              │
                                              ▼
                                      client downloads directly
                                     (object storage, not the pod)
```

Three dependencies you provide:

1. **Relational database.** SQLite works for dev; Postgres 16+ is the
   production path. App ships `alembic upgrade head` as the migration
   entrypoint — run it before the API comes up.
2. **Object storage.** Anything S3-compatible (AWS, Garage, MinIO,
   Ceph, Backblaze B2…), Azure Blob, GCS, or a plain local filesystem.
3. **OIDC provider.** Any issuer that speaks
   `/.well-known/openid-configuration`. See the README for the Authentik
   walkthrough.

## Environment variables

All settings accept nested env vars with the `CONDA_SERVER_` prefix and
`__` as the nesting delimiter. Defaults live in
[`config.py`](../src/conda_server/config.py).

| Variable | Default | Notes |
|---|---|---|
| `CONDA_SERVER_HOST` | `0.0.0.0` | |
| `CONDA_SERVER_PORT` | `8000` | |
| `CONDA_SERVER_BASE_URL` | `http://localhost:8000` | External URL, used for building OIDC redirect URIs and install-instructions. |
| `CONDA_SERVER_DATABASE__URL` | `sqlite+aiosqlite:///./conda-server.db` | `postgresql+asyncpg://…` in prod. |
| `CONDA_SERVER_STORAGE__BACKEND` | `local` | `local` / `s3` / `azure` / `gcs`. |
| `CONDA_SERVER_STORAGE__URL` | `./data` | `s3://bucket[/prefix]`, `az://container[/prefix]`, or a local path. |
| `CONDA_SERVER_STORAGE__ENDPOINT` | _unset_ | **Required for non-AWS S3.** See [S3-compatible storage](#s3-compatible-storage). |
| `CONDA_SERVER_STORAGE__REGION` | _unset_ | AWS region or the region the S3-compat implementation wants. `us-east-1` is a safe default for self-hosted. |
| `CONDA_SERVER_STORAGE__ACCESS_KEY_ID` | _unset_ | Omit to use the instance profile / env-var credential chain. |
| `CONDA_SERVER_STORAGE__SECRET_ACCESS_KEY` | _unset_ | |
| `CONDA_SERVER_STORAGE__PRESIGN_TTL_SECONDS` | `900` | Lifetime of download redirects. |
| `CONDA_SERVER_AUTH__SESSION_SECRET` | `change-me-in-production` | **Required.** Generate with `openssl rand -hex 32`. The server refuses to start with the default, or with fewer than 32 characters. |
| `CONDA_SERVER_AUTH__SESSION_HTTPS_ONLY` | `true` | Set `false` only for plain-HTTP local dev. A weak session secret is then only a warning. |
| `CONDA_SERVER_AUTH__INITIAL_ADMINS` | `[]` | JSON list of emails promoted to `admin` on login, once the issuer says they are verified. |
| `CONDA_SERVER_AUTH__OIDC__ISSUER` | _unset_ | The issuer exactly as the provider declares it in `<issuer>/.well-known/openid-configuration`; only a trailing slash makes no difference. An internal address that serves a document with another issuer is refused. |
| `CONDA_SERVER_AUTH__OIDC__CLIENT_ID` | _unset_ | |
| `CONDA_SERVER_AUTH__OIDC__CLIENT_SECRET` | _unset_ | Sent percent-encoded in the `Authorization: Basic` header, as OAuth 2.0 demands (RFC 6749, section 2.3.1). |
| `CONDA_SERVER_AUTH__OIDC__TRUST_UNVERIFIED_EMAIL` | `false` | Promote listed emails without the `email_verified` claim. Only for an issuer where people can't set their own address. |
| `CONDA_SERVER_UPLOAD__MAX_FILE_BYTES` | `1 GiB` | Per-file cap on admin uploads. Decides how much [temporary disk space](#temporary-disk-space) is needed. |
| `CONDA_SERVER_UPLOAD__MAX_TOTAL_BYTES` | `4 GiB` | Per-request cap across all files. A larger request gets a 413, before its body is read if it declares its length. |
| `CONDA_SERVER_UPSTREAM__ALLOWED_INTERNAL` | `[]` | JSON list of internal hosts and networks users may browse and import from, and mirrors may redirect to. See [Upstream addresses](#upstream-addresses). |
| `CONDA_SERVER_MIRROR__MAX_FILE_BYTES` | `5 GiB` | Cap on one file a mirror channel fetches, repodata or package, uncompressed if the upstream compresses the transfer. A larger one is refused with 502; repodata already cached is served on, however old. |
| `CONDA_SERVER_LOGGING__FORMAT` | `json` | `json` or `console`. |
| `CONDA_SERVER_LOGGING__LEVEL` | `INFO` | Lowest level written, for uvicorn's access log and the other libraries too. The server logs to stdout, CLI commands to stderr. |
| `ISSUE_REPORT_TOKEN` | _unset_ | Token for [issue reporting](#issue-reporting). Not prefixed, never stored in the database. |
| `ISSUE_REPORT_TOKEN_FILE` | _unset_ | Path to a file holding that token instead (a mounted secret). |
| `ISSUE_REPORT_ALLOWED_HOSTS` | _unset_ | Comma-separated Forgejo hosts the token may be sent to. |

TOML alternative via `conda-server.toml` (sibling to the CWD), see
[`conda-server.example.toml`](../conda-server.example.toml).

## Postgres

Standard connection-string URL with the **asyncpg** driver:

```
CONDA_SERVER_DATABASE__URL=postgresql+asyncpg://conda-server:<password>@db.example:5432/conda-server
```

Run migrations before the first API boot, and every upgrade after:

```bash
alembic upgrade head
```

In Kubernetes the canonical pattern is an **init container** that runs
`alembic upgrade head` with the same env as the main container; the API
only starts after migrations succeed. The example deployment pairs this
with a busybox `wait-for-db` init container so an out-of-order
Postgres/app sequence doesn't crashloop the pod.

**Assembling the URL safely**: keep the password as its own secret and
build the connection string with `$(VAR)` Kubernetes env substitution so
the raw secret never appears in a ConfigMap:

```yaml
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef: { name: conda-server-secrets, key: db-password }
- name: CONDA_SERVER_DATABASE__URL
  value: "postgresql+asyncpg://conda-server:$(DB_PASSWORD)@conda-server-db:5432/conda-server"
```

Name the password-only var something that doesn't start with
`CONDA_SERVER_DATABASE__`: a field that section doesn't know, such as
`CONDA_SERVER_DATABASE__PASSWORD`, stops the server at startup. The other
sections reject unknown fields too, except `UPSTREAM`. An unknown name
without a section, or with an unknown one, is ignored without a message, so
a misspelt `CONDA_SERVER_BASE_ULR` simply has no effect.

## S3-compatible storage

AWS just works with the defaults. **Self-hosted S3 (Garage, MinIO,
Ceph)** has three gotchas that will cost you hours if you miss them.

### 1. Path-style addressing

`rattler-index` defaults to virtual-host-style addressing, building URLs
like `https://<bucket>.<endpoint>/…`. That works on AWS (it has a
wildcard `*.s3.region.amazonaws.com` cert) but fails on any endpoint
serving a single TLS cert for the endpoint host — the client connects
to `mybucket.garage-s3.example.com`, gets a cert for
`garage-s3.example.com`, and rustls correctly rejects it as "self-signed"
(mismatched CN).

The indexer is already hard-coded to path-style (`<endpoint>/<bucket>/`)
via `S3Credentials(addressing_style="path", …)`. Keep it that way unless
you're on AWS and want the cosmetic perf of virtual-host.

### 2. Browser CORS for the "Show files" view

The SPA lets you peek inside an archive without involving the server —
it downloads the `.conda`, unpacks it in the browser, and shows the
file list. That fetch crosses origins (`your-frontend` →
`your-s3-endpoint`) and needs CORS headers on the S3 response.

For Garage (the CLI has no CORS subcommand, so you drive
`PutBucketCors` via the S3 API):

```bash
cat > /tmp/cors.xml <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<CORSConfiguration>
  <CORSRule>
    <AllowedOrigin>https://conda.example.com</AllowedOrigin>
    <AllowedMethod>GET</AllowedMethod>
    <AllowedMethod>HEAD</AllowedMethod>
    <AllowedHeader>*</AllowedHeader>
    <ExposeHeader>Content-Length</ExposeHeader>
    <ExposeHeader>Content-Type</ExposeHeader>
    <ExposeHeader>Content-Disposition</ExposeHeader>
    <ExposeHeader>ETag</ExposeHeader>
    <MaxAgeSeconds>3600</MaxAgeSeconds>
  </CORSRule>
</CORSConfiguration>
EOF

curl -sS -X PUT \
  --aws-sigv4 "aws:amz:us-east-1:s3" \
  --user "$AK:$SK" \
  --data-binary @/tmp/cors.xml \
  -H "Content-Type: application/xml" \
  "https://garage-s3.example.com/my-bucket?cors"
```

The frontend uses `credentials: "same-origin"` for this flow, not
`include`, so `Access-Control-Allow-Credentials: true` is **not**
required on the S3 response — plain CORS is enough.

For MinIO: `mc anonymous set-public`/the `Access-Control-*` parts of its
Web Identity policy; see MinIO docs. For AWS: `aws s3api put-bucket-cors`.

**For Azure Blob (`storage.backend=azure`):** the redirect lands on the
`https://<account>.blob.core.windows.net/...` SAS URL, which is always a
different origin than the app host, so the "Show files" fetch is blocked
until the account has a CORS rule. Unlike S3, Azure Blob CORS is a
**blob-service (account-level)** property — there is no per-container
CORS — so a single rule covers every container:

```bash
az storage cors add \
  --services b \
  --methods GET HEAD \
  --origins https://conda.example.com \
  --allowed-headers '*' \
  --exposed-headers 'Content-Length,Content-Type,Content-Disposition,ETag' \
  --max-age 3600 \
  --account-name <storage-account> \
  --account-key "$AZURE_STORAGE_KEY"   # or --auth-mode login
```

`az storage cors add` appends, so re-running piles up duplicate rules;
`az storage cors clear --services b` first if you want a clean replace.
The Helm chart's `blobCors` Job automates exactly this (clear-then-add)
as a post-install hook — set `blobCors.enabled=true`,
`blobCors.accountName`, and `blobCors.allowedOrigin`.

### 3. Content-Type / Content-Disposition at PUT time

Browsers MIME-sniff `application/octet-stream` responses, and a `.conda`
is just a zip — so a direct download from S3 without a
`Content-Disposition: attachment; filename="…"` header ends up being
saved as `foo.zip`. The app sets both headers as object attributes at
PUT time (admin uploads and mirror cache writes both), which S3 persists
and returns on every subsequent GET. No action needed from the operator
— but if you see `.conda` files downloading as `.zip`, this is why.

### 4. Aborting incomplete multipart uploads

`obstore` writes larger objects via S3 multipart uploads. The app aborts
the upload when a write breaks off, but it can't when it is killed mid-PUT
(pod OOM, node loss), the bucket is unreachable, or the write is cancelled
while the upload is being completed. The parts that were already uploaded
then stay in the bucket counting against your storage quota — they aren't
visible as objects but they're billed.

Configure the bucket to abort stale multiparts itself rather than
relying on an app-level cron. Garage 1.0+ and AWS S3 both support
the same `AbortIncompleteMultipartUpload` lifecycle rule:

```bash
cat > lifecycle.json <<'JSON'
{
  "Rules": [{
    "ID": "abort-stale-multiparts",
    "Status": "Enabled",
    "Filter": {"Prefix": ""},
    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}
  }]
}
JSON

aws --endpoint-url https://your-s3-endpoint s3api \
  put-bucket-lifecycle-configuration \
  --bucket conda-server --lifecycle-configuration file://lifecycle.json
```

One day is well past any legitimate import duration. The app does **not**
look for multiparts left by an earlier process — the bucket-level rule is
a one-time config that survives pod restarts.

## When a mirror's upstream is away

A mirror channel refreshes a cached index file (`repodata.json` and the like)
once it is older than the channel's cache time, 15 minutes by default. If that
fails, clients keep getting the file from the last refresh that worked. Every
cause is treated alike: a timeout, a full disk on this server, a file that has
grown too large or was deleted upstream, or an error status.

- The first request after the expiry, and those that arrive while it waits, can
  be held up: for up to 30 seconds if the upstream doesn't accept connections,
  and 120 seconds if it accepts them and then sends nothing.
- After that, no request waits. The upstream is left alone for 60 seconds for
  this file; the next request then starts a new try in the background and gets
  the cached copy at once. Once a try succeeds, clients get the new file. If
  nobody asks for the file for an hour after a failure, the next request waits
  for the upstream again.
- Each server process keeps track of this for itself, and forgets it when it
  restarts.
- A file without a cached copy is asked for on every request, and the client
  gets a 502 while the upstream is away.

Each failed refresh of a cached file counts as `result="stale_fallback"` in
`conda_server_mirror_upstream_fetches_total`. The chart's alert
`CondaServerMirrorUpstreamErrorRate` (with `metricsAlerts.enabled`) fires when
more than a quarter of a channel's index refreshes keep failing like this for
about 10 minutes; a single failure doesn't raise it. It sees only what clients
ask for: a mirror whose index is asked for less than every 8 minutes or so may
raise none.

## Space used by mirror channels

A mirror channel keeps every package it has fetched. To limit that, set a
retention in days: when creating the channel, on its page under *Admin
actions*, or with `PATCH /api/channels/<name>` and
`{"mirror_retention_days": 90}` (`null` keeps packages for good, which is the
default).

- Once a day, and at startup, the API deletes the packages and index shards
  that were fetched longer ago than that. It goes by when a file was fetched,
  not by when it was last used; what is needed again is fetched again.
- A change of the retention holds at once, also for a clean-up that is running:
  it goes on with the new number, or ends if packages are now kept for good.
- If files can't be deleted, the log has `mirror.prune_file_failed` for each
  and `mirror.prune_failed` for the channel, which is also
  [reported](#issue-reporting), once per clean-up. The next one then comes
  after an hour instead of a day, or after
  `CONDA_SERVER_CLEANUP__INTERVAL_SECONDS` if that is longer.
- A package that the upstream has removed in the meantime can't be fetched
  again. Keep packages for good if the mirror is also your archive.
- A channel whose storage prefix overlaps another channel's is skipped, with
  the warning `mirror.prune_skipped` in the log.

## rustls, system CA bundles, and SSL_CERT_FILE

obstore (our S3 client) uses rustls, which reads system CA bundles from
the OS default paths on Linux. The production Dockerfile is based on
`debian:bookworm-slim` but skips `apt-get install ca-certificates` for
CI-reliability reasons (the build runner doesn't always have outbound
HTTP). Instead the image ships the pixi environment's CA bundle, and
the deployment sets:

```yaml
- name: SSL_CERT_FILE
  value: "/app/.pixi/envs/default/ssl/cacert.pem"
```

If you're rolling your own Dockerfile and seeing
`InvalidCertificate(UnknownIssuer)` on any HTTPS call out of the pod,
this is the knob.

## Reverse proxy / ingress

uvicorn must run with `--proxy-headers --forwarded-allow-ips='*'` so
that it honours the `X-Forwarded-Proto` header and `request.url_for()`
returns `https://…` URLs. The shipped Dockerfile already does this;
custom CMDs need to preserve it, otherwise OIDC's `redirect_uri` check
will fail ("redirect_uri_mismatch") because the server thinks it's
serving plain HTTP.

A caching proxy or CDN in front of the server must honour
`Cache-Control`: files of private channels and all `/api` answers are
sent as `private` and must not be stored there.

If the ingress host resolves to an address that isn't reachable from
inside the cluster (e.g. `authentik.example.com` points at the ingress
controller's external IP via a split-horizon or private DNS setup), add
a `hostAliases` entry to the pod spec pointing the hostname at the
ingress controller's cluster IP. Otherwise the server can't reach the
OIDC issuer for discovery.

Let the proxy speak HTTP/1.1 with keep-alive to the server. An upload that
is refused (401, 403, 413) is answered before its body was read. On a
connection that closes after the answer (HTTP/1.0, or `Connection: close`,
the default towards upstreams in many nginx versions) the rest of the body can
then cause a reset, and the client may see that instead of the status. For
nginx: `proxy_http_version 1.1;` and `proxy_set_header Connection "";`.

## Temporary disk space

An archive is kept in the temp directory (`TMPDIR`, else `/tmp`) while it is
checked and sent to object storage. The space needed at the busiest moment is

```
(uploads at once + 4 x import jobs at once + reindexes at once) x MAX_FILE_BYTES + 2 GiB
```

An upload request keeps one archive there at a time, however many it brings,
and an import job downloads four at once. The 2 GiB are for upstream repodata
during import previews. A preview of an upstream with sharded repodata needs a
few megabytes. Of one without, it keeps the unpacked `repodata.json` of each
subdir it reads, up to 1 GiB for one file and 3 GiB in all; a preview that
would need more is refused with 502. One preview runs at a time in each server
process, so allow 3 GiB instead of 2 if your users import from very large
channels without shards.

The body of a request is only read once its sender is known to have write
access to the channel.

The Helm chart limits the volume with `tmpVolume.sizeLimit`, `10Gi` by
default: four uploads and one import job at once, with files of 1 GiB.
Kubernetes evicts a pod that exceeds the limit, which breaks off everything it
is doing, so raise it along with `app.uploadMaxFileBytes` or when more happens
at once. If you write your own manifests, set `sizeLimit` on the `emptyDir` for
`/tmp`: without it, a full node evicts pods, not necessarily this one.

With `storage.backend=local` the packages are on a volume of their own and
don't count here. If that is an `emptyDir` too
(`storage.persistence.enabled=false`), an eviction loses them.

## Memory for import previews

The solve of an import preview runs in a process of its own, with a memory limit
of 1 GiB. Allow that much on top of what the server itself needs. The process
ends with the preview, and its memory is free again then. One package of
conda-forge takes 0.1 to 0.4 GB; 95 packages at once, some of them for three
platforms, take up to 0.85 GB.

- A preview that needs more memory than the limit, or more than 120 seconds, is
  refused with 502 and a message that says which. The server goes on.
- Each server process runs one preview at a time. Up to four more wait, 30
  seconds at most, and then get a 503.
- The process gets no database address, session secret or storage credentials.
- The memory limit works on Linux only. Elsewhere the preview runs without one,
  and the log has an `import.preview_without_memory_limit` warning.

The Helm chart's default memory limit, `3Gi`, has room for this.

## Upstream addresses

Any signed-in user can browse an upstream channel by URL, and channel
writers can import from one. The server makes those requests, so it only
connects to **public** addresses for them. Loopback, private, link-local
(cloud metadata included), shared (`100.64.0.0/10`), multicast and
reserved addresses are refused, over IPv4 and IPv6 and on every redirect.

To let users import from an internal channel, list its host or network:

```bash
CONDA_SERVER_UPSTREAM__ALLOWED_INTERNAL='["conda.internal.example", "10.20.0.0/16"]'
```

- A **host name** allows that exact name, whatever it resolves to. No
  scheme, port or wildcard; write an international name in punycode.
- A **network** (CIDR, or a single address) allows every name that
  resolves into it.

If the upstream redirects to another internal host, list that one too. An
invalid entry stops the server at startup. In the Helm chart the setting is
`app.upstreamAllowedInternal`.

What such an upstream sends is limited in size, as received and unpacked, and
a shards index or shard also in time (120 seconds). The limits fit the largest
public channels several times over. An answer over a limit is refused with 502
and a message that names the file and the limit; during an import it is that
file's error. A transfer may be compressed with gzip. One in deflate, br
or zstd is refused; any other `Content-Encoding` is ignored, and the bytes are
taken as they come.

**Mirror channels:** the host in a mirror's URL needs no entry, even if it is
internal, as only admins can enter it. It may also redirect to itself (another
path, port or scheme). When a redirect leads to **another** host, the rules
above apply to that one, on every hop: if it is internal, list it. Otherwise
the client gets a 502, or the cached repodata if there is any, nothing is
stored, and the log has a `mirror.redirect_refused` warning that names the
host.

**With an outgoing proxy** (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`), the
proxy resolves the name and makes the connection, so the server can't check
the address. A request that would go through the proxy is therefore refused
unless its **host name is listed**, public hosts included. List the ones
your users import from, such as `conda.anaconda.org`, and any host they
redirect to. Hosts exempted by `NO_PROXY` are connected to directly and
checked as above. A mirror's own host uses the proxy without being listed;
another host that it redirects to has to be listed, public ones included.

**When upgrading** from a version without the check of a mirror's redirects,
add to the list before you upgrade:

- each internal host, or its network, that a mirror redirects to and that
  isn't the mirror's own host;
- behind an outgoing proxy, the name of each host that a mirror redirects to
  and that isn't its own, such as the file host or CDN of a public channel.

## NetworkPolicy pitfalls (k8s)

If you lock down pods with NetworkPolicy, a few non-obvious egress
targets matter:

- **Kubernetes API**: the `kube-proxy` iptables rules DNAT the
  `10.43.0.1:443` (or whatever your service CIDR gives) to the actual
  control-plane endpoint *before* NetworkPolicy evaluates. So an
  egress rule for `ipBlock: 10.43.0.1/32` won't match — write it
  against the real endpoint IP/port (`kubectl get endpoints -n default
  kubernetes`). Relevant for any sidecar/job that talks to the API,
  including k8up backup pods.
- **Object storage via public ingress**: if your S3 endpoint is
  TLS-terminated at the cluster's ingress controller, egress from the
  app pod to the ingress pod on the websecure port (often `:8443`, not
  `:443` — NetworkPolicy matches pod ports, not service ports).

## Backups

**Postgres**: nightly `pg_dump` is the minimum viable path. The example
deployment uses [k8up](https://k8up.io) with a `PreBackupPod` that runs
`pg_dump | restic backup --stdin` at 03:15 UTC, prunes weekly, and
verifies the restic repo monthly. Wire the k8up `Schedule` / `PreBackupPod`
manifests into your own gitops repo for the full setup, including the
NetworkPolicy entries the backup pod needs.

**Object storage**: rarely backed up directly — mirror-cached bytes are
re-pullable from upstream, and the canonical source for uploaded bytes
is whoever did the upload. If your object-store implementation doesn't
do replication for you, add a separate restic-based backup job.

**Restore drill**: an untested restore isn't really a backup. A
minimally-useful drill:

```bash
# 1. Restore the latest snapshot into a temp directory.
restic -r $RESTIC_REPO restore latest --target /tmp/restore

# 2. Check it decoded to SQL.
head /tmp/restore/conda-server-conda-server-db-dump.sql

# 3. Restore into a scratch DB to prove it replays.
psql -h db -U postgres -c "CREATE DATABASE conda_server_drill;"
psql -h db -U postgres -d conda_server_drill < /tmp/restore/conda-server-conda-server-db-dump.sql
psql -h db -U postgres -d conda_server_drill -c "SELECT count(*) FROM channels;"
```

Good cadence: once per quarter against a junior operator, with the
handbook open.

## Observability

`/metrics` is a Prometheus text-format endpoint with domain metrics:
mirror upstream fetches (by channel + kind), cache hits, admin uploads
/ deletes (by channel), reindex outcomes + duration. Labels are
bounded to finite enums so cardinality stays sane. Add it to your
Prometheus config with either a `ServiceMonitor` (if you run the
operator) or pod-discovery annotations:

```yaml
annotations:
  prometheus.io/scrape: "true"
  prometheus.io/port: "8000"
  prometheus.io/path: "/metrics"
```

Worthwhile alerts (not shipped yet):

- **Backup Job failed in the last 36h** — obvious.
- **Reindex error rate > 0 over 15m** — the background task can fail
  silently; the metric is the canary.
- **Mirror upstream fetch failure rate** — upstream degradation or
  misconfigured credentials.
- **Pod restart count > N in 1h** — catch OOMs + crashloops.

## Issue reporting

conda-server can post its own failures as issues on a GitHub or Forgejo
repository: unhandled errors in request handling (the ones that answer
500), and failed background work: package uploads, imports, mirror
fetches, reindexes, metadata backfills and cleanup sweeps. Upstream
errors (a mirror's upstream returning 404 or timing out) and rejected
input (a malformed archive) are not reported. It is **off by default**.

**1. Give the server a token**, in its environment, never in the admin
panel:

```bash
ISSUE_REPORT_TOKEN=<token>
# or, with the token in a mounted secret:
ISSUE_REPORT_TOKEN_FILE=/run/secrets/issue-report-token
```

- *GitHub*: a fine-grained personal access token for the one repository,
  with **Issues: read and write** and **Metadata: read**. The account
  behind it needs triage or write access to the repository, or GitHub
  silently drops the labels the reporter uses to recognise repeats.
- *Forgejo*: an access token with the `write:issue` and `read:repository`
  scopes, from an account that can write issues and create labels in
  the repository.

For Forgejo, also list the host the token belongs to:

```bash
ISSUE_REPORT_ALLOWED_HOSTS=git.example.com
```

The panel decides where reports go, but only the operator decides where
the token may be sent: without this list, anyone who can edit the panel
could point it at a server of their own and receive the token. GitHub
always means `api.github.com`. Only HTTPS is accepted.

**2. Configure it in the web UI**: **Admin → Issue reporting**. Choose
the forge, the repository (`owner/name`) and, for Forgejo, the instance
URL (`https://git.example.com`; `/api/v1` is added for you). **Test
connection** checks that the token can read the repository and create
issues, and posts nothing. Then tick the switch and save.

**What gets posted.** Each failure is reduced to a *fingerprint*: its
error type, its message with paths, ids, numbers, timestamps, UUIDs and
hex removed, its stack as module and function names, and where it
happened (the route template or job kind). The first occurrence of a
fingerprint opens an issue labelled `failure-fp:<hash>` with the error,
the stack trace, the conda-server version and commit, when it happened
and how often. Repeats are batched into at most one comment an hour
with the count. If the issue was closed, a repeat reopens it. At most
*N* new issues are opened per hour across the deployment (10 unless
changed in the panel); failures held back by the cap are posted once
the hour allows.

**What never gets posted.** Before anything leaves the server the report
is scrubbed of tokens and credentials (including those in URLs, query
strings and `key=value` pairs), header values, cookies, e-mail
addresses, user names, the names of private channels and of the packages
in them, and package file names. Values worth tracing are replaced by a
short keyed hash such as `<channel:3f9a0c1d2e>`. To look one up, find
the `issue_report.refs` event with that hash in conda-server's own log.
The hash is keyed with the session secret, so it can't be reversed by
guessing names.

**When the tracker is down.** Reporting never slows down or fails the
request or job it reports on: failures are queued in memory and posted
by a background task, which retries a failed post with exponential
backoff (up to an hour). The panel lists the latest posts and their
outcomes (posted, error, rate-limited) and the failures seen so far.
A failure is dropped when the in-memory queue overflows, or when the
database still can't store it after a few retries; the panel shows how
many. On shutdown, failures still queued are stored (for a few seconds
at most) and posted after the next start.

## Before you upgrade

The server refuses to start with a weak session secret; earlier releases
started anyway. You are affected if `session_https_only` is `true` (the default) and the secret is
unset, empty, the built-in default or shorter than 32 characters.

**Check the length** without printing the secret; it must be 32 or more, and
0 means unset or empty:

```bash
# In the server's environment:
printf %s "$CONDA_SERVER_AUTH__SESSION_SECRET" | wc -m
# In a Kubernetes Secret:
kubectl get secret -n <namespace> <secret> -o jsonpath='{.data.session-secret}' | base64 -d | wc -m
```

**Set a new one** if needed, made with `openssl rand -hex 32`, in one of:

- the variable `CONDA_SERVER_AUTH__SESSION_SECRET`
- `session_secret` under `[auth]` in `conda-server.toml`
- the Helm value `secrets.values.sessionSecret`, or the key `session-secret`
  of the Secret named in `secrets.existingSecret`

A new secret signs everyone out of the web UI once. API tokens and stored data
are not affected. In [issue reports](#issue-reporting), the same name gets a
different hash than before.

**Rename unprefixed variables.** Settings are now read from `CONDA_SERVER_*`
variables only. Before, a variable with just the field's name also worked:
`ENDPOINT` is now `CONDA_SERVER_STORAGE__ENDPOINT`, `LEVEL` is
`CONDA_SERVER_LOGGING__LEVEL`, and so on for every setting.

**If a new pod refuses to start** in a Helm upgrade, the old pods keep serving,
but the database migration has already run. Set the secret and upgrade again.

## Rolling updates

Once the app is backed by an externalised database and object storage
(i.e. the pod carries no state), a `RollingUpdate` strategy gives
zero-downtime deploys:

```yaml
strategy:
  type: RollingUpdate
  rollingUpdate:
    maxSurge: 1
    maxUnavailable: 0
```

The pod is stateless; scale it horizontally if you need to.

## Debugging checklist

Symptoms you'll probably see at some point, and what they usually mean:

| Symptom | Likely cause |
|---|---|
| `InvalidCertificate(UnknownIssuer)` on any outbound HTTPS | `SSL_CERT_FILE` not pointing at a CA bundle the container can read. |
| `.conda` downloads saved as `.zip` | Object stored without `Content-Disposition` — re-upload, or set the header via storage CLI. |
| "Failed to fetch" / "blocked by CORS policy" on the browser file-view ("Show files"), or the app's in-UI "download was blocked by the browser" hint | Missing CORS rule on the object storage. See [Troubleshooting: browser file listing (CORS)](#troubleshooting-browser-file-listing-cors) for the per-backend fix (S3 / Azure Blob / GCS). |
| Reindex silently "completes" but the DB doesn't reflect the new upload | Check for `S3Credentials -> Mapping` conversion errors in the pod logs. |
| `unknown subdir` on a page refresh of a deep URL like `/channels/foo/packages/bar` | The SPA fallback route isn't ordered after the repodata route. Shouldn't happen with the shipped app; verify nothing reordered it. |
| OIDC `redirect_uri_mismatch` | uvicorn not started with `--proxy-headers`, or the `BASE_URL` env doesn't match the hostname the IdP sees. |
| Sign-in answers 503, "the OIDC provider declares another issuer" | `AUTH__OIDC__ISSUER` isn't the `issuer` in the provider's discovery document, for example an internal address of the provider. The `oidc.issuer_mismatch` log line names both; set the declared one (a trailing slash makes no difference). |
| Pod can't reach its own S3 endpoint | If the endpoint resolves to a private IP outside the cluster, add `hostAliases` pointing the hostname at your ingress controller. |

## Troubleshooting: browser file listing (CORS)

**Symptom.** In the package view, clicking **Show files** fails. The app
shows a hint like *"Couldn't load files — the download was blocked by the
browser"* and links here; the browser devtools console shows a
`TypeError: Failed to fetch` and/or a *"blocked by CORS policy"* warning.

**Cause.** "Show files" downloads the `.conda` and unpacks it *in the
browser* — the server isn't involved in the parse. The download endpoint
302-redirects that fetch to a **presigned URL on your object storage**
(S3 / Azure Blob / GCS), which is a different origin than the app. Unless
the bucket/account has a CORS rule allowing your site's origin, the
browser blocks the response before JavaScript can read it. Browsers
deliberately hide whether a failure was CORS or a plain network error, so
the app can only heuristically suggest CORS — but a missing rule is by far
the most common cause.

The fix is a one-time CORS rule on the storage backend. In every case the
**allowed origin is the app's own origin** (the `scheme://host[:port]` you
load the UI from — the app fills this into its hint automatically; use the
same value below). Allow `GET` and `HEAD`. Local-filesystem backends serve
bytes through the app itself (same origin) and need no CORS rule — a
failure there is a genuine network/server issue, not CORS.

Which backend you run is shown on the **About** page (and in the
`/api/about` response as `storage_backend`).

### S3 / S3-compatible (`storage.backend=s3`)

See [Browser CORS for the "Show files" view](#2-browser-cors-for-the-show-files-view)
above for the full Garage / MinIO / AWS walkthrough. In short: apply a
bucket CORS rule via `PutBucketCors` (`aws s3api put-bucket-cors`, or the
raw S3 API for Garage) allowing `GET`/`HEAD` from your origin.

### Azure Blob (`storage.backend=azure`)

Azure Blob CORS is an **account-level** (blob-service) property — one rule
covers every container. See the
[Azure Blob steps](#2-browser-cors-for-the-show-files-view) above:

```bash
az storage cors add \
  --services b --methods GET HEAD \
  --origins https://conda.example.com \
  --allowed-headers '*' \
  --exposed-headers 'Content-Length,Content-Type,Content-Disposition,ETag' \
  --max-age 3600 \
  --account-name <storage-account> --account-key "$AZURE_STORAGE_KEY"
```

### Google Cloud Storage (`storage.backend=gcs`)

GCS CORS is a **per-bucket** property, set from a JSON file:

```bash
cat > cors.json <<'JSON'
[
  {
    "origin": ["https://conda.example.com"],
    "method": ["GET", "HEAD"],
    "responseHeader": ["Content-Length", "Content-Type", "Content-Disposition", "ETag"],
    "maxAgeSeconds": 3600
  }
]
JSON

# Modern gcloud:
gcloud storage buckets update gs://my-bucket --cors-file=cors.json
# Or legacy gsutil:
gsutil cors set cors.json gs://my-bucket
```

Verify with `gcloud storage buckets describe gs://my-bucket --format='default(cors_config)'`
(or `gsutil cors get gs://my-bucket`).

As with S3, this flow uses `credentials: "same-origin"`, so
`Access-Control-Allow-Credentials` is **not** required on the storage
response — a plain origin allow-list is enough.

## Helm chart

A chart lives at [`deploy/helm/conda-server/`](../deploy/helm/conda-server/).
See its [README](../deploy/helm/conda-server/README.md) for the install
walkthroughs (dev, self-hosted prod, hyperscaler-managed) and the
required-values cheat sheet. It bundles every gotcha from this doc:
optional Postgres StatefulSet, optional CORS post-install Job, optional
NetworkPolicy, optional k8up resources, optional PrometheusRule for the
domain alerts, and a migration step (a hook Job or an init container)
that runs `alembic upgrade head` before the API pod boots.

Garage / MinIO themselves remain out of scope — pre-provision the
bucket with your existing tooling, then let the chart's `bucketCors`
Job attach the CORS rule. The Helm chart is the recommended install
path; wire it into whatever GitOps workflow you already run.
