"""Health monitor tests: Compose-service-driven container checks.

The health check used to discover containers by name substring
(``docker ps --filter name=hindsight``) and count the hits. That let two
failure modes slip through:

* a required service that is gone (production: db up, API stopped) still
  reported "2 service(s) up",
* the optional llama.cpp sidecar was counted as if it were a required
  service.

These tests pin the replacement behaviour: the service list comes from the
deployment's own compose file, every required service is probed
individually, and startup / health / dependency status are reported
separately.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from hindsight_deploy.app import get_compose_file, get_project_name
from hindsight_deploy.memory.api_client import HindsightAPIError
from hindsight_deploy.ops import health as health_module
from hindsight_deploy.ops.health import HealthMonitor, HealthReport

# ── doubles ─────────────────────────────────────────────────────────────


class FakeDocker:
    """Stand-in for `docker` / `docker compose`.

    Dispatches on argv the way the real commands behave:

    * ``docker info --format ...``      -> server version
    * ``docker compose ... ps -q --all S``-> the container id of service S
                                           (empty output when absent)
    * ``docker inspect --format ... ID`` -> the container's state document
    """

    def __init__(self, containers=None, server_version="27.1.1",
                 compose_error=None):
        # service -> {"id":..., "state":..., "health":...}
        self.containers = containers or {}
        self.server_version = server_version
        self.compose_error = compose_error
        self.calls = []

    def run(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        if len(argv) >= 2 and argv[0] == "docker" and argv[1] == "info":
            return subprocess.CompletedProcess(argv, 0, self.server_version + "\n", "")
        if len(argv) >= 2 and argv[0] == "docker" and argv[1] == "compose":
            return self._compose(argv)
        if len(argv) >= 2 and argv[0] == "docker" and argv[1] == "inspect":
            return self._inspect(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _compose(self, argv):
        if self.compose_error:
            return subprocess.CompletedProcess(argv, 1, "", self.compose_error)
        if "ps" not in argv:
            return subprocess.CompletedProcess(argv, 1, "", f"unsupported: {argv}")
        service = argv[-1]
        spec = self.containers.get(service)
        if not spec:
            # Compose prints nothing for a service without a container.
            return subprocess.CompletedProcess(argv, 0, "", "")
        if isinstance(spec, list):
            # A service scaled to several containers: compose prints one id
            # per line.
            return subprocess.CompletedProcess(
                argv, 0, "".join(s["id"] + "\n" for s in spec))
        return subprocess.CompletedProcess(argv, 0, spec["id"] + "\n", "")

    def compose_ps_argvs(self):
        """Every `docker compose ... ps ...` argv that was issued."""
        return [c for c in self.calls if len(c) >= 3
                and c[0] == "docker" and c[1] == "compose" and "ps" in c]

    def _inspect(self, argv):
        container_id = argv[-1]
        specs = []
        for spec in self.containers.values():
            specs.extend(spec if isinstance(spec, list) else [spec])
        for spec in specs:
            if spec.get("id") == container_id:
                state = {"Status": spec.get("state", "running")}
                if spec.get("health"):
                    state["Health"] = {"Status": spec["health"]}
                return subprocess.CompletedProcess(argv, 0, json.dumps(state), "")
        return subprocess.CompletedProcess(argv, 1, "", "no such object")

    def compose_ps_calls(self):
        """Every `docker compose ... ps ...` argv that was issued."""
        return [c for c in self.calls if len(c) >= 3
                and c[0] == "docker" and c[1] == "compose" and "ps" in c]


class FakeApi:
    """Minimal Hindsight API client."""

    def __init__(self, health=None, version=None, error=None):
        self._health = health if health is not None else {
            "status": "healthy", "database": "connected"}
        self._version = version if version is not None else {"api_version": "1.4.0"}
        self._error = error

    def health(self):
        if self._error:
            raise self._error
        return self._health

    def version(self):
        if self._error:
            raise self._error
        return self._version


def install_docker(monkeypatch, docker):
    """Route health.py's subprocess calls to ``docker``."""
    monkeypatch.setattr(health_module.subprocess, "run", docker.run)
    return docker


def install_api(monkeypatch, api=None):
    """Route health.py's Hindsight API client to a fake.

    The CLI builds ``HealthMonitor(settings.mode)`` with no client, so the
    monitor constructs a real ``HindsightClient`` and calls the live API.
    On a developer machine the local stack answers and the test passes; in
    CI there is no stack, the connection is refused, and the check fails for
    a reason that has nothing to do with the behaviour under test.

    Patching the class in the health module makes the CLI tests hermetic:
    they exercise the CLI's rendering, not the API's reachability.
    """
    fake = api if api is not None else FakeApi()
    monkeypatch.setattr(health_module, "HindsightClient", lambda *a, **k: fake)
    return fake


def monitor(mode="basic", containers=None, api=None, **kwargs):
    """Build a monitor whose compose file is the deployment's own."""
    return HealthMonitor(
        mode,
        client=api if api is not None else FakeApi(),
        compose_file=get_compose_file(mode),
        project_name=get_project_name(mode),
        **kwargs,
    )


def check_by_name(report, name):
    for check in report.checks:
        if check.name == name:
            return check
    raise AssertionError(
        f"no check named {name!r}; got {[c.name for c in report.checks]}")


# ── service list comes from the compose file ────────────────────────────


def test_required_services_come_from_the_compose_file():
    """basic needs the API only; production also needs db."""
    basic = monitor("basic")._load_services(get_compose_file("basic"))[0]
    assert {name for name, spec in basic.items() if spec.required} == {"hindsight"}

    production = monitor("production")._load_services(get_compose_file("production"))[0]
    assert {name for name, spec in production.items() if spec.required} == {
        "db", "hindsight"}


def test_llama_profile_name_is_read_from_the_compose_file():
    """The profile name must come from the compose file, not a guess."""
    for mode in ("basic", "production"):
        services, _ = monitor(mode)._load_services(get_compose_file(mode))
        assert services["llama"].profiles == ["local-llm"]
        assert services["llama"].required is False


def test_production_api_depends_on_healthy_db():
    services, _ = monitor("production")._load_services(get_compose_file("production"))
    assert services["hindsight"].depends_on == ["db"]
    assert services["hindsight"].conditions["db"] == "service_healthy"


# ── per-service verdicts ────────────────────────────────────────────────


def test_basic_service_present_and_healthy_passes(monkeypatch):
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("basic").run()

    assert report.healthy, report.to_dict()
    assert check_by_name(report, "service:hindsight").ok
    assert check_by_name(report, "containers").ok
    # The service was probed through Compose, by service name.
    assert any(c[-1] == "hindsight" for c in docker.compose_ps_calls())


def test_basic_service_missing_fails_and_names_the_service(monkeypatch):
    install_docker(monkeypatch, FakeDocker({}))
    report = monitor("basic").run()

    assert not report.healthy
    startup = check_by_name(report, "service:hindsight:startup")
    assert not startup.ok
    assert startup.detail == "missing"
    assert "hindsight" in startup.evidence["service"]
    assert "missing" in check_by_name(report, "service:hindsight").detail


def test_production_missing_db_fails(monkeypatch):
    """The audit's core scenario: db is gone while the API still runs."""
    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("production").run()

    assert not report.healthy
    db_startup = check_by_name(report, "service:db:startup")
    assert not db_startup.ok
    assert db_startup.detail == "missing"
    assert not check_by_name(report, "service:db").ok
    # The summary check names the failing service.
    summary = check_by_name(report, "containers")
    assert not summary.ok
    assert "db" in summary.detail


def test_production_api_stopped_while_db_runs_fails(monkeypatch):
    """The audit's scenario: db is still up, the API container has stopped.

    The old name-substring check reported "2 service(s) up" here.
    """
    install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "running", "health": "healthy"},
        "hindsight": {"id": "cid-app", "state": "exited", "health": "none"},
    }))
    report = monitor("production").run()

    assert not report.healthy
    startup = check_by_name(report, "service:hindsight:startup")
    assert not startup.ok
    assert "exited" in startup.detail
    assert not check_by_name(report, "service:hindsight").ok
    # db itself is fine; only the API service failed.
    assert check_by_name(report, "service:db:startup").ok


def test_production_stopped_container_fails_startup(monkeypatch):
    """A container that exists but has exited is not 'up'."""
    install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "exited", "health": "none"},
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("production").run()

    assert not report.healthy
    startup = check_by_name(report, "service:db:startup")
    assert not startup.ok
    assert "exited" in startup.detail


def test_unhealthy_container_fails_health(monkeypatch):
    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "unhealthy"},
    }))
    report = monitor("basic").run()

    assert not report.healthy
    health = check_by_name(report, "service:hindsight:health")
    assert not health.ok
    assert health.detail == "unhealthy"
    assert health.evidence["health"] == "unhealthy"


def test_container_without_healthcheck_is_not_judged_unhealthy(monkeypatch):
    """No healthcheck means 'unknown', never 'unhealthy'."""
    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running"},
    }))
    report = monitor("basic").run()

    assert report.healthy, report.to_dict()
    health = check_by_name(report, "service:hindsight:health")
    assert health.ok
    assert health.detail == "no healthcheck defined"
    assert health.evidence["health"] is None


def test_startup_health_and_dependency_status_are_separate_checks(monkeypatch):
    """The audit asks for the three dimensions not to be merged."""
    install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "running", "health": "healthy"},
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("production").run()

    names = {check.name for check in report.checks}
    for expected in ("service:hindsight:startup", "service:hindsight:health",
                      "service:hindsight:dependencies"):
        assert expected in names


def test_dependency_status_fails_when_db_is_not_healthy(monkeypatch):
    """service_healthy means the dependency must actually be healthy."""
    install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "running", "health": "unhealthy"},
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("production").run()

    deps = check_by_name(report, "service:hindsight:dependencies")
    assert not deps.ok
    assert "db=unhealthy" in deps.detail


def test_optional_llama_sidecar_is_not_required(monkeypatch):
    """basic without a llama container must still pass."""
    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor("basic").run()

    assert report.healthy, report.to_dict()
    llama = check_by_name(report, "service:llama")
    assert llama.ok
    assert llama.evidence["required"] is False
    assert "optional" in llama.detail


def test_llama_sidecar_is_checked_when_the_profile_is_enabled(monkeypatch):
    """A profiled service becomes required once its profile is active."""
    monkeypatch.setenv("COMPOSE_PROFILES", "local-llm")
    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
        "llama": {"id": "cid-llama", "state": "running", "health": "healthy"},
    }))
    report = monitor("basic").run()

    llama = check_by_name(report, "service:llama")
    assert llama.evidence["required"] is True
    assert report.healthy, report.to_dict()


def test_llama_sidecar_is_probed_with_its_profile(monkeypatch):
    """The probe must enable the profile, otherwise Compose cannot resolve it."""
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    monitor("basic").run()

    llama_calls = [c for c in docker.compose_ps_calls() if c[-1] == "llama"]
    assert llama_calls, "llama service was never probed"
    assert "--profile" in llama_calls[0]
    assert "local-llm" in llama_calls[0]


def test_probe_failure_is_reported_not_silently_passed(monkeypatch):
    """A broken compose probe must fail closed."""
    install_docker(monkeypatch, FakeDocker({}, compose_error="env file not found"))
    report = monitor("basic").run()

    assert not report.healthy
    startup = check_by_name(report, "service:hindsight:startup")
    assert not startup.ok
    assert "probe failed" in startup.detail


def test_compose_probe_falls_back_to_the_example_env_file(tmp_path, monkeypatch):
    """Without a deployment .env the compose file cannot even be parsed.

    `compose ps` is read-only, so the checked-in example is safe to use for
    interpolation; otherwise an undeployed profile would report an opaque
    "probe failed" instead of "service missing".
    """
    compose_file = tmp_path / "hindsight.yaml"
    compose_file.write_text(
        "name: hindsight\n"
        "services:\n"
        "  hindsight:\n"
        "    image: ${HINDSIGHT_IMAGE_TAG:?set HINDSIGHT_IMAGE_TAG in .env}\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.example").write_text("HINDSIGHT_IMAGE_TAG=1.3.0\n",
                                            encoding="utf-8")
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    monitor_ = HealthMonitor("basic", client=FakeApi(),
                              compose_file=compose_file, project_name="hindsight")
    monitor_.run()

    compose_calls = docker.compose_ps_calls()
    assert compose_calls
    assert "--env-file" in compose_calls[0]
    assert str(tmp_path / ".env.example") in compose_calls[0]


def test_compose_probe_prefers_the_deployment_env_file(tmp_path, monkeypatch):
    """The real .env wins over the example when both exist."""
    compose_file = tmp_path / "hindsight.yaml"
    compose_file.write_text("name: hindsight\nservices:\n  hindsight:\n    image: x\n",
                            encoding="utf-8")
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("A=2\n", encoding="utf-8")
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    monitor_ = HealthMonitor("basic", client=FakeApi(),
                              compose_file=compose_file, project_name="hindsight")
    monitor_.run()

    compose_calls = docker.compose_ps_calls()
    assert str(tmp_path / ".env") in compose_calls[0]
    assert ".env.example" not in compose_calls[0]


# ── the other checks keep their behaviour ───────────────────────────────


def test_check_docker_reports_the_server_version(monkeypatch):
    install_docker(monkeypatch, FakeDocker({}, server_version="27.1.1"))
    check = monitor("basic").check_docker()
    assert check.ok
    assert check.detail == "v27.1.1"


def test_check_docker_fails_when_the_daemon_is_unreachable(monkeypatch):
    class Failing(FakeDocker):
        def run(self, argv, **kwargs):
            argv = list(argv)
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "cannot connect")

    install_docker(monkeypatch, Failing())
    check = monitor("basic").check_docker()
    assert not check.ok
    assert check.detail == "docker daemon not reachable"


def test_check_api_reports_status_and_database(monkeypatch):
    install_docker(monkeypatch, FakeDocker())
    api = FakeApi(health={"status": "healthy", "database": "connected"})
    check = monitor("basic", api=api).check_api()
    assert check.ok
    assert check.detail == "status=healthy"
    assert check.evidence["database"] == "connected"


def test_check_api_fails_on_api_error(monkeypatch):
    install_docker(monkeypatch, FakeDocker())
    api = FakeApi(error=HindsightAPIError("connection refused"))
    check = monitor("basic", api=api).check_api()
    assert not check.ok
    assert "connection refused" in check.detail


def test_check_database_requires_a_connected_database(monkeypatch):
    install_docker(monkeypatch, FakeDocker())
    connected = monitor("basic", api=FakeApi(
        health={"status": "healthy", "database": "connected"})).check_database()
    assert connected.ok
    assert connected.detail == "database=connected"

    disconnected = monitor("basic", api=FakeApi(
        health={"status": "healthy", "database": "disconnected"})).check_database()
    assert not disconnected.ok
    assert disconnected.detail == "database=disconnected"


def test_check_version_reports_the_api_version(monkeypatch):
    install_docker(monkeypatch, FakeDocker())
    check = monitor("basic", api=FakeApi(version={"api_version": "1.4.0"})).check_version()
    assert check.ok
    assert check.detail == "api_version=1.4.0"


def test_health_report_keeps_its_public_shape():
    report = HealthReport()
    report.add("api", True, "ok", database="connected")
    assert report.healthy
    assert report.to_dict()["passed"] == 1
    assert report.to_dict()["failed"] == 0
    assert report.to_dict()["checks"][0]["evidence"]["database"] == "connected"


@pytest.mark.parametrize("mode", ["basic", "production"])
def test_report_serialises_to_json_friendly_dict(monkeypatch, mode):
    install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "running", "health": "healthy"},
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    report = monitor(mode).run()
    encoded = json.dumps(report.to_dict())
    assert "service:hindsight" in encoded


def test_services_are_probed_once_per_report(monkeypatch):
    """One report is one snapshot: each service is probed exactly once."""
    docker = install_docker(monkeypatch, FakeDocker({
        "db": {"id": "cid-db", "state": "running", "health": "healthy"},
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    monitor("production").run()

    ps_calls = [c for c in docker.compose_ps_calls() if c[-1] == "hindsight"]
    assert len(ps_calls) == 1


# ── the CLI keeps rendering the report ──────────────────────────────────


def test_cli_prints_each_service_check(monkeypatch):
    """The CLI iterates report.checks; per-service entries must show up."""
    from typer.testing import CliRunner

    from hindsight_deploy import cli as cli_module

    install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    install_api(monkeypatch)
    monkeypatch.setattr(cli_module, "settings",
                        type(cli_module.settings)(mode="basic"))
    monkeypatch.setattr(cli_module, "_llm_settings", lambda: {})

    result = CliRunner().invoke(cli_module.app, ["health"])
    assert result.exit_code == 0, result.output
    assert "service:hindsight" in result.output
    assert "service:hindsight:startup" in result.output
    assert "service:hindsight:health" in result.output
    assert "service:hindsight:dependencies" in result.output


def test_cli_fails_when_a_required_service_is_missing(monkeypatch):
    from typer.testing import CliRunner

    from hindsight_deploy import cli as cli_module

    install_docker(monkeypatch, FakeDocker({}))
    install_api(monkeypatch)
    monkeypatch.setattr(cli_module, "settings",
                        type(cli_module.settings)(mode="basic"))
    monkeypatch.setattr(cli_module, "_llm_settings", lambda: {})

    result = CliRunner().invoke(cli_module.app, ["health"])
    assert result.exit_code == 1
    assert "service:hindsight" in result.output
    assert "missing" in result.output


# ── the probe query itself is shared with the backup subsystem ──────────


def test_compose_probe_includes_stopped_containers(monkeypatch):
    """`ps -q --all` — a stopped container must still be discoverable.

    Without `--all`, compose lists only running containers, so a service
    that crashed would be reported as "missing" instead of "stopped", and
    the two would be indistinguishable.
    """
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": {"id": "cid-app", "state": "running", "health": "healthy"},
    }))
    monitor("basic").run()
    ps_argvs = docker.compose_ps_argvs()
    assert ps_argvs, "no compose ps call was issued"
    for argv in ps_argvs:
        assert "--all" in argv, f"--all missing from {argv}"


def test_running_container_wins_over_a_stale_stopped_one(monkeypatch):
    """A leftover exited container must not shadow the live one.

    After a recreate the old container can still sit in the project. With
    `--all` compose returns both, and taking the first id would report a
    healthy service as stopped.
    """
    install_docker(monkeypatch, FakeDocker({
        "hindsight": [
            {"id": "cid-stale", "state": "exited", "health": ""},
            {"id": "cid-live", "state": "running", "health": "healthy"},
        ],
    }))
    probes, _ = monitor("basic")._probe_services()
    probe = next(p for p in probes if p.spec.name == "hindsight")
    assert probe.state.container_id == "cid-live"
    assert probe.state.state == "running"
    assert probe.state.health == "healthy"


def test_stale_container_first_does_not_win(monkeypatch):
    """The order compose returns the ids in must not decide the winner."""
    install_docker(monkeypatch, FakeDocker({
        "hindsight": [
            {"id": "cid-live", "state": "running", "health": "healthy"},
            {"id": "cid-stale", "state": "exited", "health": ""},
        ],
    }))
    probes, _ = monitor("basic")._probe_services()
    probe = next(p for p in probes if p.spec.name == "hindsight")
    assert probe.state.container_id == "cid-live"


def test_unreadable_container_is_only_a_last_resort(monkeypatch):
    """A container whose state cannot be read never outranks a live one."""
    docker = install_docker(monkeypatch, FakeDocker({
        "hindsight": [
            {"id": "cid-ghost", "state": "running", "health": "healthy"},
            {"id": "cid-live", "state": "running", "health": "healthy"},
        ],
    }))
    # Make the first id uninspectable: compose returns it, inspect fails.
    original_inspect = docker._inspect

    def flaky_inspect(argv):
        if argv[-1] == "cid-ghost":
            return subprocess.CompletedProcess(argv, 1, "", "no such object")
        return original_inspect(argv)

    docker._inspect = flaky_inspect
    probes, _ = monitor("basic")._probe_services()
    probe = next(p for p in probes if p.spec.name == "hindsight")
    assert probe.state.container_id == "cid-live"
