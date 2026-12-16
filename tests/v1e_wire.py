"""Shared proof-only Connect v2 mapping. Never installed with Automate."""

import base64
import os
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from connect_automate import connect as c
from connect_automate.lead_intake import custody_protocol as cp
from connect_automate.lead_intake.custody_handoff import _FormComplete, _FormIncomplete
from connect_automate.lead_intake.source import (
    MAX_SOURCE_BYTES,
    FormPayload,
    _canonical,
    _Closed,
    parse_untrusted_source,
    payload_digest,
)

SOURCE = "application/vnd.local-connect.lead-source+json"
STAMP = "2026-10-18T12:30:00Z"


def require(ok):
    if not ok:
        raise ValueError("invalid rehearsal input")


def manifest(route):
    return c._AppManifestV2(
        protocol_version=2,
        instance_id=route.provider_instance_id,
        app=dict(id=route.provider_app_id, version=route.provider_app_version, name="Automate"),
        capabilities=[
            dict(
                id=route.capability_id,
                version=route.capability_version,
                action=dict(label="Custody", description="Offline form handoff"),
                accepts=[
                    dict(media_type=m, max_bytes=MAX_SOURCE_BYTES)
                    for m in (cp.CONTROL_MEDIA_TYPE, SOURCE)
                ],
                produces=[cp.RESULT_MEDIA_TYPE],
                parameters=[
                    dict(
                        name=k,
                        label=k,
                        description=k,
                        required=k == "operation",
                        value_type="integer" if k == "generation" else "string",
                    )
                    for k in ("operation", "handoff-id", "control-id", "generation")
                ],
                effects=dict(external=False, confirmation_required=False),
            )
        ],
    )


def registration_for(description, port, token):
    url = f"http://127.0.0.1:{port}/"
    registration = c._RuntimeRegistrationV2(
        protocol_version=2,
        app_id=description.app.id,
        instance_id=description.instance_id,
        pid=os.getpid(),
        started_at=STAMP,
        transport=dict(kind="http-loopback-v2", base_url=url),
        auth=dict(scheme="bearer", token=token),
    )
    return registration


def capability(description, port, token):
    registration = registration_for(description, port, token)
    return c._generic_capabilities(registration, description, registration.transport.base_url)[0]


def prepare(cap, req, raw=None):
    params = {"operation": req.operation}
    if isinstance(req, cp.UploadRequest):
        params.update(
            {
                "handoff-id": req.handoff_id,
                "control-id": req.control_id,
                "generation": req.expected_fence_generation,
            }
        )
        identity, media, name = req.payload.capture.snapshot_id, SOURCE, "signed-form.json"
    else:
        raw = cp.canonical_request(req)
        identity, media, name = req.control_id, cp.CONTROL_MEDIA_TYPE, "control.json"
    return c.prepare_capability_job(
        cap, raw, media, name, parameters=params, job_id=req.job_id, artifact_id=identity
    ), raw


def capture(raw, artifact_id):
    source = parse_untrusted_source(raw)
    require(isinstance(source.payload, FormPayload))
    return dict(
        snapshot_id=artifact_id,
        captured_at=source.payload.snapshot.captured_at,
        recovery_deadline=source.payload.retention.recovery_deadline,
        artifact_size=len(raw),
        envelope_sha256=sha256(raw).hexdigest(),
        payload_digest=payload_digest(source),
    )


def decode(cap, metadata, raw, lookup):
    job = c.restore_persisted_capability_job(cap, metadata)
    params = dict(job.parameters)
    if params["operation"] == "upload":
        intent = lookup(params["handoff-id"])
        req = cp.UploadRequest.model_validate(
            intent.model_dump()
            | dict(
                operation="upload",
                job_id=job.job_id,
                control_id=params["control-id"],
                expected_fence_generation=params["generation"],
                payload=dict(capture=capture(raw, job.artifact.artifact_id)),
            )
        )
        cp.match_untrusted_upload(req, intent, raw)
    else:
        req = cp.parse_untrusted_request(raw)
    # Rebuild from the trusted mapping, including every redundant identifier and hash.
    expected, content = prepare(cap, req, raw)
    require((metadata, raw) == (expected.request_json, content))
    return job, req


class Recovery(_Closed):
    kind: Literal["lead.form.recovery"] = "lead.form.recovery"
    schema_version: Literal["1.0"] = "1.0"
    request: cp.ResumeRequest
    upload_job_id: cp.UuidV4
    outcome: _FormComplete | _FormIncomplete


def response(job, payload):
    fields = dict(
        protocol_version=2,
        job_id=job.job_id,
        capability=dict(id=job.capability_id, version=job.capability_version),
        provider=dict(app_id=job.provider_app_id, instance_id=job.provider_instance_id),
        created_at=STAMP,
        updated_at=STAMP,
        input_artifacts=[job.artifact.public_dict()],
    )
    if payload is None:
        result = c._JobStatusV2(**fields, status="processing")
    else:
        require(len(payload) <= cp.MAX_RESULT_BYTES)
        result = c._JobStatusV2(
            **fields,
            status="completed",
            result=dict(
                outputs=[
                    dict(
                        artifact_id=str(uuid4()),
                        display_name="receipt.json",
                        media_type=cp.RESULT_MEDIA_TYPE,
                        byte_size=len(payload),
                        sha256=sha256(payload).hexdigest(),
                        payload_base64=base64.b64encode(payload).decode("ascii"),
                    )
                ]
            ),
        )
    return _canonical(result.model_dump(exclude_none=True))
