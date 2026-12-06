import collections
import json
import re
import socket
import struct
import sys
import threading
import time
from pathlib import Path

MAX_MESSAGE = 128 * 1024 * 1024


def read_exact(connection: socket.socket, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        block = connection.recv(min(length - len(data), 65536))
        if not block:
            raise EOFError("Inspector disconnected")
        data.extend(block)
    return bytes(data)


def receive(connection: socket.socket) -> dict:
    length = struct.unpack(">I", read_exact(connection, 4))[0]
    if not 0 < length <= MAX_MESSAGE:
        raise ValueError("Invalid inspector message length")
    return json.loads(read_exact(connection, length))


def send(connection: socket.socket, request: dict) -> None:
    message = json.dumps(request, separators=(",", ":")).encode()
    connection.sendall(struct.pack(">I", len(message)) + message)


def frame_location(frame: dict) -> tuple[str, str, int, int]:
    name = frame.get("name", "")
    if not isinstance(name, str) or not re.fullmatch(r"[\w .#<>~/$()\[\]:-]{0,100}", name, re.ASCII):
        name = "[redacted]"
    source = str(frame.get("url", "")).rsplit("/", 1)[-1]
    if not re.fullmatch(r"(?:chunk-[\w-]+\.js|node:[\w:.-]+)", source, re.ASCII):
        source = ""
    return name, source, int(frame.get("line", -1)), int(frame.get("column", -1))


def summarize(samples: list[dict], start: float) -> dict:
    windows: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for sample in samples:
        window = max(0, int((sample["timestamp"] - start) / 10) * 10)
        stack = tuple(frame_location(frame) for frame in sample.get("stackFrames", [])[-12:])
        if stack:
            windows[window][stack] += 1
    return {
        "sample_count": len(samples),
        "windows": [{"seconds": window, "count": sum(stacks.values()), "stacks": stacks.most_common(12)} for window, stacks in sorted(windows.items())],
    }


def collect(connection: socket.socket, directory: Path) -> None:
    send(connection, {"id": 1, "method": "ScriptProfiler.startTracking", "params": {"includeSamples": True}})
    start = 0.0
    complete = threading.Event()
    failure = []

    def read_profile() -> None:
        nonlocal start
        try:
            while True:
                message = receive(connection)
                if message.get("id") == 1:
                    if "error" in message:
                        raise RuntimeError("Inspector start rejected")
                    (directory / "attached").touch()
                elif message.get("method") == "ScriptProfiler.trackingStart":
                    start = float(message["params"]["timestamp"])
                elif message.get("method") == "ScriptProfiler.trackingComplete":
                    samples = message.get("params", {}).get("samples", {}).get("stackTraces", [])
                    (directory / "profile.json").write_text(json.dumps(summarize(samples, start)))
                    break
                elif message.get("id") == 2 and "error" in message:
                    raise RuntimeError("Inspector stop rejected")
        except (OSError, EOFError, ValueError, RuntimeError, TypeError, KeyError) as error:
            failure.append(type(error).__name__)
        finally:
            complete.set()

    reader = threading.Thread(target=read_profile, daemon=True)
    reader.start()
    while not complete.is_set() and not (directory / "stop").exists():
        time.sleep(0.2)
    if not complete.is_set():
        send(connection, {"id": 2, "method": "ScriptProfiler.stopTracking"})
        if not complete.wait(timeout=30):
            raise TimeoutError("Inspector profile not returned")
    if failure:
        raise RuntimeError("Inspector collection failed: " + failure[0])


def main() -> None:
    directory = Path(sys.argv[1])
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(directory / "i"))
        listener.listen(1)
        listener.settimeout(30)
        (directory / "listening").touch()
        connection, _ = listener.accept()
        with connection:
            collect(connection, directory)


if __name__ == "__main__":
    main()
