"""環境變數設定載入與解析。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_tz(tz_name: str) -> tzinfo:
    """載入 IANA 時區；若精簡環境未安裝 tzdata，則安全退回對應偏移量或 UTC+8。"""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in {"Asia/Taipei", "Asia/Hong_Kong", "Asia/Shanghai", "Asia/Singapore"}:
            return timezone(timedelta(hours=8))
        return timezone.utc


def _parse_csv_set(raw: str) -> set[str]:
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _parse_csv_ints(raw: str) -> set[int]:
    result: set[int] = set()
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned:
            result.add(int(cleaned))
    return result


def _parse_kv_map(raw: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for pair in raw.split(","):
        if ":" not in pair:
            continue
        key, value = pair.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key and value:
            mapping[key] = value
    return mapping


def _parse_bool(raw: str, default: bool = True) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    return cleaned in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_chat_id: int
    allowed_chat_ids: set[int]
    mqtt_host: str = "mosquitto"
    mqtt_port: int = 1883
    mqtt_topic: str = "frigate/events"
    frigate_url: str = "http://frigate:5000"
    frigate_public_url: str = ""
    default_camera: str = "living_room_cam"
    pet_labels: set[str] = field(default_factory=lambda: {"cat", "dog"})
    min_confidence: float = 0.60
    watch_zones: set[str] = field(default_factory=set)
    zone_display_names: dict[str, str] = field(default_factory=dict)
    label_display_names: dict[str, str] = field(default_factory=dict)
    notify_cooldown_seconds: int = 60
    auto_send_clip: bool = True
    min_clip_duration_seconds: float = 2.0
    clip_fetch_delay_seconds: float = 4.0
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_filter_false_positives: bool = True
    daily_report_time: str = ""
    github_repo: str = "s1r2x3-lab/tapo-pet-monitor"
    github_branch: str = "main"
    github_token: str = ""
    db_path: str = "/app/data/pet_events.db"
    tz: str = "Asia/Taipei"
    log_level: str = "INFO"

    def display_label(self, label: str) -> str:
        key = label.strip().lower()
        return self.label_display_names.get(key, label)

    def display_zone(self, zone: str) -> str:
        key = zone.strip().lower()
        return self.zone_display_names.get(key, zone)

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("缺少必要環境變數 TELEGRAM_BOT_TOKEN，請檢查 .env 設定。")

        primary_chat_raw = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not primary_chat_raw:
            raise ValueError("缺少必要環境變數 TELEGRAM_CHAT_ID，請檢查 .env 設定。")
        primary_chat_id = int(primary_chat_raw)

        allowed = _parse_csv_ints(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
        allowed.add(primary_chat_id)

        return cls(
            telegram_bot_token=token,
            telegram_chat_id=primary_chat_id,
            allowed_chat_ids=allowed,
            mqtt_host=os.getenv("MQTT_HOST", "mosquitto").strip(),
            mqtt_port=int(os.getenv("MQTT_PORT", "1883")),
            mqtt_topic=os.getenv("MQTT_TOPIC", "frigate/events").strip(),
            frigate_url=os.getenv("FRIGATE_URL", "http://frigate:5000").rstrip("/"),
            frigate_public_url=os.getenv("FRIGATE_PUBLIC_URL", "").rstrip("/"),
            default_camera=os.getenv("DEFAULT_CAMERA", "living_room_cam").strip(),
            pet_labels=_parse_csv_set(os.getenv("PET_LABELS", "cat,dog")),
            min_confidence=float(os.getenv("MIN_CONFIDENCE", "0.60")),
            watch_zones=_parse_csv_set(os.getenv("WATCH_ZONES", "")),
            zone_display_names=_parse_kv_map(
                os.getenv(
                    "ZONE_DISPLAY_NAMES",
                    "litter_box:貓砂盆,food_bowl:飯碗區,sofa:沙發區,water_fountain:飲水機",
                )
            ),
            label_display_names=_parse_kv_map(
                os.getenv("LABEL_DISPLAY_NAMES", "cat:貓咪,dog:狗狗,bird:鳥寶")
            ),
            notify_cooldown_seconds=int(os.getenv("NOTIFY_COOLDOWN_SECONDS", "60")),
            auto_send_clip=_parse_bool(os.getenv("AUTO_SEND_CLIP", "true"), True),
            min_clip_duration_seconds=float(
                os.getenv("MIN_CLIP_DURATION_SECONDS", "2")
            ),
            clip_fetch_delay_seconds=float(os.getenv("CLIP_FETCH_DELAY_SECONDS", "4")),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash",
            gemini_filter_false_positives=_parse_bool(
                os.getenv("GEMINI_FILTER_FALSE_POSITIVES", "true"), True
            ),
            daily_report_time=os.getenv("DAILY_REPORT_TIME", "").strip(),
            github_repo=os.getenv("GITHUB_REPO", "s1r2x3-lab/tapo-pet-monitor").strip(),
            github_branch=os.getenv("GITHUB_BRANCH", "main").strip() or "main",
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            db_path=os.getenv("DB_PATH", "/app/data/pet_events.db").strip(),
            tz=os.getenv("TZ", "Asia/Taipei").strip(),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )
