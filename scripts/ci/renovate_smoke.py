"""Disposable workload tests for Renovate CI. Only test fixtures enter the containers."""

import contextlib
import re
import secrets
import subprocess
import uuid
from pathlib import Path

import yaml


FIXTURE_PYTHON = "docker.io/library/python:3.15.2-slim"


def docker(*args):
    result = subprocess.run(("docker", *args), timeout=180, text=True, capture_output=True)
    if result.returncode:
        # Never include the complete argv, since it carries synthetic passwords.
        summary = (result.stderr or result.stdout).strip().splitlines()[-4:]
        message = re.sub(r"[a-f0-9]{48}", "[redacted]", " ".join(summary))
        raise RuntimeError(f"Docker {args[0]} failed: {message[:380]}")
    return result.stdout


class Sandbox:
    def __init__(self, directory):
        self.directory = directory
        self.network = "renovate-review-" + uuid.uuid4().hex[:12]
        self.containers = []

    def file(self, name, text):
        path = self.directory / name
        path.write_text(text, encoding="utf-8")
        # Fixtures contain synthesized inputs and are read by unprivileged images.
        path.chmod(0o644)
        return path

    def run(self, image, *arguments, name=None, env=None, mounts=(),
            entrypoint=None, network=True, user=None, tmpfs=None):
        options = ["--network", self.network if network else "none",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        if name:
            container = f"{self.network}-{name}"
            options += ["-d", "--name", container, "--network-alias", name]
        else:
            options.append("--rm")
        for key, value in (env or {}).items():
            options += ["--env", f"{key}={value}"]
        for source, target in mounts:
            options += ["--mount", f"type=bind,src={source},dst={target},readonly"]
        if entrypoint:
            options += ["--entrypoint", entrypoint]
        if user:
            options += ["--user", user]
        if tmpfs:
            options += ["--tmpfs", tmpfs]
        result = docker("run", *options, image, *arguments)
        if name:
            self.containers.append(container)
        return result


@contextlib.contextmanager
def isolated(directory):
    sandbox = Sandbox(directory)
    docker("network", "create", "--internal", sandbox.network)
    try:
        yield sandbox
    finally:
        try:
            if sandbox.containers:
                docker("rm", "-f", *sandbox.containers)
        finally:
            docker("network", "rm", sandbox.network)


def aws_cli(box, image, read):
    buckets = ("zot-registry", "recovery", "lakehouse-data", "screener-recovery",
               "value-screener-recovery")
    credentials = {"AWS_ACCESS_KEY_ID": "smoke-test-user",
                   "AWS_SECRET_ACCESS_KEY": secrets.token_hex(24), "AWS_DEFAULT_REGION": "us-east-1"}
    box.run(read("seaweedfs"), "mini", "-dir=/data", name="s3", entrypoint="/usr/bin/weed",
            user="65534:65534", tmpfs="/data:rw,mode=0770,uid=65534,gid=65534",
            env=credentials | {"S3_BUCKET": buckets[0]})
    cli = 'aws --no-cli-pager --endpoint-url http://s3:8333 s3api'
    script = f"""
tries=0
until {cli} head-bucket --bucket {buckets[0]} >/dev/null 2>&1; do
  tries=$((tries+1))
  [ "$tries" -lt 20 ] || exit 1
  sleep 2
done
for bucket in {" ".join(buckets[1:])}; do
  {cli} create-bucket --bucket "$bucket" >/dev/null
done
for bucket in {" ".join(buckets)}; do
  {cli} head-bucket --bucket "$bucket" >/dev/null
done
"""
    box.run(image, "-ec", script, env=credentials, entrypoint="/bin/sh")


def keycloak(box, image, read):
    credential = secrets.token_hex(24)
    user = "smoke-admin"
    box.run(read("keycloak"), "start-dev", name="keycloak",
            env={"KC_BOOTSTRAP_ADMIN_USERNAME": user, "KC_BOOTSTRAP_ADMIN_PASSWORD": credential})
    realm = box.file("realm.yaml", yaml.safe_dump({
        "realm": "maintenance-smoke", "enabled": True, "registrationAllowed": False,
        "groups": [{"name": "synthetic-group"}],
        "clients": [{"clientId": "synthetic-client", "publicClient": True,
                     "redirectUris": ["https://example.invalid/callback"]}],
    }))
    script = """
java -jar /app/keycloak-config-cli.jar
java -jar /app/keycloak-config-cli.jar
curl -fsS "$KEYCLOAK_URL/realms/maintenance-smoke/.well-known/openid-configuration" >/dev/null
"""
    box.run(image, "-ec", script, entrypoint="/bin/sh", mounts=[(realm, "/config/realm.yaml")], env={
        "KEYCLOAK_URL": "http://keycloak:8080", "KEYCLOAK_USER": user, "KEYCLOAK_PASSWORD": credential,
        "KEYCLOAK_AVAILABILITYCHECK_ENABLED": "true", "KEYCLOAK_AVAILABILITYCHECK_TIMEOUT": "70s",
        "IMPORT_FILES_LOCATIONS": "/config/realm.yaml", "IMPORT_CACHE_ENABLED": "false",
        "IMPORT_REMOTESTATE_ENABLED": "true",
    })


def dagster(box, image, read):
    credential = secrets.token_hex(24)
    # PostgreSQL's standard container starts as root and drops to postgres.
    # The disposable database has no volumes from the host or cluster.
    container = f"{box.network}-postgres"
    box.containers.append(container)
    docker("run", "-d", "--network", box.network, "--network-alias", "postgres", "--name", container,
           "-e", f"POSTGRES_PASSWORD={credential}", read("postgres"))
    fixture = box.file("dagster_case.py", """
import os
import time
import psycopg2
from dagster import DagsterInstance, execute_job, job, op, reconstructable

@op
def probe():
    return 42

@job
def maintenance_smoke():
    probe()

def main():
    for attempt in range(25):
        try:
            with psycopg2.connect(os.environ["DAGSTER_POSTGRES_URL"], connect_timeout=2):
                break
        except psycopg2.OperationalError:
            if attempt == 24:
                raise
            time.sleep(2)
    with DagsterInstance.get() as instance:
        with execute_job(reconstructable(maintenance_smoke), instance=instance,
                         raise_on_error=True) as result:
            assert result.success and result.output_for_node("probe") == 42
            assert instance.get_run_by_id(result.run_id).status.value == "SUCCESS"

if __name__ == "__main__":
    main()
""")
    config = box.file("dagster.yaml", yaml.safe_dump({
        "storage": {"postgres": {"postgres_url": {"env": "DAGSTER_POSTGRES_URL"}}},
    }))
    # The deployed release creates the storage schema, as the cluster's database has it. The
    # candidate then has to run against it unmigrated: the rollout runs no migration either.
    for release in (read("previous"), image):
        box.run(release, "-ec", "mkdir -p /tmp/dagster && cp /case/dagster.yaml /tmp/dagster/ && python /case/dagster_case.py",
                entrypoint="/bin/sh", mounts=[(fixture, "/case/dagster_case.py"), (config, "/case/dagster.yaml")],
                env={"DAGSTER_HOME": "/tmp/dagster",
                     "DAGSTER_POSTGRES_URL": f"postgresql://postgres:{credential}@postgres/postgres"})


def otel(box, image, read):
    files = {role: yaml.safe_load(read(role)) for role in ("agent", "gateway")}
    for role, config in files.items():
        src = box.file(role + "-exact.yaml", yaml.safe_dump(config))
        box.run(image, "validate", "--config=/config.yaml", mounts=[(src, "/config.yaml")], network=False)
    for role, config in files.items():
        # Keep the OTLP receiving, processing and export pipelines. Substitute
        # isolated receivers for the remote stores so all three payloads can be
        # checked without access to the cluster or emitting real telemetry.
        pipelines = config["service"]["pipelines"]
        config["service"]["pipelines"] = {
            name: pipeline | {"receivers": ["otlp"]} for name, pipeline in pipelines.items()
            if "otlp" in pipeline["receivers"]
        }
        for name, spec in config["exporters"].items():
            spec["endpoint"] = {
                "prometheusremotewrite": "http://sink:9000/metrics",
                "otlp/gateway": "collector-gateway:4317",
                "otlphttp/victorialogs": "http://sink:9000/logs",
                "otlphttp/victoriatraces": "http://sink:9000/traces",
            }[name]
        # Both collectors emit metrics. Separate test receivers prove that
        # metrics from each collector can be exported.
        config["exporters"]["prometheusremotewrite"]["endpoint"] += "/" + role
        tmp = box.file(role + "-fixture.yaml", yaml.safe_dump(config))
        box.run(image, "--config=/config.yaml", name=f"collector-{role}", mounts=[(tmp, "/config.yaml")])
    probe = Path(__file__).with_name("renovate_otel_probe.py")
    box.run(FIXTURE_PYTHON, "/probe.py", "serve", name="sink",
            entrypoint="python3", mounts=[(probe, "/probe.py")])
    box.run(FIXTURE_PYTHON, "/probe.py", "send", entrypoint="python3", mounts=[(probe, "/probe.py")])


LOCAL_PATH_DIRECTORY = "cluster/base/infrastructure/00-local-path-provisioner"
LOCAL_PATH_NAMESPACE = "local-path-storage"
ISOLATED_CONTEXT = "kind-renovate-review"


def kubectl(context, *args):
    """Run kubectl against a context, or without one for commands that need no cluster."""
    command = ("kubectl", *(("--context", context) if context else ()), *args)
    result = subprocess.run(command, timeout=240, text=True, encoding="utf-8", capture_output=True)
    if result.returncode:
        # The reviewer prints this, so keep the cause: a bare "command failed" hides what to fix.
        summary = (result.stderr or result.stdout).strip().splitlines()[-4:]
        raise RuntimeError(f"kubectl {args[0]} failed: {' '.join(summary)[:380]}")
    return result.stdout


def repository_files(revision, directory):
    """The text of every file under a directory at a revision, keyed by path."""
    listing = subprocess.run(("git", "ls-tree", "-r", "--name-only", revision, "--", directory),
                             check=True, text=True, encoding="utf-8", capture_output=True, timeout=60)
    return {name: subprocess.run(("git", "show", f"{revision}:{name}"), check=True, text=True,
                                 encoding="utf-8", capture_output=True, timeout=60).stdout
            for name in listing.stdout.splitlines()}


def local_path(context, image, head, directory):
    """Run the provisioner exactly as the PR proposes it, then create and delete a real volume.

    The cluster maintainer reads the same canary Job after the merge, so this is the same
    request on both sides. kind ships its own provisioner in this namespace; it is replaced.
    """
    if context != ISOLATED_CONTEXT:
        raise ValueError("The provisioner test needs the isolated CI cluster")
    files = repository_files(head, LOCAL_PATH_DIRECTORY)
    for name, text in files.items():
        path = Path(directory) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    manifests = Path(directory) / "local-path.yaml"
    manifests.write_text(kubectl(None, "kustomize", str(Path(directory) / LOCAL_PATH_DIRECTORY)),
                         encoding="utf-8")
    ns = ("--namespace", LOCAL_PATH_NAMESPACE)
    for kind, name in (("deployment", "local-path-provisioner"), ("configmap", "local-path-config")):
        kubectl(context, "delete", kind, name, *ns, "--ignore-not-found")
    kubectl(context, "apply", "-f", str(manifests))
    kubectl(context, "rollout", "status", "deployment/local-path-provisioner", *ns, "--timeout=180s")
    running = kubectl(context, "get", "pods", *ns, "-l", "app=local-path-provisioner", "-o",
                      "jsonpath={.items[*].spec.containers[*].image}").split()
    if running != [image]:
        raise RuntimeError(f"The provisioner runs {running}, not the candidate {image}")
    kubectl(context, "create", "job", "ci-canary", *ns, "--from=cronjob/local-path-canary")
    kubectl(context, "wait", "--for=condition=complete", "job/ci-canary", *ns, "--timeout=180s")
    claims = kubectl(context, "get", "pvc", *ns, "-o",
                     'jsonpath={range .items[*]}{.metadata.name} {.spec.volumeName}{"\\n"}{end}')
    volumes = [line.split()[1] for line in claims.splitlines()
               if line.startswith("ci-canary-") and len(line.split()) == 2]
    if len(volumes) != 1:
        raise RuntimeError(f"Expected one volume for the canary, found {len(volumes)}")
    # Deleting the Job deletes its pod, the pod's claim and, through the delete helper pod,
    # the volume. A provisioner that creates but cannot delete fails here.
    kubectl(context, "delete", "job", "ci-canary", *ns)
    kubectl(context, "wait", "--for=delete", f"pv/{volumes[0]}", "--timeout=180s")


def fixture(profile, base, read_at):
    from scripts.ci.renovate_workload_review import DAGSTER, INFRA, OTEL, pod

    if profile == "otel":
        return lambda role: read_at(base, f"{OTEL}/{role}-configmap.yaml")[0]["data"]["config.yaml"]
    if profile == "keycloak":
        image = pod("Deployment", read_at(base, f"{INFRA}/26-keycloak/deployment.yaml"))["containers"][0]["image"]
        return lambda _: image
    if profile == "aws-cli":
        specs = read_at(base, f"{INFRA}/01-seaweedfs/helmrelease.yaml")
        release = next(doc for doc in specs if doc and doc["kind"] == "HelmRelease")
        pinned = release["spec"]["chart"]["spec"]["version"]
        if not re.fullmatch(r"4\.\d+\.0", pinned):
            raise ValueError("Check the SeaweedFS fixture version against the deployed chart")
        return lambda _: "docker.io/chrislusf/seaweedfs:" + pinned.rsplit(".", 1)[0]
    deployed = pod("Deployment", read_at(base, DAGSTER))["containers"][0]["image"]
    return {"postgres": "docker.io/library/postgres:16.15-bookworm", "previous": deployed}.__getitem__


def verify(profile, image, base, read_at, directory, head=None, context=None):
    if profile == "local-path":
        return local_path(context, image, head, directory)
    cases = {"aws-cli": aws_cli, "keycloak": keycloak, "dagster": dagster, "otel": otel}
    with isolated(directory) as box:
        cases[profile](box, image, fixture(profile, base, read_at))
