{{/*
Standard helpers — name truncation per Helm-chart-best-practices,
labels block reused by every workload, secret-name resolver so the rest
of the templates don't have to ternary every time.
*/}}

{{- define "conda-server.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "conda-server.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "conda-server.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "conda-server.labels" -}}
helm.sh/chart: {{ include "conda-server.chart" . }}
{{ include "conda-server.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "conda-server.selectorLabels" -}}
app.kubernetes.io/name: {{ include "conda-server.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "conda-server.dbSelectorLabels" -}}
app.kubernetes.io/name: {{ include "conda-server.name" . }}-db
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/*
Resolve which Secret to mount. If the operator handed us an existing
one we trust the keys match secretKeys.*; otherwise we'll create one
in templates/secret.yaml from the inline values.
*/}}
{{- define "conda-server.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "conda-server.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Image reference — falls back to the chart's appVersion if no tag is set,
which keeps a freshly-installed chart pinned to a known-good image.
*/}}
{{- define "conda-server.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) -}}
{{- end -}}

{{/*
Compose the database URL. Bundled-postgres path uses the in-namespace
StatefulSet's headless service hostname; external takes the URL verbatim
from values. Either way the password lands via $(DB_PASSWORD) env-sub
so the raw secret never appears in a ConfigMap or rendered manifest.
*/}}
{{- define "conda-server.dbUrl" -}}
{{- if .Values.postgresql.enabled -}}
postgresql+asyncpg://conda-server:$(DB_PASSWORD)@{{ include "conda-server.fullname" . }}-db:5432/conda-server
{{- else -}}
{{- required "Set externalDatabase.url or postgresql.enabled" .Values.externalDatabase.url -}}
{{- end -}}
{{- end -}}

{{/*
"true" when migrations run in a pre-install/pre-upgrade hook Job: only with an
external database and an existing Secret. The bundled Postgres and the chart's
own Secret are created after the pre-install hooks finish (and changed after
the pre-upgrade ones), so a hook would wait for them forever or read the
Secret's old content.
*/}}
{{- define "conda-server.migrateInHook" -}}
{{- if and .Values.secrets.existingSecret (not .Values.postgresql.enabled) -}}
true
{{- end -}}
{{- end -}}

{{/*
The container that brings the schema up to date, for the hook Job and for the
Deployment's init container.
*/}}
{{- define "conda-server.migrateContainer" -}}
- name: migrate
  image: {{ include "conda-server.image" . }}
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  # args: not command: — preserves the Dockerfile's pixi
  # shell-hook ENTRYPOINT so SSL_CERT_FILE/PATH/etc. are set.
  args: ["alembic", "upgrade", "head"]
  env:
    - name: SSL_CERT_FILE
      value: "/app/.pixi/envs/default/ssl/cacert.pem"
    - name: DB_PASSWORD
      valueFrom:
        secretKeyRef:
          name: {{ include "conda-server.secretName" . }}
          key: {{ .Values.secretKeys.dbPassword }}
          optional: {{ not .Values.postgresql.enabled }}
    - name: CONDA_SERVER_DATABASE__URL
      value: {{ include "conda-server.dbUrl" . | quote }}
    - name: CONDA_SERVER_LOGGING__FORMAT
      value: {{ .Values.app.logFormat | quote }}
  securityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    capabilities:
      drop: ["ALL"]
{{- end -}}

{{/*
How storage.backend=local keeps its files: "" for the other backends,
"ephemeral" for an emptyDir, "single" for a volume one node can mount and
"shared" for one that several pods can. Refuses values that can't work.
A release upgraded with --reuse-values has no storage.persistence at all, so
every default is repeated here and in templates/storage.yaml.
*/}}
{{- define "conda-server.localStorage" -}}
{{- if eq .Values.storage.backend "local" -}}
{{- $url := .Values.storage.url -}}
{{- if or (not (hasPrefix "/" $url)) (has (clean $url) (list "/" "/tmp")) -}}
{{- fail (printf "storage.url must be an absolute directory other than / and /tmp when storage.backend=local, got %q" $url) -}}
{{- end -}}
{{- $p := .Values.storage.persistence | default dict -}}
{{- $mode := "ephemeral" -}}
{{- if dig "enabled" true $p -}}
{{- $mode = ternary "shared" "single" (has "ReadWriteMany" ($p.accessModes | default list)) -}}
{{- end -}}
{{- if and (gt (int .Values.replicas) 1) (ne $mode "shared") -}}
{{- fail (printf "replicas=%d needs storage all pods can write to: use s3, azure or gcs, or a volume with storage.persistence.accessModes=[ReadWriteMany]" (int .Values.replicas)) -}}
{{- end -}}
{{- $mode -}}
{{- end -}}
{{- end -}}

{{- define "conda-server.packagesClaim" -}}
{{- dig "existingClaim" "" (.Values.storage.persistence | default dict) | default (printf "%s-packages" (include "conda-server.fullname" .)) -}}
{{- end -}}

{{/*
externalDatabase.url as pg_dump reads it: without the SQLAlchemy driver, and
of the query only asyncpg's "ssl", which libpq calls "sslmode" and gives the
same values. The other options are for the server's driver; libpq refuses
names it doesn't know.
*/}}
{{- define "conda-server.libpqUrl" -}}
{{- $url := include "conda-server.dbUrl" . -}}
{{- if not (regexMatch "^postgresql([+][a-z0-9_]+)?://" $url) -}}
{{- fail "k8up.enabled dumps the database with pg_dump and needs a postgresql+asyncpg:// externalDatabase.url" -}}
{{- end -}}
{{- $parts := splitn "?" 2 $url -}}
{{- regexReplaceAll "^postgresql[^:]*://" $parts._0 "postgresql://" -}}
{{- with regexFind "(^|&)ssl=[a-z-]+" ($parts._1 | default "") -}}
?sslmode={{ regexReplaceAll "^&?ssl=" . "" }}
{{- end -}}
{{- end -}}
