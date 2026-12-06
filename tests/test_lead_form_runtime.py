"""Offline V1c proof through the real source, workflow, and lead owners."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from threading import Event
from uuid import uuid4

import pytest
from test_lead_custody_composition import composition, forbidden, prepare
from test_lead_custody_resume import resumed
from test_lead_custody_store import managed_operation, reader
from test_lead_form_record import store as lead_store
from test_lead_form_source import FORM_BYTES, form_envelope
from test_lead_host_composition import setup as setup
from test_lead_source_admission import counts
from test_lead_source_auth import NOW, OTHER, envelope, key, resign
from test_lead_source_store import database, next_snapshot
from test_lead_source_store import private_root as private_root
from test_lead_source_store import store as source_store
from test_workflow_receipt_lookup import rows

from connect_automate.automate import PackRuntime
from connect_automate.automate.events import EventBindingError
from connect_automate.automate.host import AutomateHost, AutomateLicenseError
from connect_automate.lead_intake import SourceAuthenticationError, SourceHandoffUnknown
from connect_automate.lead_intake.content import SourceContent
from connect_automate.lead_intake.source_store import SourceStoreUnavailable, SourceStoreUncertain


@pytest.fixture
def form_case(setup):
    args, owner, _ = setup
    leads = lead_store(owner.root)
    leads.initialize()
    return args, owner, leads


def test_form_reaches_one_canonical_lead(form_case, monkeypatch):
    args, owner, leads = form_case
    runtime = PackRuntime.load(**args)
    monkeypatch.setattr(runtime, "_dispatch_event_actions", forbidden)
    access = reader(owner, clock=lambda: NOW)
    intent, upload, raw = prepare(runtime, access, form_envelope())
    handoff = composition(runtime, access, intent, leads=leads)
    result = handoff.submit(request=upload, raw_source_bytes=raw)

    record = lead_store(owner.root).read(result.lead.lead_id)
    assert result.status == "completed"
    assert record.reference == result.lead
    assert record.source_receipt == result.source_receipt
    assert record.fields.model_dump() == {
        "name": "Zoë",
        "email": "synthetic@example.test",
        "message": "Hello 😀\r\n  Name: data\r\n",
    }
    assert counts(owner) == (1, 1, 1)
    persisted = rows(args["store"])
    assert len(persisted["workflow_event_receipts"]) == 1
    assert persisted["workflow_actions"] == []
    assert "synthetic@example.test" not in repr((result, persisted))
    assert handoff.recover(request=resumed(intent, upload)) == result


def opened(case, intent, clock=lambda: NOW):
    args, owner, _ = case
    runtime = PackRuntime.load(**args)
    access = reader(source_store(owner.root), clock=clock)
    return composition(runtime, access, intent, leads=lead_store(owner.root), clock=clock)


def prepare_case(case, value=None, clock=lambda: NOW, *, signer=None):
    args, owner, leads = case
    runtime = PackRuntime.load(**args)
    access = reader(owner, clock=clock)
    intent, upload, raw = prepare(
        runtime, access, form_envelope() if value is None else value, signer=signer
    )
    return composition(runtime, access, intent, leads=leads, clock=clock), intent, upload, raw


def lead_ids(leads):
    with database(leads.path) as db:
        return [row[0] for row in db.execute("SELECT lead_id FROM leads")]


def committed(case):
    args, owner, leads = case
    return (
        counts(owner)[0],
        len(rows(args["store"])["workflow_event_receipts"]),
        len(lead_ids(leads)),
    )


def database_target(case, owner):
    args, source, leads = case
    return dict(source=source.path, workflow=args["store"].path, lead=leads.path)[owner]


def connection_matches(locator, target):
    return str(locator) == str(target) or str(locator).startswith(target.as_uri() + "?")


@pytest.mark.parametrize(
    "target,after,expected",
    [
        ("source", False, (0, 0, 0)),
        ("source", True, (1, 0, 0)),
        ("workflow", False, (1, 0, 0)),
        ("workflow", True, (1, 1, 0)),
        ("lead", False, (1, 1, 0)),
        ("lead", True, (1, 1, 1)),
    ],
)
def test_every_commit_boundary_recovers_through_reopened_stores(
    form_case, monkeypatch, target, after, expected
):
    handoff, intent, upload, raw = prepare_case(form_case)
    actual_connect = sqlite3.connect
    path = database_target(form_case, target)
    injected = False

    class Interrupted(sqlite3.Connection):
        def commit(self):
            nonlocal injected
            if injected:
                return super().commit()
            injected = True
            if after:
                super().commit()
            raise sqlite3.OperationalError("synthetic interruption")

    def connect(locator, **kwargs):
        if connection_matches(locator, path):
            kwargs["factory"] = Interrupted
        return actual_connect(locator, **kwargs)

    error = SourceStoreUncertain if target == "lead" else SourceHandoffUnknown
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connect)
        with pytest.raises(error):
            handoff.submit(request=upload, raw_source_bytes=raw)
    assert injected
    assert committed(form_case) == expected

    restored = opened(form_case, intent)
    request = resumed(intent, upload)
    if expected[1]:
        monkeypatch.setattr(restored.runtime._engine, "_admit_event", forbidden)
    if not expected[0]:
        partial = restored.recover(request=request)
        assert partial.status == "incomplete" and partial.reason == "source_unavailable"
        complete = restored.submit(request=upload, raw_source_bytes=raw)
    else:
        prior = lead_ids(form_case[2])
        complete = restored.recover(request=request)
        if prior:
            assert prior == [complete.lead.lead_id]
    assert complete.status == "completed"
    assert restored.recover(request=request) == complete
    assert committed(form_case) == (1, 1, 1)


@pytest.mark.parametrize(
    "kind", ["duplicate", "legacy-on-form", "form-on-legacy", "bad-owner", "bad-host", "bad-store"]
)
def test_prepare_refusal_precedes_custody_and_workflow(form_case, kind):
    value = envelope() if kind == "legacy-on-form" else form_envelope()
    if kind == "duplicate":
        value = form_envelope(b"Name: A\nName: B\nMessage: private")
    handoff, intent, upload, raw = prepare_case(form_case, value)
    error = SourceAuthenticationError
    if kind == "form-on-legacy":
        handoff = composition(handoff.runtime, handoff.custody, intent)
    if kind in ("bad-owner", "bad-host", "bad-store"):
        error = EventBindingError

    with pytest.raises(error) as caught:
        if kind in ("bad-owner", "bad-host", "bad-store"):
            leads = lead_store(
                form_case[1].root, organization_id=OTHER if kind == "bad-owner" else None
            )
            if kind == "bad-host":
                leads.scope = leads.scope.model_copy(update={"host_id": OTHER})
            composition(
                handoff.runtime,
                handoff.custody,
                intent,
                leads=object() if kind == "bad-store" else leads,
            )
        else:
            handoff.submit(request=upload, raw_source_bytes=raw)
    assert caught.value.__context__ is None
    assert committed(form_case) == (0, 0, 0)


@pytest.mark.parametrize("completed", [False, True])
def test_commit_does_not_turn_old_authority_into_a_replay_credential(
    form_case, monkeypatch, completed
):
    handoff, intent, upload, raw = prepare_case(form_case)
    if completed:
        handoff.submit(request=upload, raw_source_bytes=raw)
    else:
        monkeypatch.setattr(handoff.leads, "commit", lambda **kw: forbidden())
        # Build the real upstream commits and stop before the lead writer.
        handoff.runtime._submit_custody_source(
            custody=handoff, request=upload, raw_source_bytes=raw
        )
    owner = form_case[1]
    current = owner.read_authority()
    revoked = [grant.model_copy(update={"status": "revoked"}) for grant in current.key_grants]
    assert owner.publish_authority(
        next_snapshot(current, key_grants=revoked), expected_generation=current.generation
    )

    reopened = opened(form_case, intent)
    with pytest.raises(SourceAuthenticationError):
        reopened.recover(request=resumed(intent, upload))
    assert committed(form_case) == (1, 1, int(completed))


@pytest.mark.parametrize("loss", ["expired", "purged"])
def test_missing_form_with_committed_workflow_reports_incomplete(form_case, monkeypatch, loss):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.runtime._submit_custody_source(custody=handoff, request=upload, raw_source_bytes=raw)
    owner = form_case[1]
    deadline = datetime.fromisoformat(upload.payload.capture.recovery_deadline)
    clock = (lambda: deadline) if loss == "expired" else (lambda: NOW)
    if loss == "purged":
        SourceContent(owner, clock=clock).purge_message(intent.payload.source, cutoff=NOW)
    reopened = opened(form_case, intent, clock)
    monkeypatch.setattr(reopened.runtime._engine, "_admit_event", forbidden)
    result = reopened.recover(request=resumed(intent, upload))
    assert result.status == "incomplete" and result.reason == "source_unavailable"
    assert counts(owner) == (1, 0, 1)
    assert committed(form_case) == (1, 1, 0)


@pytest.mark.parametrize("target", ["workflow", "lead"])
@pytest.mark.parametrize("loss", ["expired", "revoked", "unlicensed"])
def test_current_authority_is_checked_after_downstream_lock_wait(
    form_case, monkeypatch, target, loss
):
    sample = NOW
    licensed = True
    handoff, _, upload, raw = prepare_case(form_case, clock=lambda: sample)
    monkeypatch.setattr(AutomateHost, "licensed", lambda self: licensed)
    owner = form_case[1]
    wanted = database_target(form_case, target)
    start_wait = Event()
    actual_connect = sqlite3.connect

    class ObserveLock(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == "BEGIN IMMEDIATE":
                start_wait.set()
            return super().execute(sql, *args, **kwargs)

    def connect(locator, **kwargs):
        if connection_matches(locator, wanted):
            kwargs["factory"] = ObserveLock
        return actual_connect(locator, **kwargs)

    with closing(actual_connect(wanted)) as held, ThreadPoolExecutor(1) as worker:
        held.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            future = worker.submit(handoff.submit, request=upload, raw_source_bytes=raw)
            try:
                assert start_wait.wait(4)
                assert not future.done()
                if loss == "expired":
                    sample = datetime.fromisoformat(upload.payload.capture.recovery_deadline)
                elif loss == "unlicensed":
                    licensed = False
                else:
                    current = owner.read_authority()
                    revoked = [
                        grant.model_copy(update={"status": "revoked"})
                        for grant in current.key_grants
                    ]
                    owner.publish_authority(
                        next_snapshot(current, key_grants=revoked),
                        expected_generation=current.generation,
                    )
            finally:
                held.rollback()
            if loss == "expired":
                outcome = future.result(timeout=8)
                assert outcome.status == "incomplete" and outcome.reason == "source_unavailable"
            else:
                error = AutomateLicenseError if loss == "unlicensed" else SourceAuthenticationError
                with pytest.raises(error):
                    future.result(timeout=8)
    assert committed(form_case) == (1, int(target == "lead"), 0)


def test_redelivery_and_rotated_writer_key_reuse_the_same_lead(form_case):
    first, _, upload, raw = prepare_case(form_case)
    result = first.submit(request=upload, raw_source_bytes=raw)
    original = first.leads.read(result.lead.lead_id)
    owner = form_case[1]
    rotated = key(bytes(reversed(range(32))))
    current = owner.read_authority()
    old = current.key_grants[0]
    retired = old.model_copy(update={"status": "revoked"})
    grant = old.model_copy(
        update={"key_id": OTHER, "public_key": rotated.public_key().public_bytes_raw()}
    )
    owner.publish_authority(
        next_snapshot(current, key_grants=[retired, grant]), expected_generation=current.generation
    )

    value = form_envelope()
    value["authorization"]["key_id"] = OTHER
    value["payload"]["event_id"] = str(uuid4())
    value["payload"]["watcher_event_id"] = "e" * 64
    raw = resign(value, rotated)
    handoff, _, upload, prepared_raw = prepare_case(form_case, value, signer=rotated)
    assert raw == prepared_raw
    replay = handoff.submit(request=upload, raw_source_bytes=raw)
    assert replay.lead == result.lead
    assert replay.source_receipt != result.source_receipt
    assert handoff.leads.read(replay.lead.lead_id) == original
    assert committed(form_case) == (2, 2, 1)


def test_closed_custody_resumes_at_the_bound_generation(form_case):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff._prepare(upload, raw)
    closed = handoff.custody.close_admission(managed_operation(intent, "settle"))

    restored = opened(form_case, intent)
    with pytest.raises(SourceAuthenticationError):
        restored.recover(request=resumed(intent, upload))
    request = resumed(intent, upload, closed.fence_generation)
    assert restored.recover(request=request).status == "completed"
    assert committed(form_case) == (1, 1, 1)


def test_expiry_during_source_revalidation_commits_terminal_purge(form_case):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.runtime._submit_custody_source(custody=handoff, request=upload, raw_source_bytes=raw)
    deadline = datetime.fromisoformat(upload.payload.capture.recovery_deadline)
    samples = iter((NOW, NOW))

    restored = opened(form_case, intent, clock=lambda: next(samples, deadline))
    outcome = restored.recover(request=resumed(intent, upload))
    assert outcome.status == "incomplete" and outcome.reason == "source_unavailable"
    assert counts(form_case[1]) == (1, 0, 1)
    assert committed(form_case) == (1, 1, 0)


@pytest.mark.parametrize("content", ["same", "different"])
@pytest.mark.parametrize("original_first", [True, False])
def test_competing_deliveries_commit_only_one_lead(form_case, monkeypatch, content, original_first):
    from connect_automate.lead_intake.form_record import LeadRecordConflict

    first_value = form_envelope()
    second_value = form_envelope(FORM_BYTES + b" changed" if content == "different" else FORM_BYTES)
    second_value["payload"]["event_id"] = str(uuid4())
    second_value["payload"]["watcher_event_id"] = "f" * 64
    packets = [prepare_case(form_case, value) for value in (first_value, second_value)]
    if not original_first:
        packets.reverse()
    (first, _, first_upload, first_raw), (second, _, second_upload, second_raw) = packets
    # Use independently opened stores and hold the first lead transaction until
    # both deliveries have completed their own source and workflow commits.
    first = opened(form_case, packets[0][1])
    second = opened(form_case, packets[1][1])
    entered_first = Event()
    entered_second = Event()
    release = Event()
    commit_first = first.leads.commit
    commit_second = second.leads.commit

    def hold_first(*, authorize):
        def held_authorization():
            entered_first.set()
            assert release.wait(8)
            return authorize()

        return commit_first(authorize=held_authorization)

    def signal_second(*, authorize):
        entered_second.set()
        return commit_second(authorize=authorize)

    monkeypatch.setattr(first.leads, "commit", hold_first)
    monkeypatch.setattr(second.leads, "commit", signal_second)
    with ThreadPoolExecutor(2) as workers:
        winner = workers.submit(first.submit, request=first_upload, raw_source_bytes=first_raw)
        try:
            assert entered_first.wait(8)
            other = workers.submit(
                second.submit, request=second_upload, raw_source_bytes=second_raw
            )
            assert entered_second.wait(8)
        finally:
            release.set()
        leader = winner.result(timeout=8)
        if content == "different":
            with pytest.raises(LeadRecordConflict):
                other.result(timeout=8)
        else:
            assert other.result(timeout=8).lead == leader.lead
    assert committed(form_case) == (2, 2, 1)
    record = first.leads.read(leader.lead.lead_id)
    assert record.fields.message.endswith(
        " changed" if content == "different" and not original_first else "data\r\n"
    )


def test_no_match_is_incomplete_without_a_lead(form_case, monkeypatch):
    from test_lead_host_composition import seed_workflow

    handoff, intent, upload, raw = prepare_case(form_case)
    handoff._prepare(upload, raw)
    request = resumed(intent, upload)
    seed_workflow(form_case[0], handoff._prepare_resume(request), matched=False)

    reopened = opened(form_case, intent)
    monkeypatch.setattr(reopened.leads, "commit", forbidden)
    result = reopened.recover(request=request)
    assert result.status == "incomplete" and result.reason == "workflow_no_match"
    assert committed(form_case) == (1, 1, 0)


def test_refreshed_source_receipt_must_equal_the_committed_workflow_receipt(form_case, monkeypatch):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.runtime._submit_custody_source(custody=handoff, request=upload, raw_source_bytes=raw)
    restored = opened(form_case, intent)
    actual = type(restored)._retained

    def wrong_receipt(self, request):
        raw, prepared = actual(self, request)
        receipt = prepared.event.source_receipt.model_copy(update={"admission_id": OTHER})
        return raw, replace(
            prepared, event=prepared.event.model_copy(update={"source_receipt": receipt})
        )

    monkeypatch.setattr(type(restored), "_retained", wrong_receipt)
    with pytest.raises(SourceStoreUnavailable):
        restored.recover(request=resumed(intent, upload))
    assert committed(form_case) == (1, 1, 0)


def test_unknown_form_handoff_returns_incomplete_without_opening_workflow(form_case, monkeypatch):
    args, owner, leads = form_case
    runtime = PackRuntime.load(**args)
    access = reader(owner, clock=lambda: NOW)
    intent, upload, _ = prepare(runtime, access, form_envelope(), phase="missing")
    handoff = composition(runtime, access, intent, leads=leads)
    monkeypatch.setattr(runtime, "lookup_source_outcome", forbidden)
    result = handoff.recover(request=resumed(intent, upload))
    assert result.status == "incomplete" and result.reason == "source_unavailable"
    assert committed(form_case) == (0, 0, 0)


def test_form_writer_rejects_unknown_workflow_proof(form_case):
    from test_lead_form_record import facts

    raw, workflow = facts()
    unexpected = workflow.model_copy(update={"schema_name": "unknown-proof"})
    with pytest.raises(SourceStoreUnavailable):
        form_case[2].commit(authorize=lambda: (raw, unexpected))
    assert committed(form_case) == (0, 0, 0)


def test_legacy_purge_preserves_stale_fence_refusal(form_case):
    args, owner, _ = form_case
    runtime = PackRuntime.load(**args)
    access = reader(owner, clock=lambda: NOW)
    intent, upload, raw = prepare(runtime, access)
    handoff = composition(runtime, access, intent)
    handoff.submit(request=upload, raw_source_bytes=raw)
    SourceContent(owner, clock=lambda: NOW).purge_message(intent.payload.source, cutoff=NOW)
    with pytest.raises(SourceAuthenticationError):
        access.read_retained(resumed(intent, upload))


def test_license_is_checked_after_retained_source_returns(form_case, monkeypatch):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.runtime._submit_custody_source(custody=handoff, request=upload, raw_source_bytes=raw)
    restored = opened(form_case, intent)
    authorized = restored.custody._authorize_form
    licensed = True

    def license_expires_at_source_return(request):
        nonlocal licensed
        source = authorized(request)
        licensed = False
        return source

    monkeypatch.setattr(AutomateHost, "licensed", lambda self: licensed)
    monkeypatch.setattr(restored.custody, "_authorize_form", license_expires_at_source_return)
    with pytest.raises(AutomateLicenseError):
        restored.recover(request=resumed(intent, upload))
    assert committed(form_case) == (1, 1, 0)


@pytest.mark.parametrize("loss", ["expired", "purged"])
def test_lost_lead_reply_recovers_original_after_source_loss(form_case, monkeypatch, loss):
    from connect_automate.lead_intake import custody_handoff

    handoff, intent, upload, raw = prepare_case(form_case)

    def lose_reply(**values):
        raise SourceStoreUncertain()

    with monkeypatch.context() as patch:
        patch.setattr(custody_handoff, "_FormComplete", lose_reply)
        with pytest.raises(SourceStoreUncertain):
            handoff.submit(request=upload, raw_source_bytes=raw)
    assert committed(form_case) == (1, 1, 1)
    (lead_id,) = lead_ids(form_case[2])
    original = form_case[2].read(lead_id).reference

    owner = form_case[1]
    deadline = datetime.fromisoformat(upload.payload.capture.recovery_deadline)
    clock = (lambda: deadline) if loss == "expired" else (lambda: NOW)
    if loss == "purged":
        SourceContent(owner, clock=clock).purge_message(intent.payload.source, cutoff=NOW)
    reopened = opened(form_case, intent, clock)
    monkeypatch.setattr(reopened.runtime._engine, "_admit_event", forbidden)
    recovered = reopened.recover(request=resumed(intent, upload))
    assert recovered.status == "completed"
    assert recovered.lead == original
    assert reopened.resume(request=resumed(intent, upload)) == recovered
    assert counts(owner) == (1, 0, 1)
    assert committed(form_case) == (1, 1, 1)


@pytest.mark.parametrize("binding", ["same", "conflicting"])
def test_purged_redelivery_needs_its_own_completed_binding(form_case, monkeypatch, binding):
    from connect_automate.lead_intake.form_record import LeadRecordConflict

    first, _, upload, raw = prepare_case(form_case)
    original = first.submit(request=upload, raw_source_bytes=raw)
    value = form_envelope(FORM_BYTES if binding == "same" else FORM_BYTES + b" changed")
    value["payload"]["event_id"] = str(uuid4())
    value["payload"]["watcher_event_id"] = "d" * 64
    handoff, intent, upload, raw = prepare_case(form_case, value)
    if binding == "same":
        assert handoff.submit(request=upload, raw_source_bytes=raw).lead == original.lead
    else:
        with pytest.raises(LeadRecordConflict):
            handoff.submit(request=upload, raw_source_bytes=raw)

    SourceContent(form_case[1], clock=lambda: NOW).purge_message(intent.payload.source, cutoff=NOW)
    reopened = opened(form_case, intent)
    monkeypatch.setattr(reopened.runtime._engine, "_admit_event", forbidden)
    recovered = reopened.recover(request=resumed(intent, upload))
    if binding == "same":
        assert recovered.status == "completed" and recovered.lead == original.lead
        assert recovered.source_receipt != original.source_receipt
    else:
        assert recovered.status == "incomplete" and recovered.reason == "source_unavailable"
    assert committed(form_case) == (2, 2, 1)


def test_purged_completion_requires_bound_fence_and_current_license(form_case, monkeypatch):
    handoff, intent, upload, raw = prepare_case(form_case)
    original = handoff.submit(request=upload, raw_source_bytes=raw)
    SourceContent(form_case[1], clock=lambda: NOW).purge_message(intent.payload.source, cutoff=NOW)
    reopened = opened(form_case, intent)
    with pytest.raises(SourceAuthenticationError) as refused:
        reopened.recover(request=resumed(intent, upload, generation=3))
    assert refused.value.__context__ is None
    assert reopened.recover(request=resumed(intent, upload, generation=2)) == original

    actual = reopened.leads.completed_reference
    licensed = True

    def after_read(*args):
        nonlocal licensed
        lead = actual(*args)
        licensed = False
        return lead

    monkeypatch.setattr(AutomateHost, "licensed", lambda self: licensed)
    monkeypatch.setattr(reopened.leads, "completed_reference", after_read)
    with pytest.raises(AutomateLicenseError):
        reopened.recover(request=resumed(intent, upload))
    assert committed(form_case) == (1, 1, 1)


def test_purged_completion_rejects_a_different_custody_receipt(form_case, monkeypatch):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.submit(request=upload, raw_source_bytes=raw)
    SourceContent(form_case[1], clock=lambda: NOW).purge_message(intent.payload.source, cutoff=NOW)
    reopened = opened(form_case, intent)
    actual = reopened.custody._purged_form_receipt

    def mismatched(request):
        receipt, source = actual(request)
        return receipt.model_copy(update={"admission_id": OTHER}), source

    monkeypatch.setattr(reopened.custody, "_purged_form_receipt", mismatched)
    with pytest.raises(SourceStoreUnavailable) as caught:
        reopened.recover(request=resumed(intent, upload))
    assert caught.value.__context__ is None
    assert committed(form_case) == (1, 1, 1)


def test_retired_namespace_does_not_expose_completion_while_content_is_retained(form_case):
    handoff, intent, upload, raw = prepare_case(form_case)
    handoff.submit(request=upload, raw_source_bytes=raw)
    SourceContent(form_case[1], clock=lambda: NOW).retire_namespace(intent.scope.namespace_id)
    reopened = opened(form_case, intent)
    result = reopened.recover(request=resumed(intent, upload, generation=2))
    assert result.status == "incomplete" and result.reason == "source_unavailable"
    assert counts(form_case[1]) == (1, 1, 1)
