"""Scan tracked and untracked workspace files for accidental secrets or credentials.

Uses Python stdlib only. Checks for AWS access keys, secret assignments, private key
headers, GitHub/API tokens, JWTs, and hardcoded non-placeholder 12-digit AWS account ARNs.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SKIP_SUFFIXES = {".wav", ".mp3", ".m4a", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".zip", ".pdf", ".pyc"}
SKIP_PATHS = {".git"}

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AWS Access Key ID", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("AWS Secret Key Assignment", re.compile(r"(?i)\baws_secret_access_key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{30,}")),
    ("AWS Session Token Assignment", re.compile(r"(?i)\baws_session_token\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40,}")),
    ("Private Key Header", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("OpenAI / API Secret Token", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("JWT Token", re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\b")),
    (
        "Hardcoded Real AWS Account ARN",
        re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:(?!000000000000|123456789012)\d{12}:"),
    ),
    (
        "Hardcoded Password/Secret Assignment",
        re.compile(r"(?i)\b(?:password|api_secret|client_secret)\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
    ),
]


def list_candidate_files() -> list[Path]:
    """List tracked + untracked (non-ignored) files via git ls-files; fallback to rglob."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        files = [ROOT / line.strip() for line in proc.stdout.splitlines() if line.strip()]
        return [p for p in files if p.is_file()]
    except Exception:
        return [
            p
            for p in ROOT.rglob("*")
            if p.is_file() and not any(part in SKIP_PATHS for part in p.parts)
        ]


def scan_file(path: Path) -> list[tuple[int, str, str]]:
    if path.suffix.lower() in SKIP_SUFFIXES:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    findings: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, regex in PATTERNS:
            if regex.search(line):
                snippet = line.strip()[:100]
                findings.append((lineno, label, snippet))
    return findings


def main() -> int:
    files = list_candidate_files()
    all_findings: list[tuple[Path, int, str, str]] = []

    for path in files:
        for lineno, label, snippet in scan_file(path):
            all_findings.append((path.relative_to(ROOT), lineno, label, snippet))

    if all_findings:
        print(f"SECRET SCAN FAILED: {len(all_findings)} potential issue(s) found:")
        for rel, lineno, label, snippet in all_findings:
            print(f"  - {rel}:{lineno} [{label}] {snippet}")
        return 1

    print(f"SECRET SCAN PASSED: scanned {len(files)} file(s), 0 secrets or hardcoded credentials found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
