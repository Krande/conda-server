# conda-server Helm chart

Packages the conda-server app + everything an operator typically wants
to deploy alongside it.

## Install scenarios

The chart is designed around three install shapes, in order of growing
sophistication.

### 1. Dev / kicking the tyres

Bundled Postgres, packages on a volume, no ingress, no OIDC. Fine
for `helm install` against any cluster (kind, k3d, k3s) just to see
the UI come up.

```bash
helm install dev ./deploy/helm/conda-server \
  --set postgresql.enabled=true \
  --set storage.backend=local \
  --set storage.url=/data \
  --set secrets.values.sessionSecret="$(openssl rand -hex 32)" \
  --set secrets.values.dbPassword="$(openssl rand -hex 16)" \
  --set app.sessionHttpsOnly=false \
  --set 'app.initialAdmins[0]=you@example.com'
```

A reference values file with the same shape lives at
[`ci/test-values.yaml`](./ci/test-values.yaml).

### 2. Self-hosted production

External Postgres + S3-compatible object storage (Garage / MinIO / B2)
+ OIDC + ingress + bucket CORS + alert rules + k8up backups. Designed
for a gitops workflow. See
[`ci/prod-values.yaml`](./ci/prod-values.yaml).

```bash
helm install prod ./deploy/helm/conda-server -f my-values.yaml
```

### 3. Hyperscaler-managed

External managed Postgres (RDS, CloudSQL, Aurora, …) + S3 (real AWS)
+ corporate OIDC. Drop `storage.endpoint` (defaults work), keep
`postgresql.enabled=false`, point `externalDatabase.url` at the
managed cluster, leave `bucketCors.enabled=false` (AWS S3 has its own
CORS UI / Terraform resource).

## Required values cheat-sheet

| Value                              | Required when                                   |
| ---------------------------------- | ----------------------------------------------- |
| `app.baseUrl`                      | always — used for OIDC redirect and UI snippets |
| `secrets.values.sessionSecret`     | unless `secrets.existingSecret` is set          |
| `postgresql.enabled` OR `externalDatabase.url` | always — pick exactly one          |
| `secrets.values.dbPassword`        | when bundled Postgres is enabled OR the external URL uses `$(DB_PASSWORD)` substitution |
| `storage.backend` + `storage.url`  | always                                          |
| `storage.persistence.*`            | when `backend=local` and the defaults (10Gi, default storage class) don't fit |
| `storage.endpoint`                 | when `backend=s3` and the endpoint isn't AWS    |
| `secrets.values.s3AccessKeyId/SecretAccessKey` | when `backend=s3` and not using IAM/instance profile |
| the same two, as account name / account key | when `backend=azure` and not using a managed identity. The account name is needed either way, here or in an `https://<account>.blob.core.windows.net/<container>` URL |
| `secrets.values.s3SecretAccessKey` | when `backend=gcs` and not using workload identity: the service-account JSON |
| `app.oidc.issuer`                  | when OIDC is wanted                             |
| `secrets.values.oidcClientId/Secret` | when `app.oidc.issuer` is set                 |
| `ingress.host`                     | when `ingress.enabled=true`                     |
| `bucketCors.bucket/endpoint/allowedOrigin` | when `bucketCors.enabled=true`          |
| `blobCors.accountName/allowedOrigin` | when `blobCors.enabled=true` (azure backend) |

## Before you upgrade

### From 0.1.x to 0.2.0

Every upgrade to 0.2.0 replaces the API pods, and restarts the bundled
Postgres once. Its data and all resource names stay as they are.

- **Default image.** Without `image.tag` the chart ran the 0.0.1 image; it now
  runs the release named in `appVersion`. The migrations of all releases in
  between are applied, so back up the database first, or set `image.tag` to
  stay where you are.
- **`storage.backend=local`** now creates a 10Gi PVC and mounts it at
  `storage.url`. Set `storage.persistence` first if the default storage class
  doesn't suit: the class can't be changed later. The volume starts empty; copy
  out packages you kept under `/tmp` before you upgrade. Upgrades now have a
  short downtime, and more than one replica needs a ReadWriteMany volume.
- **`storage.backend=azure` or `gcs`** now uses the storage keys in the Secret
  if they are set. Leave them empty to keep using a managed or workload
  identity.
- **`k8up` with an external database** now dumps that database. Set
  `k8up.image` if the server is newer than Postgres 16.
- **Migrations** run in an init container of the API pod, unless you use both
  `externalDatabase.url` and `secrets.existingSecret`: then nothing changes.
- **After a first install that timed out**, delete the Job it left behind:
  `kubectl delete job -l app.kubernetes.io/instance=<release>`.

## How the moving parts fit together

**Migrations**: `alembic upgrade head` runs before new API pods serve, so
they never crashloop on a behind schema. Where it runs depends on what
exists before the release does:

- `externalDatabase.url` + `secrets.existingSecret`: a Job, as a Helm
  pre-install/pre-upgrade hook. If it fails, the release stops there.
- the chart's own Secret or the bundled Postgres: an init container of the
  API pod, because Helm creates both only after the pre-install hooks. If it
  fails, the new pod doesn't start; on a rolling update the old ones keep
  serving. See `kubectl logs <pod> -c migrate`.

Disable both with `migrationJob.enabled=false` if you run alembic out of
band.

**Bundled Postgres** (StatefulSet): single-replica, RWO PVC, no HA.
Good for dev + small prod. Disable + use `externalDatabase.url` for
managed or HA Postgres.

**Local package storage** (`storage.backend=local`): a PVC mounted at
`storage.url`. `helm uninstall` keeps it. On a ReadWriteOnce volume only one
replica is possible and an upgrade stops the old pod first, so there is a
short downtime. `storage.persistence.enabled=false` uses an emptyDir and
loses the packages whenever the pod is replaced.

**Bucket CORS Job** (Helm post-install/post-upgrade hook): runs
`PutBucketCors` against the configured S3 endpoint via curl with
`--aws-sigv4`. Required for the SPA's "Show files" feature when the
storage origin differs from the app origin (every S3-compat self-host).
Idempotent.

**Blob CORS Job** (Helm post-install/post-upgrade hook): the Azure
counterpart, gated on `blobCors.enabled`. Runs `az storage cors add`
(clear-then-add for idempotency) to set a blob-service CORS rule on the
storage account. Azure CORS is account-level, not per-container, so one
rule covers every container. Same purpose as the S3 job: unblock the
SPA's "Show files" cross-origin fetch to `*.blob.core.windows.net`.

**NetworkPolicy** (off by default): one for the API pod (ingress from
your ingress controller's namespace) and one for the bundled Postgres
(ingress only from same-namespace pods, to support sibling backup
PreBackupPods that don't carry stable labels). Egress is intentionally
not restricted by the chart — locking it down requires
deployment-specific knowledge of where your DB / S3 / OIDC live.

**k8up resources** (off by default; needs the k8up operator
pre-installed): nightly `pg_dump → restic backup --stdin` of the bundled
or the external Postgres, weekly prune, monthly repo check. For an
external server newer than `postgresql.image`, set `k8up.image`. Schedules are configurable. Repo + REST
credentials live in operator-managed Secrets you reference by name.

**PrometheusRule / ConfigMap** (off by default): four alert rules
specific to conda-server's domain metrics — reindex failures,
mirror upstream error rate, scrape-target-missing, reindex-stuck.
Pick `metricsAlerts.kind: PrometheusRule` if you have the operator,
`ConfigMap` for plain Prometheus that globs a rules directory.

## Secret management

The chart ships a path of least resistance — set
`secrets.values.*` and the chart creates a Secret for you. **For
production prefer `secrets.existingSecret`** + your favourite secret
operator (External Secrets, Sealed Secrets, Vault Agent Injector,
SOPS) so the secret material doesn't end up rendered into Helm
release history.

The expected key names are configurable via `secretKeys.*` so an
existing Vault layout can map to the chart without renames.

Generate the session secret with `openssl rand -hex 32`. The API pod
refuses to start when it is empty, the built-in default or shorter than
32 characters, unless `app.sessionHttpsOnly` is `false`. The migration
Job doesn't need it.

## Things the chart deliberately leaves out

- **OIDC provider config** — manual, IdP-specific (see
  [`docs/deploying.md`](../../../docs/deploying.md) for the Authentik
  walkthrough).
- **Bundled Garage / MinIO / Ceph** — single-node Garage works but the
  cluster bootstrap (layout assign + key import) is finicky enough
  that it deserves its own chart. Use the `bucketCors` Job to attach a
  CORS rule to a pre-provisioned bucket.
- **Vault `ExternalSecret` CRDs** — too tied to your Vault path
  layout. Manage these in your own gitops repo and point at them via
  `secrets.existingSecret`.
- **ArgoCD `Application` object** — deployment-tool-specific.

## Validating local changes

```bash
helm lint deploy/helm/conda-server
helm template foo deploy/helm/conda-server -f deploy/helm/conda-server/ci/test-values.yaml | kubectl apply --dry-run=client -f -
helm template foo deploy/helm/conda-server -f deploy/helm/conda-server/ci/prod-values.yaml | kubectl apply --dry-run=client -f -
```

The prod-values render references the `monitoring.coreos.com/v1`
PrometheusRule CRD; expect a "no matches for kind" error when applying
against a cluster without prometheus-operator. That's not a chart bug.

## Release process

```bash
# Bump `version` in Chart.yaml when the chart changes. `appVersion` is
# written by the app's release, together with pyproject.toml.
helm package deploy/helm/conda-server -d /tmp
# Push the .tgz to whatever chart registry you use (OCI, ChartMuseum,
# a static HTTP host with helm-repo-index, GitHub Pages, …).
```

There's no automated release publishing yet — the gitops repo
references the chart by path for now.
