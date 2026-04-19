from __future__ import annotations

import os
from typing import Any

from flask import Flask, Response, jsonify, request

from magyarkozlony_ai import (
    DEFAULT_MODEL,
    build_dashboard_runtime_args,
    ensure_dirs,
    get_dashboard_payload,
    render_dashboard_html_modern,
)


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


def build_runtime_args() -> Any:
    return build_dashboard_runtime_args(
        days_back=env_int("DAYS_BACK", 10),
        days_forward=env_int("DAYS_FORWARD", 1),
        feed_limit=env_int("FEED_LIMIT", 40),
        max_acts=env_int("MAX_ACTS", 5),
        no_ai=env_bool("NO_AI", False),
        model=os.getenv("OPENAI_MODEL", DEFAULT_MODEL),
        redownload=env_bool("REDOWNLOAD", False),
        cache_seconds=env_int("CACHE_SECONDS", 600),
        auto_refresh_seconds=env_int("AUTO_REFRESH_SECONDS", 300),
    )


def create_app() -> Flask:
    ensure_dirs()
    app = Flask(__name__)

    @app.get("/")
    def index() -> Response:
        args = build_runtime_args()
        payload = get_dashboard_payload(args, force_refresh="refresh" in request.args)
        html = render_dashboard_html_modern(payload, args.auto_refresh_seconds)
        return Response(html, mimetype="text/html; charset=utf-8")

    @app.get("/healthz")
    def healthz() -> Response:
        return jsonify({"ok": True})

    @app.get("/api/dashboard")
    def api_dashboard() -> Response:
        args = build_runtime_args()
        payload = get_dashboard_payload(args, force_refresh="refresh" in request.args)
        return jsonify(payload)

    return app


app = create_app()


if __name__ == "__main__":
    port = env_int("PORT", 8788)
    app.run(host="0.0.0.0", port=port, debug=False)
