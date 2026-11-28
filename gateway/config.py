"""
gateway.config — Configuration loader.

Reads environment variables (from .env or OS) and parses gateway/policy.yaml.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Locate project root (parent of this file's directory)
# ---------------------------------------------------------------------------
_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader — sets missing env vars from a KEY=VALUE file."""
    if not path.is_file():
        return
    with open(path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


# Load .env from project root (does NOT overwrite existing env vars)
_load_dotenv(_PROJECT_ROOT / ".env")
_load_dotenv(_PROJECT_ROOT / ".env.example")

# ---------------------------------------------------------------------------
# Scalar settings
# ---------------------------------------------------------------------------
MOCK_MODE: bool = os.getenv("MOCK_MODE", "true").lower() in ("true", "1", "yes")
GATEWAY_HOST: str = os.getenv("GATEWAY_HOST", "0.0.0.0")
GATEWAY_PORT: int = int(os.getenv("GATEWAY_PORT", "8000"))
SQLITE_DB_PATH: str = os.getenv("SQLITE_DB_PATH", "./data/agentbreaker.db")
POLICY_FILE_PATH: str = os.getenv("POLICY_FILE_PATH", "./gateway/policy.yaml")
UPSTREAM_LLM_URL: str = os.getenv("UPSTREAM_LLM_URL", "")
UPSTREAM_API_KEY: str = os.getenv("UPSTREAM_API_KEY", "")
MOCK_CRM_SECRET_KEY: str = os.getenv(
    "MOCK_CRM_SECRET_KEY", "demo-server-side-secret-do-not-expose"
)

# ---------------------------------------------------------------------------
# Policy file parsing
# ---------------------------------------------------------------------------

def _resolve_policy_path() -> Path:
    """Return absolute policy path, resolving relative paths from project root."""
    p = Path(POLICY_FILE_PATH)
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return p.resolve()


def _load_policy(path: Path) -> dict[str, Any]:
    """Load and validate policy.yaml, compiling forbidden_patterns.

    YAML's ``\\b`` is interpreted as the ASCII backspace character (0x08),
    but policy regex patterns intend the ``\\b`` word-boundary anchor.
    We sanitize any stray 0x08 bytes back to literal ``\\b`` before parsing.
    """
    if not path.is_file():
        raise FileNotFoundError(
            f"Policy file not found: {path}. "
            "AgentBreaker cannot start without a valid policy — fail-closed."
        )
    raw_bytes = path.read_bytes()
    # Replace literal backspace (from YAML interpreting \b) with \\b
    sanitized = raw_bytes.replace(b"\x08", b"\\b")
    raw: dict[str, Any] = yaml.safe_load(sanitized.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("policy.yaml must contain a YAML mapping at root level")
    return raw


_POLICY_PATH = _resolve_policy_path()
POLICY: dict[str, Any] = _load_policy(_POLICY_PATH)

# ---------------------------------------------------------------------------
# Derived / convenience accessors
# ---------------------------------------------------------------------------

# Breaker thresholds
BREAKER_CFG: dict[str, Any] = POLICY.get("breaker", {})
LOOP_WINDOW_SECONDS: int = int(BREAKER_CFG.get("loop_window_seconds", 60))
LOOP_REPEAT_THRESHOLD: int = int(BREAKER_CFG.get("loop_repeat_threshold", 3))
JACCARD_SIMILARITY_THRESHOLD: float = float(
    BREAKER_CFG.get("jaccard_similarity_threshold", 0.75)
)
HALF_OPEN_COOLDOWN_SECONDS: float = float(
    BREAKER_CFG.get("half_open_cooldown_seconds", 5)
)
HALF_OPEN_BUDGET_HAIRCUT: float = float(
    BREAKER_CFG.get("half_open_budget_haircut", 0.50)
)
MILESTONE_VELOCITY_MULTIPLIER: float = float(
    BREAKER_CFG.get("milestone_velocity_multiplier", 3.0)
)

# RBAC roles mapping
RBAC_ROLES: dict[str, dict[str, Any]] = POLICY.get("rbac_roles", {})

# Pre-compiled forbidden regexes (fail-closed: if any regex is invalid, raise at startup)
_raw_patterns: list[str] = POLICY.get("forbidden_patterns", [])
FORBIDDEN_REGEXES: list[re.Pattern[str]] = [re.compile(p) for p in _raw_patterns]

# Allowed email domains (for send_email enforcement)
ALLOWED_EMAIL_DOMAINS: list[str] = POLICY.get("allowed_email_domains", [])
