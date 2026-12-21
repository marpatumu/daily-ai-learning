"""Configuration loader and runtime path isolation."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
OUTPUT_DIR = PROJECT_ROOT / "output"
RUNTIME_DIR = PROJECT_ROOT / "runtime"
LOGS_DIR = PROJECT_ROOT / "logs"
STATE_DIR = PROJECT_ROOT / "state"
TEMPLATES_DIR = PROJECT_ROOT / "templates"


def load_dotenv(env_path: Path | None = None) -> None:
    """Load simple KEY=VALUE lines from .env without overriding existing env vars."""
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def ensure_runtime_dirs() -> dict[str, Path]:
    """Ensure local runtime directories exist inside the project root (D: on Windows)."""
    dirs = {
        "data": DATA_DIR,
        "articles": DATA_DIR / "articles",
        "output": OUTPUT_DIR,
        "temp": RUNTIME_DIR / "temp",
        "cache": RUNTIME_DIR / "cache",
        "chrome_profile": RUNTIME_DIR / "chrome-profile",
        "logs": LOGS_DIR,
        "state": STATE_DIR,
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a child-process environment redirecting TEMP/TMP into project runtime/temp."""
    dirs = ensure_runtime_dirs()
    env = dict(os.environ)
    temp_str = str(dirs["temp"])
    env["TEMP"] = temp_str
    env["TMP"] = temp_str
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def load_json_config(filename: str) -> dict[str, Any]:
    path = CONFIG_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))


def load_all_configs() -> dict[str, Any]:
    load_dotenv()
    ensure_runtime_dirs()
    return {
        "sources": load_json_config("sources.json"),
        "preferences": load_json_config("preferences.json"),
        "glossary": load_json_config("glossary.json"),
    }
