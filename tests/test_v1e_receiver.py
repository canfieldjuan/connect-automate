"""Offline V1e.1. No EW database, installed app, mailbox or permanent keys."""

from uuid import uuid4

import pytest
import v1e_wire as wire
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_automate_runtime import PACK_ID
from test_lead_custody_store import managed_operation, managed_request
from test_lead_form_source import form_envelope
from test_lead_source_auth import encode, resign
from test_lead_source_store import private_root as make_root
from v1e_channel import digest
from v1e_fixture import provision, running
from v1e_receiver import identity

from connect_automate.lead_intake import custody_protocol as cp

BODY = (
    "Name: Zoë Example\r\nEmail: lead@example.test\r\n"
    "Message:   Café, 東京, and 🧪.\r\n\r\n  Keep  these spaces.\t\r\n"
).encode()


@pytest.fixture
def source_signer():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def rehearsal(tmp_path, request, source_signer):
    private_root = make_root.__wrapped__(tmp_path)
    caller, receiver = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    value = form_envelope(getattr(request, "param", BODY))
    part = value["payload"]["snapshot"]["part"]
    part["part_id"] = "1"
    part["source_owner_evidence"].update(
        signing_domain="example.test",
        signing_selector="form",
        raw_message_sha256="4d82637dd34e94a20b09fb8e24e0a92cacc8c83c60f2f96b3ffbe2944a836fb1",
    )
    raw = resign(value, source_signer)
    data = managed_request(value).model_dump()
    route = data["payload"]["route"]
    route.update(pack_id=PACK_ID, provider_instance_id=str(uuid4()))
    data["scope"]["route_digest"] = digest(encode(route))
    intent = cp.parse_untrusted_request(encode(data))
    capture = wire.capture(raw, value["payload"]["snapshot"]["snapshot_id"])
    upload = managed_operation(intent, "upload", capture)
    case = provision(
        private_root,
        intent,
        source_signer.public_key().public_bytes_raw(),
        caller.public_key().public_bytes_raw(),
        receiver,
    )
    base = tmp_path / "runtime"
    base.mkdir()
    root = make_root.__wrapped__(base)
    return (case, root, caller), intent, upload, raw


def call(pair, req, raw=None, *, get=False):
    client, channel = pair
    job, content = wire.prepare(client.capability, req, raw)
    channel.fingerprint = identity(job, req)
    result = client.get(job) if get else client.submit(job, content)
    if result.status == "processing":
        return None
    (artifact,) = result.result.outputs
    assert artifact.media_type == cp.RESULT_MEDIA_TYPE
    if req.operation in ("upload", "status"):
        return cp.parse_untrusted_status_result_v1_2(artifact.payload)
    if req.operation == "resume":
        return wire.Recovery.model_validate_json(artifact.payload)
    return cp.parse_untrusted_result(artifact.payload)


def test_real_restart(rehearsal, capsys):
    setup, intent, upload, raw = rehearsal
    with running(*setup) as first:
        assert call(first, intent).reason == "ready"
        status = call(first, upload, raw)
        assert status.capture_phase == "custodied"
        resume = managed_operation(
            intent, "resume", upload.payload.capture.model_dump(), status.fence_generation
        )
        before = call(first, resume)
        assert before.upload_job_id == upload.job_id
        assert before.outcome.source_receipt == status.source_receipt
    with running(*setup) as second:
        assert call(second, upload, raw, get=True) == status
        assert call(second, resume, get=True) == before
        fresh = managed_operation(
            intent, "resume", upload.payload.capture.model_dump(), status.fence_generation
        )
        assert call(second, fresh).outcome == before.outcome
    assert first[1].report == second[1].report == ((1, 1, 1), [before.outcome.lead])
    with capsys.disabled():
        print("V1e.1 restart same_lead=true source=1 workflow=1 lead=1", len(BODY), digest(BODY))


@pytest.mark.parametrize(
    "cut", ["before_mapping", "mapped", "bound", "source", "workflow", "effect", "answered"]
)
def test_upload_interrupted(rehearsal, cut, capsys):
    from http.client import RemoteDisconnected

    from connect_automate import connect as c

    setup, intent, upload, raw = rehearsal
    with running(*setup) as first:
        assert call(first, intent).reason == "ready"
        job, _ = wire.prepare(first[0].capability, upload, raw)
    with (
        running(*setup, crash=cut) as interrupted,
        pytest.raises((RemoteDisconnected, ConnectionResetError)),
    ):
        call(interrupted, upload, raw)

    # Discard source bytes. Restore only the immutable v2 metadata and capture reference.
    del raw
    with running(*setup) as reopened:
        client, channel = reopened
        restored = c.restore_persisted_capability_job(client.capability, job.request_json)
        channel.fingerprint = identity(restored, upload)
        if cut == "before_mapping":
            with pytest.raises(c.ConnectError) as err:
                client.get(restored)
            assert err.value.code == "JOB_NOT_FOUND"
        elif cut in ("mapped", "bound"):
            assert client.get(restored).status == "processing"
        else:
            (artifact,) = client.get(restored).result.outputs
            observed = cp.parse_untrusted_status_result_v1_2(artifact.payload)
            assert observed.capture_phase == "custodied"
        cap = (
            upload.payload.capture.model_dump() if cut not in ("before_mapping", "mapped") else None
        )
        fresh = call(reopened, managed_operation(intent, "status", cap))
        if cut in ("source", "workflow", "effect", "answered"):
            assert fresh.source_receipt == observed.source_receipt
            if cut == "source":
                assert fresh.workflow.workflow_outcome == "not_found"
            else:
                assert fresh.workflow.workflow_outcome == "accepted"
            recovery = call(
                reopened, managed_operation(intent, "resume", cap, fresh.fence_generation)
            )
            assert recovery.upload_job_id == upload.job_id
            assert recovery.outcome.source_receipt == fresh.source_receipt
            expected = ((1, 1, 1), [recovery.outcome.lead])
        else:
            assert fresh.capture_phase == ("upload_possible" if cut == "bound" else "prepared")
            settled = call(reopened, managed_operation(intent, "settle", cap))
            assert settled.capture_phase == "fenced_empty"
            assert settled.fence_generation == 2
            assert (
                call(reopened, managed_operation(intent, "status", cap, 2)).capture_phase
                == "fenced_empty"
            )
            expected = ((0, 0, 0), [])
    assert channel.report == expected
    with capsys.disabled():
        print("V1e.1", cut, "commits", expected[0])


def test_replay_after_restart(rehearsal):
    from http.client import HTTPConnection

    import v1e_channel as ch

    setup, intent, _, _ = rehearsal
    saved = None
    for _ in range(2):
        with running(*setup) as pair:
            client, channel = pair
            assert call(pair, intent).reason == "ready"
            job, _ = wire.prepare(client.capability, intent)
            path = ch.JOBS + "/" + job.job_id
            conn = HTTPConnection("127.0.0.1", channel.port, timeout=5)
            headers = {
                "Authorization": "Bearer " + client.capability.token,
                "X-Nonce": "a" * 64,
                "X-Deadline": str(channel.until),
            }
            conn.request("GET", ch.MANIFEST, headers=headers)
            manifest = conn.getresponse()
            proof = ch.challenge(
                channel.grant,
                headers["X-Nonce"],
                manifest.headers["X-Salt"],
                int(manifest.headers["X-Expires"]),
                manifest.read(),
            )
            ch.verify(channel.receiver, manifest.headers["X-Proof"], proof)
            request = ch.attempt(proof, "GET", path, identity(job, intent), "", b"")
            headers["X-Identity"] = identity(job, intent)
            headers["X-Proof"] = saved or channel.signer.sign(request).hex()
            conn.request("GET", path, headers=headers)
            result = conn.getresponse()
            if saved is None:
                assert result.status == 200
                ch.verify(
                    channel.receiver,
                    result.headers["X-Proof"],
                    ch.reply(request, 200, result.read()),
                )
                saved = headers["X-Proof"]
            else:
                assert result.status == 400 and result.read() == b""
            assert result.will_close
            conn.close()


def test_proof_vectors():
    import time

    import v1e_channel as ch
    from cryptography.exceptions import InvalidSignature

    caller = Ed25519PrivateKey.generate()
    key = caller.public_key()
    proof = ch.challenge("run", "nonce", "salt", 123, b"{}")
    expected = (
        b'{"domain":"v1e.manifest.1","expires_ns":123,"grant":"run","manifest":"'
        b'44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",'
        b'"nonce":"nonce","salt":"salt"}'
    )
    assert proof == expected
    from io import BytesIO

    with pytest.raises(ValueError):
        ch.read_body(BytesIO(b"data"), 5)
    path = ch.JOBS
    req = ch.attempt(proof, "POST", path, "capture", "form", b"data")
    response = ch.reply(req, 200, b"result")
    signature = caller.sign(req).hex()
    ch.verify(key, signature, req)
    with pytest.raises(ValueError):
        ch.verify(key, signature.upper(), req)
    for changed in (
        ch.attempt(proof, "GET", path, "capture", "form", b"data"),
        ch.attempt(proof, "POST", path, "other", "form", b"data"),
        ch.attempt(proof, "POST", path, "capture", "form", b"changed"),
        response,
    ):
        with pytest.raises(InvalidSignature):
            ch.verify(key, signature, changed)
    for changed in (ch.reply(req, 404, b"result"), ch.reply(req, 200, b"different")):
        with pytest.raises(InvalidSignature):
            ch.verify(key, caller.sign(response).hex(), changed)
    now = time.time_ns()
    ch.budget(now + 10**9, now + 10**9)
    for expired in (now, now + 2 * 10**9):
        with pytest.raises(ValueError):
            ch.budget(expired, now + 10**9)
    for size in ("0", "-1", str(ch.LIMIT + 1)):
        with pytest.raises(ValueError):
            ch.length(size)
    assert ch.length("1") == 1 and ch.length(str(ch.LIMIT)) == ch.LIMIT
    with pytest.raises(ValueError):
        ch.job_path("GET", str(uuid4()))
    with pytest.raises(ValueError):
        ch.job_path("POST", path + "/")


def test_wire_refusals(rehearsal):
    import json

    import httpx
    from test_lead_source_auth import envelope
    from v1e_channel import unpack

    from connect_automate import connect as c

    _, intent, upload, raw = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    job, content = wire.prepare(cap, intent)
    files = [
        ("request", ("request.json", job.request_json, "application/json")),
        ("artifact", (job.display_name, content, job.artifact.media_type)),
    ]
    frame = httpx.Request("POST", cap.base_url, files=files)
    media = frame.headers["Content-Type"]
    body = frame.read()
    assert unpack(cap, media, body, None) == (job, intent, content)
    boundary = media.split("=")[1]
    for m, b in (
        (
            media.replace(boundary, boundary.upper()),
            body.replace(boundary.encode(), boundary.upper().encode()),
        ),
        (media[:-2], body.replace(boundary.encode(), boundary[:-2].encode())),
        (media[:-1], body.replace(boundary.encode(), boundary[:-1].encode())),
        (media, body.replace(b'name="artifact"', b'name="request"')),
        (media, body + body),
        (media, body[:-2]),
        (media, body.split(b"Content-Type")[0]),
    ):
        with pytest.raises((ValueError, IndexError)):
            unpack(cap, m, b, None)
    with pytest.raises(ValueError):
        wire.capture(encode(envelope()), upload.payload.capture.snapshot_id)
    job, _ = wire.prepare(cap, upload, raw)

    def lookup(_):
        return intent

    assert wire.decode(cap, job.request_json, raw, lookup) == (job, upload)
    wrong_id = upload.payload.capture.model_copy(update={"snapshot_id": str(uuid4())})
    wrong = managed_operation(intent, "upload", wrong_id.model_dump())
    with pytest.raises(cp.CustodyInputError):
        wire.decode(cap, wire.prepare(cap, wrong, raw)[0].request_json, raw, lookup)
    data = json.loads(job.request_json)
    for params in (
        {},
        {"operation": "status"},
        data["parameters"] | {"generation": True},
        data["parameters"] | {"extra": "value"},
    ):
        with pytest.raises((ValueError, KeyError, c.ConnectError)):
            wire.decode(cap, encode(data | dict(parameters=params)), raw, lookup)
    for metadata in (
        job.request_json + b" ",
        job.request_json.replace(
            b'"protocol_version":2', b'"protocol_version":2,"protocol_version":2'
        ),
        job.request_json.replace(job.artifact.sha256.encode(), b"a" * 64),
    ):
        with pytest.raises(ValueError):
            wire.decode(cap, metadata, raw, lookup)
    with pytest.raises(ValueError, match="invalid rehearsal input"):
        wire.decode(
            cap, wire.prepare(cap, intent)[0].request_json, cp.canonical_request(upload), lookup
        )
    assert wire.response(job, b"x" * cp.MAX_RESULT_BYTES)
    with pytest.raises(ValueError):
        wire.response(job, b"x" * (cp.MAX_RESULT_BYTES + 1))


def test_owner_guards(rehearsal):
    import sqlite3

    from v1e_fixture import opened
    from v1e_receiver import Jobs

    (case, _, _), intent, upload, raw = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    job, control = wire.prepare(cap, intent)
    with opened(case) as (receiver, _):
        with pytest.raises(sqlite3.OperationalError, match="locked"), opened(case):
            pytest.fail("competing worker")
        with pytest.raises(ValueError):
            receiver.authorize(intent.model_copy(update={"proof_reference": str(uuid4())}))
        changed = intent.payload.model_copy(update={"rule_version": 2})
        with pytest.raises(ValueError):
            receiver.authorize(intent.model_copy(update={"payload": changed}))
        with pytest.raises(ValueError):
            receiver.authorize(upload)
        committed = receiver.post(job, intent, control)
        assert committed == receiver.post(job, intent, control)
        assert receiver.get(cap, job.job_id, identity(job, intent)) == committed
        with pytest.raises(ValueError):
            receiver.get(cap, job.job_id, "0" * 64)
        alias = intent.model_copy(update={"control_id": str(uuid4())})
        with pytest.raises(ValueError):
            receiver.post(wire.prepare(cap, alias)[0], alias, control)
        with pytest.raises(ValueError):
            receiver.post(
                wire.prepare(cap, upload, raw)[0],
                upload,
                resign(form_envelope(), Ed25519PrivateKey.generate()),
            )
        assert receiver.jobs.find(upload.job_id) is None
        wrong = managed_operation(intent, "upload", upload.payload.capture.model_dump(), 2)
        with pytest.raises(ValueError):
            receiver.post(wire.prepare(cap, wrong, raw)[0], wrong, raw)
        assert receiver.jobs.find(wrong.job_id) is None
        receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            receiver.apply(
                managed_operation(intent, "resume", upload.payload.capture.model_dump(), 2), b""
            )
        other = upload.payload.capture.model_dump() | dict(snapshot_id=str(uuid4()))
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            receiver.apply(managed_operation(intent, "resume", other), b"")
        case["scope"]["until"] = 0
        with pytest.raises(ValueError):
            receiver.get(cap, job.job_id, identity(job, intent))
    with pytest.raises(ValueError), Jobs.open(case["root"] / "jobs.sqlite3", "different-run"):
        pytest.fail("mismatched journal")


def test_startup(rehearsal):
    import shutil
    from copy import deepcopy
    from datetime import UTC, datetime

    from v1e_authority import initialize_access, journal_id
    from v1e_fixture import opened
    from v1e_receiver import Jobs

    from connect_automate import entitlement
    from connect_automate.automate.host import AutomateLicenseError

    (base, _, _), _, _, _ = rehearsal
    for attr in ("until", "source", "incarnation", "pack", "grant", "receiver", "file"):
        case = deepcopy(base)
        if attr == "file":
            case["files"][case["path"]] = 0
        else:
            case["scope"][attr] = 0 if attr == "until" else str(uuid4())
        # Bind a new empty journal to each deliberately inconsistent startup pin.
        root = case["root"] / attr
        root.mkdir(mode=0o700)
        journal = root / "jobs.sqlite3"
        initialize_access(root, case["scope"])
        Jobs.initialize(journal, journal_id(case["scope"]))
        case["root"] = root
        for name in ("authority.sqlite3", "leads.sqlite3", entitlement.ENTITLEMENT_FILE_NAME):
            shutil.copyfile(base["root"] / name, root / name)
            (root / name).chmod(0o600)
        with pytest.raises(ValueError, match="invalid rehearsal input"), opened(case):
            pytest.fail("bad readiness")
    with (
        pytest.raises(AutomateLicenseError),
        opened(base | dict(now=datetime(2027, 1, 2, tzinfo=UTC))),
    ):
        pytest.fail("expired licence")


def test_expired_reservation(rehearsal):
    from datetime import datetime

    from test_lead_custody_store import RESERVATION

    setup, intent, upload, raw = rehearsal
    with running(*setup) as first:
        assert call(first, intent).reason == "ready"
    setup[0]["now"] = datetime.fromisoformat(RESERVATION)
    with running(*setup) as second:
        assert call(second, managed_operation(intent, "status")).capture_phase == "expired_unfenced"
        assert call(second, upload, raw).code == "refused"
        assert call(second, managed_operation(intent, "settle")).capture_phase == "fenced_empty"
    assert second[1].report == ((0, 0, 0), [])


def test_channel_guards(rehearsal):
    from http.client import HTTPConnection

    import v1e_channel as ch
    from cryptography.exceptions import InvalidSignature

    setup, intent, _, _ = rehearsal
    with running(*setup) as (client, channel):
        job, raw = wire.prepare(client.capability, intent)
        headers = {
            "Authorization": "Bearer " + client.capability.token,
            "X-Nonce": "a" * 64,
            "X-Deadline": str(channel.until),
        }
        for extra in (
            {"Authorization": "Bearer wrong"},
            {"Transfer-Encoding": "chunked"},
            {"Content-Length": "1"},
        ):
            conn = HTTPConnection("127.0.0.1", channel.port, timeout=5)
            conn.request("GET", ch.MANIFEST, headers=headers | extra)
            result = conn.getresponse()
            assert (result.status, result.read()) == (400, b"")
            conn.close()

        channel.fingerprint = "0" * 64
        with pytest.raises(InvalidSignature):
            client.submit(job, raw)
        channel.fingerprint = identity(job, intent)
        receiver = channel.receiver
        channel.receiver = Ed25519PrivateKey.generate().public_key()
        with pytest.raises(InvalidSignature):
            client.submit(job, raw)
        channel.receiver = receiver
        channel.until = 0
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            client.submit(job, raw)
        channel.until = setup[0]["scope"]["until"]
        from connect_automate import connect as c

        with pytest.raises(c.ConnectError) as err:
            client.get(job)
        assert err.value.code == "JOB_NOT_FOUND"

        class ChangedReply:
            def verify(self, signature, message):
                receiver.verify(signature, message)
                if b"v1e.response.1" in message:
                    raise InvalidSignature

        channel.receiver = ChangedReply()
        with pytest.raises(InvalidSignature):
            client.submit(job, raw)
        channel.receiver = receiver
        assert client.get(job).status == "completed"


@pytest.mark.parametrize("rehearsal", [b"Name: A\nName: B\nMessage: rejected"], indirect=True)
def test_signed_malformed(rehearsal):
    from v1e_fixture import opened

    from connect_automate.lead_intake.form import FormInputError

    (case, _, _), intent, upload, raw = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    with opened(case) as (receiver, _):
        job, content = wire.prepare(cap, intent)
        receiver.post(job, intent, content)
        with pytest.raises(FormInputError):
            receiver.post(wire.prepare(cap, upload, raw)[0], upload, raw)
        assert receiver.jobs.find(upload.job_id) is None


def test_consumed_and_expired_attempt(rehearsal):
    """Unit vector at the handler with a correctly signed, expired GET."""
    from http.client import HTTPMessage
    from types import SimpleNamespace

    import v1e_channel as ch
    from v1e_fixture import opened

    (case, _, caller), intent, _, _ = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    job, _ = wire.prepare(cap, intent)
    with opened(case) as (receiver, _):
        handler = ch.Handler.__new__(ch.Handler)
        handler.server = SimpleNamespace(
            signer=Ed25519PrivateKey.from_private_bytes(case["signer"]),
            receiver=receiver,
            cap=cap,
            caller=caller.public_key(),
            until=case["scope"]["until"],
        )
        handler.send = lambda *a, **kw: pytest.fail("expired attempt disclosed a reply")
        handler.command = "GET"
        handler.path = ch.JOBS + "/" + job.job_id
        handler.headers = HTTPMessage()
        handler.headers["Authorization"] = "Bearer " + cap.token
        handler.headers["X-Identity"] = identity(job, intent)
        proof = ch.challenge("run", "nonce", "salt", 1, b"{}")
        handler.proof = (proof, 1)
        message = ch.attempt(proof, "GET", handler.path, identity(job, intent), "", b"")
        handler.headers["X-Proof"] = caller.sign(message).hex()
        checkpoints = []
        receiver.authority.checkpoint = checkpoints.append
        with pytest.raises(ValueError, match="invalid rehearsal input"):
            handler.dispatch()
        assert not checkpoints  # Expired proofs must stop before any owner waits.
        assert handler.proof is None and handler.close_connection


@pytest.mark.parametrize("operation", ["prepare", "settle", "resume"])
@pytest.mark.parametrize("cut", ["mapped", "effect"])
def test_interrupted_control(rehearsal, operation, cut):
    from http.client import RemoteDisconnected

    setup, intent, upload, raw = rehearsal
    request = intent
    if operation != "prepare":
        with running(*setup) as initial:
            assert call(initial, intent).reason == "ready"
            if operation == "settle":
                request = managed_operation(intent, operation)
            else:
                assert call(initial, upload, raw).capture_phase == "custodied"
                request = managed_operation(intent, operation, upload.payload.capture.model_dump())
    with (
        running(*setup, crash=cut) as pair,
        pytest.raises((RemoteDisconnected, ConnectionResetError)),
    ):
        call(pair, request)
    with running(*setup) as pair:
        assert call(pair, request, get=True) is None
        answer = call(pair, request)
        assert call(pair, request, get=True) == answer
        if operation == "resume":
            assert answer.upload_job_id == upload.job_id
            assert initial[1].report == ((1, 1, 1), [answer.outcome.lead])
        elif operation == "settle":
            assert answer.capture_phase == "fenced_empty"
            assert answer.fence_generation == 2
        else:
            assert answer.reason == "ready"


def test_manifest_close_refuses_reconnect(rehearsal):
    import secrets
    from http.client import NotConnected
    from threading import Thread
    from types import SimpleNamespace

    import httpx
    import v1e_channel as ch
    from cryptography.exceptions import InvalidSignature
    from v1e_fixture import Loopback, opened

    connections, posts = [], []

    class ClosingManifest(ch.Handler):
        def setup(self):
            super().setup()
            connections.append(self.client_address)

        def send(self, status, body, **proof):
            self.close_connection = True
            super().send(status, body, **proof)

        def do_POST(self):
            # A reconnect must fail even before the second server reads the form.
            posts.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send(400, b"")

    with (
        opened(rehearsal[0][0]) as (receiver, _),
        Loopback(("127.0.0.1", 0), ClosingManifest) as server,
    ):
        server.receiver = receiver
        server.signer = Ed25519PrivateKey.generate()
        server.cap = SimpleNamespace(token=secrets.token_urlsafe(32))
        server.grant, server.manifest, server.until = "run", b"{}", 2**62
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            channel = ch.Channel(
                server.server_address[1],
                server.grant,
                Ed25519PrivateKey.generate(),
                server.signer.public_key(),
                server.until,
            )
            channel.fingerprint = "0" * 64
            with (
                httpx.Client(transport=channel, trust_env=False) as client,
                pytest.raises((NotConnected, InvalidSignature)) as refused,
            ):
                client.post(
                    f"http://127.0.0.1:{channel.port}{ch.JOBS}",
                    content=BODY,
                    headers={"Authorization": "Bearer " + server.cap.token},
                )
            assert (len(connections), len(posts)) == (1, 0)
            assert isinstance(refused.value, NotConnected)
        finally:
            server.shutdown()
            thread.join()


def receiver_payload(reply):
    import base64

    from connect_automate import connect

    status, data = reply
    assert status == 200
    result = connect._JobStatusV2.model_validate_json(data)
    assert result.status == "completed"
    (artifact,) = result.result.outputs
    assert artifact.media_type == cp.RESULT_MEDIA_TYPE
    payload = base64.b64decode(artifact.payload_base64, validate=True)
    assert (len(payload), digest(payload)) == (artifact.byte_size, artifact.sha256)
    return payload


def seed_competing_lead(hand, intent, source_signer):
    from test_lead_custody_store import RESERVATION

    # An independent event for the same physical message wins the real writer first.
    value = form_envelope(BODY + b" changed")
    value["payload"].update(event_id=str(uuid4()), watcher_event_id="f" * 64)
    prior = resign(value, source_signer)
    data = managed_request(value).model_dump()
    data["payload"]["route"] = intent.payload.route.model_dump()
    data["scope"]["route_digest"] = intent.scope.route_digest
    winning_intent = cp.parse_untrusted_request(encode(data))
    winning_upload = managed_operation(
        winning_intent,
        "upload",
        wire.capture(prior, value["payload"]["snapshot"]["snapshot_id"]),
    )
    hand.custody.register_intent(winning_intent, reservation_expires_at=RESERVATION)
    hand.custody.bind_upload(winning_upload)
    hand.submit(request=winning_upload, raw_source_bytes=prior)
    return winning_intent, winning_upload


def fail_store_open(patch, path):
    import sqlite3

    from test_lead_form_runtime import connection_matches

    # Inject only the I/O failure. The real owners classify it as
    # SourceHandoffUnknown (workflow lookup) or SourceStoreError (lead).
    connect = sqlite3.connect

    def fault(locator, **kwargs):
        if connection_matches(locator, path):
            raise sqlite3.OperationalError("synthetic store unavailable")
        return connect(locator, **kwargs)

    patch.setattr(sqlite3, "connect", fault)


@pytest.mark.parametrize("case_name", ["journal", "source", "lead", "workflow_io", "lead_io"])
def test_receiver_translation(rehearsal, source_signer, monkeypatch, case_name):
    from test_lead_form_runtime import committed, lead_ids
    from v1e_fixture import opened

    (case, _, _), intent, upload, raw = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    with opened(case) as (receiver, workflow):
        hand = receiver.hand
        prepare_job, control = wire.prepare(cap, intent)
        assert (
            cp.parse_untrusted_result(
                receiver_payload(receiver.post(prepare_job, intent, control))
            ).reason
            == "ready"
        )
        upload_job, _ = wire.prepare(cap, upload, raw)
        winning_intent, winning_upload = intent, upload
        if case_name == "lead":
            winning_intent, winning_upload = seed_competing_lead(hand, intent, source_signer)
        else:
            receiver.post(upload_job, upload, raw)
        (lead_id,) = lead_ids(hand.leads)
        record = hand.leads.read(lead_id)
        status = managed_operation(
            winning_intent, "status", winning_upload.payload.capture.model_dump()
        )
        before = hand.status_v1_2(request=status)
        assert before.source_receipt == record.source_receipt
        assert before.workflow.workflow_outcome == "accepted"
        original = receiver.jobs.find(upload.job_id)
        capture = upload.payload.capture.model_dump()
        if case_name == "journal":
            req = managed_operation(intent, "upload", capture)
        elif case_name == "source":
            req = managed_operation(intent, "settle", capture | {"snapshot_id": str(uuid4())})
        elif case_name == "lead":
            req = upload
        else:
            req = managed_operation(intent, "resume", capture)
        job, content = wire.prepare(cap, req, raw)
        assert receiver.jobs.find(job.job_id) is None
        uncertain = case_name in ("workflow_io", "lead_io")
        with monkeypatch.context() as patch:
            if uncertain:
                fail_store_open(
                    patch, workflow.path if case_name == "workflow_io" else hand.leads.path
                )
            reply = receiver.post(job, req, content)
        payload = receiver_payload(reply)
        parse = (
            cp.parse_untrusted_status_result_v1_2
            if req.operation == "upload"
            else cp.parse_untrusted_result
        )
        result = parse(payload)
        assert result.model_dump() == dict(
            schema_version="1.2" if req.operation == "upload" else "1.0",
            status="unresolved",
            handoff_id=intent.handoff_id,
            code="unknown" if uncertain else "conflict",
        )
        row = receiver.jobs.find(job.job_id)
        if case_name == "journal":
            assert row is None
        else:
            assert row == (
                job.request_json,
                cp.canonical_request(req),
                None if uncertain else reply[1],
            )
            if uncertain:
                retry = receiver.post(job, req, content)
                recovered = wire.Recovery.model_validate_json(receiver_payload(retry))
                assert recovered.outcome.lead == record.reference
                assert recovered.outcome.source_receipt == record.source_receipt
                assert receiver.jobs.find(job.job_id)[2] == retry[1]
            else:
                assert receiver.get(cap, job.job_id, identity(job, req)) == reply
        if case_name != "lead":
            assert original is not None and original[2] is not None
            assert receiver.jobs.find(upload.job_id) == original
        assert hand.leads.read(lead_id) == record
        assert hand.status_v1_2(request=status) == before
        expected = 2 if case_name == "lead" else 1
        assert committed((dict(store=workflow), hand._owner, hand.leads)) == (expected, expected, 1)


@pytest.mark.parametrize("operation", ["prepare", "settle"])
def test_precise_control_reply(rehearsal, operation):
    from base64 import b64decode
    from datetime import timedelta

    from test_lead_source_auth import NOW
    from v1e_fixture import opened

    from connect_automate import connect as outer

    def result(payload):
        reply = outer._JobStatusV2.model_validate_json(payload)
        (artifact,) = reply.result.outputs
        return cp.parse_untrusted_result(b64decode(artifact.payload_base64, validate=True))

    (case, _, _), intent, _, _ = rehearsal
    cap = wire.capability(wire.manifest(intent.payload.route), 32123, "a" * 43)
    req = intent if operation == "prepare" else managed_operation(intent, "settle")
    job, control = wire.prepare(cap, req)
    with opened(case) as (receiver, _):
        if operation == "settle":
            initial, body = wire.prepare(cap, intent)
            receiver.post(initial, intent, body)
        case["now"] = NOW + timedelta(microseconds=1)
        try:
            status, payload = receiver.post(job, req, control)
        finally:
            precise = receiver.hand.status_v1_2(request=managed_operation(intent, "status"))
            print(operation, precise.capture_phase, precise.observed_at)
            assert precise.capture_phase == (
                "prepared" if operation == "prepare" else "fenced_empty"
            )
            assert precise.observed_at == "2026-10-18T12:30:00.000001Z"
        assert status == 200
        assert result(payload) == cp.UnresolvedResult(
            schema_version="1.0", status="unresolved", code="unknown", handoff_id=req.handoff_id
        )
        assert receiver.jobs.find(req.job_id)[2] is None
        case["now"] = NOW + timedelta(seconds=1)
        retried = receiver.post(job, req, control)
        assert retried[0] == 200 and retried[1] != payload
        assert result(retried[1]).observed_at == "2026-10-18T12:30:01Z"
        assert result(retried[1]).fence_generation == precise.fence_generation
        assert receiver.get(cap, req.job_id, identity(job, req)) == retried
