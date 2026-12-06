"""Read a transcript from its configured server or the local persisted store."""

from __future__ import annotations

import errno
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from .client import JsonDict, OpenCodeManagerClient
from .config import DEFAULT_BASE_URL
from .errors import OpxError

_LISTENING = re.compile(rb"^(?:opencode )?server listening on (http://127\.0\.0\.1:[1-9][0-9]{0,4})\s*$", re.MULTILINE)
_STARTUP_TIMEOUT = 45.0
_BIND_ATTEMPTS = 3


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        if port == httpx.URL(DEFAULT_BASE_URL).port:
            raise OpxError("OS allocated the reserved OpenCode service port.")
        return port


def _port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            return True
    return False


def _reap_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@contextmanager
def _owned_process(port: int, env: dict[str, str], log_path: Path) -> Iterator[subprocess.Popen[bytes]]:
    with log_path.open("wb") as log:
        try:
            proc = subprocess.Popen(
                ["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            raise OpxError(f"Cannot start a temporary OpenCode server: {exc}") from exc
        try:
            yield proc
        finally:
            _reap_process(proc)


def _await_listening(proc: subprocess.Popen[bytes], port: int, url: str, log_path: Path) -> bool:
    """Return false only for a detected bind collision; never accept another server."""
    deadline = time.monotonic() + _STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            if _port_in_use(port):
                return False
            raise OpxError(f"Temporary OpenCode server exited during startup (status {proc.returncode}).")
        match = _LISTENING.search(log_path.read_bytes())
        if match is not None:
            if match.group(1).decode("ascii") != url:
                raise OpxError("Temporary OpenCode server announced an unexpected listening address.")
            return True
        try:
            proc.wait(timeout=min(0.05, max(0.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired as exc:
            if time.monotonic() >= deadline:
                raise OpxError("Temporary OpenCode server did not announce a listening address within 45 seconds.") from exc
    raise OpxError("Temporary OpenCode server did not announce a listening address within 45 seconds.")


@contextmanager
def _temporary_server() -> Iterator[tuple[str, httpx.BasicAuth]]:
    if os.environ.get("OPENCODE_DB") == ":memory:":
        raise OpxError("Cannot recover a stopped OpenCode session from OPENCODE_DB=:memory:.")

    password = secrets.token_urlsafe(32)
    env = {
        **os.environ,
        "OPENCODE_SERVER_USERNAME": "opencode",
        "OPENCODE_SERVER_PASSWORD": password,
    }
    env.pop("OPENCODE_API_KEY", None)
    with tempfile.TemporaryDirectory(prefix="ocm-transcript-") as scratch:
        log_path = Path(scratch) / "server.log"
        for _ in range(_BIND_ATTEMPTS):
            port = _free_port()
            url = f"http://127.0.0.1:{port}"
            with _owned_process(port, env, log_path) as proc:
                if _await_listening(proc, port, url, log_path):
                    yield url, httpx.BasicAuth("opencode", password)
                    return
        raise OpxError("Could not allocate an unused port for a temporary OpenCode server.")


def fetch_transcript(session_id: str) -> JsonDict:
    """Fetch without starting a server for an explicitly selected endpoint."""
    if "OPENCODE_BASE_URL" in os.environ:
        try:
            with OpenCodeManagerClient() as client:
                return client.transcript_export(session_id)
        except httpx.ConnectError as exc:
            raise OpxError("Cannot connect to the explicitly configured OpenCode server; local fallback is disabled.") from exc

    try:
        with OpenCodeManagerClient(local_url=DEFAULT_BASE_URL) as client:
            return client.transcript_export(session_id)
    except httpx.ConnectError as exc:
        if exc.request.url != httpx.URL(f"{DEFAULT_BASE_URL}/session"):
            raise

    with _temporary_server() as (url, auth):
        with OpenCodeManagerClient(local_url=url, auth=auth) as client:
            return client.transcript_export(session_id)
