"""Automate side of the isolated rehearsal. No source bytes in the job index."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256

from pydantic import ValidationError
from v1e_wire import Recovery, require, response

from connect_automate import connect as c
from connect_automate.lead_intake import SourceHandoffUnknown
from connect_automate.lead_intake import custody_protocol as cp
from connect_automate.lead_intake.auth import SourceAuthenticationError, authenticate_source
from connect_automate.lead_intake.form import parse_synthetic_form
from connect_automate.lead_intake.form_record import LeadRecordConflict
from connect_automate.lead_intake.source import _canonical
from connect_automate.lead_intake.source_store import SourceStoreConflict, SourceStoreError


def identity(job, req):
    return sha256(
        _canonical(
            dict(
                metadata=sha256(job.request_json).hexdigest(),
                request=sha256(cp.canonical_request(req)).hexdigest(),
            )
        )
    ).hexdigest()


class Jobs:
    """One private journal per scoped run. Only this owner opens the journal."""

    @staticmethod
    def initialize(path, binding):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE run (binding TEXT NOT NULL)")
            db.execute("INSERT INTO run VALUES (?)", (binding,))
            db.execute("""CREATE TABLE jobs (
                job TEXT PRIMARY KEY, control TEXT UNIQUE, handoff TEXT, operation TEXT,
                metadata BLOB NOT NULL, request BLOB NOT NULL, answer BLOB)""")
            db.execute("""CREATE UNIQUE INDEX single ON jobs(handoff, operation)
                         WHERE operation IN ('prepare','upload')""")

    @classmethod
    @contextmanager
    def open(cls, path, binding):
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            require(db.execute("SELECT binding FROM run").fetchall() == [(binding,)])
            db.commit()
            owner = cls()
            owner.db = db
            yield owner

    def operation(self, handoff, op):
        row = self.db.execute(
            "SELECT request FROM jobs WHERE handoff=? AND operation=?", (handoff, op)
        ).fetchone()
        require(row is not None)
        return cp.parse_untrusted_request(row[0])

    def intent(self, handoff):
        return self.operation(handoff, "prepare")

    def find(self, job_id):
        return self.db.execute(
            "SELECT metadata,request,answer FROM jobs WHERE job=?", (job_id,)
        ).fetchone()

    def claim(self, job, req):
        with self.db:
            self.db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,NULL)",
                (
                    job.job_id,
                    req.control_id,
                    req.handoff_id,
                    req.operation,
                    job.request_json,
                    cp.canonical_request(req),
                ),
            )

    def finish(self, job_id, answer):
        with self.db:
            self.db.execute("UPDATE jobs SET answer=? WHERE job=?", (answer, job_id))


def observation(hand, req):
    if req.operation == "status":
        return hand.status_v1_2(request=req)
    status = cp.StatusRequest.model_validate(
        req.model_dump()
        | dict(
            operation="status",
            expected_fence_generation=1
            if req.operation == "prepare"
            else req.expected_fence_generation,
            payload=dict(capture=None) if req.operation == "prepare" else req.payload.model_dump(),
        )
    )
    result = hand.status_v1_2(request=status)
    if req.operation == "upload":
        return result
    if result.status != "resolved":
        return unresolved(req, "unknown")
    # A 1.0 control cannot express every precise status. Keep the exact
    # instant or report an uncertain effect without caching a terminal reply.
    data = result.model_dump(by_alias=True)
    instant = datetime.fromisoformat(result.observed_at)
    data.update(schema_version="1.0", observed_at=instant.isoformat().replace("+00:00", "Z"))
    try:
        return cp.ResolvedResult.model_validate(data)
    except ValidationError:
        raise SourceHandoffUnknown() from None


def unresolved(req, code):
    data = dict(status="unresolved", handoff_id=req.handoff_id, code=code)
    if req.operation in ("status", "upload"):
        return cp.UnresolvedStatusResultV12(schema_version="1.2", **data)
    return cp.UnresolvedResult(schema_version="1.0", **data)


def encode(result):
    if isinstance(result, Recovery):
        return _canonical(result.model_dump(by_alias=True))
    if result.schema_version == "1.2":
        return cp.canonical_status_result_v1_2(result)
    return cp.canonical_result(result)


def policy(req):
    return req.model_dump(
        exclude={
            "operation",
            "job_id",
            "control_id",
            "handoff_id",
            "expected_fence_generation",
            "payload",
        }
    )


class Receiver:
    def __init__(self, hand, jobs, authority, deadline, checkpoint=lambda _: None):
        self.hand, self.jobs, self.scope, self.deadline = hand, jobs, authority.scope, deadline
        self.authority = authority
        self.checkpoint = checkpoint

    def current(self):
        with self.authority.effect("check"):
            self.hand._check_runtime()

    def authorize(self, req):
        self.current()
        require(policy(req) == self.scope["authority"])
        if req.operation == "prepare":
            require(req.payload.model_dump() == self.scope["intent"])
        else:
            self.jobs.intent(req.handoff_id)  # Stored only after the exact intent was authorized.

    def get(self, cap, job_id, fingerprint):
        self.current()
        row = self.jobs.find(job_id)
        if row is None:
            return 404, c._ErrorEnvelopeV2(
                protocol_version=2,
                error=dict(code="JOB_NOT_FOUND", message="No mapping", retryable=False),
            ).model_dump_json().encode()
        metadata, control, answer = row
        job = c.restore_persisted_capability_job(cap, metadata)
        req = cp.parse_untrusted_request(control)
        self.authorize(req)
        require(identity(job, req) == fingerprint)
        if answer is not None:
            return 200, answer
        # Never resume from GET. Only project an observation of this exact capture.
        if req.operation == "upload":
            status = observation(self.hand, req)
            if getattr(status, "capture_phase", None) == "custodied":
                return 200, response(job, encode(status))
        return 200, response(job, None)

    @staticmethod
    def generation(req, facts):
        require(getattr(facts, "fence_generation", None) == req.expected_fence_generation)

    def post(self, job, req, raw):
        self.authorize(req)
        row = self.jobs.find(job.job_id)
        if row is not None:
            require(row[:2] == (job.request_json, cp.canonical_request(req)))
            if row[2] is not None:
                return 200, row[2]
        if req.operation == "upload":
            verified = authenticate_source(
                raw, trust=self.hand._owner.read_authority(), now=self.hand.clock()
            )
            parse_synthetic_form(verified.source.payload.snapshot)
            facts = self.hand.custody.observe(
                handoff_id=req.handoff_id,
                scope=req.scope,
                enrolled_machine_id=req.enrolled_machine_id,
            )
            self.generation(req, facts)
        if row is None:
            self.checkpoint("before_mapping")
            try:
                with self.authority.effect("claim"):
                    self.jobs.claim(job, req)
            except sqlite3.IntegrityError:
                return 200, response(job, encode(unresolved(req, "conflict")))
            self.checkpoint("mapped")
        try:
            with self.authority.writing(lambda owner, db: self.recheck(req, owner, db)):
                result = self.apply(req, raw)
        except (LeadRecordConflict, SourceStoreConflict):
            result = unresolved(req, "conflict")
        except SourceAuthenticationError:
            result = unresolved(req, "refused")
        except (SourceHandoffUnknown, SourceStoreError):
            return 200, response(job, encode(unresolved(req, "unknown")))
        self.checkpoint("effect")
        answer = response(job, encode(result))
        with self.authority.effect("finish"):
            self.jobs.finish(job.job_id, answer)
        self.checkpoint("answered")
        return 200, answer

    def recheck(self, req, owner, db):
        # Source owns the fence under its writer lock. Reuse its persisted
        # reservation and policy after waiting for the revocation lock.
        if owner == "source":
            if req.operation == "prepare":
                require(self.hand.clock() < datetime.fromisoformat(self.deadline))
            elif req.operation == "upload":
                store = self.hand._owner
                prepared, deadline = store._custody_intent(db, req.handoff_id)
                store._capture_eligible(
                    db, prepared, req.payload.capture, deadline, self.hand.clock()
                )
            return
        # Downstream writes can race settlement after the retained read.
        capture = req.payload.capture
        facts = self.hand.custody.observe(
            handoff_id=req.handoff_id,
            scope=req.scope,
            enrolled_machine_id=req.enrolled_machine_id,
            capture=capture,
        )
        self.generation(req, facts)
        require(self.hand.clock() < datetime.fromisoformat(capture.recovery_deadline))

    def apply(self, req, raw):
        match req.operation:
            case "prepare":
                self.hand.custody.register_intent(req, reservation_expires_at=self.deadline)
            case "upload":
                self.hand.custody.bind_upload(req)
                self.checkpoint("bound")
                self.hand.submit(request=req, raw_source_bytes=raw)
            case "settle":
                self.hand.custody.close_admission(req)
            case "resume":
                upload = self.jobs.operation(req.handoff_id, "upload")
                require(upload.payload.capture == req.payload.capture)
                facts = self.hand.custody.observe(
                    handoff_id=req.handoff_id,
                    scope=req.scope,
                    enrolled_machine_id=req.enrolled_machine_id,
                    capture=req.payload.capture,
                )
                self.generation(req, facts)
                return Recovery(
                    request=req, upload_job_id=upload.job_id, outcome=self.hand.recover(request=req)
                )
        return observation(self.hand, req)
