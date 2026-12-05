import os
import signal
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread


def test_legacy_startup_requires_health_and_session_api(tmp_path: Path) -> None:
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
                    self._respond(b'{}')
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

    legacy = tmp_path / "opencode-legacy" / "opencode"
    legacy.parent.mkdir()
    legacy.write_text("#!/bin/sh\nexec sleep 60\n")
    legacy.chmod(0o700)
    pid_file = tmp_path / "opencode-serve.pid"
    script = Path(__file__).resolve().parents[1] / ".github/scripts/start-legacy-proof-server.sh"
    with ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                ["bash", str(script)],
                env={
                    **os.environ,
                    "HOME": str(tmp_path),
                    "RUNNER_TEMP": str(tmp_path),
                    "OPENCODE_AUTH_JSON": "{}",
                    "OPENCODE_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "NO_PROXY": "127.0.0.1",
                },
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert result.returncode == 0, result.stderr
            assert stalled.is_set() and healthy.is_set()
            assert rejected.is_set() and session_ready.is_set()
        finally:
            release.set()
            server.shutdown()
            thread.join()
            if pid_file.exists():
                os.kill(int(pid_file.read_text()), signal.SIGTERM)
