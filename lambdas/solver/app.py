"""ColdChain-Sync Deterministic Constraint Solver Lambda.

Computes:
  - staleness_weight    = exp(-max(0, ping_age_sec) / 1800.0)
  - effective_slack_min = slack_min - delay_min
  - flags:
      * STALE_DATA     when ping_age_sec >= 1800
      * THERMAL_BREACH when sensor_temp_c < 2.0 or sensor_temp_c > 8.0
  - deterministic action in {ESCALATE_MANUAL, REROUTE_ALT_LEG, PRE_COOL_BUFF, HOLD_AT_HUB}
  - counterfactual rejected_actions, reason, and slack_margin
"""

from __future__ import annotations

import math
from typing import Any

TEMP_MIN_C = 2.0
TEMP_MAX_C = 8.0
PRE_COOL_HIGH_C = 6.2
PRE_COOL_LOW_C = 2.8
STALE_THRESHOLD_SEC = 1800.0
REROUTE_SLACK_THRESHOLD_MIN = 20.0
STALE_CRITICAL_SLACK_MIN = 15.0

ALL_ACTIONS = (
    "ESCALATE_MANUAL",
    "REROUTE_ALT_LEG",
    "PRE_COOL_BUFF",
    "HOLD_AT_HUB",
)


def _to_float(value: Any, default: float) -> float:
    if value is None or value == "":
        return default
    return float(value)


def solve_dispatch(event: dict[str, Any]) -> dict[str, Any]:
    sensor_temp_c = _to_float(event.get("sensor_temp_c", event.get("temp_c")), 5.0)
    delay_min = _to_float(event.get("delay_min"), 0.0)
    slack_min = _to_float(event.get("slack_min"), 60.0)
    ping_age_sec = _to_float(event.get("ping_age_sec"), 0.0)

    staleness_weight = math.exp(-max(0.0, ping_age_sec) / STALE_THRESHOLD_SEC)
    effective_slack_min = slack_min - delay_min
    slack_margin = round(effective_slack_min, 2)

    flags: list[str] = []
    if ping_age_sec >= STALE_THRESHOLD_SEC:
        flags.append("STALE_DATA")
    if sensor_temp_c < TEMP_MIN_C or sensor_temp_c > TEMP_MAX_C:
        flags.append("THERMAL_BREACH")

    is_stale = "STALE_DATA" in flags
    is_breach = "THERMAL_BREACH" in flags
    is_thermal_warning = (sensor_temp_c >= PRE_COOL_HIGH_C) or (sensor_temp_c <= PRE_COOL_LOW_C)

    if is_breach:
        action = "ESCALATE_MANUAL"
        reason = (
            f"Sensor temperature {sensor_temp_c:.1f}C is outside safe 2.0C-8.0C biologics range; "
            "manual QA escalation required before continuing transit."
        )
    elif is_stale and effective_slack_min <= STALE_CRITICAL_SLACK_MIN:
        action = "ESCALATE_MANUAL"
        reason = (
            f"Telemetry is stale ({int(ping_age_sec)}s old, weight {staleness_weight:.3f}) "
            f"and effective slack is only {effective_slack_min:.1f} min; manual verification required."
        )
    elif effective_slack_min < 0:
        action = "ESCALATE_MANUAL"
        reason = (
            f"Delay ({delay_min:.1f} min) exceeds available slack ({slack_min:.1f} min), "
            f"leaving negative slack ({effective_slack_min:.1f} min); manual dispatch override required."
        )
    elif effective_slack_min <= REROUTE_SLACK_THRESHOLD_MIN:
        action = "REROUTE_ALT_LEG"
        reason = (
            f"Effective slack narrowed to {effective_slack_min:.1f} min after {delay_min:.1f} min delay "
            f"while temperature remains in-band ({sensor_temp_c:.1f}C); reroute via faster alternate leg."
        )
    elif is_thermal_warning or is_stale:
        action = "PRE_COOL_BUFF"
        if is_stale:
            reason = (
                f"Telemetry is stale ({int(ping_age_sec)}s old, weight {staleness_weight:.3f}) "
                f"with {effective_slack_min:.1f} min slack; stage pre-cool thermal buffer while awaiting fresh ping."
            )
        else:
            reason = (
                f"Temperature ({sensor_temp_c:.1f}C) is near 2.0C-8.0C boundary with "
                f"{effective_slack_min:.1f} min slack; apply pre-cool buffer to preserve margin."
            )
    else:
        action = "HOLD_AT_HUB"
        reason = (
            f"Temperature is nominal ({sensor_temp_c:.1f}C), telemetry is fresh "
            f"({int(ping_age_sec)}s old, weight {staleness_weight:.3f}), and slack margin is "
            f"{effective_slack_min:.1f} min; safe to hold scheduled hub staging."
        )

    rejection_reasons = {
        "ESCALATE_MANUAL": (
            "Avoided unnecessary escalation because cargo remains within thermal bounds with controllable risk."
            if action != "ESCALATE_MANUAL"
            else ""
        ),
        "REROUTE_ALT_LEG": (
            "Manual escalation supersedes rerouting due to hard breach or unrecoverable margin."
            if action == "ESCALATE_MANUAL"
            else f"Current effective slack ({effective_slack_min:.1f} min) does not require reroute cost."
        ),
        "PRE_COOL_BUFF": (
            "Hard escalation takes priority over passive pre-cool buffering."
            if action == "ESCALATE_MANUAL"
            else (
                f"Tight slack ({effective_slack_min:.1f} min) leaves insufficient dwell time for hub pre-cooling."
                if action == "REROUTE_ALT_LEG"
                else f"In-band temperature ({sensor_temp_c:.1f}C) and fresh telemetry need no extra buffer."
            )
        ),
        "HOLD_AT_HUB": (
            "Unsafe to hold at hub given active thermal breach, stale critical ping, or negative slack."
            if action == "ESCALATE_MANUAL"
            else (
                f"Holding would exhaust the remaining {effective_slack_min:.1f} min slack."
                if action == "REROUTE_ALT_LEG"
                else "Holding without thermal buffering risks drifting outside 2.0C-8.0C or masking stale data."
            )
        ),
    }

    rejected_actions = [
        {"action": candidate, "reason": rejection_reasons[candidate]}
        for candidate in ALL_ACTIONS
        if candidate != action
    ]

    return {
        "branch": "solver",
        "status": "OK",
        "sensor_temp_c": round(sensor_temp_c, 2),
        "delay_min": round(delay_min, 2),
        "slack_min": round(slack_min, 2),
        "ping_age_sec": round(ping_age_sec, 1),
        "staleness_weight": round(staleness_weight, 4),
        "effective_slack_min": round(effective_slack_min, 2),
        "slack_margin": slack_margin,
        "flags": flags,
        "action": action,
        "reason": reason,
        "rejected_actions": rejected_actions,
    }


def lambda_handler(event: dict[str, Any], _context: Any = None) -> dict[str, Any]:
    return solve_dispatch(event)
