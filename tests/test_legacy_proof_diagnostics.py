import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from .conftest import _legacy_trace_failure


def test_first_transport_failure_captures_stopped_owned_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as child, socket.socket() as listener:
        try:
            os.kill(child.pid, signal.SIGSTOP)
            _, status = os.waitpid(child.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status)
            pidfile = tmp_path / "opencode-serve.pid"
            pidfile.write_text(str(child.pid))
            monkeypatch.setenv("OPENCODE_PROOF_PID_FILE", str(pidfile))
            listener.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            _legacy_trace_failure.cache_clear()
            report = _legacy_trace_failure(url)
            assert "before direct probes" in report
            assert "after direct probes" in report
            assert any(line.split()[:2] == [str(child.pid), "T"] for line in report.splitlines())
            assert "health: ConnectError" in report
        finally:
            _legacy_trace_failure.cache_clear()
            os.kill(child.pid, signal.SIGCONT)
            child.terminate()
