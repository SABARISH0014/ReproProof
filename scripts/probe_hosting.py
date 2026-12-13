"""Run a small HTTP and SSE probe."""

import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

TOKEN_ENV = "REPROPROOF_PROBE_TOKEN"
BODY_LIMIT = 64 * 1024


@dataclass
class Job:
    progress_events: int = 0
    done: bool = False


class ProbeServer(ThreadingHTTPServer):
    def __init__(self, host: str, port: int, token: str, duration: int) -> None:
        self.authorization = f"Bearer {token}".encode()
        self.duration = duration
        self.jobs: dict[str, Job] = {}
        self.changed = threading.Condition()
        self.stopping = threading.Event()
        super().__init__((host, port), ProbeHandler)

    def start_job(self) -> str:
        job_id = secrets.token_hex(16)
        job = Job()
        with self.changed:
            self.jobs[job_id] = job
        threading.Thread(target=self.run_job, args=(job,), daemon=True).start()
        return job_id

    def run_job(self, job: Job) -> None:
        started = time.monotonic()
        for count in range(1, self.duration + 1):
            if self.stopping.wait(started + count - time.monotonic()):
                return
            with self.changed:
                job.progress_events = count
                job.done = count == self.duration
                self.changed.notify_all()

    def server_close(self) -> None:
        with self.changed:
            self.stopping.set()
            self.changed.notify_all()
        super().server_close()


class ProbeHandler(BaseHTTPRequestHandler):
    server: ProbeServer
    timeout = 30

    def log_message(self, format: str, *args: object) -> None:
        pass

    def respond(self, status: int, data: dict[str, object] | None = None) -> None:
        body = b"" if data is None else json.dumps(data).encode("utf-8")
        self.send_response(status)
        if data is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        self.close_connection = True
        try:
            self.route = urlsplit(self.path).path
        except ValueError:
            self.respond(400)
            return False
        if self.route != "/health":
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not hmac.compare_digest(
                auth[0].encode("latin-1"), self.server.authorization
            ):
                self.respond(401)
                return False
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            self.respond(400)
            return False
        length = lengths[0].strip() if lengths else "0"
        if not length.isascii() or not length.isdecimal():
            self.respond(400)
            return False
        length = length.lstrip("0") or "0"
        if len(length) > len(str(BODY_LIMIT)) or int(length) > BODY_LIMIT:
            self.respond(413)
            return False
        if len(self.rfile.read(int(length))) != int(length):
            self.respond(400)
            return False
        return True

    def do_POST(self) -> None:
        if self.route == "/jobs":
            self.respond(202, {"job_id": self.server.start_job()})
        else:
            self.respond(404)

    def do_GET(self) -> None:
        if self.route == "/health":
            self.respond(200, {"status": "ok"})
        elif self.route == "/whoami":
            self.whoami()
        else:
            parts = self.route.split("/")
            if len(parts) in (3, 4) and parts[1] == "jobs":
                self.job_status(parts[2], parts[3:])
            else:
                self.respond(404)

    def whoami(self) -> None:
        forwarded_headers = [
            name
            for name in ("CF-Connecting-IP", "X-Forwarded-For")
            if name in self.headers
        ]
        client_address = (
            self.headers[forwarded_headers[0]].split(",", 1)[0].strip()
            if forwarded_headers
            else self.client_address[0]
        )
        self.respond(
            200,
            {
                "client_address": client_address,
                "forwarded_headers": forwarded_headers,
                "http_version": self.request_version,
                "time_utc": datetime.now(UTC).isoformat(),
            },
        )

    def job_status(self, job_id: str, suffix: list[str]) -> None:
        with self.server.changed:
            job = self.server.jobs.get(job_id)
            if job is not None:
                snapshot: dict[str, object] = {
                    "progress_events": job.progress_events,
                    "state": "done" if job.done else "running",
                }
        if job is None or suffix not in ([], ["events"]):
            self.respond(404)
        elif suffix:
            self.stream_events(job)
        else:
            self.respond(200, snapshot)

    def stream_events(self, job: Job) -> None:
        changed = self.server.changed
        sent = 0
        keep_alive = time.monotonic() + 15
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()
            while True:
                with changed:
                    if (
                        job.progress_events == sent
                        and not job.done
                        and not self.server.stopping.is_set()
                    ):
                        changed.wait(timeout=max(0, keep_alive - time.monotonic()))
                    progress, done = job.progress_events, job.done
                if self.server.stopping.is_set():
                    return
                for count in range(sent + 1, progress + 1):
                    self.wfile.write(
                        f'data: {{"progress_events":{count}}}\n\n'.encode()
                    )
                sent = progress
                if time.monotonic() >= keep_alive:
                    self.wfile.write(b": keep-alive\n\n")
                    keep_alive += 15
                if done:
                    self.wfile.write(b'event: done\ndata: {"state":"done"}\n\n')
                self.wfile.flush()
                if done:
                    return
        except (ConnectionError, TimeoutError):
            return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--duration", type=int, default=150, metavar="SECONDS")
    args = parser.parse_args(argv)
    if args.duration < 1:
        parser.error("--duration must be a positive integer")
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < 24:
        print(f"{TOKEN_ENV} must contain at least 24 characters.", file=sys.stderr)
        return 2
    with ProbeServer(args.host, args.port, token, args.duration) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
