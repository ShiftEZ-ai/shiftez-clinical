"""Check the shared Compose runtime contract."""

import http.client
import os
from pathlib import Path
import re
import time
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def compose():
    return yaml.safe_load((ROOT / "infra/compose.yml").read_text(encoding="utf-8"))


def test_runtime_uses_pinned_images_without_host_exposure():
    config = compose()
    services = config["services"]
    assert set(services) == {"api", "worker", "db", "edge", "migration"}
    assert "name" not in config
    for name, service in services.items():
        assert re.fullmatch(r"\$\{[A-Z_]+:\?required\}@sha256:\$\{[A-Z0-9_]+:\?required\}", service["image"])
        assert service["pull_policy"] == "missing"
        assert service["cgroup_parent"] == "${CGROUP_PARENT:?required}"
        assert re.fullmatch(r"\$\{[A-Z_]+:\?required\}", service["cpus"])
        assert re.fullmatch(r"\$\{[A-Z_]+:\?required\}", service["mem_limit"])
        assert not {"build", "ports", "container_name", "network_mode", "pid", "privileged"} & service.keys()
        assert all(mount["read_only"] and mount["bind"]["create_host_path"] is False
                   for mount in service["volumes"] if isinstance(mount, dict))
        assert all(mount.split(":")[0] in config["volumes"] for mount in service["volumes"] if isinstance(mount, str))
        assert "devices" not in service
        assert service.get("cap_add", []) == (["NET_BIND_SERVICE"] if service is services["edge"] else [])
        if name == "migration":
            assert service["profiles"] == ["ops"]
            assert "restart" not in service
        else:
            assert "profiles" not in service
            assert service["restart"] == "unless-stopped"
            healthcheck = service["healthcheck"]
            assert not healthcheck.get("disable", False)
            for setting in ("start_period", "interval", "timeout"):
                assert re.fullmatch(r"[1-9][0-9]*s", healthcheck[setting])
            assert healthcheck["retries"] > 0
            mode, executable, *_ = healthcheck["test"]
            assert mode in {"CMD", "CMD-SHELL"} and executable.strip()
    assert services["api"]["image"] == services["worker"]["image"] == services["migration"]["image"]
    for volume in config["volumes"].values():
        assert volume["external"] is True
        assert re.fullmatch(r"\$\{[A-Z_]+:\?required\}", volume["name"])


def test_migration_is_explicit_and_runtime_roles_have_separate_inputs():
    config = compose()
    services = config["services"]
    assert config["networks"]["data"]["internal"] is True
    assert config["networks"]["data"]["ipam"]["config"] == [{"subnet": "${DATA_SUBNET:?required}"}]
    assert services["db"]["networks"] == services["migration"]["networks"] == ["data"]
    assert "data" not in services["edge"].get("networks", [])
    assert all("data" in services[name]["networks"] for name in ("api", "worker"))
    assert services["migration"]["command"] == ["python", "scripts/manage.py", "check-migrations"]
    input_dirs = set()
    for name in ("api", "worker", "migration"):
        service = services[name]
        assert service["read_only"] and service["cap_drop"] == ["ALL"]
        assert service["depends_on"] == {"db": {"condition": "service_healthy"}}
        assert service["environment"]["ROTA_ENV"] == "production"
        binds = [mount for mount in service["volumes"] if isinstance(mount, dict)]
        assert len(binds) == (2 if name == "api" else 1)
        database_url_file = service["environment"]["DATABASE_URL_FILE"]
        mount, = (mount for mount in binds if database_url_file.startswith(mount["target"] + "/"))
        input_dirs.add(mount["source"])
    assert len(input_dirs) == 3


def test_only_api_mounts_the_password_policy_file():
    services = compose()["services"]
    key = "ROTA_COMMON_PASSWORDS_FILE"
    assert {name for name, service in services.items() if key in service.get("environment", {})} == {"api"}
    path = services["api"]["environment"][key]
    assert path.startswith("/")
    source = "${API_COMMON_PASSWORDS_FILE:?required}"
    mounts = [
        (name, mount)
        for name, service in services.items()
        for mount in service["volumes"]
        if isinstance(mount, dict) and (mount["target"] == path or mount["source"] == source)
    ]
    assert mounts == [("api", {
        "type": "bind",
        "source": source,
        "target": path,
        "read_only": True,
        "bind": {"create_host_path": False},
    })]


def test_only_api_mounts_the_writable_managed_identity_volume():
    config = compose()
    assert config["volumes"]["identity"] == {"external": True, "name": "${IDENTITY_VOLUME:?required}"}
    mounts = [
        (name, mount)
        for name, service in config["services"].items()
        for mount in service["volumes"]
        if isinstance(mount, str) and mount.split(":")[0] == "identity"
    ]
    assert mounts == [("api", "identity:/var/lib/rota-identity:rw")]
    api = config["services"]["api"]
    assert api["environment"]["ROTA_IDENTITY_USERS_FILE"] == "/var/lib/rota-identity/users"


def test_edge_uses_a_fixed_private_address_and_mounts_tls_files():
    config = compose()
    api = config["services"]["api"]
    edge = config["services"]["edge"]
    assert api["environment"]["FORWARDED_ALLOW_IPS"] == "${EDGE_IPV4:?required}"
    assert edge["networks"] == {"default": {"ipv4_address": api["environment"]["FORWARDED_ALLOW_IPS"]}}
    assert config["networks"]["default"]["ipam"]["config"] == [{
        "subnet": "${RUNTIME_SUBNET:?required}",
        "ip_range": "${RUNTIME_DYNAMIC_SUBNET:?required}",
    }]
    tls, = (mount for mount in edge["volumes"] if isinstance(mount, dict) and mount["target"] == "/run/tls")
    assert tls["source"] == "${EDGE_TLS_DIR:?required}"


def test_database_and_edge_probes_check_their_local_listeners():
    services = compose()["services"]
    assert services["db"]["stop_grace_period"] == "60s"
    assert services["db"]["shm_size"] == "256m"
    assert services["db"]["healthcheck"]["test"][0] == "CMD-SHELL"
    assert "pg_isready -q -h localhost" in services["db"]["healthcheck"]["test"][1]
    assert services["edge"]["healthcheck"]["test"] == [
        "CMD", "wget", "-qO", "/dev/null", "http://localhost:8080/live",
    ]


@pytest.mark.parametrize(("status", "failed"), [(200, False), (503, True)])
def test_api_probe_checks_readiness_with_the_configured_host(monkeypatch, status, failed):
    probe = compose()["services"]["api"]["healthcheck"]["test"]
    dockerfile = (ROOT / "infra/Dockerfile").read_text(encoding="utf-8")
    port = int(re.search(r"^EXPOSE (\d+)$", dockerfile, re.MULTILINE)[1])
    connect = Mock()
    connect.return_value.getresponse.return_value.status = status
    monkeypatch.setattr(http.client, "HTTPConnection", connect)
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://example.invalid")
    assert probe[:3] == ["CMD", "python", "-c"]

    with pytest.raises(SystemExit) as result:
        exec(compile(probe[3], "<api healthcheck>", "exec"), {})
    connect.assert_called_once_with("localhost", port, timeout=3)
    connect.return_value.request.assert_called_once_with(
        "GET", "/health/ready", headers={"Host": "example.invalid"},
    )
    assert result.value.code is failed


@pytest.mark.parametrize(("age", "failed"), [(1, False), (60, True), (-1, True)])
def test_worker_probe_refuses_stale_or_future_heartbeats(monkeypatch, tmp_path, age, failed):
    probe = compose()["services"]["worker"]["healthcheck"]["test"]
    heartbeat = tmp_path / "alive"
    heartbeat.touch()
    now = 1_700_000_000
    os.utime(heartbeat, (now - age, now - age))
    monkeypatch.setenv("ROTA_WORKER_ALIVE_FILE", str(heartbeat))
    monkeypatch.setattr("sys.argv", ["-c", "60"])
    monkeypatch.setattr(time, "time", lambda: now)
    assert probe[:3] == ["CMD", "python", "-c"]
    assert probe[4] == "${WORKER_HEARTBEAT_MAX_AGE_SECONDS:?required}"

    with pytest.raises(SystemExit) as result:
        exec(compile(probe[3], "<worker healthcheck>", "exec"), {})
    assert result.value.code is failed
