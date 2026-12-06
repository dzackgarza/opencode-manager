from __future__ import annotations

import json
import os
import re
import subprocess
import time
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


def _legacy_thread_snapshot() -> str:
    pid_file = os.environ.get("OPENCODE_PROOF_PID_FILE")
    if not pid_file:
        return "Managed proof PID file not supplied."
    try:
        pid = int(Path(pid_file).read_text().strip())
        if pid <= 0:
            raise ValueError("invalid managed proof PID")
        result = subprocess.run(
            ["ps", "-L", "-p", str(pid), "-o", "tid=,stat=,wchan:32=,time="],
            check=True,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"Managed proof thread state unavailable ({type(error).__name__})."
    return f"TID STAT WCHAN CPU_TIME\n{result.stdout.strip()}"


@cache
def _legacy_trace_failure(url: str) -> str:
    if httpx.URL(url).host not in {"127.0.0.1", "localhost", "::1"}:
        return "Managed trace probes require loopback."
    observed = time.time_ns()
    before = _legacy_thread_snapshot()
    probes = []
    project = session_headers(SessionContext(directory=str(ROOT)), accept="application/json")
    with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as http:
        for label, path, headers in (
            ("health", "/global/health", {}),
            ("default session", "/session", session_headers(None, accept="application/json")),
            ("project session", "/session", project),
        ):
            try:
                status = str(http.get(path, headers=headers).status_code)
            except httpx.TransportError as error:
                status = type(error).__name__
            probes.append(f"{label}: {status}")
    after = _legacy_thread_snapshot()
    return (
        f"Legacy proof first transport failure at {observed}; direct probes: {'; '.join(probes)}\n"
        f"Thread state before direct probes:\n{before}\nThread state after direct probes:\n{after}"
    )


@pytest.fixture(autouse=True)
def ensure_live_server_for_live_tests(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("live") is None:
        return
    try:
        require_live_session_api(DEFAULT_BASE_URL)
    except httpx.TransportError as error:
        if os.environ.get("OPENCODE_PROOF_TRACE_LOG"):
            error.add_note(_legacy_trace_failure(DEFAULT_BASE_URL))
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
