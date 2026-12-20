"""ColdChain-Sync Non-Blocking Voice Branch Lambda.

Evaluates optional driver voice confirmation against IoT sensor telemetry:
  - Optional transcribe:StartTranscriptionJob when use_transcribe=true and S3 audio exists.
    Never blocks or fails the dispatch run if Transcribe is unavailable or slow.
  - Emits one voice_flag:
      * NO_AUDIO              when no audio key, transcript, or spoken temperature is provided
      * LOW_CONFIDENCE_SPEECH when confidence < 0.65 (or missing) or spoken temperature is missing
      * VOICE_SENSOR_CONFLICT when |spoken_temp_c - sensor_temp_c| > 2.0
      * VOICE_ALIGNED         otherwise
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

LOW_CONFIDENCE_THRESHOLD = 0.65
CONFLICT_DELTA_C = 2.0

TEMP_PATTERN = re.compile(
    r"(?:temp(?:erature)?|reading|reefer|box|at|is)?\s*(-?\d+(?:\.\d+)?)\s*(?:°\s*c|degrees?\s*c(?:elsius)?|deg\s*c|c\b|degrees?\b)",
    re.IGNORECASE,
)


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_temp_from_transcript(transcript: str) -> float | None:
    if not transcript:
        return None
    match = TEMP_PATTERN.search(transcript)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def _maybe_start_transcribe(
    audio_key: str | None,
    use_transcribe: bool,
    run_id: str,
    shipment_id: str,
) -> tuple[str | None, str]:
    if not use_transcribe:
        return None, "NOT_REQUESTED"
    if not audio_key:
        return None, "SKIPPED_NO_AUDIO_KEY"

    bucket = os.environ.get("AUDIO_BUCKET", "")
    if not bucket:
        return None, "SKIPPED_NO_BUCKET"

    language_code = os.environ.get("TRANSCRIBE_LANGUAGE_CODE", "en-US")
    media_format = "wav"
    lower_key = audio_key.lower()
    for ext in ("wav", "mp3", "mp4", "flac", "ogg", "amr", "webm"):
        if lower_key.endswith(f".{ext}"):
            media_format = ext
            break

    try:
        import boto3

        s3 = boto3.client("s3")
        s3.head_object(Bucket=bucket, Key=audio_key)

        transcribe = boto3.client("transcribe")
        safe_shipment = re.sub(r"[^A-Za-z0-9._-]+", "-", shipment_id)[:24] or "shp"
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "-", run_id)[:24] or "run"
        job_name = f"coldchain-{safe_shipment}-{safe_run}-{int(time.time())}"[:200]
        media_uri = f"s3://{bucket}/{audio_key}"

        transcribe.start_transcription_job(
            TranscriptionJobName=job_name,
            LanguageCode=language_code,
            MediaFormat=media_format,
            Media={"MediaFileUri": media_uri},
        )
        return job_name, "STARTED"
    except Exception as exc:  # Deliberately non-blocking for dispatch reliability
        return None, f"UNAVAILABLE:{type(exc).__name__}"


def evaluate_voice(event: dict[str, Any]) -> dict[str, Any]:
    shipment_id = str(event.get("shipment_id") or "SHP-DEMO")
    run_id = str(event.get("run_id") or "local")
    sensor_temp_c = _to_float(event.get("sensor_temp_c", event.get("temp_c")))
    spoken_temp_c = _to_float(event.get("spoken_temp_c"))
    confidence = _to_float(event.get("confidence"))
    transcript = str(event.get("transcript") or "").strip()
    audio_key = event.get("audio_key") or None
    use_transcribe = bool(event.get("use_transcribe", False))

    transcribe_job_name, transcribe_status = _maybe_start_transcribe(
        audio_key=audio_key,
        use_transcribe=use_transcribe,
        run_id=run_id,
        shipment_id=shipment_id,
    )

    if spoken_temp_c is None and transcript:
        spoken_temp_c = _extract_temp_from_transcript(transcript)

    has_any_voice = bool(audio_key or transcript or spoken_temp_c is not None)
    temp_delta_c: float | None = None
    flags: list[str] = []

    if not has_any_voice:
        voice_flag = "NO_AUDIO"
        note = "No driver voice audio or transcript supplied; dispatch relies on IoT telemetry only."
    elif confidence is None or confidence < LOW_CONFIDENCE_THRESHOLD or spoken_temp_c is None:
        voice_flag = "LOW_CONFIDENCE_SPEECH"
        flags.append(voice_flag)
        if spoken_temp_c is None:
            note = "Voice input present, but no temperature reading could be extracted reliably."
        else:
            note = (
                f"Speech recognition confidence ({confidence if confidence is not None else 'missing'}) "
                f"is below {LOW_CONFIDENCE_THRESHOLD:.2f} threshold; verify spoken temperature manually."
            )
    else:
        if sensor_temp_c is not None:
            temp_delta_c = round(abs(spoken_temp_c - sensor_temp_c), 2)
        if temp_delta_c is not None and temp_delta_c > CONFLICT_DELTA_C:
            voice_flag = "VOICE_SENSOR_CONFLICT"
            flags.append(voice_flag)
            note = (
                f"Driver reported {spoken_temp_c:.1f}C while sensor reports {sensor_temp_c:.1f}C "
                f"(delta {temp_delta_c:.1f}C > {CONFLICT_DELTA_C:.1f}C limit); manual check required."
            )
        else:
            voice_flag = "VOICE_ALIGNED"
            note = (
                f"Driver voice reading ({spoken_temp_c:.1f}C, conf {confidence:.2f}) aligns with "
                f"sensor telemetry ({sensor_temp_c:.1f}C)."
                if sensor_temp_c is not None
                else f"Driver voice reading ({spoken_temp_c:.1f}C, conf {confidence:.2f}) captured."
            )

    return {
        "branch": "voice",
        "status": "OK",
        "voice_flag": voice_flag,
        "flags": flags,
        "spoken_temp_c": round(spoken_temp_c, 2) if spoken_temp_c is not None else None,
        "sensor_temp_c": round(sensor_temp_c, 2) if sensor_temp_c is not None else None,
        "temp_delta_c": temp_delta_c,
        "confidence": round(confidence, 3) if confidence is not None else None,
        "transcript": transcript,
        "audio_key": audio_key,
        "transcribe_job_name": transcribe_job_name,
        "transcribe_status": transcribe_status,
        "note": note,
    }


def lambda_handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    return evaluate_voice(event)
