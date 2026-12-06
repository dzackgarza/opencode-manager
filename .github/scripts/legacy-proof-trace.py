import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SPAN_NAMES = frozenset({"Project.fromDirectory", "InstanceStore.boot", "InstanceStore.load", "Session.list", "SessionHttpApi.list"})


def completed_spans(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    output = []
    for resource in payload.get("resourceSpans", []):
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                name = span.get("name")
                start = span.get("startTimeUnixNano")
                end = span.get("endTimeUnixNano")
                if name not in SPAN_NAMES or not isinstance(start, str) or not isinstance(end, str):
                    continue
                if len(start) == len(end) == 19 and start.isascii() and end.isascii() and start.isdecimal() and end.isdecimal():
                    output.append(f"{name} start={start} end={end}")
    return output


class TraceReceiver(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        pass

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8 * 1024 * 1024:
                self.send_response(413)
                self.end_headers()
                return
            payload = self.rfile.read(length)
            if self.path == "/v1/traces":
                for event in completed_spans(json.loads(payload)):
                    print(event, flush=True)
        except (ValueError, TypeError, AttributeError):
            self.send_response(400)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def main() -> None:
    with ThreadingHTTPServer(("127.0.0.1", 0), TraceReceiver) as server:
        Path(sys.argv[1]).write_text(str(server.server_port))
        server.serve_forever()


if __name__ == "__main__":
    main()
