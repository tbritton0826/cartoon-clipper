from __future__ import annotations

import argparse
import json
import re
import uuid
from pathlib import Path
from typing import Any


OPENING_MODES = {"automatic", "manual", "disabled"}
CREDITS_MODES = {"automatic", "manual_start", "final_duration", "disabled"}
OVERRIDE_OPENING_MODES = OPENING_MODES | {"inherit"}
OVERRIDE_CREDITS_MODES = CREDITS_MODES | {"inherit"}

DEFAULT_PROFILE_DATA: dict[str, object] = {
    "version": 1,
    "profiles": [
        {
            "id": "chalkzone-sample",
            "enabled": True,
            "name": "ChalkZone",
            "series_match": "ChalkZone",
            "opening": {"mode": "manual", "start": 0.0, "end": 45.0},
            "credits": {"mode": "automatic", "start": None, "final_duration": None},
            "episode_overrides": [],
        }
    ],
}


def _clean_text(value: object, field: str, *, required: bool = False, limit: int = 160) -> str:
    text = re.sub(r"[\x00-\x1f]+", " ", str(value or "")).strip()
    if required and not text:
        raise ValueError(f"{field} is required.")
    return text[:limit]


def _number(value: object, field: str, *, required: bool = False) -> float | None:
    if value in {None, ""}:
        if required:
            raise ValueError(f"{field} is required.")
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be a number of seconds.") from error
    if number < 0 or number > 86400:
        raise ValueError(f"{field} must be between 0 and 86400 seconds.")
    return round(number, 3)


def _normalize_opening(raw: object, *, override: bool = False) -> dict[str, object]:
    values = raw if isinstance(raw, dict) else {}
    allowed = OVERRIDE_OPENING_MODES if override else OPENING_MODES
    default_mode = "inherit" if override else "automatic"
    mode = str(values.get("mode", default_mode)).strip().lower()
    if mode not in allowed:
        raise ValueError(f"Invalid opening mode: {mode or '(empty)' }.")
    start = _number(values.get("start"), "Opening start", required=mode == "manual")
    end = _number(values.get("end"), "Opening end", required=mode == "manual")
    if mode == "manual" and (start is None or end is None or end <= start):
        raise ValueError("Opening end must be later than opening start.")
    if mode != "manual":
        start = None
        end = None
    return {"mode": mode, "start": start, "end": end}


def _normalize_credits(raw: object, *, override: bool = False) -> dict[str, object]:
    values = raw if isinstance(raw, dict) else {}
    allowed = OVERRIDE_CREDITS_MODES if override else CREDITS_MODES
    default_mode = "inherit" if override else "automatic"
    mode = str(values.get("mode", default_mode)).strip().lower()
    if mode not in allowed:
        raise ValueError(f"Invalid ending-credits mode: {mode or '(empty)'}.")
    start = _number(values.get("start"), "Credits start", required=mode == "manual_start")
    final_duration = _number(
        values.get("final_duration"),
        "Final credits duration",
        required=mode == "final_duration",
    )
    if mode == "manual_start" and (start is None or start <= 0):
        raise ValueError("Manual credits start must be greater than zero.")
    if mode == "final_duration" and (final_duration is None or final_duration <= 0):
        raise ValueError("Final credits duration must be greater than zero.")
    if mode != "manual_start":
        start = None
    if mode != "final_duration":
        final_duration = None
    return {"mode": mode, "start": start, "final_duration": final_duration}


def normalize_profiles(raw: object) -> dict[str, object]:
    values = raw if isinstance(raw, dict) else {}
    raw_profiles = values.get("profiles", [])
    if not isinstance(raw_profiles, list):
        raise ValueError("Profiles must be a list.")
    if len(raw_profiles) > 100:
        raise ValueError("No more than 100 trimming profiles are allowed.")

    profiles: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for index, raw_profile in enumerate(raw_profiles, start=1):
        if not isinstance(raw_profile, dict):
            raise ValueError(f"Profile {index} must be an object.")
        name = _clean_text(raw_profile.get("name"), f"Profile {index} name", required=True)
        series_match = _clean_text(
            raw_profile.get("series_match"),
            f"Profile {index} series match",
            required=True,
        )
        profile_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw_profile.get("id", ""))).strip("-")
        if not profile_id or profile_id in seen_ids:
            profile_id = uuid.uuid4().hex
        seen_ids.add(profile_id)

        raw_overrides = raw_profile.get("episode_overrides", [])
        if not isinstance(raw_overrides, list):
            raise ValueError(f"Episode overrides for {name} must be a list.")
        if len(raw_overrides) > 200:
            raise ValueError(f"{name} has too many episode overrides.")
        overrides: list[dict[str, object]] = []
        for override_index, raw_override in enumerate(raw_overrides, start=1):
            if not isinstance(raw_override, dict):
                raise ValueError(f"Override {override_index} for {name} must be an object.")
            episode_match = _clean_text(
                raw_override.get("episode_match"),
                f"Override {override_index} episode match",
                required=True,
            )
            overrides.append(
                {
                    "episode_match": episode_match,
                    "opening": _normalize_opening(raw_override.get("opening"), override=True),
                    "credits": _normalize_credits(raw_override.get("credits"), override=True),
                }
            )

        profiles.append(
            {
                "id": profile_id,
                "enabled": bool(raw_profile.get("enabled", True)),
                "name": name,
                "series_match": series_match,
                "opening": _normalize_opening(raw_profile.get("opening")),
                "credits": _normalize_credits(raw_profile.get("credits")),
                "episode_overrides": overrides,
            }
        )
    return {"version": 1, "profiles": profiles}


def resolve_profile(profile_data: object, filename: str) -> dict[str, object] | None:
    normalized = normalize_profiles(profile_data)
    lowered = filename.casefold()
    candidates = [
        profile
        for profile in normalized["profiles"]
        if profile["enabled"] and str(profile["series_match"]).casefold() in lowered
    ]
    if not candidates:
        return None
    profile = max(candidates, key=lambda item: len(str(item["series_match"])))
    opening = dict(profile["opening"])
    credits = dict(profile["credits"])
    override_name = ""
    matching_overrides = [
        override
        for override in profile["episode_overrides"]
        if str(override["episode_match"]).casefold() in lowered
    ]
    if matching_overrides:
        override = max(matching_overrides, key=lambda item: len(str(item["episode_match"])))
        override_name = str(override["episode_match"])
        if override["opening"]["mode"] != "inherit":
            opening = dict(override["opening"])
        if override["credits"]["mode"] != "inherit":
            credits = dict(override["credits"])
    return {
        "profile_id": profile["id"],
        "profile_name": profile["name"],
        "series_match": profile["series_match"],
        "episode_override": override_name,
        "opening_mode": opening["mode"],
        "opening_start": opening["start"],
        "opening_end": opening["end"],
        "credits_mode": credits["mode"],
        "credits_start": credits["start"],
        "credits_final_duration": credits["final_duration"],
    }


def load_profiles(path: Path) -> dict[str, object]:
    if not path.exists():
        return normalize_profiles(DEFAULT_PROFILE_DATA)
    return normalize_profiles(json.loads(path.read_text(encoding="utf-8")))


def _format_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value).replace("\n", " ").replace("\r", " ")


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve a Cartoon Clipper trimming profile.")
    parser.add_argument("profile_file", type=Path)
    parser.add_argument("filename")
    arguments = parser.parse_args()
    resolved = resolve_profile(load_profiles(arguments.profile_file), arguments.filename)
    if resolved is None:
        return 0
    for key, value in resolved.items():
        print(f"{key}={_format_value(value)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
