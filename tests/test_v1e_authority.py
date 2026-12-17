"""Offline proof of authorization across waits. Synthetic records and temporary keys only."""

from contextlib import suppress
from uuid import uuid4

import pytest
import v1e_wire as wire
from cryptography.exceptions import InvalidSignature
from test_lead_custody_store import managed_operation
from test_lead_form_runtime import committed
from test_v1e_receiver import call
from test_v1e_receiver import rehearsal as rehearsal
from test_v1e_receiver import source_signer as source_signer
from v1e_authority import revoke, rotate
from v1e_fixture import opened, running
from v1e_receiver import identity


def test_authority_expires_while_upload_waits(rehearsal):
    (case, _, _), intent, upload, raw = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)

    def expire(phase):
        if phase == "bound":
            case["scope"]["until"] = 0

    with opened(case, expire) as (receiver, workflow):
        job, control = wire.prepare(cap, intent)
        receiver.post(job, intent, control)
        job, _ = wire.prepare(cap, upload, raw)
        with suppress(ValueError):
            receiver.post(job, upload, raw)
        assert committed((dict(store=workflow), receiver.hand._owner, receiver.hand.leads)) == (
            0,
            0,
            0,
        )
        assert receiver.jobs.find(job.job_id)[2] is None


def counts(receiver, workflow):
    return committed((dict(store=workflow), receiver.hand._owner, receiver.hand.leads))


def reserve(receiver, intent):
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    job, control = wire.prepare(cap, intent)
    receiver.post(job, intent, control)
    return cap


@pytest.mark.parametrize(
    "point,expected",
    [
        ("before_mapping", (0, 0, 0)),
        ("before_claim", (0, 0, 0)),
        ("after_claim", (0, 0, 0)),
        ("before_source", (0, 0, 0)),
        ("after_source", (1, 0, 0)),
        ("before_workflow", (1, 0, 0)),
        ("after_workflow", (1, 1, 0)),
        ("before_lead", (1, 1, 0)),
        ("after_lead", (1, 1, 1)),
        ("effect", (1, 1, 1)),
        ("before_finish", (1, 1, 1)),
        ("after_finish", (1, 1, 1)),
    ],
)
def test_revoke_at_commit(rehearsal, point, expected):
    (case, _, _), intent, upload, raw = rehearsal
    seen = []

    def stop(phase):
        if phase == point:
            seen.append(phase)
            revoke(case)

    with opened(case) as (receiver, workflow):
        cap = reserve(receiver, intent)
        job, _ = wire.prepare(cap, upload, raw)
        # Exercise the actual source write after binding, not just intent metadata.
        if point.endswith("_source"):

            def activate(phase):
                if phase == "bound":
                    receiver.authority.checkpoint = stop

            receiver.checkpoint = activate
        else:
            receiver.authority.checkpoint = receiver.checkpoint = stop
        with suppress(ValueError):
            receiver.post(job, upload, raw)
        assert seen == [point]
        assert counts(receiver, workflow) == expected
        saved = receiver.jobs.find(job.job_id)
        assert (saved is None) == (point in {"before_claim", "before_mapping"})
        if saved is not None:
            assert (saved[2] is not None) == (point == "after_finish")
        with pytest.raises(ValueError):
            receiver.get(cap, job.job_id, identity(job, upload))
        with pytest.raises(ValueError):
            receiver.post(job, upload, raw)
        assert receiver.jobs.find(job.job_id) == saved
        assert counts(receiver, workflow) == expected
    with pytest.raises(ValueError), opened(case):
        pytest.fail("revoked grant restarted")


def test_rotation_and_restart(rehearsal, capsys):
    (case, root, caller), intent, upload, raw = rehearsal
    machine = intent.enrolled_machine_id
    with running(case, root, caller) as first:
        call(first, intent)
        status = call(first, upload, raw)
        resume = managed_operation(intent, "resume", upload.payload.capture.model_dump())
        original = call(first, resume)
        with pytest.raises(ValueError):
            rotate(case, str(uuid4()))
        assert call(first, resume, get=True) == original
        updated, new_caller = rotate(case, machine)
        with pytest.raises(InvalidSignature):
            call(first, resume, get=True)
        with pytest.raises(ValueError):
            rotate(case, machine)
    with pytest.raises(ValueError), opened(case):
        pytest.fail("superseded grant restarted")
    with running(updated, root, new_caller) as second:
        client, channel = second
        channel.signer = caller
        with pytest.raises(InvalidSignature):
            call(second, resume, get=True)
        channel.signer = new_caller
        assert call(second, resume, get=True) == original
        assert call(second, upload, raw, get=True) == status
        fresh = managed_operation(intent, "resume", upload.payload.capture.model_dump())
        assert call(second, fresh).outcome == original.outcome
        revoke(updated)
        with pytest.raises(InvalidSignature):
            call(second, resume, get=True)
    assert first[1].report == second[1].report == ((1, 1, 1), [original.outcome.lead])
    with capsys.disabled():
        print("V1e.2 rotation same_lead=true old_key=refused revoked_get=refused")


def test_licence_expires_during_wait(rehearsal):
    from datetime import UTC, datetime

    from connect_automate.automate.host import AutomateLicenseError

    (case, _, _), intent, upload, raw = rehearsal
    with opened(case) as (receiver, workflow):
        cap = reserve(receiver, intent)

        def expire(phase):
            if phase == "before_lead":
                case["now"] = datetime(2027, 1, 1, tzinfo=UTC)

        receiver.authority.checkpoint = expire
        with pytest.raises(AutomateLicenseError):
            receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        assert counts(receiver, workflow) == (1, 1, 0)
        assert receiver.jobs.find(upload.job_id)[2] is None


@pytest.mark.parametrize(
    "point,prior",
    [
        ("before_workflow", (1, 0, 0)),
        ("before_lead", (1, 1, 0)),
        ("before_finish", (1, 1, 1)),
        ("before_reply", (1, 1, 1)),
    ],
)
def test_waiting_worker_cannot_disclose(rehearsal, point, prior, capsys):
    from concurrent.futures import ThreadPoolExecutor
    from multiprocessing import get_context

    setup, intent, upload, raw = rehearsal
    armed, waiting, release = (get_context("spawn").Event() for _ in range(3))
    with running(*setup, pause=(point, armed, waiting, release)) as pair:
        assert call(pair, intent).reason == "ready"
        cached = point == "before_reply"
        if cached:
            assert call(pair, upload, raw).capture_phase == "custodied"
        armed.set()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(call, pair, upload, raw, get=cached)
            try:
                assert waiting.wait(8)
                revoke(setup[0])
            finally:
                release.set()
            with pytest.raises(InvalidSignature):
                result.result(timeout=10)
        with pytest.raises(InvalidSignature):
            call(pair, intent, get=True)
    assert pair[1].report[0] == prior
    with capsys.disabled():
        print("V1e.2", point, "revoked reply=withheld commits", prior)


@pytest.mark.parametrize("fault", ["wrong_key", "late_proof", "bad_status", "grant"])
def test_verified_endpoint_replaced_before_upload(rehearsal, fault):
    from threading import Thread

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from v1e_channel import Handler, challenge
    from v1e_fixture import Loopback

    setup, intent, upload, raw = rehearsal
    visits = []

    class Replacement(Handler):
        def do_GET(self):
            visits.append((self.command, self.path))
            expires = self.one("X-Deadline")
            if fault == "late_proof":
                expires = str(int(expires) + 1)
            proof = challenge(
                channel.grant, self.one("X-Nonce"), "salt", int(expires), server.manifest
            )
            self.send(
                400 if fault == "bad_status" else 200,
                server.manifest,
                Salt="salt",
                Expires=expires,
                Proof=server.signer.sign(proof).hex(),
            )

        def do_POST(self):
            visits.append((self.command, self.path))
            self.send_error(400)

    with running(*setup) as pair:
        call(pair, intent)
        _, channel = pair
        # A different loopback endpoint has the old public manifest and bearer.
        with Loopback(("127.0.0.1", 0), Replacement) as server:
            server.manifest = wire.manifest(intent.payload.route).model_dump_json().encode()
            server.signer = (
                Ed25519PrivateKey.generate()
                if fault == "wrong_key"
                else Ed25519PrivateKey.from_private_bytes(setup[0]["signer"])
            )
            if fault == "grant":
                channel.until = 0
            channel.port = server.server_address[1]
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                with pytest.raises(
                    ValueError if fault in {"late_proof", "grant"} else InvalidSignature
                ):
                    call(pair, upload, raw)
            finally:
                server.shutdown()
                thread.join()
        assert visits == [("GET", "/v2/manifest")]
    assert pair[1].report[0] == (0, 0, 0)


@pytest.mark.parametrize("step", ["sign", "reply"])
def test_deadline_spans_signing_and_receipt(rehearsal, monkeypatch, step):
    import time
    from types import SimpleNamespace

    import v1e_channel as ch

    setup, intent, upload, raw = rehearsal
    with running(*setup) as pair:
        call(pair, intent)
        channel = pair[1]
        signer, verifier = channel.signer, channel.receiver

        class Advance:
            def sign(self, body):
                signature = signer.sign(body)
                if step == "sign":
                    expire()
                return signature

            def verify(self, signature, body):
                verifier.verify(signature, body)
                if step == "reply" and b"v1e.response.1" in body:
                    expire()

        with monkeypatch.context() as patch:

            def expire():
                patch.setattr(
                    ch, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + ch.WINDOW_NS)
                )

            channel.signer = channel.receiver = Advance()
            with pytest.raises(ValueError, match="invalid rehearsal input"):
                call(pair, upload, raw)
        channel.signer, channel.receiver = signer, verifier
        if step == "reply":
            assert call(pair, upload, raw, get=True).capture_phase == "custodied"
    assert pair[1].report[0] == ((1, 1, 1) if step == "reply" else (0, 0, 0))


@pytest.mark.parametrize("change", ["reservation", "settle", "recovery"])
def test_custody_changes_while_waiting(rehearsal, change):
    from datetime import datetime

    (case, _, _), intent, upload, raw = rehearsal
    seen = []
    with opened(case) as (receiver, workflow):
        cap = reserve(receiver, intent)

        def change_access(phase):
            if seen:
                return
            if change == "reservation" and phase == "before_source":
                seen.append(phase)
                case["now"] = datetime.fromisoformat(receiver.deadline)
            if change != "reservation" and phase == "before_lead":
                seen.append(phase)
                capture = upload.payload.capture
                if change == "settle":
                    receiver.hand.custody.close_admission(
                        managed_operation(intent, "settle", capture.model_dump())
                    )
                else:
                    case["now"] = datetime.fromisoformat(capture.recovery_deadline)

        def start(phase):
            if phase == "bound":
                receiver.authority.checkpoint = change_access

        receiver.checkpoint = start
        with suppress(ValueError):
            receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        assert seen
        assert counts(receiver, workflow) == ((0, 0, 0) if change == "reservation" else (1, 1, 0))


def test_held_through_commit(rehearsal, monkeypatch):
    import sqlite3
    from contextlib import closing

    from test_lead_form_runtime import connection_matches

    (case, _, _), intent, upload, raw = rehearsal
    original = sqlite3.connect
    seen = []
    with opened(case) as (receiver, workflow):
        cap = reserve(receiver, intent)

        class Inspect(sqlite3.Connection):
            def commit(self):
                if self.total_changes:
                    with (
                        closing(original(case["root"] / "access.sqlite3", timeout=0)) as other,
                        pytest.raises(sqlite3.OperationalError, match="locked"),
                    ):
                        other.execute("BEGIN IMMEDIATE")
                    seen.append(True)
                super().commit()

        def connect(locator, **kwargs):
            if connection_matches(locator, receiver.hand.leads.path):
                kwargs["factory"] = Inspect
            return original(locator, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect)
        receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        assert seen
        assert counts(receiver, workflow) == (1, 1, 1)


@pytest.mark.parametrize("cause", ["attempt", "grant", "prepare"])
def test_expiry_at_commit(rehearsal, monkeypatch, cause):
    import time
    from datetime import datetime
    from types import SimpleNamespace

    import v1e_authority as auth

    (case, _, _), intent, upload, raw = rehearsal
    deadline = time.time_ns() + 5_000_000_000
    with opened(case) as (receiver, workflow):

        def expire(phase):
            if cause == "prepare" and phase == "before_source":
                case["now"] = datetime.fromisoformat(receiver.deadline)
            if phase == "before_lead":
                if cause == "attempt":
                    monkeypatch.setattr(auth, "time", SimpleNamespace(time_ns=lambda: deadline))
                else:
                    case["args"]["grant_keys"] = {}

        with receiver.authority.attempt(deadline), suppress(ValueError):
            receiver.authority.checkpoint = expire
            cap = reserve(receiver, intent)
            if cause != "prepare":
                receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        if cause == "prepare":
            assert (
                receiver.hand.custody.observe(
                    handoff_id=intent.handoff_id,
                    scope=intent.scope,
                    enrolled_machine_id=intent.enrolled_machine_id,
                )
                is None
            )
        else:
            assert counts(receiver, workflow) == (1, 1, 0)
            assert receiver.jobs.find(upload.job_id)[2] is None
        assert receiver.authority.expires == case["scope"]["until"]


def test_grant_caps_attempt_and_rotation(rehearsal, monkeypatch):
    from types import SimpleNamespace

    import v1e_authority as auth

    (case, _, _), intent, _, _ = rehearsal
    until = case["scope"]["until"]
    with opened(case) as (receiver, _), receiver.authority.attempt(until + 1):
        monkeypatch.setattr(auth, "time", SimpleNamespace(time_ns=lambda: until))
        with pytest.raises(ValueError):
            receiver.current()
        with pytest.raises(ValueError):
            rotate(case, intent.enrolled_machine_id)


def test_discovery_uses_dispatch_budget(rehearsal, monkeypatch):
    from types import SimpleNamespace

    import v1e_channel as ch

    setup, intent, _, _ = rehearsal
    with running(*setup) as pair:
        import time

        deadline = time.time_ns() + ch.WINDOW_NS
        monkeypatch.setattr(ch, "time", SimpleNamespace(time_ns=lambda: deadline))
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            call(pair, intent)
    assert pair[1].report[0] == (0, 0, 0)


@pytest.mark.parametrize("mode", ["direct", "buffered"])
def test_interrupt_blocked_socket(mode):
    import socket
    import time

    from v1e_channel import DeadlineSocket

    reader, writer = socket.socketpair()
    with reader, writer, DeadlineSocket(reader, time.time_ns() + 100_000_000) as bounded:
        bounded.settimeout(2)
        started = time.monotonic()
        with bounded.makefile("rb") as stream, pytest.raises(TimeoutError):
            if mode == "direct":
                bounded.recv(1)
            else:
                stream.read(1)
        assert time.monotonic() - started < 1


@pytest.mark.parametrize("operation", ["receive", "send"])
def test_expired_socket_stops_ready_io(operation):
    import socket
    import time

    from v1e_channel import DeadlineSocket

    reader, writer = socket.socketpair()
    with reader, writer, DeadlineSocket(reader, time.time_ns() + 5_000_000_000) as bounded:
        writer.sendall(b"xy")
        buf = bytearray(1)
        assert bounded.recv_into(buf) == 1 and buf == b"x"
        bounded.sendall(b"y")
        assert writer.recv(1) == b"y"
        bounded.deadline = time.time_ns()
        with pytest.raises(TimeoutError, match="offline dispatch expired"):
            if operation == "receive":
                bounded.recv_into(buf)
            else:
                bounded.sendall(b"z")
        assert buf == b"x"


@pytest.mark.parametrize("cut", ["server", "caller", "grant", "manifest", "reply", "missing"])
def test_handler_limits_and_refusals(rehearsal, monkeypatch, cut):
    import time
    from http.client import HTTPMessage
    from types import SimpleNamespace

    import v1e_authority as auth
    import v1e_channel as ch
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    (case, _, caller), intent, _, _ = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    early = time.time_ns() + ch.WINDOW_NS
    late = early + ch.WINDOW_NS
    sent = []
    with opened(case) as (receiver, _):
        h = ch.Handler.__new__(ch.Handler)
        h.server = SimpleNamespace(
            cap=cap,
            receiver=receiver,
            caller=caller.public_key(),
            manifest=b"{}",
            grant=auth.grant_id(case["scope"]),
            until=early if cut == "grant" else late,
            signer=Ed25519PrivateKey.from_private_bytes(case["signer"]),
        )
        h.send = lambda status, body, **kw: sent.append((status, kw))
        h.command, h.path = "GET", ch.MANIFEST
        h.connection = SimpleNamespace(deadline=early if cut == "server" else late)
        h.headers = HTTPMessage()
        h.headers["Authorization"] = "Bearer " + cap.token
        h.headers["X-Nonce"] = "a" * 64
        h.headers["X-Deadline"] = str(late if cut in {"grant", "server"} else early)

        def stop(phase):
            if phase == "before_" + cut:
                monkeypatch.setattr(auth, "time", SimpleNamespace(time_ns=lambda: early))
            if cut == "missing" and phase == "before_reply":
                revoke(case)

        receiver.authority.checkpoint = stop
        if cut == "manifest":
            with pytest.raises(ValueError):
                h.dispatch()
            assert not sent
            return
        h.dispatch()
        assert sent[0][1]["Expires"] == str(early)
        if cut in {"server", "caller", "grant"}:
            return
        job, _ = wire.prepare(cap, intent)
        h.path = ch.JOBS + "/" + job.job_id
        h.headers["X-Identity"] = identity(job, intent)
        message = ch.attempt(h.proof[0], "GET", h.path, identity(job, intent), "", b"")
        h.headers["X-Proof"] = caller.sign(message).hex()
        with pytest.raises(ValueError):
            h.dispatch()
        assert len(sent) == 1


def test_revoked_cannot_start_or_rotate(rehearsal):
    (case, _, _), intent, _, _ = rehearsal
    revoke(case)
    with pytest.raises(ValueError):
        rotate(case, intent.enrolled_machine_id)
    with pytest.raises(ValueError), opened(case):
        pytest.fail("revoked receiver advertised readiness")


def test_rotated_worker_recovers_partial_commit(rehearsal):
    (case, root, _), intent, upload, raw = rehearsal
    with opened(case) as (receiver, workflow):
        cap = reserve(receiver, intent)
        rotated = []

        def change(phase):
            if phase == "after_workflow":
                rotated.append(rotate(case, intent.enrolled_machine_id))

        receiver.authority.checkpoint = change
        with suppress(ValueError):
            receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        assert counts(receiver, workflow) == (1, 1, 0)
        assert receiver.jobs.find(upload.job_id)[2] is None
    del raw
    ((updated, caller),) = rotated
    with running(updated, root, caller) as pair:
        resume = managed_operation(intent, "resume", upload.payload.capture.model_dump())
        result = call(pair, resume)
        assert result.upload_job_id == upload.job_id
        assert call(pair, resume, get=True) == result
    assert pair[1].report == ((1, 1, 1), [result.outcome.lead])


def test_discovery_outlives_grant(rehearsal):
    import httpx
    import v1e_channel as ch

    setup, _, _, _ = rehearsal
    with running(*setup) as (client, channel):
        channel.until = 0
        discovery = httpx.Request(
            "GET",
            httpx.URL(client.capability.base_url).join(ch.MANIFEST),
            headers={"Authorization": "Bearer " + client.capability.token},
        )
        assert discovery.url.path == ch.MANIFEST
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            channel.handle_request(discovery)


def test_changed_signed_reply(rehearsal):
    setup, intent, _, _ = rehearsal
    with running(*setup) as pair:
        channel = pair[1]
        key = channel.receiver

        class Substituted:
            def verify(self, signature, message):
                if b"v1e.response.1" in message:
                    message += b"!"
                key.verify(signature, message)

        channel.receiver = Substituted()
        with pytest.raises(InvalidSignature):
            call(pair, intent)
        channel.receiver = key
        assert call(pair, intent, get=True).reason == "ready"


@pytest.mark.parametrize("side", ["caller", "receiver"])
def test_deadline_interrupts_slow_headers(rehearsal, monkeypatch, side):
    import socket
    from http.client import HTTPException
    from socketserver import StreamRequestHandler
    from threading import Event, Thread

    import httpx
    import v1e_channel as ch
    from v1e_fixture import Loopback

    monkeypatch.setattr(ch, "WINDOW_NS", 400_000_000)
    stop, finished = Event(), Event()

    def drip(sock):
        with suppress(OSError):
            for _ in range(30):
                if stop.wait(0.05):
                    return
                sock.sendall(b"x")
            finished.set()

    class Slow(StreamRequestHandler):
        def handle(self):
            self.connection.recv(4096)
            drip(self.connection)

    with Loopback(("127.0.0.1", 0), Slow if side == "caller" else ch.Handler) as server:
        server.timeout = 3
        worker = Thread(target=server.handle_request)
        worker.start()
        try:
            if side == "caller":
                (case, _, caller), _, _, _ = rehearsal
                channel = ch.Channel(
                    server.server_address[1],
                    "run",
                    caller,
                    caller.public_key(),
                    case["scope"]["until"],
                )
                request = httpx.Request(
                    "GET",
                    "http://127.0.0.1/v2/manifest",
                    headers={"Authorization": "Bearer synthetic"},
                )
                with pytest.raises((HTTPException, OSError)):
                    channel.handle_request(request)
            else:
                with socket.create_connection(server.server_address, timeout=3) as sock:
                    sock.sendall(b"GET /v2/manifest HTTP/1.1\r\nX-Slow: ")
                    drip(sock)
            assert not finished.is_set()
        finally:
            stop.set()
            worker.join(4)
        assert not worker.is_alive()


def test_journal_cannot_cross_scopes(rehearsal):
    from v1e_authority import journal_id
    from v1e_receiver import Jobs

    (case, _, _), intent, _, _ = rehearsal
    with opened(case) as (receiver, _):
        reserve(receiver, intent)
    scope = case["scope"]
    for field in scope.keys() - {"revision", "caller", "receiver"}:
        other = scope | {field: str(uuid4())}
        with pytest.raises(ValueError), Jobs.open(case["root"] / "jobs.sqlite3", journal_id(other)):
            pytest.fail(f"journal adopted across changed {field}")


def test_busy_commit_must_reauthorize(rehearsal):
    """A reader can block SQLite's final upgrade to an exclusive commit lock."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event

    (case, _, _), intent, upload, raw = rehearsal
    ready, release = Event(), Event()
    with opened(case) as (receiver, workflow), ThreadPoolExecutor(1) as pool:
        cap = reserve(receiver, intent)
        job, _ = wire.prepare(cap, upload, raw)

        def hold_read():
            with closing(sqlite3.connect(receiver.hand.leads.path)) as db:
                db.execute("BEGIN")
                db.execute("SELECT COUNT(*) FROM leads").fetchone()
                ready.set()
                release.wait(1)

        def block(phase):
            if phase == "before_lead":
                pool.submit(hold_read)
                assert ready.wait(3)

        receiver.authority.checkpoint = block
        try:
            receiver.post(job, upload, raw)
            assert ready.is_set()
        finally:
            release.set()
        assert counts(receiver, workflow) == (1, 1, 0)
        assert receiver.jobs.find(job.job_id)[2] is None
    with opened(case) as (receiver, workflow):
        resume = managed_operation(intent, "resume", upload.payload.capture.model_dump())
        request, control = wire.prepare(cap, resume)
        receiver.post(request, resume, control)
        assert counts(receiver, workflow) == (1, 1, 1)


def test_idle_after_manifest(rehearsal):
    """The signed attempt may end before the receiver's own connection window."""
    import time
    from http.client import HTTPConnection

    from v1e_channel import MANIFEST

    setup, _, _, _ = rehearsal
    with running(*setup) as (client, channel):
        conn = HTTPConnection("127.0.0.1", channel.port, timeout=2)
        try:
            deadline = time.time_ns() + 600_000_000
            conn.request(
                "GET",
                MANIFEST,
                headers={
                    "Authorization": "Bearer " + client.capability.token,
                    "X-Nonce": "a" * 64,
                    "X-Deadline": str(deadline),
                },
            )
            response = conn.getresponse()
            assert response.status == 200
            assert int(response.headers["X-Expires"]) == deadline
            response.read()
            assert conn.sock.recv(1) == b""
        finally:
            conn.close()
    assert channel.report[0] == (0, 0, 0)


def test_reply_body_obeys_shorter_manifest(rehearsal):
    import time
    from threading import Event, Thread

    import httpx
    import v1e_channel as ch
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from v1e_fixture import Loopback

    (case, _, caller), intent, _, _ = rehearsal
    signer = Ed25519PrivateKey.from_private_bytes(case["signer"])
    waiting, release = Event(), Event()

    class Stall(ch.Handler):
        def do_GET(self):
            if self.path == ch.MANIFEST:
                expires = time.time_ns() + 600_000_000
                proof = ch.challenge("run", self.one("X-Nonce"), "salt", expires, b"{}")
                self.send(
                    200, b"{}", Salt="salt", Expires=str(expires), Proof=signer.sign(proof).hex()
                )
                return
            self.close_connection = True
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{")
            waiting.set()
            release.wait(2)

    with Loopback(("127.0.0.1", 0), Stall) as server:
        server.timeout = 3
        worker = Thread(target=server.handle_request)
        worker.start()
        try:
            channel = ch.Channel(
                server.server_address[1], "run", caller, signer.public_key(), case["scope"]["until"]
            )
            channel.fingerprint = "a" * 64
            request = httpx.Request(
                "GET",
                f"http://127.0.0.1:{channel.port}{ch.JOBS}/{intent.job_id}",
                headers={"Authorization": "Bearer synthetic"},
            )
            with pytest.raises(TimeoutError):
                channel.handle_request(request)
            assert waiting.is_set()
        finally:
            release.set()
            worker.join(4)
        assert not worker.is_alive()
