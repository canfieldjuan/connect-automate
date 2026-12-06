"""Atomic local source custody, not lead creation or a production receiver.

Raw requests are authenticated under SourceStore's writer transaction. No caller
supplied authenticated object is accepted. Host content/lifecycle operations use
the same custody validator and writer; this boundary is not for adoption.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BeforeValidator, Field

from ..entitlement import UuidV4
from .auth import SourceAuthenticationError, authenticate_source
from .form import FormInputError, parse_synthetic_form
from .receipts import ReceiptReference
from .source import (
    MAX_SOURCE_BYTES,
    FormPayload,
    Revision,
    _Closed,
    canonical_source,
    parse_untrusted_source,
    payload_digest,
)
from .source_store import (
    SourceStore,
    SourceStoreError,
    SourceStoreInputError,
    SourceStoreUnavailable,
    _boundary,
    _decode,
)


class SourceReceipt(ReceiptReference):
    schema_name: Literal["lead.source.receipt"] = Field(alias="schema")
    schema_version: Literal["1.0"]
    key_id: UuidV4
    trust_generation: Revision
    policy_id: UuidV4
    policy_version: Revision


def _receipt_value(value: object) -> object:
    if isinstance(value, SourceReceipt):
        return value.model_dump(by_alias=True)
    return value


class SourceAdmissionResult(_Closed):
    receipt: Annotated[SourceReceipt, BeforeValidator(_receipt_value)]
    applied: bool
    content_state: Literal["retained", "purged"]


class SourceAdmissionConflict(SourceStoreError):
    message = "lead source event conflict"


def _json(model: _Closed) -> str:
    return json.dumps(
        model.model_dump(by_alias=True), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


class SourceAdmission:
    """Host-constructed boundary; the host supplies the store and qualified UTC clock."""

    def __init__(self, store: SourceStore, *, clock: Callable[[], datetime]):
        if not isinstance(store, SourceStore) or not callable(clock):
            raise SourceStoreInputError()
        self._store, self._clock = store, clock

    @property
    def deployment(self) -> tuple[str, str]:
        """Configured host/organization only; no I/O or source authorization."""
        return self._store.host_id, self._store.organization_id

    def _existing(self, db, row) -> tuple[SourceReceipt, str]:
        return self._validate_content(db, self._store._receipt_metadata(db, row))

    @staticmethod
    def _validate_content(db, metadata) -> tuple[SourceReceipt, str]:
        receipt, state = metadata.receipt, metadata.state
        if state == "purged":
            return receipt, state
        content = db.execute(
            "SELECT envelope FROM source_content WHERE admission_id=?", (receipt.admission_id,)
        ).fetchone()
        raw = content[0]
        if hashlib.sha256(raw).hexdigest() != metadata.envelope_sha256:
            raise SourceStoreUnavailable()
        source = parse_untrusted_source(raw)
        if canonical_source(source) != raw or payload_digest(source) != receipt.payload_digest:
            raise SourceStoreUnavailable()
        if (
            source.payload.source != metadata.identity
            or source.payload.snapshot.captured_at != metadata.captured_at
            or source.payload.event_id != receipt.event_id
        ):
            raise SourceStoreUnavailable()
        # Reuse the verifier to check the first-auth stamp under its historical
        # authority, without requiring that old key to remain currently active.
        historical = db.execute(
            "SELECT snapshot FROM authority_history WHERE generation=?", (receipt.trust_generation,)
        ).fetchone()
        if historical is None:
            raise SourceStoreUnavailable()
        try:
            original = authenticate_source(
                raw, trust=_decode(historical[0]), now=datetime.fromisoformat(receipt.accepted_at)
            )
        except SourceAuthenticationError:
            original = None
        if original is None or (
            original.host_id,
            original.organization_id,
            original.namespace_id,
            original.key_id,
            original.policy_id,
            original.policy_version,
            original.source.payload.retention.recovery_deadline,
        ) != (
            receipt.host_id,
            receipt.organization_id,
            receipt.namespace_id,
            receipt.key_id,
            receipt.policy_id,
            receipt.policy_version,
            receipt.recovery_deadline,
        ):
            raise SourceStoreUnavailable()
        return receipt, state

    @staticmethod
    def _raw(raw):
        if type(raw) is not bytes or not 0 < len(raw) <= MAX_SOURCE_BYTES:
            raise SourceAuthenticationError()

    @_boundary
    def admit_source(self, raw: bytes) -> SourceAdmissionResult:
        self._raw(raw)
        with self._store._transaction() as db:
            result = self._admit(db, raw)
        return result

    @_boundary
    def _admit_managed(
        self, request, raw, *, incarnation, existing_admission=None, form=False
    ):
        self._raw(raw)
        with self._store._transaction() as db:
            self._store._incarnation(db, incarnation)
            result = self._admit(db, raw, request, existing_admission, form=form)
        return result

    def _admit(self, db, raw, request=None, existing_admission=None, *, form=False):
        """Single content/receipt writer for legacy, fenced and retained replay."""
        authority, _ = self._store._authority(db)
        first = authenticate_source(
            raw, trust=authority, now=self._store._check_clock(db, self._clock())
        )
        payload = first.source.payload
        # The managed host chooses the route, and the signed type must agree.
        # The legacy raw admission route cannot supply this host setting.
        if isinstance(payload, FormPayload) is not form:
            raise SourceAuthenticationError()
        if isinstance(payload, FormPayload):
            malformed = False
            try:
                parse_synthetic_form(payload.snapshot)
            except FormInputError:
                malformed = True
            if malformed:
                raise SourceAuthenticationError()
        if request is None:
            self._store._unreserved_event(db, first.namespace_id, payload.event_id)
        else:
            self._store._managed_admission_state(db, request, raw, first, existing_admission)
        self._store._admission_policy(db, payload.source, payload.snapshot.captured_at)
        row = db.execute(
            "SELECT admission_id, organization_id, namespace_id, event_id, receipt, "
            "envelope_sha256 FROM source_receipts "
            "WHERE organization_id=? AND namespace_id=? AND event_id=?",
            (first.organization_id, first.namespace_id, payload.event_id),
        ).fetchone()
        applied = row is None
        state = "retained"
        if row is not None:
            receipt, state = self._existing(db, row)
            if receipt.payload_digest != first.payload_digest:
                raise SourceAdmissionConflict()
        else:
            if existing_admission is not None:
                raise SourceAuthenticationError()
            ident = str(uuid4())
            canonical = canonical_source(first.source)
            # Deferred FKs let content be staged before the final decision
            # sample. The immutable receipt is the last row written.
            db.execute("INSERT INTO source_content VALUES (?, ?)", (ident, canonical))
            db.execute(
                "INSERT INTO source_custody VALUES (?, ?, ?, 'retained')",
                (ident, _json(payload.source), payload.snapshot.captured_at),
            )
        current, _ = self._store._authority(db)
        final = authenticate_source(
            raw, trust=current, now=self._store._check_clock(db, self._clock())
        )
        if (
            final.trust_generation != first.trust_generation
            or final.verified_at < first.verified_at
        ):
            raise SourceAuthenticationError()
        if request is not None:
            facts = self._store._managed_admission_state(
                db, request, raw, final, existing_admission
            )
        self._store._record_clock(db, final.verified_at, final.trust_generation)
        if applied:
            receipt = SourceReceipt.model_validate(
                {
                    "schema": "lead.source.receipt",
                    "schema_version": "1.0",
                    "admission_id": ident,
                    "host_id": final.host_id,
                    "organization_id": final.organization_id,
                    "namespace_id": final.namespace_id,
                    "event_id": payload.event_id,
                    "payload_digest": final.payload_digest,
                    "accepted_at": final.verified_at.isoformat(timespec="microseconds").replace(
                        "+00:00", "Z"
                    ),
                    "key_id": final.key_id,
                    "trust_generation": final.trust_generation,
                    "policy_id": final.policy_id,
                    "policy_version": final.policy_version,
                    "recovery_deadline": payload.retention.recovery_deadline,
                }
            )
            db.execute(
                "INSERT INTO source_receipts VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    final.organization_id,
                    final.namespace_id,
                    payload.event_id,
                    _json(receipt),
                    hashlib.sha256(canonical).hexdigest(),
                ),
            )
        if request is not None:
            if existing_admission is None:
                self._store._link_custody(db, request, facts, receipt.admission_id)
            self._store._custody_request_state(db, request)
        return SourceAdmissionResult(receipt=receipt, applied=applied, content_state=state)
