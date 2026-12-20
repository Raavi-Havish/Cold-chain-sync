"""ColdChain-Sync Ingest Lambda.

Handles HTTP API requests:
  - OPTIONS *                  : CORS preflight
  - POST /events               : Validates payload, issues presigned S3 PUT URL for raw-voice/,
                                 and starts the Step Functions STANDARD dispatch pipeline.
  - GET /dossiers/{shipment_id}: Queries DynamoDB history for the given shipment ID.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from decimal import Decimal
from typing import Any

SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
DEFAULT_ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if obj % 1 == 0:
            return int(obj)
        return float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _cors_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": DEFAULT_ALLOWED_ORIGIN,
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type,Authorization,X-Amz-Date,X-Requested-With",
    }


def _response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": _cors_headers(),
        "body": json.dumps(body, default=_json_default),
    }


def _sanitize_segment(value: str, fallback: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", (value or "").strip()).strip("-")
    return cleaned[:64] if cleaned else fallback


def _get_clients() -> tuple[Any, Any, Any]:
    import boto3  # Imported lazily for local unit/smoke test portability.

    s3 = boto3.client("s3")
    sfn = boto3.client("stepfunctions")
    dynamodb = boto3.resource("dynamodb")
    return s3, sfn, dynamodb


def _parse_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    return float(value)


def _handle_get_dossiers(event: dict[str, Any], dynamodb: Any) -> dict[str, Any]:
    path_params = event.get("pathParameters") or {}
    raw_shipment_id = path_params.get("shipment_id", "")
    shipment_id = _sanitize_segment(raw_shipment_id, "")
    if not shipment_id:
        return _response(400, {"error": "shipment_id path parameter is required"})

    table_name = os.environ.get("DOSSIER_TABLE", "")
    if not table_name:
        return _response(500, {"error": "DOSSIER_TABLE environment variable is not configured"})

    query_params = event.get("queryStringParameters") or {}
    try:
        limit = max(1, min(100, int(query_params.get("limit", "25"))))
    except ValueError:
        limit = 25

    from boto3.dynamodb.conditions import Key

    table = dynamodb.Table(table_name)
    pk = f"SHIPMENT#{shipment_id}"
    result = table.query(
        KeyConditionExpression=Key("PK").eq(pk),
        ScanIndexForward=False,
        Limit=limit,
    )
    items = result.get("Items", [])
    return _response(
        200,
        {
            "shipment_id": shipment_id,
            "partition_key": pk,
            "count": len(items),
            "dossiers": items,
        },
    )


def _handle_post_event(event: dict[str, Any], s3: Any, sfn: Any) -> dict[str, Any]:
    raw_body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64

        raw_body = base64.b64decode(raw_body).decode("utf-8")

    try:
        payload = json.loads(raw_body) if isinstance(raw_body, str) else dict(raw_body)
    except (json.JSONDecodeError, TypeError) as exc:
        return _response(400, {"error": f"Invalid JSON body: {exc}"})

    shipment_id = _sanitize_segment(str(payload.get("shipment_id", "SHP-DEMO")), "SHP-DEMO")
    now_ms = int(time.time() * 1000)
    run_id = _sanitize_segment(str(payload.get("run_id") or uuid.uuid4().hex[:12]), uuid.uuid4().hex[:12])

    try:
        sensor_temp_c = _parse_float(
            payload.get("sensor_temp_c", payload.get("temp_c")),
            5.0,
        )
        delay_min = _parse_float(payload.get("delay_min"), 0.0)
        slack_min = _parse_float(payload.get("slack_min"), 60.0)
        ping_age_sec = _parse_float(payload.get("ping_age_sec"), 60.0)
        spoken_temp_raw = payload.get("spoken_temp_c")
        spoken_temp_c = None if spoken_temp_raw in (None, "") else float(spoken_temp_raw)
        confidence_raw = payload.get("confidence")
        confidence = None if confidence_raw in (None, "") else float(confidence_raw)
    except (TypeError, ValueError) as exc:
        return _response(400, {"error": f"Numeric field validation failed: {exc}"})

    audio_bucket = os.environ.get("AUDIO_BUCKET", "")
    state_machine_arn = os.environ.get("STATE_MACHINE_ARN", "")

    wants_upload_url = bool(payload.get("request_upload_url") or payload.get("audio_filename"))
    audio_key = payload.get("audio_key")
    upload_url = None
    content_type = str(payload.get("audio_content_type") or "audio/wav")

    if wants_upload_url and not audio_key:
        raw_filename = str(payload.get("audio_filename") or f"{run_id}.wav")
        safe_filename = _sanitize_segment(raw_filename, f"{run_id}.wav")
        if not safe_filename.lower().endswith((".wav", ".mp3", ".m4a", ".ogg", ".webm")):
            safe_filename = f"{safe_filename}.wav"
        audio_key = f"raw-voice/{shipment_id}/{run_id}-{safe_filename}"

    if audio_key and not str(audio_key).startswith("raw-voice/"):
        return _response(400, {"error": "audio_key must reside under the raw-voice/ prefix"})

    if wants_upload_url and audio_bucket and audio_key:
        upload_url = s3.generate_presigned_url(
            ClientMethod="put_object",
            Params={
                "Bucket": audio_bucket,
                "Key": audio_key,
                "ContentType": content_type,
            },
            ExpiresIn=300,
        )

    execution_input = {
        "shipment_id": shipment_id,
        "run_id": run_id,
        "timestamp_ms": now_ms,
        "started_at_ms": now_ms,
        "scenario": str(payload.get("scenario") or "custom"),
        "sensor_temp_c": sensor_temp_c,
        "delay_min": delay_min,
        "slack_min": slack_min,
        "ping_age_sec": ping_age_sec,
        "spoken_temp_c": spoken_temp_c,
        "confidence": confidence,
        "transcript": str(payload.get("transcript") or ""),
        "audio_key": audio_key,
        "use_transcribe": bool(payload.get("use_transcribe", False)),
        "photo_ref": payload.get("photo_ref"),
        "origin_hub": str(payload.get("origin_hub") or "HUB-NORTH"),
        "dest_hub": str(payload.get("dest_hub") or "HUB-METRO"),
        "cargo_class": str(payload.get("cargo_class") or "Biologics (2C-8C)"),
    }

    execution_arn = None
    if state_machine_arn:
        execution_name = _sanitize_segment(f"{shipment_id}-{run_id}-{now_ms}", uuid.uuid4().hex)[:80]
        exec_resp = sfn.start_execution(
            stateMachineArn=state_machine_arn,
            name=execution_name,
            input=json.dumps(execution_input),
        )
        execution_arn = exec_resp.get("executionArn")

    return _response(
        202,
        {
            "status": "ACCEPTED",
            "signoff_required": True,
            "shipment_id": shipment_id,
            "run_id": run_id,
            "timestamp_ms": now_ms,
            "executionArn": execution_arn,
            "audio_key": audio_key,
            "upload_url": upload_url,
            "upload_content_type": content_type if upload_url else None,
            "dynamodb_sk_preview": f"TS#{now_ms}#{run_id}",
            "note": "Review-Ready Draft pipeline started; poll GET /dossiers/{shipment_id} for the finalized dossier.",
        },
    )


def lambda_handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    http_meta = (event.get("requestContext") or {}).get("http") or {}
    method = str(http_meta.get("method") or event.get("httpMethod") or "POST").upper()

    if method == "OPTIONS":
        return {
            "statusCode": 204,
            "headers": _cors_headers(),
            "body": "",
        }

    s3, sfn, dynamodb = _get_clients()

    if method == "GET":
        return _handle_get_dossiers(event, dynamodb)
    if method == "POST":
        return _handle_post_event(event, s3, sfn)

    return _response(405, {"error": f"Unsupported HTTP method: {method}"})
