"""Issue #27: exercise the production CLI against the pinned, real v2 server."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from opencode_manager.client import OpenCodeManagerClient, SubmissionRequest, WaitConfig, observed_identity
from opencode_manager.config import SessionContext, session_headers
from opencode_manager.errors import OpxError, PromptDeliveryError
from opencode_manager.v2 import SessionAPI, object_payload

from .conftest import LiveRuntime, require_live_session_api


class _EchoProvider(BaseHTTPRequestHandler):
    """Only the model provider is a fixture; OpenCode owns all session state."""

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        last = body["messages"][-1]["content"]
        assert isinstance(last, str)
        chunks = [
            {"delta": {"role": "assistant", "content": f"proof:{last}"}, "finish_reason": None},
            {"delta": {}, "finish_reason": "stop"},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choice in chunks:
            event = {
                "id": "chatcmpl-proof",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, **choice}],
            }
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@contextmanager
def _runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    binary_env: str,
    version: str,
    handler: type[BaseHTTPRequestHandler] = _EchoProvider,
    database: Path | None = None,
    unavailable_ui_proxy: str | None = None,
) -> Iterator[httpx.Client]:
    binary = os.environ.get(binary_env)
    if not binary:
        pytest.skip(f"Set {binary_env} to the OpenCode {version} executable.")
    binary = str(Path(binary).resolve())
    assert subprocess.check_output([binary, "--version"], text=True).strip() == version
    password = secrets.token_urlsafe(32)
    provider = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        settings = {
            "baseURL": f"http://127.0.0.1:{provider.server_port}/v1",
            "apiKey": secrets.token_urlsafe(32),
        }
        if version == "1.18.18":
            config = {
                "provider": {
                    "proof": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "Proof",
                        "options": settings,
                        "models": {"echo": {"name": "Echo"}, "other": {"name": "Other"}},
                    }
                },
                "model": "proof/other",
                "default_agent": "proof-agent",
                "agent": {
                    "proof-agent": {
                        "mode": "primary",
                        "prompt": "Echo the prompt.",
                        "model": "proof/echo",
                    }
                },
            }
        else:
            config = {
                "providers": {
                    "proof": {
                        "package": "@opencode/ai/providers/openai-compatible",
                        "settings": settings,
                        "models": {"echo": {}, "other": {}},
                    }
                },
                "model": "proof/other",
                "default_agent": "build",
                "agents": {"proof-agent": {"mode": "primary", "system": "Echo the prompt."}},
            }
        (workspace / "opencode.json").write_text(json.dumps(config), encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {"PATH": os.environ["PATH"]}
        if unavailable_ui_proxy is not None:
            env.update(
                {
                    "OPENCODE_DISABLE_EMBEDDED_WEB_UI": "true",
                    "HTTPS_PROXY": unavailable_ui_proxy,
                    "HTTP_PROXY": unavailable_ui_proxy,
                    "NO_PROXY": "127.0.0.1",
                }
            )
        if database is not None:
            env["OPENCODE_DB"] = str(database)
        if version != "1.18.18":
            env["OPENCODE_SERVER_PASSWORD"] = password
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
            path = tmp_path / key.lower()
            path.mkdir()
            env[key] = str(path)
        url = f"http://127.0.0.1:{port}"
        with (tmp_path / "server.log").open("w+") as log:
            proc = subprocess.Popen(
                [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=workspace,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                monkeypatch.setenv("OPENCODE_BASE_URL", url)
                auth = None
                if version == "1.18.18":
                    monkeypatch.delenv("OPENCODE_SERVER_USERNAME", raising=False)
                    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
                else:
                    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "opencode")
                    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", password)
                    auth = ("opencode", password)
                monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
                monkeypatch.chdir(workspace)
                with httpx.Client(base_url=url, auth=auth, timeout=30) as http:
                    deadline = time.monotonic() + 60
                    last_error = "No successful health response"
                    while time.monotonic() < deadline:
                        assert proc.poll() is None, (tmp_path / "server.log").read_text()
                        try:
                            health_path = "/global/health" if version == "1.18.18" else "/api/session/active"
                            if http.get(health_path, timeout=2).status_code == 200:
                                break
                        except httpx.TransportError as exc:
                            last_error = str(exc)
                        time.sleep(0.1)
                    else:
                        pytest.fail(f"OpenCode {version} did not become ready: {last_error}")
                    yield http
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join()


@pytest.fixture
def v2_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_232_BIN", version="opencode v2.3.2") as http:
        yield http


@pytest.fixture(name="legacy_runtime")
def _legacy_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_LEGACY_BIN", version="1.18.18") as http:
        yield http


def _cli(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "opencode_manager.cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_legacy_doctor_proves_api_reachability_without_web_ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as unavailable_proxy:
        unavailable_proxy.bind(("127.0.0.1", 0))
        proxy_url = f"http://127.0.0.1:{unavailable_proxy.getsockname()[1]}"
        with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_LEGACY_BIN", version="1.18.18", unavailable_ui_proxy=proxy_url) as http:
            try:
                ui = http.get("/app", timeout=3)
            except httpx.TransportError:
                ui = None
            assert ui is None or ui.status_code != 200
            before = http.get("/session").json()
            assert isinstance(before, list)

            _assert_legacy_doctor(http, before)


def _assert_legacy_doctor(http: httpx.Client, before: list[object]) -> None:
    def forbid_transitional_route(request: httpx.Request) -> None:
        assert request.url.path != "/api/session/active"

    http.event_hooks["request"].append(forbid_transitional_route)
    assert not SessionAPI.detect(http)
    require_live_session_api(str(http.base_url).rstrip("/"))
    report = json.loads(_cli("doctor", "--json"))
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["server_app"]["ok"] is True
    assert "/session returned valid session data." == checks["server_app"]["detail"]
    assert checks["server_health"]["ok"] is True
    assert http.get("/session").json() == before


def test_v232_transcript_and_continuation(v2_runtime: httpx.Client) -> None:
    http = v2_runtime
    directory = str(Path.cwd())
    response = http.post(
        "/api/session",
        json={"title": "Pinned regression", "location": {"directory": directory}},
    )
    response.raise_for_status()
    session_id = response.json()["data"]["id"]
    path = f"/api/session/{session_id}"
    try:
        for old in (f"/session/{session_id}", f"/session/{session_id}/message"):
            response = http.get(old)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/html")
        http.post(f"{path}/agent", json={"agent": "proof-agent"}).raise_for_status()
        http.post(f"{path}/model", json={"model": {"providerID": "proof", "id": "echo"}}).raise_for_status()
        for index in range(26):
            http.post(f"{path}/prompt", json={"text": f"turn-{index}"}).raise_for_status()
            http.post(f"/api/experimental/session/{session_id}/wait").raise_for_status()
        export = http.get(f"/api/experimental/session/{session_id}/export")
        export.raise_for_status()
        raw = export.json()["data"]["messages"]
        assert len(raw) > 50
        first_page = http.get(f"{path}/message", params={"order": "asc", "limit": 50})
        first_page.raise_for_status()
        assert len(first_page.json()["data"]) == 50
        assert first_page.json()["cursor"]["next"]
        with OpenCodeManagerClient() as client:
            session = client.get_session(session_id)
            assert session["directory"] == directory
            normalized = client.list_messages(session_id)
            assert [object_payload(message["info"], "info")["id"] for message in normalized] == [message["id"] for message in raw]
            assert observed_identity(normalized) == ("proof-agent", "proof/echo#default")
        rendered = json.loads(_cli("transcript", session_id, "--json"))
        assert rendered["directory"] == directory
        assert [turn["userPrompt"] for turn in rendered["turns"]] == [f"turn-{index}" for index in range(26)]
        assert [[message["text"] for message in turn["assistantMessages"]] for turn in rendered["turns"]] == [[f"proof:turn-{index}"] for index in range(26)]
        assert [event["id"] for event in rendered["events"]] == [message["id"] for message in raw if message["type"] not in {"user", "assistant"}]
        result = json.loads(_cli("chat", session_id, "continued", "--json"))
        assert result["assistantMessage"] == "proof:continued"
        export = http.get(f"/api/experimental/session/{session_id}/export")
        export.raise_for_status()
        assistants = [message for message in export.json()["data"]["messages"] if message["type"] == "assistant"]
        assert len(assistants) == 27
        assert assistants[-1]["agent"] == "proof-agent"
        assert assistants[-1]["model"]["id"] == "echo"
        assert assistants[-1]["model"]["providerID"] == "proof"
        rendered = json.loads(_cli("transcript", session_id, "--json"))
        assert len(rendered["turns"]) == 27
        assert rendered["turns"][-1]["userPrompt"] == "continued"
        assert rendered["turns"][-1]["assistantMessages"][0]["text"] == "proof:continued"
        markdown = _cli("transcript", session_id)
        assert "proof:continued" in markdown
    finally:
        http.delete(path).raise_for_status()


def test_legacy_proof_provider_requires_connected_configured_model(legacy_runtime: httpx.Client, tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / ".github/scripts/check-legacy-proof-provider.sh"
    config = json.loads(Path("opencode.json").read_text())
    agent = config["default_agent"]
    selected = tmp_path / "selected-proof.json"
    for model, expected_status, expected_message in (
        ("proof/echo", 0, "available on a connected provider"),
        ("proof/missing", 1, "unavailable on the connected provider"),
        ("unconnected/echo", 1, "not connected"),
    ):
        config["agent"][agent]["model"] = model
        selected.write_text(json.dumps(config))
        _assert_provider_check(script, selected, expected_status, expected_message)
        assert str(legacy_runtime.base_url).startswith("http://127.0.0.1:")


def _assert_provider_check(script: Path, selected: Path, expected_status: int, expected_message: str) -> None:
    result = subprocess.run(
        ["bash", str(script), str(selected)],
        capture_output=True,
        text=True,
        timeout=70,
        check=False,
    )
    assert result.returncode == expected_status, result.stderr
    assert expected_message in result.stdout + result.stderr
    assert "apiKey" not in result.stdout + result.stderr


def test_legacy_opening_turn_uses_agent_model_without_history(legacy_runtime: httpx.Client) -> None:
    http = legacy_runtime
    result = json.loads(_cli("begin-session", "opening", "--agent", "proof-agent", "--json"))
    session_id = result["sessionID"]
    try:
        _cli("wait", session_id)
        response = http.get(f"/session/{session_id}/message")
        response.raise_for_status()
        messages = response.json()
        assert observed_identity(messages) == ("proof-agent", "proof/echo")
        rendered = json.loads(_cli("transcript", session_id, "--json"))
        assert len(rendered["turns"]) == 1
        assert rendered["turns"][0]["userPrompt"] == "opening"
        assert rendered["turns"][0]["assistantMessages"][0]["text"] == "proof:opening"
        continued = json.loads(_cli("chat", session_id, "continued", "--json"))
        assert continued["assistantMessage"] == "proof:continued"
        response = http.get(f"/session/{session_id}/message")
        response.raise_for_status()
        assert observed_identity(response.json()) == ("proof-agent", "proof/echo")
    finally:
        http.delete(f"/session/{session_id}").raise_for_status()


def test_legacy_busy_state_matches_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    release = threading.Event()

    class HeldProvider(_EchoProvider):
        def do_POST(self) -> None:
            entered.set()
            assert release.wait(30)
            super().do_POST()

    with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_LEGACY_BIN", version="1.18.18", handler=HeldProvider) as http:
        other = Path.cwd() / "other workspace"
        other.mkdir()
        headers = session_headers(SessionContext(directory=str(other)))
        response = http.post("/session", headers=headers, json={"title": "Busy state proof"})
        response.raise_for_status()
        session_id = response.json()["id"]
        try:
            http.post(
                f"/session/{session_id}/prompt_async",
                headers=headers,
                json={"agent": "proof-agent", "model": {"providerID": "proof", "modelID": "echo"}, "parts": [{"type": "text", "text": "status proof"}]},
            ).raise_for_status()
            assert entered.wait(25)
            response = http.get("/session/status", headers=headers)
            response.raise_for_status()
            assert response.json()[session_id]["type"] == "busy"
            with OpenCodeManagerClient() as client:
                assert client.session_status(session_id) == "busy"
            runtime = LiveRuntime(str(http.base_url).rstrip("/"), other)
            with pytest.raises(subprocess.TimeoutExpired, match="OpenCode state: busy; messages: 1 user, 1 assistant"):
                runtime.run("wait", session_id, timeout=1)
        finally:
            release.set()


def test_legacy_delete_cancels_inflight_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    release = threading.Event()

    class HeldProvider(_EchoProvider):
        def do_POST(self) -> None:
            entered.set()
            assert release.wait(30)
            super().do_POST()

    with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_LEGACY_BIN", version="1.18.18", handler=HeldProvider) as http:
        session_id = json.loads(_cli("begin-session", "Held prompt", "--agent", "proof-agent", "--json"))["sessionID"]
        try:
            assert entered.wait(25)
            status = http.get("/session/status")
            status.raise_for_status()
            assert status.json()[session_id]["type"] == "busy"
            assert _cli("delete", session_id).strip() == session_id
            assert http.get(f"/session/{session_id}").status_code == 404
            status = http.get("/session/status")
            status.raise_for_status()
            assert session_id not in status.json()
        finally:
            release.set()


def test_legacy_wait_reports_terminal_provider_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class RejectProvider(_EchoProvider):
        def do_POST(self) -> None:
            body = json.dumps({"error": {"message": "proof request rejected", "type": "invalid_request_error", "code": "invalid_request_error"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _runtime(tmp_path, monkeypatch, binary_env="OPENCODE_LEGACY_BIN", version="1.18.18", handler=RejectProvider):
        with OpenCodeManagerClient() as client:
            session_id = str(client.create_session(title="Provider failure proof")["id"])
            client.submit_prompt_no_wait(session_id, SubmissionRequest(prompt="opening", visibility="chat", agent="proof-agent"))
            with pytest.raises(PromptDeliveryError, match=r"APIError.*400"):
                client.wait_until_idle(session_id, timeout_sec=12, wait=WaitConfig(require_new_assistant=True))
            with pytest.raises(PromptDeliveryError, match=r"APIError.*400"):
                client.wait_until_idle(session_id, timeout_sec=4)
            runtime = LiveRuntime(os.environ["OPENCODE_BASE_URL"], Path.cwd())
            diagnostic = runtime._timeout_state(("wait", session_id))
            assert "assistant errors: 1; HTTP error statuses: [400]" in diagnostic
            assert "proof request rejected" not in diagnostic


def _create_persisted_session(http: httpx.Client, version: str) -> str:
    if version == "1.18.18":
        session_id = json.loads(_cli("begin-session", "persist me", "--agent", "proof-agent", "--json"))["sessionID"]
        _cli("wait", session_id)
    else:
        directory = str(Path.cwd())
        response = http.post("/api/session", json={"title": "Offline proof", "location": {"directory": directory}})
        response.raise_for_status()
        session_id = response.json()["data"]["id"]
        path = f"/api/session/{session_id}"
        http.post(f"{path}/agent", json={"agent": "proof-agent"}).raise_for_status()
        http.post(f"{path}/model", json={"model": {"providerID": "proof", "id": "echo"}}).raise_for_status()
        http.post(f"{path}/prompt", json={"text": "persist me"}).raise_for_status()
        http.post(f"/api/experimental/session/{session_id}/wait").raise_for_status()
    return session_id


def _persist_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary_env: str, version: str, database: Path) -> tuple[str, object, str]:
    with _runtime(tmp_path, monkeypatch, binary_env=binary_env, version=version, database=database) as http:
        session_id = _create_persisted_session(http, version)
        expected = json.loads(_cli("transcript", session_id, "--json"))
        assert expected["turns"][0]["assistantMessages"][0]["text"] == "proof:persist me"
        server_url = str(http.base_url).rstrip("/")
        from opencode_manager import transcript_source
        from opencode_manager.transcript import render_transcript_json

        with monkeypatch.context() as live_env:
            live_env.delenv("OPENCODE_BASE_URL")
            live_env.setenv("PATH", str(tmp_path / "no-executable"))
            live_env.setattr(transcript_source, "DEFAULT_BASE_URL", server_url)
            assert render_transcript_json(transcript_source.fetch_transcript(session_id)) == expected
            with pytest.raises((httpx.HTTPStatusError, OpxError)):
                transcript_source.fetch_transcript("ses_not_found")
    assert database.is_file()
    with pytest.raises(httpx.ConnectError):
        httpx.get(server_url, timeout=1, trust_env=False)
    return session_id, expected, server_url


_COLLISION_SCRIPT = """
import sys
from opencode_manager import cli, transcript_source
allocate = transcript_source._free_port
occupied = int(sys.argv.pop(1))
def occupied_once():
    transcript_source._free_port = allocate
    return occupied
transcript_source._free_port = occupied_once
cli.main()
"""


def _assert_transcript_bind_retry(unrelated: socket.socket, session_id: str, env: dict[str, str], expected: object) -> None:
    retry = subprocess.run(
        [sys.executable, "-c", _COLLISION_SCRIPT, str(unrelated.getsockname()[1]), "transcript", session_id, "--json"],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert retry.returncode == 0, retry.stderr
    assert json.loads(retry.stdout) == expected
    with socket.create_connection(unrelated.getsockname(), timeout=1):
        conn, _ = unrelated.accept()
        conn.close()


def _offline_environment(tmp_path: Path, binary_env: str, database: Path) -> tuple[dict[str, str], Path]:
    executable = Path(os.environ[binary_env]).resolve()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "server-pids"
    wrapper = bin_dir / "opencode"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" = serve ]; then echo "$$ $5" >> {shlex.quote(str(pid_file))}; fi\nexec {shlex.quote(str(executable))} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "OPENCODE_DB": str(database), "OPENCODE_API_KEY": "not-the-private-password"}
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        env[key] = str(tmp_path / key.lower())
    return env, pid_file


@pytest.mark.parametrize(("binary_env", "version"), [("OPENCODE_232_BIN", "opencode v2.3.2"), ("OPENCODE_LEGACY_BIN", "1.18.18")])
def test_offline_transcript_reopens_persisted_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary_env: str, version: str) -> None:
    database = tmp_path / "custom.sqlite"
    session_id, expected, server_url = _persist_transcript(tmp_path, monkeypatch, binary_env, version, database)

    env, pid_file = _offline_environment(tmp_path, binary_env, database)
    args = [sys.executable, "-m", "opencode_manager.cli", "transcript", session_id, "--json"]

    def run(*extra: str, environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*args, *extra], env=env if environment is None else environment, text=True, capture_output=True, timeout=60, check=False)

    def assert_reaped(count: int) -> None:
        launches = [tuple(map(int, line.split())) for line in pid_file.read_text().splitlines()]
        assert len(launches) == count
        for pid, port in launches:
            assert port not in (0, 4096)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    _assert_concurrent_exports(args, env, session_id, expected, assert_reaped)
    _assert_standalone_export(session_id, env, expected, assert_reaped)
    _assert_render_failure(session_id, env, assert_reaped)
    _assert_store_rejections(run, env, server_url, tmp_path, assert_reaped)


def _assert_concurrent_exports(args: list[str], env: dict[str, str], session_id: str, expected: object, assert_reaped: Callable[[int], None]) -> None:
    with socket.socket() as unrelated:
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen()
        with (
            subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first,
            subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as second,
        ):
            first_out, first_err = first.communicate(timeout=60)
            second_out, second_err = second.communicate(timeout=60)
            assert first.returncode == 0, first_err
            assert second.returncode == 0, second_err
            assert json.loads(first_out) == expected == json.loads(second_out)
        assert_reaped(2)

        _assert_transcript_bind_retry(unrelated, session_id, env, expected)
        assert_reaped(4)


_RENDER_FAILURE_SCRIPT = """
import sys
from opencode_manager import cli
from opencode_manager.errors import TranscriptRenderError
def fail(*args, **kwargs):
    raise TranscriptRenderError("injected render failure")
cli.render_transcript_json = fail
cli.main()
"""


def _assert_standalone_export(session_id: str, env: dict[str, str], expected: object, assert_reaped: Callable[[int], None]) -> None:
    standalone = subprocess.run(
        [sys.executable, "-m", "opencode_manager.transcript_cli", session_id, "--json"],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert standalone.returncode == 0, standalone.stderr
    assert json.loads(standalone.stdout) == expected
    assert_reaped(5)


def _assert_render_failure(session_id: str, env: dict[str, str], assert_reaped: Callable[[int], None]) -> None:
    failed = subprocess.run(
        [sys.executable, "-c", _RENDER_FAILURE_SCRIPT, "transcript", session_id, "--json"],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert failed.returncode != 0
    assert "injected render failure" in failed.stderr
    assert_reaped(6)


def _assert_store_rejections(
    run: Callable[..., subprocess.CompletedProcess[str]], env: dict[str, str], server_url: str, tmp_path: Path, assert_reaped: Callable[[int], None]
) -> None:
    for overrides, message, count in (
        ({"OPENCODE_DB": str(tmp_path / "empty.sqlite")}, "Session not found", 7),
        ({"OPENCODE_BASE_URL": server_url}, "explicitly configured", 7),
        ({"OPENCODE_DB": ":memory:"}, ":memory:", 7),
    ):
        rejected = run(environment={**env, **overrides})
        assert rejected.returncode != 0
        assert message in rejected.stderr
        assert_reaped(count)

    invalid_database = tmp_path / "not-sqlite.db"
    invalid_database.write_bytes(b"not a sqlite database")
    broken_store = run(environment={**env, "OPENCODE_DB": str(invalid_database)})
    assert broken_store.returncode != 0
    assert "Temporary OpenCode server exited during startup" in broken_store.stderr
    assert_reaped(8)
