"""Private, per-rehearsal authority. Never installed or shared with the sender."""

import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from v1e_wire import require

from connect_automate.automate.pack import verify_grant
from connect_automate.lead_intake.source import _canonical


def grant_id(scope):
    return sha256(_canonical(scope)).hexdigest()


def journal_id(scope):
    # Rotation changes the proof, never the job namespace or enrolled machine.
    return grant_id({k: v for k, v in scope.items() if k not in {"revision", "caller", "receiver"}})


def initialize_access(root, scope):
    with closing(sqlite3.connect(root / "access.sqlite3")) as db, db:
        db.execute("CREATE TABLE access (id INTEGER PRIMARY KEY CHECK(id=1), active TEXT)")
        db.execute("INSERT INTO access VALUES(1,?)", (grant_id(scope),))


@contextmanager
def exclusive(root, scope):
    # A different process may withdraw permission while an owner waits for a writer.
    path = root / "access.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        require(db.execute("SELECT active FROM access").fetchall() == [(grant_id(scope),)])
        yield db


def revoke(case):
    with exclusive(case["root"], case["scope"]) as db:
        db.execute("UPDATE access SET active=NULL")


def rotate(case, machine):
    """Trusted fixture operation. The caller cannot provide replacement scope or keys."""
    scope = case["scope"]
    require(machine == scope["authority"]["enrolled_machine_id"])
    caller, receiver = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    updated = scope | dict(
        revision=scope["revision"] + 1,
        caller=caller.public_key().public_bytes_raw().hex(),
        receiver=receiver.public_key().public_bytes_raw().hex(),
    )
    with exclusive(case["root"], scope) as db:
        require(time.time_ns() < scope["until"])
        db.execute("UPDATE access SET active=?", (grant_id(updated),))
    return case | dict(scope=updated, signer=receiver.private_bytes_raw()), caller


class Authority:
    """One synchronous CA worker with an independent administration transaction."""

    def __init__(self, case, host, clock, checkpoint):
        self.case, self.host, self.clock, self.checkpoint = case, host, clock, checkpoint
        self.scope = case["scope"]
        self.recheck = lambda owner, db: None
        self.expires = self.scope["until"]

    @contextmanager
    def attempt(self, expires):
        previous = self.expires
        self.expires = min(previous, expires)
        try:
            yield
        finally:
            self.expires = previous

    @contextmanager
    def writing(self, check):
        previous = self.recheck
        self.recheck = check
        try:
            yield
        finally:
            self.recheck = previous

    @contextmanager
    def effect(self, owner, validate=lambda: None):
        self.checkpoint("before_" + owner)
        with exclusive(self.case["root"], self.scope):
            args = self.case["args"]
            self.host.require_license()
            verify_grant(
                args["grant_bytes"],
                keys=args["grant_keys"],
                pack_id=self.scope["intent"]["route"]["pack_id"],
                subject=args["subject"],
                now=self.clock(),
            )
            validate()
            require(time.time_ns() < self.expires)
            yield
        self.checkpoint("after_" + owner)

    def protect(self, store, method, owner):
        # Enter the original owner first. A blocked writer must not delay revocation.
        # The outer stack releases authority only after the real commit or rollback.
        original = getattr(store, method)

        @contextmanager
        def transaction(*args, **kwargs):
            with ExitStack() as lock, original(*args, **kwargs) as db:
                yield db
                connection = db[0] if owner == "lead" else db
                if connection.total_changes:
                    connection.execute("PRAGMA busy_timeout=0")
                    lock.enter_context(self.effect(owner, lambda: self.recheck(owner, connection)))

        setattr(store, method, transaction)
