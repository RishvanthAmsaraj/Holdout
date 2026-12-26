"""The container files: an unprivileged user, a loopback port, a token that must be set, no secrets, pinned images."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

DOCKER = Path(__file__).resolve().parents[1] / "docker"
FILE = (DOCKER / "Dockerfile").read_text()


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((DOCKER / "docker-compose.yml").read_text())
    return loaded


def test_the_image_is_pinned_and_built_in_stages() -> None:
    images = re.findall(r"^FROM (\S+)", FILE, re.M)
    assert len(images) == 3 and all(":" in i and "latest" not in i for i in images)
    assert images[-1].startswith("python:3.12-slim")
    installs = re.findall(r"^RUN uv sync (.*)$", FILE, re.M)
    # not --locked: that would look for the test guard's source, which is not sent to the builder
    assert len(installs) == 2 and all("--frozen --no-dev" in i and "--extra all" in i for i in installs)
    assert "ADD " not in FILE and "curl" not in FILE


def test_it_runs_as_nobody_in_particular() -> None:
    last = FILE.rsplit("\nFROM ", 1)[1]
    assert re.search(r"^USER holdout$", last, re.M) and "--shell /usr/sbin/nologin" in last
    assert "VOLUME /data" in last and "QR_DATA_DIR=/data" in last and "-m 0700 /data" in last
    assert "HEALTHCHECK" in last and "/healthz" in last
    assert last.index("USER holdout") < last.index("ENTRYPOINT")


def test_nothing_secret_is_sent_to_the_builder_or_kept_in_the_files() -> None:
    ignored = (DOCKER / "Dockerfile.dockerignore").read_text().splitlines()
    rules = [r for r in ignored if r and not r.startswith("#")]
    assert rules[0] == "*" and {"**/.env*", "**/secrets"} <= set(rules)
    for text in (FILE, (DOCKER / "docker-compose.yml").read_text()):
        assert "ALLOW_LIVE_TRADING" not in text and not re.search(r"(KEY|SECRET|PASSWORD)\s*[:=]\s*\S", text)


def test_the_services_are_locked_down(compose: dict[str, Any]) -> None:
    services = compose["services"]
    assert set(services) == {"app", "radar", "ollama"} and services["ollama"]["profiles"] == ["llm"]
    for name in ("app", "radar"):
        s = services[name]
        assert s["read_only"] is True and s["cap_drop"] == ["ALL"] and s["volumes"] == ["data:/data"]
        assert "no-new-privileges:true" in s["security_opt"] and "privileged" not in s
    assert services["app"]["ports"] == ["127.0.0.1:8000:8000"]  # this machine only
    assert "ports" not in services["radar"] and "ports" not in services["ollama"]
    assert services["app"]["environment"]["QR_API_TOKEN"].startswith("${QR_API_TOKEN:?")
    assert services["app"]["environment"]["QR_EXECUTION__MODE"] == "${QR_EXECUTION__MODE:-SHADOW}"
    assert "healthcheck" in services["radar"] and "latest" not in services["ollama"]["image"]


def test_the_image_is_built_only_from_what_has_landed() -> None:
    """Building downloads packages and runs the project's build: not for a pull request, and with no token at hand."""
    text = (DOCKER.parent / ".github" / "workflows" / "image.yml").read_text()
    flow = yaml.safe_load(text)
    assert set(flow[True]) == {"push", "workflow_dispatch"} and flow[True]["push"] == {"branches": ["main"]}  # "on"
    assert flow["permissions"] == {"contents": "read"} and "secrets." not in text and "docker push" not in text
    [job] = flow["jobs"].values()
    assert job["steps"][0]["with"]["persist-credentials"] is False
    ran = " ".join(s.get("run", "") for s in job["steps"])
    assert "docker build -f docker/Dockerfile" in ran and "--network none" in ran and "demo --offline" in ran


def test_compose_accepts_the_file_and_insists_on_a_token() -> None:
    docker = shutil.which("docker")
    config = [str(docker), "compose", "-f", str(DOCKER / "docker-compose.yml"), "config", "-q"]
    clean = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
    if docker is None or subprocess.run([docker, "compose", "version"], capture_output=True, check=False).returncode:
        pytest.skip("docker compose is not installed")
    refused = subprocess.run(config, capture_output=True, text=True, env=clean, check=False)
    assert refused.returncode != 0 and "QR_API_TOKEN" in refused.stderr
    done = subprocess.run(config, capture_output=True, text=True, env={**clean, "QR_API_TOKEN": "t" * 32}, check=False)
    assert done.returncode == 0, done.stderr
