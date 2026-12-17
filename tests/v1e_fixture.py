"""Provisioning is separate from startup. Reopening never creates a missing store."""

import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from http.server import HTTPServer
from multiprocessing import get_context
from uuid import uuid4

import httpx
import test_automate_runtime as signed
import v1e_wire as wire
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from test_lead_custody_store import RESERVATION, reader
from test_lead_form_record import store as lead_store
from test_lead_form_runtime import committed, connection_matches, lead_ids
from test_lead_host_composition import source_binding
from test_lead_receipt_vocabulary import workflow
from test_lead_source_auth import NOW, encode, trust_data
from test_lead_source_store import store
from test_workflow_receipt_lookup import rows
from v1e_authority import Authority, grant_id, initialize_access, journal_id
from v1e_channel import Channel, Handler, digest
from v1e_receiver import Jobs, Receiver, policy
from v1e_wire import require

from connect_automate import connect as c
from connect_automate import entitlement
from connect_automate.automate import AdapterRegistry, AutomateHost, PackRuntime
from connect_automate.automate.store import WorkflowStore
from connect_automate.lead_intake import (
    SourceAdmission,
    SourceTrustSnapshot,
)
from connect_automate.lead_intake import (
    custody_protocol as cp,
)
from connect_automate.lead_intake.custody_handoff import _CustodyHandoff


def provision(root, description, source_key, caller, receiver):
    pack, grant, licence = (Ed25519PrivateKey.generate() for _ in range(3))
    owner = store(root)
    trust = trust_data()
    trust["key_grants"][0]["public_key"] = source_key
    owner.initialize(SourceTrustSnapshot.model_validate(trust))
    leads = lead_store(root)
    leads.initialize()
    path = signed._store(root).path
    license_path = root / entitlement.ENTITLEMENT_FILE_NAME
    license_path.write_bytes(
        signed._signed_license(
            licence, [entitlement.CONNECT_FEATURE_ID, entitlement.AUTOMATIONS_FEATURE_ID]
        )
    )
    license_path.chmod(0o600)
    args = dict(
        pack_bytes=signed._envelope(
            pack,
            encode(
                dict(format_version=2, pack_id=signed.PACK_ID, pack_version=1, workflow=workflow())
            ),
        ),
        grant_bytes=signed._grant_bytes(grant),
        publisher_keys=signed._pack_keys(pack),
        grant_keys=signed._pack_keys(grant),
        subject=signed.SUBJECT,
        now=NOW,
        event_bindings={"inbox": source_binding()},
    )
    scope = dict(
        run=uuid4().hex,
        revision=1,
        authority=policy(description),
        intent=description.payload.model_dump(),
        until=time.time_ns() + 120_000_000_000,
        incarnation=owner.read_incarnation(),
        caller=caller.hex(),
        receiver=receiver.public_key().public_bytes_raw().hex(),
        source=source_key.hex(),
        pack=digest(args["pack_bytes"]),
        grant=digest(args["grant_bytes"]),
    )
    initialize_access(root, scope)
    Jobs.initialize(root / "jobs.sqlite3", journal_id(scope))
    files = [
        owner.path,
        leads.path,
        path,
        root / "jobs.sqlite3",
        root / "access.sqlite3",
        license_path,
    ]
    return dict(
        root=root,
        path=path,
        scope=scope,
        args=args,
        files={p: p.stat().st_ino for p in files},
        keyring=signed._ent_keyring(licence),
        signer=receiver.private_bytes_raw(),
    )


@contextmanager
def opened(case, checkpoint=lambda _: None):
    root, scope = case["root"], case["scope"]
    require({p: p.stat().st_ino for p in case["files"]} == case["files"])
    require(time.time_ns() < scope["until"])
    require(
        Ed25519PrivateKey.from_private_bytes(case["signer"]).public_key().public_bytes_raw().hex()
        == scope["receiver"]
    )
    require(
        (digest(case["args"]["pack_bytes"]), digest(case["args"]["grant_bytes"]))
        == (scope["pack"], scope["grant"])
    )
    with Jobs.open(root / "jobs.sqlite3", journal_id(scope)) as jobs:
        owner, leads = store(root), lead_store(root)
        require(owner.read_incarnation() == scope["incarnation"])
        leads.default_stages()
        require(owner.read_authority().key_grants[0].public_key.hex() == scope["source"])

        def clock():
            return case.get("now", NOW)

        class Gate(entitlement.EntitlementGate):
            def _current_time(self):
                return clock()

        now = clock()
        gate = Gate.for_test(
            path=root / entitlement.ENTITLEMENT_FILE_NAME, keyring_document=case["keyring"], now=now
        )
        workflow_store = WorkflowStore(case["path"])
        host = AutomateHost(entitlement=gate)
        authority = Authority(case, host, clock, checkpoint)
        authority.protect(workflow_store, "connection", "workflow")
        authority.protect(owner, "_transaction", "source")
        authority.protect(leads, "_open", "lead")
        with authority.effect("startup"):
            pass
        runtime = PackRuntime.load(
            **(case["args"] | dict(now=now)),
            store=workflow_store,
            host=host,
            registry=AdapterRegistry.with_defaults(),
            source_admission=SourceAdmission(owner, clock=clock),
            source_clock=clock,
        )
        access = reader(owner, expected_incarnation=scope["incarnation"], clock=clock)
        hand = _CustodyHandoff(
            runtime=runtime,
            custody=access,
            leads=leads,
            clock=clock,
            route=cp.RouteReference.model_validate(scope["intent"]["route"]),
            enrolled_machine_id=scope["authority"]["enrolled_machine_id"],
        )
        yield Receiver(hand, jobs, authority, RESERVATION, checkpoint), workflow_store


class Loopback(HTTPServer):
    def server_bind(self):
        # HTTPServer's default implementation calls getfqdn even for literal IPs.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()

    def handle_error(self, *args):
        raise RuntimeError("receiver failed") from None


def worker(case, registration, pipe, crash, pause):
    def checkpoint(phase):
        if pause is not None and phase == pause[0] and pause[1].is_set():
            pause[2].set()
            assert pause[3].wait(10)
        if phase == "bound" and crash in ("source", "workflow"):
            target = receiver.hand._owner.path if crash == "source" else workflow_store.path
            original = sqlite3.connect

            class StopAfterCommit(sqlite3.Connection):
                def commit(self):
                    super().commit()
                    os._exit(81)

            def connect(path, **kwargs):
                if connection_matches(path, target):
                    kwargs["factory"] = StopAfterCommit
                return original(path, **kwargs)

            sqlite3.connect = connect
        if phase == crash:
            os._exit(81)

    with (
        opened(case, checkpoint) as (receiver, workflow_store),
        Loopback(("127.0.0.1", 0), Handler) as s,
    ):
        scope = case["scope"]
        s.receiver = receiver
        prior_leads = lead_ids(receiver.hand.leads)
        s.grant = grant_id(scope)
        s.signer = Ed25519PrivateKey.from_private_bytes(case["signer"])
        s.caller = Ed25519PublicKey.from_public_bytes(bytes.fromhex(scope["caller"]))
        s.until = scope["until"]
        port = s.server_address[1]
        token = secrets.token_urlsafe(32)
        manifest = wire.manifest(receiver.hand.route)
        s.manifest = manifest.model_dump_json().encode()
        s.cap = wire.capability(manifest, port, token)
        registration.write_bytes(
            wire.registration_for(manifest, port, token).model_dump_json().encode()
        )
        registration.chmod(0o600)
        s.timeout = 0.05
        pipe.send(port)
        while not pipe.poll():
            s.handle_request()
        hand = receiver.hand
        counts = committed((dict(store=workflow_store), hand._owner, hand.leads))
        refs = []
        for i in lead_ids(hand.leads):
            record = hand.leads.read(i)
            assert record.source.model_dump() == scope["intent"]["source"]
            assert (
                record.binding.part_sha256
                == "19464d191d82ddd6df516e2c44bb406f5153b0eb918698531a7b9fe38a981b14"
            )
            assert record.fields.model_dump() == dict(
                name="Zoë Example",
                email="lead@example.test",
                message="  Café, 東京, and 🧪.\r\n\r\n  Keep  these spaces.\t\r\n",
            )
            assert record.review_state == "NEEDS_REVIEW"
            assert record.stage_id == hand.leads.default_stages()[0].stage_id
            refs.append(record.reference)
        if prior_leads:
            assert prior_leads == [reference.lead_id for reference in refs]
        assert not rows(workflow_store)["workflow_actions"]
        pipe.send((counts, refs))


@contextmanager
def running(case, root, caller, crash=None, *, pause=None):
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    directory = root / "local-connect/v2/providers"
    if os.name == "nt":
        from connect_automate.connect_windows import ensure_private_directory

        ensure_private_directory(directory, root=root)
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    registration = directory / "receiver.json"
    process = ctx.Process(target=worker, args=(case, registration, child, crash, pause))
    process.start()
    child.close()
    try:
        assert parent.poll(20)
        port = parent.recv()
        scope = case["scope"]
        channel = Channel(
            port,
            grant_id(scope),
            caller,
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(scope["receiver"])),
            scope["until"],
        )
        with httpx.Client(transport=channel, trust_env=False) as client:
            catalog = c.discover_capabilities_for_reconciliation(
                root,
                client=client,
                provider_instance_id=scope["intent"]["route"]["provider_instance_id"],
            )
            (cap,) = catalog.items
            yield c.ConnectV2Client(cap, client=client), channel
        if not crash:
            parent.send("stop")
            assert parent.poll(10)
            channel.report = parent.recv()
        process.join(10)
        assert process.exitcode == (81 if crash else 0)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        parent.close()
        registration.unlink(missing_ok=True)
