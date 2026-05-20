from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = Path(__file__).parent / ".env"


def _reload() -> None:
    """Load (or reload) the .env file into os.environ."""
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_FILE, override=True)
    except Exception:
        pass


# Load on import
_reload()


def get_config() -> dict:
    """Return full config dict, re-reading .env every call."""
    _reload()
    return {
        "moodle_url":               os.getenv("MOODLE_URL", ""),
        "moodle_username":          os.getenv("MOODLE_USERNAME", ""),
        "moodle_password":          os.getenv("MOODLE_PASSWORD", ""),
        "google_email":             os.getenv("GOOGLE_EMAIL", ""),
        "google_password":          os.getenv("GOOGLE_PASSWORD", ""),
        "save_path":                os.getenv("SAVE_PATH",
                                              str(Path.home() / "Downloads" / "MoodleFiles")),
        "max_concurrent_downloads": int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3")),
    }


def save_config(data: dict) -> None:
    """
    Write key=value pairs to .env.
    Keys must be passed in UPPER_SNAKE_CASE (the .env variable names).
    """
    try:
        from dotenv import set_key
        for key, value in data.items():
            set_key(str(ENV_FILE), key.upper(), str(value), quote_mode="never")
    except Exception:
        _write_manual(data)
    _reload()


def _write_manual(data: dict) -> None:
    """Fallback .env writer when python-dotenv set_key is not available."""
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

    updated = {k.upper(): str(v) for k, v in data.items()}
    new_lines: list[str] = []
    written: set[str] = set()

    for line in lines:
        key = line.split("=")[0].strip()
        if key in updated:
            new_lines.append(f"{key}={updated[key]}")
            written.add(key)
        else:
            new_lines.append(line)

    for k, v in updated.items():
        if k not in written:
            new_lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def has_credentials() -> bool:
    """True only when all credentials needed for silent auto-login are present."""
    cfg = get_config()
    return all([
        cfg["moodle_url"],
        cfg["moodle_username"],
        cfg["moodle_password"],
        cfg["google_email"],
        cfg["google_password"],
    ])
