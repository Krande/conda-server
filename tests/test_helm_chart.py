"""Renders the Helm chart and checks what a template can get wrong silently.

Skipped where the ``helm`` command isn't installed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

CHART = Path(__file__).resolve().parents[1] / "deploy" / "helm" / "conda-server"
HELM = shutil.which("helm")
needs_helm = pytest.mark.skipif(HELM is None, reason="helm is not installed")

INLINE_SECRET = ("secrets.values.sessionSecret=0123456789abcdef0123456789abcdef",)
EXTERNAL_DB = ("externalDatabase.url=postgresql+asyncpg://app:$(DB_PASSWORD)@db.example:5432/app",)
EXISTING_SECRET = ("secrets.existingSecret=mine",)
BUNDLED_DB = ("postgresql.enabled=true", "secrets.values.dbPassword=pw")


def _helm(*sets: str, values: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [str(HELM), "template", "rel", str(CHART)]
    if values:
        cmd += ["-f", str(CHART / "ci" / values)]
    for item in sets:
        cmd += ["--set", item]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def render(*sets: str, values: str | None = None) -> dict[tuple[str, str], dict]:
    result = _helm(*sets, values=values)
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def pod_spec(docs: dict, kind: str = "Deployment", name: str = "rel-conda-server") -> dict:
    return docs[kind, name]["spec"]["template"]["spec"]


def env(container: dict) -> dict[str, dict]:
    return {item["name"]: item for item in container["env"]}


@needs_helm
def test_integer_settings_are_written_as_integers():
    docs = render(*INLINE_SECRET, *EXTERNAL_DB, "app.cleanupIntervalSeconds=2592000")
    api = env(pod_spec(docs)["containers"][0])
    assert api["CONDA_SERVER_UPLOAD__MAX_FILE_BYTES"]["value"] == "1073741824"
    assert api["CONDA_SERVER_UPLOAD__MAX_TOTAL_BYTES"]["value"] == "4294967296"
    assert api["CONDA_SERVER_CLEANUP__INTERVAL_SECONDS"]["value"] == "2592000"


def _hooks_before_install(docs: dict) -> list[tuple[str, str]]:
    return [
        key
        for key, doc in docs.items()
        if "pre-install" in doc["metadata"].get("annotations", {}).get("helm.sh/hook", "")
    ]


@needs_helm
@pytest.mark.parametrize(
    "sets",
    [
        (*INLINE_SECRET, *EXTERNAL_DB),
        (*INLINE_SECRET, *BUNDLED_DB),
        (*EXISTING_SECRET, "postgresql.enabled=true"),
    ],
    ids=["chart-secret", "chart-secret-and-db", "chart-db"],
)
def test_no_hook_waits_for_what_the_chart_creates(sets):
    docs = render(*sets)
    assert _hooks_before_install(docs) == []
    assert pod_spec(docs)["initContainers"][-1]["name"] == "migrate"


@needs_helm
def test_migrations_run_in_a_hook_when_all_they_need_exists():
    docs = render(*EXISTING_SECRET, *EXTERNAL_DB)
    assert _hooks_before_install(docs) == [("Job", "rel-conda-server-migrate-1")]
    assert "initContainers" not in pod_spec(docs)


@needs_helm
@pytest.mark.parametrize("sets", [EXTERNAL_DB, BUNDLED_DB])
def test_migrations_can_be_turned_off(sets):
    docs = render(*INLINE_SECRET, *sets, "migrationJob.enabled=false")
    names = [c["name"] for c in pod_spec(docs).get("initContainers", [])]
    assert "migrate" not in names
    assert _hooks_before_install(docs) == []


def _database(docs: dict) -> dict:
    return docs["StatefulSet", "rel-conda-server-db"]["spec"]


@needs_helm
def test_database_container_is_locked_down():
    [container] = _database(render(*INLINE_SECRET, *BUNDLED_DB))["template"]["spec"]["containers"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        # What the image's entrypoint needs to hand its directories to the
        # postgres user and to become that user.
        "capabilities": {
            "drop": ["ALL"],
            "add": ["CHOWN", "DAC_READ_SEARCH", "FOWNER", "SETGID", "SETUID"],
        },
    }


@needs_helm
def test_database_can_write_where_the_image_does():
    spec = _database(render(*INLINE_SECRET, *BUNDLED_DB))
    pod = spec["template"]["spec"]
    mounts = {m["mountPath"]: m for m in pod["containers"][0]["volumeMounts"]}
    assert set(mounts) == {"/var/lib/postgresql/data", "/var/run/postgresql", "/tmp"}
    assert not any(m.get("readOnly") for m in mounts.values())
    volumes = {v["name"]: v for v in pod["volumes"]}
    for path in ("/var/run/postgresql", "/tmp"):
        assert volumes[mounts[path]["name"]]["emptyDir"] == {}


@needs_helm
def test_database_keeps_its_data_volume():
    # An installed StatefulSet refuses any change to volumeClaimTemplates, and
    # a pod volume named like the claim would hide the data.
    spec = _database(render(*INLINE_SECRET, *BUNDLED_DB))
    pod = spec["template"]["spec"]
    [container] = pod["containers"]
    assert {"name": "data", "mountPath": "/var/lib/postgresql/data"} in container["volumeMounts"]
    assert env(container)["PGDATA"]["value"] == "/var/lib/postgresql/data/pgdata"
    assert "data" not in [v["name"] for v in pod["volumes"]]
    assert spec["volumeClaimTemplates"] == [
        {
            "metadata": {"name": "data"},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "5Gi"}},
            },
        }
    ]


LOCAL = (*INLINE_SECRET, *EXTERNAL_DB)


def _packages(docs: dict) -> tuple[str, dict]:
    """Where the packages volume is mounted, and what it is."""
    spec = pod_spec(docs)
    [mount] = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "packages"]
    [volume] = [v for v in spec["volumes"] if v["name"] == "packages"]
    return mount["mountPath"], volume


@needs_helm
def test_local_storage_is_a_volume_that_outlives_the_release():
    docs = render(*LOCAL)
    path, volume = _packages(docs)
    assert path == "/data"
    assert volume["persistentVolumeClaim"]["claimName"] == "rel-conda-server-packages"
    claim = docs["PersistentVolumeClaim", "rel-conda-server-packages"]
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    # The new pod can't mount a ReadWriteOnce volume the old one still holds.
    strategy = docs["Deployment", "rel-conda-server"]["spec"]["strategy"]
    assert strategy == {"type": "Recreate"}


@needs_helm
def test_local_storage_on_an_existing_claim():
    docs = render(*LOCAL, "storage.persistence.existingClaim=packages", "storage.url=/srv/pkgs")
    path, volume = _packages(docs)
    assert path == "/srv/pkgs"
    assert volume["persistentVolumeClaim"]["claimName"] == "packages"
    assert not [kind for kind, _ in docs if kind == "PersistentVolumeClaim"]


@needs_helm
def test_local_storage_without_persistence_is_an_empty_dir():
    docs = render(*LOCAL, "storage.persistence.enabled=false")
    assert _packages(docs)[1]["emptyDir"] == {}
    assert not [kind for kind, _ in docs if kind == "PersistentVolumeClaim"]


@needs_helm
def test_upgrade_with_values_from_before_persistence_existed():
    # What --reuse-values leaves behind: no storage.persistence key.
    assert "persistentVolumeClaim" in _packages(render(*LOCAL, "storage.persistence=null"))[1]


@needs_helm
@pytest.mark.parametrize(
    ("sets", "message"),
    [
        (("replicas=2",), "replicas=2 needs storage"),
        (("replicas=2", "storage.persistence.enabled=false"), "replicas=2 needs storage"),
        (("storage.url=data",), "must be an absolute directory"),
        (("storage.url=/tmp/",), "must be an absolute directory"),
    ],
)
def test_local_storage_that_cannot_work_is_refused(sets, message):
    result = _helm(*LOCAL, *sets)
    assert result.returncode != 0
    assert message in result.stderr


@needs_helm
def test_several_replicas_with_shared_storage():
    shared = render(*LOCAL, "replicas=2", "storage.persistence.accessModes={ReadWriteMany}")
    bucket = render(*LOCAL, "replicas=2", "storage.backend=s3", "storage.url=s3://b")
    for docs in (shared, bucket):
        assert docs["Deployment", "rel-conda-server"]["spec"]["strategy"]["type"] == "RollingUpdate"
    assert [v["name"] for v in pod_spec(bucket)["volumes"]] == ["tmp"]


@needs_helm
@pytest.mark.parametrize(
    ("backend", "url", "expected"),
    [
        ("local", "/data", set()),
        ("s3", "s3://b", {"ACCESS_KEY_ID", "SECRET_ACCESS_KEY"}),
        ("azure", "az://c", {"ACCESS_KEY_ID", "SECRET_ACCESS_KEY"}),
        ("gcs", "gs://b", {"SECRET_ACCESS_KEY"}),
    ],
)
def test_storage_credentials_reach_the_backends_that_read_them(backend, url, expected):
    docs = render(*LOCAL, f"storage.backend={backend}", f"storage.url={url}")
    prefix = "CONDA_SERVER_STORAGE__"
    api = env(pod_spec(docs)["containers"][0])
    keys = {n.removeprefix(prefix): v for n, v in api.items() if n.endswith(("KEY_ID", "CESS_KEY"))}
    assert set(keys) == expected
    # Optional, so that a cloud identity works without them.
    assert all(v["valueFrom"]["secretKeyRef"]["optional"] for v in keys.values())


@needs_helm
@pytest.mark.parametrize("persistence", ["true", "false"])
@pytest.mark.parametrize(
    ("sets", "expected"),
    [
        ((), {"sizeLimit": "10Gi"}),
        (("tmpVolume.sizeLimit=25Gi",), {"sizeLimit": "25Gi"}),
        (("tmpVolume.sizeLimit=",), {}),
        # What --reuse-values leaves behind from before the key existed.
        (("tmpVolume=null",), {}),
    ],
)
def test_temporary_volume_limit(sets, expected, persistence):
    docs = render(*LOCAL, f"storage.persistence.enabled={persistence}", *sets)
    volumes = {v["name"]: v for v in pod_spec(docs)["volumes"]}
    assert volumes["tmp"]["emptyDir"] == expected
    assert "packages" in volumes


def _dump(docs: dict) -> tuple[str, dict[str, dict]]:
    spec = docs["PreBackupPod", "rel-conda-server-db-dump"]["spec"]
    return spec["backupCommand"], env(spec["pod"]["spec"]["containers"][0])


@needs_helm
def test_backup_dumps_the_bundled_database():
    command, variables = _dump(render(*INLINE_SECRET, *BUNDLED_DB, "k8up.enabled=true"))
    assert "-h rel-conda-server-db " in command
    assert set(variables) == {"PGPASSWORD"}


@needs_helm
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", ""),
        ("?ssl=verify-full", "?sslmode=verify-full"),
        ("?command_timeout=60&ssl=require", "?sslmode=require"),
        ("?command_timeout=60", ""),
    ],
)
def test_backup_dumps_the_external_database(query, expected):
    base = "app:$(DB_PASSWORD)@db.example:5432/app"
    url = f"externalDatabase.url=postgresql+asyncpg://{base}{query}"
    command, variables = _dump(render(*EXISTING_SECRET, url, "k8up.enabled=true"))
    assert "rel-conda-server-db" not in command
    assert variables["DATABASE_URL"]["value"] == f"postgresql://{base}{expected}"
    # $(DB_PASSWORD) is only replaced by a variable listed before it.
    assert list(variables) == ["DB_PASSWORD", "DATABASE_URL"]


@needs_helm
def test_backup_of_a_database_pg_dump_cannot_read_is_refused():
    url = "externalDatabase.url=sqlite+aiosqlite:////data/app.db"
    result = _helm(*EXISTING_SECRET, url, "k8up.enabled=true")
    assert result.returncode != 0
    assert "pg_dump" in result.stderr


def test_default_image_is_the_released_version():
    # The release writes both, so that the default image tag exists.
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    project = tomllib.loads((CHART.parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
    assert chart["appVersion"] == project["project"]["version"]


def _pod_specs(node: object) -> list[dict]:
    if isinstance(node, list):
        return [spec for item in node for spec in _pod_specs(item)]
    if not isinstance(node, dict):
        return []
    found = [node] if isinstance(node.get("containers"), list) else []
    return found + [spec for value in node.values() for spec in _pod_specs(value)]


@needs_helm
@pytest.mark.parametrize("values", ["test-values.yaml", "prod-values.yaml"])
def test_no_pod_gets_service_variables(values):
    # A Service named conda-server would set CONDA_SERVER_PORT=tcp://...
    docs = render(
        "k8up.enabled=true",
        "blobCors.enabled=true",
        "blobCors.accountName=acct",
        "blobCors.allowedOrigin=https://conda.example.com",
        values=values,
    )
    specs = _pod_specs(list(docs.values()))
    assert len(specs) >= 5
    assert all(spec.get("enableServiceLinks") is False for spec in specs)


@needs_helm
def test_backup_repository_password_uses_the_name_k8up_reads():
    docs = render(values="prod-values.yaml")
    rest = docs["Schedule", "rel-conda-server-backup"]["spec"]["backend"]["rest"]
    assert set(rest) == {"url", "userSecretRef", "passwordSecretReg"}


@needs_helm
@pytest.mark.parametrize("kind", ["PrometheusRule", "ConfigMap"])
def test_mirror_alert_counts_refreshes_that_fell_back_to_an_old_copy(kind):
    docs = render(
        *INLINE_SECRET,
        *EXTERNAL_DB,
        "metricsAlerts.enabled=true",
        f"metricsAlerts.kind={kind}",
    )
    if kind == "ConfigMap":
        [text] = docs[kind, "rel-conda-server-alerts"]["data"].values()
        spec = yaml.safe_load(text)
    else:
        spec = docs[kind, "rel-conda-server"]["spec"]
    alerts = {rule["alert"]: rule for group in spec["groups"] for rule in group["rules"]}
    rule = alerts["CondaServerMirrorUpstreamErrorRate"]
    _, index_part = rule["expr"].split("\nor\n")
    assert 'result="stale_fallback"' in index_part
    # Longer than "for", a window would hold a single failed refresh until the alert fires.
    windows = [int(minutes) for minutes in re.findall(r"\[(\d+)m\]", index_part)]
    assert windows and max(windows) < int(rule["for"].removesuffix("m"))
    assert "old index" in rule["annotations"]["description"]
