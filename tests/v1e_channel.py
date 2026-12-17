"""Single-use rehearsal proof over one real HTTP/1.1 loopback connection."""

import secrets
import socket
import sqlite3
import time
from contextlib import suppress
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler

import httpx
from cryptography.exceptions import InvalidSignature
from v1e_receiver import identity
from v1e_wire import decode, require

from connect_automate import connect as c
from connect_automate.automate.host import AutomateLicenseError
from connect_automate.lead_intake.source import MAX_SOURCE_BYTES, _canonical

MANIFEST = "/v2/manifest"
JOBS = "/v2/jobs"
LIMIT = MAX_SOURCE_BYTES + 65536
WINDOW_NS = 5_000_000_000


class DeadlineSocket(socket.socket):
    """Take ownership of a connected socket before either peer creates a file wrapper."""

    def __init__(self, sock, deadline):
        super().__init__(sock.family, sock.type, sock.proto, fileno=sock.detach())
        self.deadline = deadline

    def _arm(self):
        # A shutdown from a timer thread need not wake a pending Windows read.
        # Bound the blocking operation itself, even after partial progress.
        remaining = self.deadline - time.time_ns()
        if remaining <= 0:
            raise TimeoutError("offline dispatch expired")
        self.settimeout(remaining / 1e9)

    def recv(self, *args, **kwargs):
        self._arm()
        return super().recv(*args, **kwargs)

    def recv_into(self, *args, **kwargs):
        # SocketIO uses recv_into for every refill of HTTP headers and bodies.
        self._arm()
        return super().recv_into(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        self._arm()
        return super().sendall(*args, **kwargs)


def digest(blob):
    return sha256(blob).hexdigest()


def challenge(grant, nonce, salt, expires, manifest):
    return _canonical(
        dict(
            domain="v1e.manifest.1",
            grant=grant,
            nonce=nonce,
            salt=salt,
            expires_ns=expires,
            manifest=digest(manifest),
        )
    )


def attempt(proof, method, path, fingerprint, content_type, body):
    return _canonical(
        dict(
            domain="v1e.request.1",
            challenge=digest(proof),
            method=method,
            path=path,
            identity=fingerprint,
            media=content_type,
            body=digest(body),
        )
    )


def reply(request, status, body):
    return _canonical(
        dict(domain="v1e.response.1", attempt=digest(request), status=status, body=digest(body))
    )


def verify(key, signature, message):
    # One spelling for a signature on this closed test wire.
    if signature is None:
        raise InvalidSignature
    signature_bytes = bytes.fromhex(signature)
    require(signature_bytes.hex() == signature)
    key.verify(signature_bytes, message)


def budget(expires, until):
    require(time.time_ns() < expires <= until)


def length(value):
    size = int(value)
    require(0 < size <= LIMIT)
    return size


def job_path(method, path):
    if method == "POST":
        require(path == JOBS)
        return None
    job_id = c.validate_job_id(path.removeprefix(JOBS + "/"))
    require(path == JOBS + "/" + job_id)
    return job_id


def read_body(stream, size):
    body = stream.read(size)
    require(len(body) == size)
    return body


def unpack(cap, media, body, lookup):
    # The qualification sender uses httpx's exact two-part binary encoding.
    prefix = "multipart/form-data; boundary="
    boundary = media.removeprefix(prefix)
    require(media == prefix + bytes.fromhex(boundary).hex())
    require(len(boundary) == 32)
    marker = b"--" + boundary.encode()
    _, first, second, _ = body.split(marker)
    metadata, raw = (part.split(b"\r\n\r\n", 1)[1][:-2] for part in (first, second))
    job, req = decode(cap, metadata, raw, lookup)
    frame = httpx.Request(
        "POST",
        cap.base_url,
        headers={"Content-Type": media},
        files=[
            ("request", ("request.json", metadata, "application/json")),
            ("artifact", (job.display_name, raw, job.artifact.media_type)),
        ],
    )
    require(frame.read() == body)
    return job, req, raw


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    proof = None

    def __init__(self, request, client_address, server):
        with (
            DeadlineSocket(request, time.time_ns() + WINDOW_NS) as bounded,
            suppress(ConnectionError, TimeoutError),
        ):
            super().__init__(bounded, client_address, server)

    def log_message(self, *args):
        pass

    def send_error(self, *args, **kwargs):
        self.close_connection = True
        self.send(400, b"")

    def send(self, status, body, **proof):
        self.send_response_only(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in proof.items():
            self.send_header("X-" + k, v)
        self.end_headers()
        self.wfile.write(body)

    def one(self, name):
        (value,) = self.headers.get_all(name, [])
        return value

    def dispatch(self):
        s = self.server
        require(secrets.compare_digest(self.one("Authorization"), "Bearer " + s.cap.token))
        require("Transfer-Encoding" not in self.headers)
        if self.command == "GET":
            require("Content-Length" not in self.headers)
        if (self.command, self.path) == ("GET", MANIFEST):
            self.close_connection = False
            salt = secrets.token_hex(32)
            expires = min(self.connection.deadline, int(self.one("X-Deadline")), s.until)
            self.connection.deadline = expires
            proof = challenge(s.grant, self.one("X-Nonce"), salt, expires, s.manifest)
            self.proof = (proof, expires)
            signature = s.signer.sign(proof).hex()
            with s.receiver.authority.attempt(expires), s.receiver.authority.effect("manifest"):
                return self.send(
                    200,
                    s.manifest,
                    Salt=salt,
                    Expires=str(expires),
                    Proof=signature,
                )
        self.close_connection = True
        proof, expires = self.proof
        self.proof = None
        job_id = job_path(self.command, self.path)
        fingerprint = self.one("X-Identity")
        body = b""
        media = ""
        if self.command == "POST":
            size = length(self.one("Content-Length"))
            media = self.one("Content-Type")
            body = read_body(self.rfile, size)
        request = attempt(proof, self.command, self.path, fingerprint, media, body)
        verify(s.caller, self.one("X-Proof"), request)
        if self.command == "POST":
            job, req, raw = unpack(s.cap, media, body, s.receiver.jobs.intent)
            require(identity(job, req) == fingerprint)
        budget(expires, s.until)
        with s.receiver.authority.attempt(expires):
            if self.command == "POST":
                status, result = s.receiver.post(job, req, raw)
            else:
                status, result = s.receiver.get(s.cap, job_id, fingerprint)
            signature = s.signer.sign(reply(request, status, result)).hex()
            with s.receiver.authority.effect("reply"):
                self.send(status, result, Proof=signature)

    def do_GET(self):
        try:
            self.dispatch()
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            InvalidSignature,
            c.ConnectError,
            RecursionError,
            sqlite3.Error,
            AutomateLicenseError,
        ):
            self.send_error(400)

    do_POST = do_GET


class Channel(httpx.BaseTransport):
    """Real sockets, explicit connect, no proxies, redirects, retries or reconnect."""

    def __init__(self, port, grant, signer, receiver, until):
        self.port, self.grant, self.signer, self.receiver, self.until = (
            port,
            grant,
            signer,
            receiver,
            until,
        )
        self.fingerprint = None
        self.discovery_deadline = None

    def handle_request(self, request):
        path = request.url.raw_path.decode()
        deadline = self.discovery_deadline
        if deadline is None:
            deadline = time.time_ns() + WINDOW_NS
        self.discovery_deadline = deadline if path == MANIFEST else None
        remaining = deadline - time.time_ns()
        require(remaining > 0)
        conn = HTTPConnection("127.0.0.1", self.port, timeout=remaining / 1e9)
        conn.auto_open = 0
        try:
            conn.connect()
            conn.sock = DeadlineSocket(conn.sock, deadline)
            return self.exchange(conn, request, path, deadline)
        finally:
            conn.close()

    def exchange(self, conn, request, path, deadline):
        transport = conn.sock
        auth = request.headers["authorization"]
        nonce = secrets.token_hex(32)
        conn.request(
            "GET",
            MANIFEST,
            headers={"Authorization": auth, "X-Nonce": nonce, "X-Deadline": str(deadline)},
        )
        response = conn.getresponse()
        manifest = response.read(c.MAX_MANIFEST_BYTES + 1)
        if response.status != 200:
            raise InvalidSignature
        expires = int(response.headers["X-Expires"])
        proof = challenge(self.grant, nonce, response.headers["X-Salt"], expires, manifest)
        verify(self.receiver, response.headers["X-Proof"], proof)
        budget(expires, min(self.until, deadline))
        transport.deadline = expires
        if path == MANIFEST:
            return httpx.Response(200, content=manifest, headers=response.headers.items())
        body = request.read()
        media = request.headers.get("Content-Type", "")
        message = attempt(proof, request.method, path, self.fingerprint, media, body)
        headers = {
            "Authorization": auth,
            "X-Identity": self.fingerprint,
            "X-Proof": self.signer.sign(message).hex(),
        }
        if media:
            headers["Content-Type"] = media
        budget(expires, self.until)
        conn.request(request.method, path, body=body or None, headers=headers)
        response = conn.getresponse()
        data = response.read(c.MAX_GENERIC_STATUS_BYTES + 1)
        verify(self.receiver, response.headers["X-Proof"], reply(message, response.status, data))
        budget(expires, self.until)
        return httpx.Response(response.status, content=data, headers=response.headers.items())
