from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

from aiogram import Dispatcher
from aiogram.types import Update

from app.scheduled_tasks import build_assistant_runtime, build_media_runtime, build_runtime


def _read_text_file(path: str) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def _decode_update_payload(args: argparse.Namespace) -> dict[str, Any]:
    sources = [
        bool(str(args.update_json or "").strip()),
        bool(str(args.update_json_file or "").strip()),
        bool(str(args.update_b64 or "").strip()),
        bool(str(args.update_b64_file or "").strip()),
    ]
    if sum(1 for item in sources if item) != 1:
        raise ValueError(
            "Provide exactly one of --update-json, --update-json-file, --update-b64, or --update-b64-file."
        )

    if args.update_json:
        raw = str(args.update_json).strip()
    elif args.update_json_file:
        raw = _read_text_file(str(args.update_json_file))
    elif args.update_b64:
        raw = base64.b64decode(str(args.update_b64).strip()).decode("utf-8")
    else:
        raw = base64.b64decode(_read_text_file(str(args.update_b64_file))).decode("utf-8")

    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Telegram update payload must be a JSON object.")
    if set(payload) == {"jc_ads_ticket"} and args.bot == "main" and not args.validate_only:
        return payload
    if "update_id" not in payload:
        raise ValueError("Telegram update payload is missing update_id.")
    return payload


async def run_update(update_payload: dict[str, Any], *, validate_only: bool = False) -> int:
    return await run_update_for_bot(update_payload, bot_name="main", validate_only=validate_only)


async def run_update_for_bot(update_payload: dict[str, Any], *, bot_name: str, validate_only: bool = False) -> int:
    if validate_only:
        Update.model_validate(update_payload)
        print(f"Telegram update payload valid: {update_payload.get('update_id')}")
        return 0

    normalized_bot = str(bot_name or "main").strip().lower()
    if normalized_bot == "ads2":
        # ADS2 uses a separate Thai Duong shop. The legacy client reads the
        # generic THAI_DUONG_* names, so project the profile credentials before
        # building the runtime.
        for suffix in (
            "THAI_DUONG_API_BASE_URL",
            "THAI_DUONG_API_TOKEN",
            "THAI_DUONG_AUTH_REFRESH_TOKEN",
            "THAI_DUONG_AUTH_USERNAME",
            "THAI_DUONG_AUTH_EMAIL",
            "THAI_DUONG_AUTH_PASSWORD",
            "THAI_DUONG_CUSTOMER_CODE",
            "THAI_DUONG_AUTO_AUTH_ENABLED",
            "THAI_DUONG_AUTO_REFRESH_THRESHOLD_MINUTES",
            "THAI_DUONG_AUTO_AUTH_MIN_RETRY_SECONDS",
            "THAI_DUONG_AUTH_LOGIN_PATH",
            "THAI_DUONG_AUTH_REFRESH_PATH",
            "THAI_DUONG_AUTO_AUTH_STATE_PATH",
        ):
            profile_value = str(os.environ.get(f"ADS2_{suffix}", "") or "").strip()
            if profile_value:
                os.environ[suffix] = profile_value

    if normalized_bot == "bot3":
        runtime = build_assistant_runtime()
    elif normalized_bot == "main":
        runtime = build_runtime()
    elif normalized_bot == "ads2":
        runtime = build_runtime(profile="ads2")
    elif normalized_bot == "media":
        runtime = build_media_runtime()
    else:
        raise ValueError("--bot phai la main, ads2, bot3 hoac media")

    dispatcher = Dispatcher()
    dispatcher.include_router(runtime.bot.router)
    try:
        try:
            me = await runtime.telegram.get_me()
            runtime.bot._bot_username = str(getattr(me, "username", "") or "").strip().lstrip("@").lower()
        except Exception:  # noqa: BLE001
            runtime.bot.logger.warning("Khong lay duoc username bot khi xu ly webhook update.")

        update = Update.model_validate(update_payload, context={"bot": runtime.telegram})
        await dispatcher.feed_update(runtime.telegram, update)
        print(f"Telegram update processed: {update_payload.get('update_id')} bot={normalized_bot}")
        return 0
    finally:
        await runtime.telegram.session.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Process one Telegram webhook update.")
    parser.add_argument("--update-json", default="", help="Raw Telegram update JSON.")
    parser.add_argument("--update-json-file", default="", help="Path to Telegram update JSON.")
    parser.add_argument("--update-b64", default="", help="Base64-encoded Telegram update JSON.")
    parser.add_argument("--update-b64-file", default="", help="Path to base64-encoded Telegram update JSON.")
    parser.add_argument(
        "--bot",
        choices=["main", "ads2", "bot3", "media"],
        default="main",
        help="Bot router to process the update.",
    )
    parser.add_argument("--validate-only", action="store_true", help="Only validate update payload shape.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        payload = _decode_update_payload(args)
        if set(payload) == {"jc_ads_ticket"}:
            # Private, single-use companion job. Never construct a Telegram
            # user update or route it through the standard campaign planner.
            from app.jc_ads_bridge import run_ticket
            return run_ticket(payload["jc_ads_ticket"])
        return asyncio.run(
            run_update_for_bot(
                payload,
                bot_name=str(args.bot or "main"),
                validate_only=bool(args.validate_only),
            )
        )
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Telegram update failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
