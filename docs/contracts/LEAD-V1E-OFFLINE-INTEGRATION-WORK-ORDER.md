# V1e work order for offline Email Watcher and Lead Intake integration

**Proposed, contract only.** Lead Intake owns this joint work order. Email
Watcher (EW) owns the sender. Connect Automate (CA) owns the local receiver
and canonical lead. Independent review and Juan's acceptance of the exact
revision precede a separate implementation PR. This proposal grants no
implementation or execution authority.

**Finish line for the rehearsal.** Start two isolated processes on one
machine. Feed one signed synthetic form to the EW queue. Observe one durable
`NEEDS_REVIEW` lead through authenticated recovery after both processes
restart, with no repeat capture and zero workflow actions. Repeat on Windows
and Linux. The [accepted first-proof amendment](LEAD-FIRST-PROOF-AMENDMENT.md#work-order)
at `c9a3f11839a2e70400b194a61b15948c97e0ee94` still requires a later, separately
authorized real notification on Juan's PC to finish V1e. V2 owns the list.

## Root cause and inventory

The V1d proof carries information across the call stack that a receiver in
another process cannot see. A green in-process replay cannot establish that
the uploaded job identifies the right reservation or that a restarted sender
can recover the lead through Connect alone.

| Pinned baseline | What to reuse and what changes |
| --- | --- |
| [EW main](https://github.com/canfieldjuan/eom-email-watcher/tree/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7) at `a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7`, [V1d work order](https://github.com/canfieldjuan/eom-email-watcher/blob/e74fd7513dd7867289b1779cea3794d64ef325d3/docs/LEAD_V1D_SYNTHETIC_DELIVERY_WORK_ORDER.md) | Keep its queue, capture lock, one-shot RAW reader, fixture resolver, DKIM/MIME verifier, signed source and persisted recovery references. [The queue pump](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/src/eom_email_watcher/engine_api.py#L4563-L4564) supplies no lead adapter. Only the isolated runner supplies one through the existing dispatch owner. |
| [EW signed delivery proof](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/tests/test_lead_signed_delivery.py#L487-L749) | The test constructs the upload request outside the HTTP handler, injects it into a mock POST, looks up GET by SQL and calls the handoff directly. Replace those shortcuts in the new proof. Retain the original tests as controls. |
| CA main `715ec9dd935c98365a4c65b1c511fe019f147445`, [V1c](LEAD-V1C-FORM-RECORD-WORK-ORDER.md) | [Host startup](../../src/connect_automate/automate/host.py#L70-L89) checks licensing. [Custody composition](../../src/connect_automate/lead_intake/custody_handoff.py#L264-L392) already submits, recovers and observes. Add a qualification-only provider around those owners. Preserve the existing CLI. |
| [Connect v2 client](../../src/connect_automate/connect.py#L1974-L2090) and [custody models](../../src/connect_automate/lead_intake/custody_protocol.py#L50-L158) | Reuse discovery, job construction, POST, GET, canonical controls and the existing stores. Add a bounded transport mapping and current caller verification. The [reference provider's in-memory jobs](../../scripts/connect_reference_provider.py#L75-L148) cannot establish restart behavior. |

**Comparison baseline.** [EW run 49624042350](https://github.com/canfieldjuan/eom-email-watcher/actions/runs/49624042350)
tested `81f2a7d08a9c63d7c1544bdad162bb40ccd87872`, the same tree as the EW
merge. The pinned receiver suite passed 163 tests on each OS with 24 matching
outcome lines. Each packaged engine passed both isolation tests. The fixed
decoded form is 109 bytes, SHA-256
`19464d191d82ddd6df516e2c44bb406f5153b0eb918698531a7b9fe38a981b14`.
Reuse `tests/test_lead_signed_delivery.py`, `tests/test_lead_form.py` and
`tests/lead_packaged_proof.py` in EW and [CA commit-order tests](../../tests/test_lead_form_runtime.py).
Keep Python 3.13, EW's locked dkimpy 1.1.8, the synthetic root UTF-8
plain-text part, base64 transfer, temporary keys, signed no-action pack and
exact field expectations. No model or prompt. Retain the
[test entitlement owner](../../tests/test_automate_runtime.py#L82-L94) with a controlled clock
that can advance through expiry. A frozen valid clock cannot test expiry.

EW [declares an older dependency](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/pyproject.toml#L8)
than [its receiver proof](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/.github/workflows/ci.yml#L26-L38).
Use explicit immutable candidate revisions in isolated test environments.
Record loaded module paths and hashes in **both** workers. Fail on unintended
imports. No shipping dependency change is implied.

## Required change surface

### Process and authority boundary

1. **Joint harness.** Launch fresh EW and CA processes with distinct private
   roots, isolated Connect registration and temporary test keys only. An
   external controller supplies the synthetic input and initial scoped trust,
   controls failure points and collects redacted evidence. It must never
   carry job data between workers, decide outcomes or repair their stores.
   Only the synthetic mailbox and resolver substitute for external services.
   Use actual loopback HTTP. Forbid mock transport, cross-app database
   access, direct cross-process library calls, proxies, redirects and public
   network traffic. Keep fixtures, admission hooks and provider launchers
   outside distributables.
2. **CA startup.** Bind one isolated proof run, organization, host, namespace,
   machine, provider instance/version, pack, route, mailbox, source, selector,
   rule/version, retention policy and allowed operations. Use independently
   scoped inputs for multi-message cases. Validate the temporary signed
   entitlement, signed pack and grant, no-action policy, private storage,
   expected store incarnation and exclusive ownership before advertising
   readiness. Reopen the same identity after restart. A port or bearer may
   change. A different instance, reset store or changed route cannot adopt
   pending jobs. Absent, expired or wrong-scope authority refuses.
3. **Authenticate both ways.** Keep Connect bearer transport. For this
   rehearsal, pin temporary caller and receiver verification keys out of band,
   distinct from DKIM, source, entitlement and pack keys. Use the existing
   Ed25519 support with separate request and response signing domains.
   Bind each job attempt to the run and grant revision, audience, method and
   path, operation, canonical request identity, scope, route, job, control,
   handoff and applicable generation, artifact ID, size and digests, including
   the full capture reference once available. Sign a fresh single-use
   challenge and bind the response status and exact response
   digest to that attempt. Verify the receiver before disclosing source
   content. Keep attempt proofs outside immutable job bytes. Reject stale,
   repeated or substituted proofs across restarts. Require current authority
   even for GET, cached answers and refusals that reveal existence. A bearer,
   source signature or `proof_reference` alone cannot authorize a job.
4. **Enforcement.** In the first implementation diff pin the closed proof
   encoding, canonical bytes, lifetime within the grant, one-use consumption
   and restart behavior with positive and negative vectors. Recheck current
   grant, licence, scope, deadlines and applicable fence after waits at each
   effect owner. Serialize revocation against commits. If revocation wins,
   no later write or disclosure. If commit wins, preserve history and deny
   subsequent unauthorized reads. Test key rotation with the same authorized
   machine and refusal of another machine. No proof keys, signatures used as
   credentials, bearer values or personal fields in job parameters or logs.

### Wire and owner responsibilities

Use the [custody application contract](LEAD-RECEIVER-CUSTODY.md#proposed-application-contract)
and [delivery plan](LEAD-VERTICAL-DELIVERY.md). One `lead.source.custody`
capability at `1.0` over Connect v2. Use existing discovery, `POST /v2/jobs`
and `GET /v2/jobs/{job_id}`. No additional endpoints, scheduler or poller.
Use the existing `GET /v2/manifest` exchange to verify the pinned receiver
and bind the actual connection used for disclosure. A previous manifest
alone cannot authorize a new connection. The proof runner must demonstrate
refusal of a replaced endpoint before sending any source bytes. Use a fresh
signed response to a caller nonce for discovery. Keep the verified channel
through the request and refuse silent reconnects. Supply per-attempt proofs
on the qualification transport only. Preserve existing v2 bodies and routes.
Each POST has exactly one request and one hashed input artifact. Parse bounded
multipart and strict closed JSON at the receiver. Refuse missing, duplicate,
mixed or extra parts, unknown fields, inconsistent IDs, unsupported versions,
wrong media, digest or size and partial captures before the affected write.
Carry the remaining dispatch budget through discovery, I/O, parsing and
waits. Enforce the reservation deadline for capture. Expiry still permits
reconciliation. No timeout proves that a remote write failed.

| Operation | Artifact, binding and result |
| --- | --- |
| Prepare | Canonical `PrepareRequest`. Only [the custody writer](../../src/connect_automate/lead_intake/custody_store.py#L142-L179) reserves bounded capacity and returns the pinned generation and deadline. EW reobserves readiness and current selection under the source lock before capture. Denial, ambiguity or expiry means no RAW read. |
| Upload | One exact canonical signed `lead.source.admission` `2.0` envelope. EW freezes the existing upload reference before POST. CA reconstructs the complete `UploadRequest` from wire data and its pinned intent, verifies the capture pair and source binding, binds once and calls `submit`. Preserve distinct source, workflow and lead commits. |
| Status | Canonical `StatusRequest`. Return the existing `1.2` observation, including `expired_unfenced` when applicable. Read-only. Never settle, purge, read a body or dispatch work. GET resolves the original job. A fresh observation uses a distinct status operation. |
| Settle | Canonical `SettleRequest` at the observed generation. Only the receiver writer can fence a late upload. Reobserve after success or uncertainty. |
| Resume | Canonical `ResumeRequest`. Call `recover` with current authority. Return the original committed lead reference or a typed incomplete outcome. No second source upload or signing. |

**Mapping differences from V1d.** Use the control and result media constants in
[the protocol](../../src/connect_automate/lead_intake/custody_protocol.py#L38-L40)
and `application/vnd.local-connect.lead-source+json` for upload. EW currently
[prepares and restores generic JSON](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/src/eom_email_watcher/automation/lead_capture.py#L88-L129).
Use one CA-owned mapping for create, restore and receive. The EW runner
uses that same contract and its frozen metadata. Do not
reinterpret a persisted generic job. Controls carry their own request IDs
and the outer job ID must agree. Require `operation` on every job, equal to
its control discriminator or `upload` for a source. Only upload also carries
`handoff-id`, `control-id` and integer `generation`. Reject other
parameters. Resolve scope, machine and proof reference from the authorized
prepare. Take the snapshot ID from the artifact ID, size and envelope hash
from verified bytes, payload digest from the canonical source owner, and
capture time and recovery deadline from the signed source. Check every
redundant binding. Never pass a second artifact or a serialized request in
a parameter. Preserve the [existing v2 limits](../../src/connect_automate/connect.py#L330-L345)
and the source and control owners' byte limits.

**Results.** Return one closed result artifact. Use canonical `1.0` custody
results for prepare and settle, `1.2` for status and upload observation.
For resume define a separate proof-only closed `lead.form.recovery` version
`1.0` binding the resume job, original upload job, scope, handoff, generation
and capture to the existing complete or incomplete form outcome. A complete
result requires the lead and matching source receipt. An incomplete result
has no lead. Resolve the original upload ID through the bound handoff.
Use the operation's unresolved result for refusal, conflict or unknown.
For resume use the existing `1.0` unresolved branch. Do not reveal job
existence to unauthorized callers.
Select the result model by requested operation, version and status. Validate the
outer job, provider, input identity, result digest and entire inner binding
before acknowledging EW. A completed transport job, successful workflow or
custody receipt alone cannot complete the fire. Enforce the existing 4096-byte
result and wrapped action limits with worst-case vectors before effects.
A lost or malformed reply after commit requires reconciliation.

### Restart, ordering and queue progress

- **EW** persists immutable operation IDs and sufficient metadata to rebuild
  the exact job before first send. Reuse those IDs on retry with fresh
  authorization. Only a new observation gets a new status identity. No body,
  envelope, retry spool or credential in EW storage, logs or artifacts.
- **CA** maps jobs durably by authorized scope and immutable request
  fingerprint through owner APIs. Reuse existing mutation records. Add only
  the missing metadata and owner lookups for restart. No adapter SQL or
  duplicate source storage. Prove restart on either side of mapping and
  effect commits. Resolve an interrupted operation from authoritative state,
  never an empty replacement store. GET is read-only. A cached snapshot or
  missing job cannot establish current absence. Issue fresh status as needed.
- **Joint recovery** follows [EW reconciliation](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/src/eom_email_watcher/automation/lead_capture.py#L175-L209).
  After an uncertain upload, look up that job first. Never recapture to
  recover. If the upload has no mapping, observe the original reservation.
  Preserve uncertainty through timeout, missing mapping or stale observation.
  Only the matching next generation observed `fenced_empty` proves capture
  loss. For custody, resume by reference. Under current
  authorization a committed lead survives expiry or purge. Missing content
  before lead commit yields incomplete. Keep physical identity and original
  removal cutoff. Exercise the [existing purge owner](../../src/connect_automate/lead_intake/content.py#L163)
  in the CA worker via fixture fault scheduling only. A new remote deletion
  operation is outside this rehearsal.
- **Conflict** ([review 6358864422](https://github.com/canfieldjuan/eom-email-watcher/pull/402#pullrequestreview-6358864422)).
  Translate `LeadRecordConflict` at the receiver to a closed conflict result.
  Preserve the winner and the losing operation's references. No successful
  acknowledgement, fabricated loss or unhandled exception. In the
  [EW dispatch owner](https://github.com/canfieldjuan/eom-email-watcher/blob/a35cd527525c1e6ec17f96fc8e36cc9f2a493ed7/src/eom_email_watcher/engine_api.py#L5512-L5550)
  let the existing pending-fire rotation run. With batch limit one, put the
  conflict first and a valid independent fire second in the **same queue**.
  Prove the second progresses on the next eligible pump, including across
  restart. Keep the conflict distinguishable from a transient outage.
  The adapter must handle the typed result without catching unrelated errors.

## Verification and exit

1. **At the start of the authorized implementation**, reproduce the missing
   process boundary with the pinned controls. Record which step needs
   in-process state. Keep V1c and V1d green. First prove the CA receiver
   with a real v2 client. Land that dependency before pinning the reviewed
   revision in the EW joint proof.
   Use synthetic fixtures only. No shared mutable checkout or live profile.
2. **Success and restart.** Observe one selection, prepare, capture, upload,
   custody receipt, workflow receipt and canonical lead. Verify the exact
   decoded digest, full physical identity, fields including whitespace,
   initial stage, review state and zero actions via receiver-owned assertions.
   Kill and reopen actual workers separately and together. Drop replies after
   each durable step, including lead commit and before EW completion. After
   lead commit, recover the identical reference. Replaying a completed fire
   has no new effect.
3. **Ordering.** Stop before and after intent, prepare, capture claim,
   upload-reference write, send, bind, custody, workflow, lead and settlement.
   Test before, at and after reservation and recovery deadlines, including
   waits. Race capture with expiry, late upload with settle in both orders,
   removal before and after custody and lead, a later capture outside cutoff,
   stale dispatch with recovery, duplicate writers, both changed-payload
   orders and equal fields under distinct physical IDs. Retain V1d's
   unknown-outcome and reference-only cases. Run the queue progress case.
4. **Refusal and privacy.** Exercise wrong sender, template, mailbox, rule,
   signature, scope, grant, job, route, instance, pack, actor and result
   bindings. Include action-bearing packs, stale and replayed attempts,
   revoked access during waits, cross-run GET, store replacement, malformed
   and boundary-sized requests and responses. Prove no unauthorized write,
   no loss of a prior commit and no false success. Trace no external requests,
   mailbox writes, attachment fetch, rendering or actions. Check sender
   databases and side files, temp paths, retries, logs and exported evidence
   for synthetic body and secret markers. Preserve adjacent attachment,
   followed-body, queue and packaged isolation controls on both platforms.
   Extend package inventories to the new runner, registration, trust and test
   fixtures on both sides. Prove shipping entry points cannot activate them.
5. **Evidence.** For each changed guard require targeted control and
   neutralizing mutation evidence under process-tree memory and time limits.
   Seal synthetic-only commands, revision and tree hashes, environment and
   loaded pins, process/restart evidence, counts, timings, refusals and
   output digests outside worktrees. Compare hosted Windows and Linux
   behavior and exact decoded bytes. Compare stable IDs within each run
   since independent runs generate fresh IDs. Require independent review
   of each head.
   Stop the isolated workers, withdraw only their registration and retire
   temporary keys. Retain sealed evidence. Rollback disables the proof
   runner while preserving recovery references and existing product data.

## Restrictions and explicit non-scope

Two isolated processes cost a test launcher but expose the missing request
binding and restart path that mocks conceal. Scoped temporary trust adds
setup because a loopback address or token cannot identify the authorized
caller or receiver. A signed no-action route and synthetic source limit the
claim to storage and recovery. A live mailbox or action pack could expose
unrelated data or contact a customer without improving this proof.

**Native sign-in, Windows Hello, Gmail and live activation remain on hold.**
No PC preflight, OAuth, public DNS, real keys or mail, production registration,
installed-app changes, live entitlement checks, list access or shipping claim.
Proof-only authentication does not qualify protected machine enrollment.
The actual sender, template, PC eligibility and private evidence controls
remain unverified. The [separate real-run boundary](LEAD-FIRST-PROOF-AMENDMENT.md#what-juan-supplies-and-when)
still requires Juan's private selection and explicit authorization. Keep
both entitlement branches in that later plan. Business verification, owner
recovery and the sales register remain parked.

**Contract verification.** Resolve citations against the pinned trees, check
the prior contracts are unchanged and audit a documentation-only diff.
**NOT DONE** for independent review, exact-revision acceptance, implementation,
hosted integration and the real V1e run.
