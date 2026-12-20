"""ColdChain-Sync Finalize Lambda.

Merges parallel solver and voice branch outputs, computes latency_ms and cost_usd_est,
attaches mandatory human sign-off metadata and EY Techathon 7.0 PS2 extension schema,
persists the dossier to DynamoDB (PK=SHIPMENT#<id>, SK=TS#<ms>#<run_id>), and publishes
an SNS alert whenever flags is non-empty.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

EY_EXTENSION_VERSION = "1.0.0-ps2-draft"
DEFAULT_BASE_COST_USD = 0.00042
TRANSCRIBE_COST_EST_USD = 0.006


def _to_decimal(obj: Any) -> Any:
    """Recursively convert floats to Decimal for DynamoDB compatibility."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return Decimal(str(round(obj, 6)))
    if isinstance(obj, dict):
        return {k: _to_decimal(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_decimal(item) for item in obj]
    return obj


def _merge_flags(solver_flags: list[str], voice_flags: list[str]) -> list[str]:
    merged: list[str] = []
    for flag in list(solver_flags) + list(voice_flags):
        if flag and flag not in merged:
            merged.append(flag)
    return merged


def _build_evidence_spans(solver: dict[str, Any], voice: dict[str, Any]) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = [
        {
            "source": "solver",
            "field": "sensor_temp_c",
            "value": solver.get("sensor_temp_c"),
            "note": "Primary IoT reefer telemetry input (safe range 2.0C-8.0C).",
        },
        {
            "source": "solver",
            "field": "staleness_weight",
            "value": solver.get("staleness_weight"),
            "note": f"Exponential decay from ping_age_sec={solver.get('ping_age_sec')}.",
        },
        {
            "source": "solver",
            "field": "effective_slack_min",
            "value": solver.get("effective_slack_min"),
            "note": f"slack_min ({solver.get('slack_min')}) - delay_min ({solver.get('delay_min')}).",
        },
    ]
    if voice.get("transcript"):
        spans.append(
            {
                "source": "voice",
                "field": "transcript",
                "value": voice.get("transcript"),
                "note": f"voice_flag={voice.get('voice_flag')}, confidence={voice.get('confidence')}",
            }
        )
    if voice.get("spoken_temp_c") is not None:
        spans.append(
            {
                "source": "voice",
                "field": "spoken_temp_c",
                "value": voice.get("spoken_temp_c"),
                "note": f"Delta vs sensor: {voice.get('temp_delta_c')}C.",
            }
        )
    return spans


def build_dossier(
    event: dict[str, Any],
    now_ms: int | None = None,
    base_cost_usd_est: float | None = None,
) -> dict[str, Any]:
    if isinstance(event.get("input"), dict) and "branch_results" in event["input"]:
        unwrapped = dict(event["input"])
        if event.get("executionArn") and not unwrapped.get("executionArn"):
            unwrapped["executionArn"] = event["executionArn"]
        event = unwrapped

    current_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    shipment_id = str(event.get("shipment_id") or "SHP-DEMO")
    run_id = str(event.get("run_id") or uuid.uuid4().hex[:12])
    timestamp_ms = int(event.get("timestamp_ms") or current_ms)
    started_at_ms = int(event.get("started_at_ms") or timestamp_ms)
    latency_ms = max(0, current_ms - started_at_ms)

    branch_results = event.get("branch_results") or []
    solver_res: dict[str, Any] = {}
    voice_res: dict[str, Any] = {}

    for branch in branch_results:
        if not isinstance(branch, dict):
            continue
        bname = branch.get("branch")
        if bname == "solver" or ("staleness_weight" in branch and "action" in branch):
            solver_res = branch
        elif bname == "voice" or "voice_flag" in branch:
            voice_res = branch

    if not voice_res:
        voice_res = {
            "branch": "voice",
            "status": "FALLBACK",
            "voice_flag": "NO_AUDIO",
            "flags": [],
            "spoken_temp_c": None,
            "confidence": None,
            "transcript": "",
            "audio_key": event.get("audio_key"),
            "transcribe_job_name": None,
            "transcribe_status": "NOT_PROVIDED",
            "note": "No voice branch output present; continued with telemetry only.",
        }

    flags = _merge_flags(solver_res.get("flags") or [], voice_res.get("flags") or [])

    if base_cost_usd_est is None:
        try:
            base_cost_usd_est = float(os.environ.get("BASE_COST_USD_EST", str(DEFAULT_BASE_COST_USD)))
        except ValueError:
            base_cost_usd_est = DEFAULT_BASE_COST_USD

    transcribe_started = voice_res.get("transcribe_status") == "STARTED"
    cost_usd_est = round(base_cost_usd_est + (TRANSCRIBE_COST_EST_USD if transcribe_started else 0.0), 6)

    ey_extension_schema = {
        "version": EY_EXTENSION_VERSION,
        "photo_ref": event.get("photo_ref"),
        "blur_check_status": "PENDING_PS2_EXTENSION",
        "evidence_spans": _build_evidence_spans(solver_res, voice_res),
    }

    created_at_iso = datetime.fromtimestamp(current_ms / 1000.0, tz=timezone.utc).isoformat()
    sk = f"TS#{timestamp_ms}#{run_id}"

    dossier: dict[str, Any] = {
        "PK": f"SHIPMENT#{shipment_id}",
        "SK": sk,
        "shipment_id": shipment_id,
        "run_id": run_id,
        "timestamp_ms": timestamp_ms,
        "created_at_iso": created_at_iso,
        "scenario": str(event.get("scenario") or "custom"),
        "origin_hub": str(event.get("origin_hub") or "HUB-NORTH"),
        "dest_hub": str(event.get("dest_hub") or "HUB-METRO"),
        "cargo_class": str(event.get("cargo_class") or "Biologics (2C-8C)"),
        "signoff_required": True,
        "review_status": "REVIEW_READY_DRAFT",
        "action": solver_res.get("action", "ESCALATE_MANUAL"),
        "reason": solver_res.get("reason", "Solver output missing; defaulted to manual escalation."),
        "staleness_weight": solver_res.get("staleness_weight", 0.0),
        "effective_slack_min": solver_res.get("effective_slack_min", 0.0),
        "slack_margin": solver_res.get("slack_margin", solver_res.get("effective_slack_min", 0.0)),
        "rejected_actions": solver_res.get("rejected_actions", []),
        "flags": flags,
        "voice_flag": voice_res.get("voice_flag", "NO_AUDIO"),
        "audio_key": event.get("audio_key") or voice_res.get("audio_key"),
        "executionArn": event.get("executionArn"),
        "latency_ms": latency_ms,
        "cost_usd_est": cost_usd_est,
        "solver": solver_res,
        "voice": voice_res,
        "ey_extension_schema": ey_extension_schema,
        "sns_alert_published": False,
    }
    return dossier


def finalize_and_persist(
    event: dict[str, Any],
    dynamodb_table: Any = None,
    sns_client: Any = None,
    topic_arn: str | None = None,
) -> dict[str, Any]:
    dossier = build_dossier(event)

    if dynamodb_table is not None:
        dynamodb_table.put_item(Item=_to_decimal(dossier))

    if dossier["flags"] and sns_client is not None and topic_arn:
        subject = f"ColdChain-Sync Alert: {dossier['shipment_id']} [{dossier['action']}]"[:100]
        message = json.dumps(
            {
                "shipment_id": dossier["shipment_id"],
                "run_id": dossier["run_id"],
                "SK": dossier["SK"],
                "action": dossier["action"],
                "flags": dossier["flags"],
                "voice_flag": dossier["voice_flag"],
                "reason": dossier["reason"],
                "signoff_required": True,
                "staleness_weight": dossier["staleness_weight"],
                "effective_slack_min": dossier["effective_slack_min"],
            },
            indent=2,
        )
        sns_client.publish(TopicArn=topic_arn, Subject=subject, Message=message)
        dossier["sns_alert_published"] = True

    return dossier


def lambda_handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    table_name = os.environ.get("DOSSIER_TABLE", "")
    topic_arn = os.environ.get("ALERT_TOPIC_ARN", "")

    dynamodb_table = None
    sns_client = None
    if table_name or topic_arn:
        import boto3

        if table_name:
            dynamodb_table = boto3.resource("dynamodb").Table(table_name)
        if topic_arn:
            sns_client = boto3.client("sns")

    return finalize_and_persist(
        event=event,
        dynamodb_table=dynamodb_table,
        sns_client=sns_client,
        topic_arn=topic_arn,
    )
