from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv


@dataclass(frozen=True)
class AppConfig:
    yandex_token: str
    apple_bearer_token: str
    apple_media_user_token: str
    apple_storefront: str | None
    match_threshold: float
    db_path: Path
    reports_dir: Path


def _clean_token(value: str | None) -> str:
    if not value:
        return ""
    cleaned = value.strip().strip('"').strip("'")
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def load_config(env_path: Path | None = None) -> AppConfig:
    base_dir = Path(__file__).resolve().parent.parent
    dotenv_file = env_path or (base_dir / ".env")
    if dotenv_file.exists():
        load_dotenv(dotenv_file, override=True)
    else:
        load_dotenv(override=True)

    yandex_token = _clean_token(os.getenv("YANDEX_MUSIC_TOKEN"))
    apple_bearer = _clean_token(os.getenv("APPLE_BEARER_TOKEN"))
    apple_user = _clean_token(os.getenv("APPLE_MEDIA_USER_TOKEN"))
    storefront_raw = _clean_token(os.getenv("APPLE_STOREFRONT"))
    storefront = storefront_raw.lower() if storefront_raw else None

    threshold_raw = os.getenv("MATCH_THRESHOLD", "75").strip()
    try:
        match_threshold = float(threshold_raw)
    except ValueError:
        match_threshold = 75.0

    reports_dir = base_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    return AppConfig(
        yandex_token=yandex_token,
        apple_bearer_token=apple_bearer,
        apple_media_user_token=apple_user,
        apple_storefront=storefront,
        match_threshold=match_threshold,
        db_path=base_dir / "migration_state.db",
        reports_dir=reports_dir,
    )

