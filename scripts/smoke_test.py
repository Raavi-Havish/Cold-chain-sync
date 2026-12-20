"""Local end-to-end smoke test for ColdChain-Sync Lambdas (no AWS required).

Imports solver, voice, and finalize directly via importlib so each Lambda stays
isolated under its own directory name `app.py`. Exercises all 3 JSON fixtures,
plus thermal breach, low-confidence speech, and VoiceFallback resilience paths.
"""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeTable:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def put_item(self, Item: dict[str, Any]) -> None:  # noqa: N803 (boto3 signature)
        self.items.append(Item)


class FakeSNS:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, TopicArn: str, Subject: str, Message: str) -> dict[str, str]:  # noqa: N803
        self.published.append({"TopicArn": TopicArn, "Subject": Subject, "Message": Message})
        return {"MessageId": f"mock-{len(self.published)}"}


def main() -> None:
    solver = load_module("coldchain_solver", ROOT / "lambdas" / "solver" / "app.py")
    voice = load_module("coldchain_voice", ROOT / "lambdas" / "voice" / "app.py")
    finalize = load_module("coldchain_finalize", ROOT / "lambdas" / "finalize" / "app.py")

    fake_table = FakeTable()
    fake_sns = FakeSNS()
    fake_topic = "arn:aws:sns:us-east-1:000000000000:mock-topic"

    # 1. Fixture: fog_delay_35m
    fog = json.loads((ROOT / "fixtures" / "fog_delay_35m.json").read_text(encoding="utf-8"))
    s_fog = solver.lambda_handler(fog)
    v_fog = voice.lambda_handler(fog)
    assert s_fog["action"] == "REROUTE_ALT_LEG", f"Expected REROUTE_ALT_LEG, got {s_fog['action']}"
    assert s_fog["effective_slack_min"] == 15.0
    assert s_fog["slack_margin"] == 15.0
    assert s_fog["flags"] == []
    assert math.isclose(s_fog["staleness_weight"], math.exp(-120 / 1800.0), rel_tol=1e-3)
    assert v_fog["voice_flag"] == "VOICE_ALIGNED"
    assert len(s_fog["rejected_actions"]) == 3

    d_fog = finalize.finalize_and_persist(
        {
            **fog,
            "run_id": "run-fog",
            "timestamp_ms": 1734700000000,
            "started_at_ms": 1734700000000,
            "branch_results": [s_fog, v_fog],
        },
        dynamodb_table=fake_table,
        sns_client=fake_sns,
        topic_arn=fake_topic,
    )
    assert d_fog["signoff_required"] is True
    assert d_fog["PK"] == "SHIPMENT#SHP-FOG-35M"
    assert d_fog["SK"] == "TS#1734700000000#run-fog"
    assert d_fog["ey_extension_schema"]["blur_check_status"] == "PENDING_PS2_EXTENSION"
    assert d_fog["sns_alert_published"] is False  # no alert flags

    # 2. Fixture: stale_ping_45m
    stale = json.loads((ROOT / "fixtures" / "stale_ping_45m.json").read_text(encoding="utf-8"))
    s_stale = solver.lambda_handler(stale)
    v_stale = voice.lambda_handler(stale)
    assert "STALE_DATA" in s_stale["flags"]
    assert s_stale["action"] == "ESCALATE_MANUAL"
    assert math.isclose(s_stale["staleness_weight"], math.exp(-2700 / 1800.0), rel_tol=1e-3)
    assert v_stale["voice_flag"] == "NO_AUDIO"

    d_stale = finalize.finalize_and_persist(
        {
            **stale,
            "run_id": "run-stale",
            "timestamp_ms": 1734700100000,
            "started_at_ms": 1734700100000,
            "branch_results": [s_stale, v_stale],
        },
        dynamodb_table=fake_table,
        sns_client=fake_sns,
        topic_arn=fake_topic,
    )
    assert "STALE_DATA" in d_stale["flags"]
    assert d_stale["sns_alert_published"] is True

    # 3. Fixture: voice_conflict
    vc = json.loads((ROOT / "fixtures" / "voice_conflict.json").read_text(encoding="utf-8"))
    s_vc = solver.lambda_handler(vc)
    v_vc = voice.lambda_handler(vc)
    assert s_vc["action"] == "HOLD_AT_HUB"
    assert v_vc["voice_flag"] == "VOICE_SENSOR_CONFLICT"
    assert v_vc["temp_delta_c"] == 4.8

    d_vc = finalize.finalize_and_persist(
        {
            "input": {
                **vc,
                "run_id": "run-vc",
                "timestamp_ms": 1734700200000,
                "started_at_ms": 1734700200000,
                "branch_results": [v_vc, s_vc],  # reversed order check
            },
            "executionArn": "arn:aws:states:us-east-1:000000000000:execution:mock:run-vc",
        },
        dynamodb_table=fake_table,
        sns_client=fake_sns,
        topic_arn=fake_topic,
    )
    assert "VOICE_SENSOR_CONFLICT" in d_vc["flags"]
    assert d_vc["action"] == "HOLD_AT_HUB"
    assert d_vc["sns_alert_published"] is True
    assert d_vc["executionArn"].endswith(":run-vc")

    # 4. Thermal breach + low confidence speech
    breach_event = {
        "shipment_id": "SHP-BREACH",
        "sensor_temp_c": 9.4,
        "delay_min": 5,
        "slack_min": 60,
        "ping_age_sec": 30,
        "transcript": "box feels warm maybe 9C",
        "confidence": 0.42,
    }
    s_b = solver.lambda_handler(breach_event)
    v_b = voice.lambda_handler(breach_event)
    assert "THERMAL_BREACH" in s_b["flags"]
    assert s_b["action"] == "ESCALATE_MANUAL"
    assert v_b["voice_flag"] == "LOW_CONFIDENCE_SPEECH"

    # 5. VoiceFallback pass-state resilience
    fallback_voice = {
        "branch": "voice",
        "status": "FALLBACK",
        "voice_flag": "VOICE_UNAVAILABLE_FALLBACK",
        "flags": ["VOICE_UNAVAILABLE_FALLBACK"],
    }
    d_fb = finalize.build_dossier(
        {
            **fog,
            "run_id": "run-fb",
            "timestamp_ms": 1734700300000,
            "started_at_ms": 1734700300000,
            "branch_results": [s_fog, fallback_voice],
        }
    )
    assert d_fb["action"] == "REROUTE_ALT_LEG"
    assert "VOICE_UNAVAILABLE_FALLBACK" in d_fb["flags"]

    # 6. Pre-cool boundary check + missing-temp low-confidence speech
    precool = solver.lambda_handler(
        {"sensor_temp_c": 7.1, "delay_min": 5, "slack_min": 60, "ping_age_sec": 60}
    )
    assert precool["action"] == "PRE_COOL_BUFF"
    missing_temp = voice.lambda_handler(
        {"sensor_temp_c": 5.0, "transcript": "stuck in traffic", "confidence": 0.95}
    )
    assert missing_temp["voice_flag"] == "LOW_CONFIDENCE_SPEECH"

    # Ensure DynamoDB mock received 3 items and SNS published 2 alerts (stale + voice_conflict)
    assert len(fake_table.items) == 3
    assert len(fake_sns.published) == 2

    print("SMOKE TEST PASSED")
    print(f"  - fog_delay_35m  : action={d_fog['action']}, staleness={d_fog['staleness_weight']}, voice={d_fog['voice_flag']}, flags={d_fog['flags']}")
    print(f"  - stale_ping_45m : action={d_stale['action']}, staleness={d_stale['staleness_weight']}, voice={d_stale['voice_flag']}, flags={d_stale['flags']}")
    print(f"  - voice_conflict : action={d_vc['action']}, staleness={d_vc['staleness_weight']}, voice={d_vc['voice_flag']}, flags={d_vc['flags']}")
    print(f"  - thermal_breach : action={s_b['action']}, flags={s_b['flags']}, voice={v_b['voice_flag']}")
    print(f"  - voice_fallback : action={d_fb['action']}, flags={d_fb['flags']}")
    print(f"  - mock DynamoDB items={len(fake_table.items)}, mock SNS alerts={len(fake_sns.published)}")


if __name__ == "__main__":
    main()
