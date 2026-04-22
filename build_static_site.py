from __future__ import annotations

import json
import os
from pathlib import Path

from magyarkozlony_ai import (
    DEFAULT_MODEL,
    build_dashboard_runtime_args,
    ensure_dirs,
    get_dashboard_payload,
    render_dashboard_html_modern,
)


ROOT_DIR = Path(__file__).resolve().parent
SITE_DIR = ROOT_DIR / "site"


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def repair_mojibake_text(text: str) -> str:
    try:
        repaired = text.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return text
    return repaired if repaired.count("\ufffd") <= text.count("\ufffd") else text


def main() -> None:
    ensure_dirs()
    SITE_DIR.mkdir(parents=True, exist_ok=True)

    args = build_dashboard_runtime_args(
        days_back=env_int("DAYS_BACK", 10),
        days_forward=env_int("DAYS_FORWARD", 1),
        feed_limit=env_int("FEED_LIMIT", 40),
        max_acts=env_int("MAX_ACTS", 5),
        no_ai=env_bool("NO_AI", True),
        model=os.getenv("OPENAI_MODEL", DEFAULT_MODEL),
        redownload=env_bool("REDOWNLOAD", False),
        cache_seconds=0,
        auto_refresh_seconds=env_int("AUTO_REFRESH_SECONDS", 1800),
    )

    payload = get_dashboard_payload(args, force_refresh=True)
    html = repair_mojibake_text(render_dashboard_html_modern(payload, args.auto_refresh_seconds))
    payload_json = repair_mojibake_text(json.dumps(payload, ensure_ascii=False, indent=2))

    (SITE_DIR / "index.html").write_text(html, encoding="utf-8")
    (SITE_DIR / "dashboard.json").write_text(payload_json, encoding="utf-8")
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")


if __name__ == "__main__":
    main()
