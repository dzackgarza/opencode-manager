from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import httpx
import pytest

from opencode_manager.config import SessionContext, session_headers
from opencode_manager.v2 import SessionAPI

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
DEFAULT_BASE_URL = os.environ.get("OPENCODE_BASE_URL", "http://127.0.0.1:4097")
PROOF_AGENT = "opencode-manager-proof"


@dataclass
class CliResult:
    args: list[str]
    exit_code: int
    stdout: str
    stderr: str

    def json(self) -> dict[str, object]:
        return json.loads(self.stdout)


@dataclass
class LiveRuntime:
    base_url: str
    workspace_dir: Path
    created_sessions: list[str] = field(default_factory=list)

    def env(self) -> dict[str, str]:
        return {**os.environ, "OPENCODE_BASE_URL": self.base_url}

    def run(self, *args: str, timeout: int = 180) -> CliResult:
        try:
            completed = subprocess.run(
                ["ocm", *args],
                cwd=self.workspace_dir,
                env=self.env(),
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            error.add_note(self._timeout_state(args))
            raise
        return CliResult(
            args=list(args),
            exit_code=completed.returncode,
            stdout=completed.stdout.strip(),
            stderr=completed.stderr.strip(),
        )

    def _timeout_state(self, args: tuple[str, ...]) -> str:
        if len(args) < 2 or args[0] not in {"wait", "chat", "final", "delete", "transcript"}:
            return "OpenCode state: no session ID available"
        headers = session_headers(SessionContext(directory=str(self.workspace_dir)))
        try:
            response = httpx.get(f"{self.base_url}/session/status", headers=headers, timeout=3.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            return f"OpenCode state: unavailable ({type(error).__name__})"
        entry = payload.get(args[1]) if isinstance(payload, dict) else None
        state = entry.get("type") if isinstance(entry, dict) else None
        status = state if state in ("busy", "idle", "retry") else "unreported"
        try:
            response = httpx.get(f"{self.base_url}/session/{args[1]}/message", headers=headers, timeout=3.0)
            response.raise_for_status()
            messages = response.json()
        except (httpx.HTTPError, ValueError) as error:
            return f"OpenCode state: {status}; message metadata unavailable ({type(error).__name__})"
        return f"OpenCode state: {status}; {self._message_metadata(messages)}"

    @staticmethod
    def _message_metadata(messages: object) -> str:
        if not isinstance(messages, list):
            return "message metadata unavailable (invalid response)"
        roles = {"user": 0, "assistant": 0, "system": 0}
        terminal = 0
        errors = 0
        http_statuses: set[int] = set()
        for message in messages:
            info = message.get("info") if isinstance(message, dict) else None
            if not isinstance(info, dict):
                continue
            role = info.get("role")
            if not isinstance(role, str) or role not in roles:
                continue
            roles[role] += 1
            if role != "assistant":
                continue
            timing = info.get("time")
            if isinstance(timing, dict) and isinstance(timing.get("completed"), int | float):
                terminal += 1
            error = info.get("error")
            if isinstance(error, dict):
                errors += 1
                data = error.get("data")
                code = data.get("statusCode") if isinstance(data, dict) else None
                if isinstance(code, int) and 100 <= code <= 599:
                    http_statuses.add(code)
        return (
            f"messages: {roles['user']} user, {roles['assistant']} assistant, {roles['system']} system; "
            f"completed assistants: {terminal}; assistant errors: {errors}; HTTP error statuses: {sorted(http_statuses)}"
        )

    def begin(self, prompt: str) -> str:
        result = self.run("begin-session", prompt, "--agent", PROOF_AGENT, "--json")
        assert result.exit_code == 0, result.stderr
        session_id = str(result.json()["sessionID"])
        self.created_sessions.append(session_id)
        waited = self.run("wait", session_id)
        assert waited.exit_code == 0, waited.stderr
        return session_id

    def transcript_json(self, session_id: str) -> dict[str, object]:
        result = self.run("transcript", session_id, "--json")
        assert result.exit_code == 0, result.stderr
        return result.json()

    def session_messages(self, session_id: str) -> list[dict[str, object]]:
        response = httpx.get(f"{self.base_url}/session/{session_id}/message", timeout=10.0)
        response.raise_for_status()
        payload = response.json()
        assert isinstance(payload, list)
        return [item for item in payload if isinstance(item, dict)]

    def session_ids(self) -> list[str]:
        response = httpx.get(f"{self.base_url}/session", timeout=10.0)
        response.raise_for_status()
        payload = response.json()
        assert isinstance(payload, list)
        output: list[str] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            session_id = item.get("id")
            if isinstance(session_id, str) and session_id:
                output.append(session_id)
        return output

    @staticmethod
    def transcript_session_id(markdown: str) -> str:
        match = re.search(r"Confirmed session ID: `([^`]+)`", markdown)
        assert match is not None
        return match.group(1)

    def delete_session(self, session_id: str) -> None:
        subprocess.run(
            ["ocm", "delete", session_id],
            cwd=self.workspace_dir,
            env=self.env(),
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )


def require_live_session_api(url: str) -> None:
    with httpx.Client(base_url=url, headers=session_headers(None), timeout=5.0) as http:
        assert not SessionAPI.detect(http), f"expected live legacy OpenCode session API at {url}"


def _http_probe(url: str, path: str, *, trust_env: bool, headers: dict[str, str]) -> str:
    try:
        response = httpx.get(f"{url}{path}", headers=headers, timeout=3, trust_env=trust_env)
    except httpx.TransportError as error:
        return type(error).__name__
    return str(response.status_code)


def _curl_probe(url: str, path: str) -> str:
    try:
        result = subprocess.run(
            [
                "curl",
                "--noproxy",
                "*",
                "--silent",
                "--output",
                os.devnull,
                "--write-out",
                "%{http_code}",
                "--connect-timeout",
                "2",
                "--max-time",
                "3",
                "--header",
                "Accept: application/json",
                "--",
                f"{url}{path}",
            ],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return type(error).__name__
    return f"exit {result.returncode}, HTTP {result.stdout}"


@cache
def _live_api_diagnostics(url: str) -> str:
    if httpx.URL(url).host not in {"127.0.0.1", "localhost", "::1"}:
        return "Managed proof diagnostics require a loopback endpoint."
    headers = session_headers(None, accept="application/json")
    directory_headers = session_headers(SessionContext(directory=str(ROOT)), accept="application/json")
    details = [
        f"HTTPX ambient /session: {_http_probe(url, '/session', trust_env=True, headers=headers)}",
        f"HTTPX direct /session: {_http_probe(url, '/session', trust_env=False, headers=headers)}",
        f"curl direct /session: {_curl_probe(url, '/session')}",
        f"curl direct /global/health: {_curl_probe(url, '/global/health')}",
        f"HTTPX direct project /session: {_http_probe(url, '/session', trust_env=False, headers=directory_headers)}",
    ]
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        try:
            pid = int((Path(runner_temp) / "opencode-serve.pid").read_text().strip())
            assert pid > 0
            os.kill(pid, 0)
        except (OSError, ValueError, AssertionError) as error:
            details.append(f"Managed server PID check: {type(error).__name__}")
        else:
            details.append("Managed server PID check: process exists")
    return "; ".join(details)


@pytest.fixture(autouse=True)
def ensure_live_server_for_live_tests(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("live") is None:
        return
    try:
        require_live_session_api(DEFAULT_BASE_URL)
    except httpx.TransportError as error:
        error.add_note(_live_api_diagnostics(DEFAULT_BASE_URL))
        raise
    project_config = ROOT / "opencode.json"
    assert project_config.is_file(), (
        f"expected repo-local OpenCode config at {project_config}; run the live suite from the repository root so standard project config discovery applies"
    )


@pytest.fixture
def live_runtime() -> Iterator[LiveRuntime]:
    runtime = LiveRuntime(
        base_url=DEFAULT_BASE_URL,
        workspace_dir=ROOT,
    )
    try:
        yield runtime
    finally:
        for session_id in runtime.created_sessions:
            runtime.delete_session(session_id)
