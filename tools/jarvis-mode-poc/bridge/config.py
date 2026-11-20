"""Settings come from environment variables, so nothing personal or secret lives in the code."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"


def load() -> dict:
    env = os.environ.get
    resource = env("JARVIS_VOICE_RESOURCE")
    if not resource:
        raise SystemExit("Set JARVIS_VOICE_RESOURCE to the name of your Azure AI Foundry resource.")
    return {
        "resource": resource,
        "tenant_id": env("JARVIS_TENANT_ID") or None,  # Entra ID through the az CLI; no API key
        "api_version": env("JARVIS_API_VERSION", "2026-04-10"),
        "model": env("JARVIS_MODEL", "gpt-realtime-2.1"),
        "voice": env("JARVIS_VOICE", "en-US-Ava:DragonHDLatestNeural"),
        "languages": [x.strip() for x in env("JARVIS_LANGUAGES", "en").split(",") if x.strip()],
        "transcription_model": env("JARVIS_TRANSCRIPTION_MODEL", "azure-speech"),
        "phrases": [x.strip() for x in env("JARVIS_PHRASES", "").split(",") if x.strip()],
        "silence_ms": int(env("JARVIS_SILENCE_MS", "650")),
        "public_port": int(env("JARVIS_PUBLIC_PORT", "8765")),
        "private_port": int(env("JARVIS_PRIVATE_PORT", "8766")),
        "data": Path(env("JARVIS_DATA_DIR") or ROOT / "data"),
    }


def shared_secret(data: Path) -> str:
    """Secret for the phone link, created on first run and kept out of the repo (data/ is ignored)."""
    data.mkdir(parents=True, exist_ok=True)
    path = data / "secret.txt"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()
