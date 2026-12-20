Note: This is only a prototype built with the help of various tools and doesn't constitute the complete product at the current level although it is being upgraded for actual deployment, regarding which ,it is appropriate to contact us.
# ColdChain-Sync

**Serverless Cold-Chain Dispatch Triage & Human-in-the-Loop Dossier Engine**  
Built for **AWS Winter Hacks** with optional forward-compatible extension metadata.

> **Operator Sign-Off Mode.**  
> ColdChain-Sync never auto-approves dispatch actions. Every persisted dossier sets `signoff_required = true` and preserves counterfactual alternatives alongside explicit conflict and staleness flags.

---

## Architecture

```text
Browser SPA (web/index.html)
  - Web Speech API or WAV fixture upload
  - Operator Sign-Off Mode banner (manual approval enforced)
  - Replayable timeline scrubber + AWS Proof Drawer
        |
        |  POST /events   |   GET /dossiers/{shipment_id}
        v
Amazon API Gateway (HTTP API)
        |
        v
Ingest Lambda (lambdas/ingest/app.py)
  - CORS headers
  - Issues presigned S3 PUT URL under raw-voice/
  - Starts Step Functions STANDARD execution
  - Queries DynamoDB history for GET /dossiers/{shipment_id}
        |
        +--> Private S3 Bucket (AES-256, raw-voice/, public access blocked)
        |
        v
AWS Step Functions (STANDARD)
  ParallelEvaluation (ResultPath: $.branch_results)
    ├── Branch 1: Solver Lambda (lambdas/solver/app.py)
    │     - Exponential staleness decay: exp(-max(0, ping_age_sec) / 1800.0)
    │     - Effective slack: slack_min - delay_min
    │     - Flags: STALE_DATA, THERMAL_BREACH
    │     - Deterministic action + rejected_actions counterfactuals
    └── Branch 2: Voice Lambda (lambdas/voice/app.py)
          - Non-blocking (Retry 1x after 1s on States.ALL -> Catch -> VoiceFallback Pass)
          - Optional Amazon Transcribe job (when use_transcribe=true & S3 object exists)
          - Flags: NO_AUDIO, LOW_CONFIDENCE_SPEECH, VOICE_SENSOR_CONFLICT, or VOICE_ALIGNED
        |
        v
Finalize Lambda (lambdas/finalize/app.py)
  - Merges parallel branches into single dossier
  - Computes latency_ms and cost_usd_est
  - Attaches signoff_required = true and optional extension_metadata (v1.0.0)
  - Writes DynamoDB item (PK=SHIPMENT#<id>, SK=TS#<ms>#<run_id>)
  - Publishes SNS alert when flags is non-empty
```

---

## Key Features & Novelty

- **Staleness-Aware Deterministic Solver**: Models telemetry decay with `staleness_weight = exp(-max(0, ping_age_sec) / 1800.0)` and computes `effective_slack_min = slack_min - delay_min`. Selects one deterministic action from `{ESCALATE_MANUAL, REROUTE_ALT_LEG, PRE_COOL_BUFF, HOLD_AT_HUB}` with an explicit human-readable reason.
- **Counterfactual Decision Auditing**: Every dossier records `rejected_actions` explaining why each non-selected option was ruled out, enabling fast operator triage and replayable post-incident timelines.
- **Non-Blocking Driver Voice Verification**: Compares spoken driver temperature updates (from Web Speech API, manual input, or optional Amazon Transcribe) against IoT sensor telemetry. Emits `VOICE_SENSOR_CONFLICT` when `|spoken_temp_c - sensor_temp_c| > 2.0`, `LOW_CONFIDENCE_SPEECH` when `confidence < 0.65` or temperature cannot be extracted, `NO_AUDIO` when absent, or `VOICE_ALIGNED` when consistent.
- **Resilient Step Functions Pipeline**: The `voice` branch retries once after 1 second on `States.ALL` and catches errors into a `VoiceFallback` `Pass` state so speech/transcription failures never block or abort a dispatch run.
- **Human-in-the-Loop Safety**: Enforces `signoff_required: true` at the storage layer and displays a fixed "Operator Sign-Off Mode" banner in the SPA with zero auto-approve controls.
- **Zero Heavy Local Dependencies**: Uses Python 3.12 stdlib/`boto3`, AWS SAM/CloudFormation, optional Amazon Transcribe, browser Web Speech API / stdlib WAV fixtures, and a self-contained single-file HTML/CSS/JS frontend.

---

## Repository Layout

```text
.
├── .gitignore
├── README.md
├── AI_TOOLS_DISCLOSURE.md
├── infra/
│   └── template.yaml
├── lambdas/
│   ├── ingest/app.py
│   ├── solver/app.py
│   ├── voice/app.py
│   └── finalize/app.py
├── fixtures/
│   ├── fog_delay_35m.json
│   ├── stale_ping_45m.json
│   ├── voice_conflict.json
│   └── generate_sample_wav.py
├── web/
│   └── index.html
└── scripts/
    ├── smoke_test.py
    └── verify_secrets.py
```

---

## Local Verification (No AWS Required)

```powershell
# Generate short test WAV fixture using Python stdlib wave module
python fixtures/generate_sample_wav.py

# Run local end-to-end smoke test for solver, voice, and finalize
python scripts/smoke_test.py

# Scan tracked and untracked files for accidental keys/tokens/credentials
python scripts/verify_secrets.py
```

Open `web/index.html` directly in a browser. With no API URL configured, it runs the exact same deterministic solver, voice checks, counterfactual builder, and replayable timeline locally in fallback mode.

---

## AWS SAM Deployment

Requires the AWS CLI (configured with your own credentials) and the AWS SAM CLI.

```powershell
# Validate the SAM template
sam validate -t infra/template.yaml

# Build all four Python 3.12 Lambda functions
sam build -t infra/template.yaml

# Guided deployment (creates samconfig.toml, which is gitignored)
sam deploy --guided
```

After deployment, copy the `ApiUrl` stack output into the **API Base URL** field at the top of `web/index.html` (or serve `web/index.html` from a static host and set the `AllowedOrigin` parameter to match).

---

## Optional Extension Metadata

Every dossier persisted by `lambdas/finalize/app.py` includes a versioned forward-compatible field:

```json
"extension_metadata": {
  "version": "1.0.0",
  "status": "OPTIONAL_DISABLED",
  "photo_ref": null,
  "evidence_spans": [
    {
      "source": "solver",
      "field": "sensor_temp_c",
      "value": 5.4,
      "note": "Telemetry temperature input"
    }
  ]
}
```

Future optional integrations can attach S3 visual inspection keys to `photo_ref`, update `status` (without modifying core dispatch history keys), and append bounding-box or OCR citations to `evidence_spans`.

---

## Limitations

- **Amazon Transcribe is asynchronous**: When `use_transcribe=true` and an S3 object exists under `raw-voice/`, the voice Lambda initiates a Transcribe job (returning `transcribe_job_name` and `transcribe_status`) and falls back gracefully without polling or blocking the Step Functions dispatch window. Real-time spoken evaluation in the SPA uses browser Web Speech API or fixture transcripts.
- **No heavy ML / vision weights**: Optional visual checks and OCR are disabled by default via `extension_metadata` to keep cold starts fast and local setup dependency-free.
- **Single-region prototype**: `infra/template.yaml` targets one AWS region and uses `PAY_PER_REQUEST` DynamoDB billing with a 30-day S3 expiration rule on `raw-voice/`.
- **Demo authentication**: The HTTP API is unauthenticated for hackathon demo ease. Add an IAM, JWT, or Cognito authorizer before any production deployment.
- **Manual sign-off workflow**: Sign-off is surfaced as a mandatory operator gate (`signoff_required=true`); recording cryptographically signed operator approvals is a post-hackathon roadmap item.

---

## AI Coding Tools Disclosure

AI coding assistance—including **Google Antigravity**—was used to scaffold, draft, and verify repository code, documentation, and local test scripts. See [AI_TOOLS_DISCLOSURE.md](AI_TOOLS_DISCLOSURE.md) for the full compliance record.
