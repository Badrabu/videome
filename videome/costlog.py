"""Append-only log of OpenRouter generations and their cost."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from videome.settings import PROJECT_ROOT

DEFAULT_LOG_PATH = PROJECT_ROOT / "logs" / "generations.jsonl"


def log_generation(record: dict, path: Path | None = None) -> Path:
    log_path = Path(path) if path else DEFAULT_LOG_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)

    entry = {
        "logged_at": datetime.now(timezone.utc).isoformat(),
        **record,
    }
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=True) + "\n")
    return log_path
