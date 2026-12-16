"""Single-use rehearsal proof over one real HTTP/1.1 loopback connection."""

import secrets
import sqlite3
import time
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler

import httpx
from cryptography.exceptions import InvalidSignature
from v1e_receiver import identity
from v1e_wire import decode, require

from connect_automate import connect as c
from connect_automate.lead_intake.source import MAX_SOURCE_BYTES, _canonical

MANIFEST = "/v2/manifest"
JOBS = "/v2/jobs"
LIMIT = MAX_SOURCE_BYTES + 65536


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
    timeout = 5
    proof = None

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
            expires = min(time.time_ns() + 5_000_000_000, s.until)
            proof = challenge(s.grant, self.one("X-Nonce"), salt, expires, s.manifest)
            self.proof = (proof, expires)
            return self.send(
                200, s.manifest, Salt=salt, Expires=str(expires), Proof=s.signer.sign(proof).hex()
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
        if self.command == "POST":
            status, result = s.receiver.post(job, req, raw)
        else:
            status, result = s.receiver.get(s.cap, job_id, fingerprint)
        self.send(status, result, Proof=s.signer.sign(reply(request, status, result)).hex())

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

    def handle_request(self, request):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.auto_open = 0
        try:
            conn.connect()
            auth = request.headers["authorization"]
            nonce = secrets.token_hex(32)
            conn.request("GET", MANIFEST, headers={"Authorization": auth, "X-Nonce": nonce})
            response = conn.getresponse()
            manifest = response.read(c.MAX_MANIFEST_BYTES + 1)
            expires = int(response.headers["X-Expires"])
            proof = challenge(self.grant, nonce, response.headers["X-Salt"], expires, manifest)
            verify(self.receiver, response.headers["X-Proof"], proof)
            budget(expires, self.until)
            path = request.url.raw_path.decode()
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
            conn.request(request.method, path, body=body or None, headers=headers)
            response = conn.getresponse()
            data = response.read(c.MAX_GENERIC_STATUS_BYTES + 1)
            verify(
                self.receiver, response.headers["X-Proof"], reply(message, response.status, data)
            )
            return httpx.Response(response.status, content=data, headers=response.headers.items())
        finally:
            conn.close()
