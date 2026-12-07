import os
import signal
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

from .conftest import require_live_session_api


def test_legacy_startup_requires_health_and_session_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stalled = Event()
    release = Event()
    healthy = Event()
    rejected = Event()
    session_ready = Event()

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/session":
                assert self.headers["Accept"] == "application/json"
                if rejected.is_set():
                    self._respond(b"[]")
                    session_ready.set()
                else:
                    self._respond(b"{}")
                    rejected.set()
                return
            if self.path != "/global/health":
                self.send_error(404)
                return
            if not stalled.is_set():
                stalled.set()
                release.wait()
                return
            self._respond(b'{"healthy":true,"version":"1.18.18"}')
            healthy.set()

        def _respond(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _startup_files(tmp_path) as github_env, _startup_server(HealthHandler, release, monkeypatch) as url:
        script = Path(__file__).resolve().parents[1] / ".github/scripts/start-legacy-proof-server.sh"
        result = _run_startup(script, tmp_path, url, github_env)
        assert result.returncode == 0, result.stderr
        assert stalled.is_set() and healthy.is_set()
        assert rejected.is_set() and session_ready.is_set()
        for line in github_env.read_text().splitlines():
            name, value = line.split("=", 1)
            monkeypatch.setenv(name, value)
        require_live_session_api(url)
        _assert_isolated_server_state(tmp_path)


def _assert_isolated_server_state(tmp_path: Path) -> None:
    database, config, state, cache, data, disable_update = (tmp_path / "child-environment").read_text().splitlines()
    root = Path(database).parent
    assert root.parent == tmp_path
    assert root != tmp_path
    assert root.stat().st_mode & 0o777 == 0o700
    assert Path(config) == root / "config" and Path(config).is_dir()
    prepared = Path(config) / "opencode"
    assert (prepared / "package-lock.json").read_text() == '{"lockfileVersion":3}'
    assert (prepared / "node_modules" / ".installation-complete").is_file()
    assert not (tmp_path / "opencode-legacy-config").exists()
    assert Path(state) == root / "state" and Path(state).is_dir()
    assert Path(cache) == root / "cache" and Path(cache).is_dir()
    assert Path(data) == root / "data" and Path(data).is_dir()
    auth = Path(data) / "opencode" / "auth.json"
    assert auth.read_text() == "{}"
    assert auth.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / ".local/share/opencode/auth.json").exists()
    assert disable_update == "true"


@contextmanager
def _startup_files(tmp_path: Path) -> Iterator[Path]:
    prepared = tmp_path / "opencode-legacy-config"
    (prepared / "node_modules").mkdir(parents=True)
    (prepared / "node_modules" / ".installation-complete").touch()
    (prepared / "package-lock.json").write_text('{"lockfileVersion":3}')
    legacy = tmp_path / "opencode-legacy" / "opencode"
    legacy.parent.mkdir()
    legacy.write_text(
        "#!/bin/sh\n"
        'test -z "${OPENCODE_AUTH_JSON+x}" || exit 1\n'
        'printf "%s\\n" "${OPENCODE_DB-}" "${XDG_CONFIG_HOME-}" "${XDG_STATE_HOME-}" '
        '"${XDG_CACHE_HOME-}" "${XDG_DATA_HOME-}" "${OPENCODE_DISABLE_AUTOUPDATE-}" > "$RUNNER_TEMP/child-environment"\n'
        "exec sleep 60\n"
    )
    legacy.chmod(0o700)
    github_env = tmp_path / "github-env"
    github_env.touch()
    pid_file = tmp_path / "opencode-serve.pid"
    try:
        yield github_env
    finally:
        if pid_file.exists():
            os.kill(int(pid_file.read_text()), signal.SIGTERM)


@contextmanager
def _startup_server(handler: type[BaseHTTPRequestHandler], release: Event, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, socket.socket() as proxy:
        proxy.bind(("127.0.0.1", 0))
        proxy.listen()
        for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.getsockname()[1]}")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            release.set()
            server.shutdown()
            thread.join()


def _run_startup(script: Path, tmp_path: Path, url: str, github_env: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "OPENCODE_AUTH_JSON": "{}",
            "OPENCODE_BASE_URL": url,
            "GITHUB_ENV": str(github_env),
            "OPENCODE_DB": str(tmp_path / "ambient.db"),
            "XDG_CONFIG_HOME": str(tmp_path / "ambient-config"),
            "XDG_STATE_HOME": str(tmp_path / "ambient-state"),
            "XDG_CACHE_HOME": str(tmp_path / "ambient-cache"),
            "XDG_DATA_HOME": str(tmp_path / "ambient-data"),
            "OPENCODE_DISABLE_AUTOUPDATE": "false",
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
