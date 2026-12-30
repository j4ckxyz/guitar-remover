"""The HTTP side of the agent API. Standard library only, one request per connection,
and nothing is read from or told to a caller before its token has been checked."""
from __future__ import annotations

import json
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, urlsplit

from .. import __version__
from ..audio_io import FORMATS
from ..separator import PARTS
from .config import HOST, Limits, limits_dict
from .jobs import QUALITIES, ApiError, JobManager, Options, _Window
from .openapi import document
from .tokens import Client, TokenStore

_ROUTES = [  # method, path, scope, handler
    ("GET", re.compile(r"/v1/info"), "status", "info"),
    ("GET", re.compile(r"/v1/openapi\.json"), "status", "openapi"),
    ("GET", re.compile(r"/v1/jobs"), "status", "list_jobs"),
    ("POST", re.compile(r"/v1/jobs"), "submit", "create_job"),
    ("GET", re.compile(r"/v1/jobs/(job_[0-9a-f]{32})"), "status", "get_job"),
    ("DELETE", re.compile(r"/v1/jobs/(job_[0-9a-f]{32})"), "submit", "delete_job"),
    ("POST", re.compile(r"/v1/jobs/(job_[0-9a-f]{32})/cancel"), "submit", "cancel_job"),
    ("GET", re.compile(r"/v1/jobs/(job_[0-9a-f]{32})/files/([a-z]{1,12})"), "download",
     "get_file"),
]
_JOB_OPTIONS = {"parts", "leave_out", "format", "quality", "sample_rate", "name"}
_CONTENT_TYPES = {".wav": "audio/wav", ".flac": "audio/flac", ".mp3": "audio/mpeg"}


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16
    # On Windows "reuse" would let another program take over the port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, port: int, limits: Limits, tokens: TokenStore, jobs: JobManager):
        self.limits, self.tokens, self.jobs = limits, tokens, jobs
        self.requests = _Window(60)
        self.failures = _Window(60)
        self.guard = threading.Lock()  # for the two windows above
        self._slots = threading.BoundedSemaphore(limits.connections)
        self._deadlines: dict[socket.socket, float] = {}
        self._dl_lock = threading.Lock()
        super().__init__((HOST, port), Handler)

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Skips HTTPServer's reverse DNS lookup of our own address.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "localhost", self.server_address[1]

    # -- a bounded number of connections, each with a deadline ------------------
    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            body = b'{"error": {"code": "busy", "message": "Too many connections."}}'
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\n"
                                b"Content-Type: application/json\r\nConnection: close\r\n"
                                b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
            except OSError:
                pass
            self.shutdown_request(request)
            return
        self.set_deadline(request, self.limits.header_seconds)
        try:
            super().process_request(request, client_address)
        except BaseException:  # no thread available
            self._release(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def _release(self, request) -> None:
        with self._dl_lock:
            self._deadlines.pop(request, None)
        self._slots.release()

    def set_deadline(self, request, seconds: float) -> None:
        with self._dl_lock:
            self._deadlines[request] = time.monotonic() + seconds

    def service_actions(self):
        """Every half second: hang up on whoever is past their deadline, so trickling a
        byte at a time doesn't hold a connection open."""
        now = time.monotonic()
        with self._dl_lock:
            late = [s for s, t in self._deadlines.items() if now > t]
            for s in late:
                del self._deadlines[s]
        for s in late:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request, client_address):
        kind = sys.exc_info()[0]
        if kind is not None and not issubclass(kind, OSError):  # hung up: not our problem
            print(f"api: error in a request: {kind.__name__}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # for any single read or write
    server: ApiServer
    server_version, sys_version = "GuitarRemover", ""
    client: Client | None = None
    route = "-"
    sent = False
    unread = 0  # bytes of the request's body we haven't taken in

    # -- plumbing ----------------------------------------------------------------
    def do_GET(self):
        self._handle()

    do_POST = do_DELETE = do_GET

    def handle_expect_100(self):
        return True  # "100 Continue" waits until we know we want the file

    def log_message(self, format, *args):  # noqa: A002
        pass  # see _log: never the address, which holds song names

    def _log(self, status: int) -> None:
        who = self.client.id if self.client else "-"
        print(f"api: {self.command or '-'} {self.route} {status} client={who}",
              file=sys.stderr, flush=True)

    def send_error(self, code, message=None, explain=None):
        """Errors found by the standard library (malformed requests), as JSON."""
        self.command = getattr(self, "command", None)
        self._json(code, {"error": {"code": "bad_request",
                                    "message": "This request couldn't be understood."}})

    def _start(self, status: int, headers: dict[str, str]) -> None:
        self.sent = True
        self.close_connection = True
        self.send_response(status)
        for k, v in {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                     "Connection": "close", **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        self._log(status)

    def _json(self, status: int, data: dict | None, headers: dict | None = None) -> None:
        body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode()
        head = {"Content-Length": str(len(body)), **(headers or {})}
        if status == 204:
            del head["Content-Length"]
        elif body:
            head["Content-Type"] = "application/json; charset=utf-8"
        self._start(status, head)
        self.wfile.write(body)

    def _fail(self, e: ApiError, headers: dict | None = None) -> None:
        headers = dict(headers or {})
        if e.retry_after:
            headers["Retry-After"] = str(e.retry_after)
        self._json(e.status, {"error": {"code": e.code, "message": e.message}}, headers)
        # Closing with data still arriving would reset the connection and could lose the
        # answer, so take in a little of what was already on its way.
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(1)
            left = min(self.unread, 1 << 20)
            while left > 0 and (chunk := self.rfile.read1(min(left, 1 << 16))):
                left -= len(chunk)
        except OSError:
            pass

    # -- one request ---------------------------------------------------------------
    def _handle(self) -> None:
        self.close_connection = True
        try:
            length = self._check_framing()
            self._check_origin()
            self.client = self._authenticate()
            with self.server.guard:
                wait = self.server.requests.hit(self.client.id,
                                                self.server.limits.requests_per_minute)
            if wait:
                raise ApiError(429, "rate_limited", "Too many requests. Slow down.", wait)
            handler, args, query = self._find()
            handler(*args, query=query, length=length)
        except ApiError as e:
            headers = {"WWW-Authenticate": "Bearer"} if e.status == 401 else None
            if not self.sent:
                self._fail(e, headers)
        except OSError:
            raise  # the caller hung up, or ran out of time
        except Exception as exc:  # noqa: BLE001
            print(f"api: {self.route}: {type(exc).__name__}", file=sys.stderr)
            if not self.sent:
                self._fail(ApiError(500, "internal", "Something went wrong on this computer."))

    def _check_framing(self) -> int | None:
        """One unambiguous length, or none. Anything else is how requests get smuggled."""
        if self.headers.get_all("Transfer-Encoding"):
            raise ApiError(411, "length_required", "Send a Content-Length. (With curl, use "
                           "-T or --data-binary with a file.)")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1 or lengths and not re.fullmatch(r"[0-9]{1,15}", lengths[0]):
            raise ApiError(400, "bad_request", "Bad Content-Length.")
        self.unread = int(lengths[0]) if lengths else 0
        return self.unread if lengths else None

    def _check_origin(self) -> None:
        if self.headers.get("Tailscale-Funnel-Request") is not None:
            raise ApiError(403, "funnel_refused", "This API must not be on the public internet. "
                           "Turn Tailscale Funnel off.")
        # No web page has any business here, and a name that isn't ours means a page is
        # pretending to be us (DNS rebinding).
        host = (self.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        if self.headers.get("Origin") is not None or not (
                name in ("127.0.0.1", "localhost") or name.endswith(".ts.net")):
            raise ApiError(403, "forbidden", "Use this API from a program, at its own address.")

    def _authenticate(self) -> Client:
        given = self.headers.get_all("Authorization") or []
        scheme, _, token = (given[0] if len(given) == 1 else "").partition(" ")
        client = self.server.tokens.check(token.strip()) if scheme.lower() == "bearer" else None
        if client:
            return client
        with self.server.guard:
            wait = self.server.failures.hit("", self.server.limits.failed_logins_per_minute)
        if wait:  # only ever slows down callers without a valid token
            raise ApiError(429, "rate_limited", "Too many failed attempts.", wait)
        raise ApiError(401, "unauthorized", "Send a valid token: Authorization: Bearer …")

    def _find(self):
        url = urlsplit(self.path)
        allowed = []
        for method, pattern, scope, name in _ROUTES:
            if m := pattern.fullmatch(url.path):
                if method != self.command:
                    allowed.append(method)
                    continue
                self.route = name
                if scope not in self.client.scopes:
                    raise ApiError(403, "forbidden", f"This token doesn't have the '{scope}' "
                                   "permission.")
                try:
                    pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True,
                                      max_num_fields=10, errors="strict") if url.query else []
                except ValueError:
                    raise ApiError(400, "bad_request", "Bad options in the address.") from None
                query = dict(pairs)
                known = _JOB_OPTIONS if name == "create_job" else set()
                if len(query) != len(pairs) or set(query) - known:
                    raise ApiError(400, "bad_option", "Unknown or repeated option. Options are: "
                                   f"{', '.join(sorted(known)) or 'none'}.")
                return getattr(self, f"_{name}"), m.groups(), query
        if allowed:
            raise ApiError(405, "method_not_allowed", f"Use {' or '.join(allowed)}.")
        raise ApiError(404, "not_found", "No such address. See /v1/openapi.json.")

    # -- endpoints ---------------------------------------------------------------------
    def _info(self, query, length):
        jobs = self.server.jobs.list(self.client)
        self._json(200, {
            "app": "Guitar Remover", "version": __version__,
            "ready": self.server.jobs.model() is not None,
            "parts": list(PARTS), "formats": list(FORMATS), "qualities": list(QUALITIES),
            "scopes": self.client.scopes,
            "active_jobs": sum(j.status in ("queued", "running") for j in jobs),
            "limits": limits_dict(self.server.limits)})

    def _openapi(self, query, length):
        self._json(200, document())

    def _list_jobs(self, query, length):
        jobs = self.server.jobs
        self._json(200, {"jobs": [jobs.describe(j) for j in jobs.list(self.client)]})

    def _get_job(self, job_id, query, length):
        jobs = self.server.jobs
        self._json(200, jobs.describe(jobs.get(self.client, job_id)))

    def _cancel_job(self, job_id, query, length):
        jobs = self.server.jobs
        self._json(202, jobs.describe(jobs.cancel(self.client, job_id)))

    def _delete_job(self, job_id, query, length):
        self.server.jobs.delete(self.client, job_id)
        self._json(204, None)

    def _create_job(self, query, length):
        options = Options.parse(query)
        name = "".join(c for c in query.get("name", "") if c.isprintable()).strip()[:120]
        if not length:
            raise ApiError(411 if length is None else 400, "length_required",
                           "Send the audio file as the body, with its Content-Length.")
        jobs = self.server.jobs
        with jobs.admit(self.client, length):
            self.server.set_deadline(self.connection, self.server.limits.upload_seconds)
            if self.headers.get("Expect", "").lower() == "100-continue":
                self.send_response_only(100)
                self.end_headers()
            job, reused = jobs.receive(self.client, name or "Song", options, _Body(self), length)
        self._json(200 if reused else 202, {**jobs.describe(job), "reused": reused},
                   {"Location": f"/v1/jobs/{job.id}"})

    def _get_file(self, job_id, file_id, query, length):
        with self.server.jobs.open_file(self.client, job_id, file_id) as (fh, rec, filename):
            self.server.set_deadline(self.connection, self.server.limits.download_seconds)
            ext = filename[filename.rfind("."):]
            plain = re.sub(r'[^A-Za-z0-9 ._()-]', "_", filename)
            self._start(200, {
                "Content-Type": _CONTENT_TYPES.get(ext, "application/octet-stream"),
                "Content-Length": str(rec["bytes"]),
                "Content-Disposition": f'attachment; filename="{plain}"; '
                                       f"filename*=UTF-8''{quote(filename)}",
                "X-Content-SHA256": rec["sha256"]})
            while chunk := fh.read(1 << 18):
                self.wfile.write(chunk)


class _Body:
    """The request body, keeping count of what is left of it."""

    def __init__(self, handler: Handler):
        self.h = handler

    def read(self, n: int) -> bytes:
        try:
            chunk = self.h.rfile.read1(n)
        except OSError:  # too slow, or gone
            raise ApiError(408, "timeout", "The file took too long to arrive.") from None
        self.h.unread -= len(chunk)
        return chunk
