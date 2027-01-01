"""nas-lite 環境變數與 Telegram 動態持久化設定（支援重啟不遺失）。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


def resolve_tz(tz_name: str) -> tzinfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in {"Asia/Taipei", "Asia/Hong_Kong", "Asia/Shanghai", "Asia/Singapore"}:
            return timezone(timedelta(hours=8))
        return timezone.utc


def _parse_bool(raw: str, default: bool = True) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    return val in {"1", "true", "yes", "on"}


def _parse_csv_ints(raw: str) -> set[int]:
    return {int(x.strip()) for x in raw.split(",") if x.strip()}


@dataclass
class ZoneRect:
    """正規化矩形監控區域（0.0 ~ 1.0，格式 x1,y1,x2,y2）。"""

    key: str
    name: str
    x1: float
    y1: float
    x2: float
    y2: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "x1": self.x1,
            "y1": self.y1,
            "x2": self.x2,
            "y2": self.y2,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ZoneRect":
        return cls(
            key=str(data["key"]).strip().lower(),
            name=str(data["name"]).strip(),
            x1=max(0.0, min(1.0, float(data["x1"]))),
            y1=max(0.0, min(1.0, float(data["y1"]))),
            x2=max(0.0, min(1.0, float(data["x2"]))),
            y2=max(0.0, min(1.0, float(data["y2"]))),
        )


@dataclass(frozen=True)
class BaseSettings:
    tapo_ip: str
    tapo_user: str
    tapo_password: str
    tapo_rtsp_port: int = 554
    tapo_onvif_port: int = 2020
    telegram_bot_token: str = ""
    telegram_chat_id: int = 0
    allowed_chat_ids: set[int] = field(default_factory=set)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    clips_dir: str = "/share/PetMonitor/clips"
    data_dir: str = "/share/PetMonitor/data"
    retention_days: int = 14
    github_repo: str = "s1r2x3-lab/tapo-pet-monitor"
    github_branch: str = "main"
    github_token: str = ""
    tz: str = "Asia/Taipei"
    log_level: str = "INFO"

    def rtsp_url(self, stream: str = "stream1") -> str:
        user = quote(self.tapo_user, safe="")
        pwd = quote(self.tapo_password, safe="")
        return f"rtsp://{user}:{pwd}@{self.tapo_ip}:{self.tapo_rtsp_port}/{stream}"

    @classmethod
    def from_env(cls) -> "BaseSettings":
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("缺少 TELEGRAM_BOT_TOKEN，請檢查 .env 設定。")
        chat_raw = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not chat_raw:
            raise ValueError("缺少 TELEGRAM_CHAT_ID，請檢查 .env 設定。")
        primary_id = int(chat_raw)
        allowed = _parse_csv_ints(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
        allowed.add(primary_id)

        tapo_ip = os.getenv("TAPO_IP", os.getenv("FRIGATE_TAPO_IP", "")).strip()
        tapo_user = os.getenv("TAPO_USER", os.getenv("FRIGATE_TAPO_USER", "")).strip()
        tapo_pass = os.getenv("TAPO_PASSWORD", os.getenv("FRIGATE_TAPO_PASSWORD", "")).strip()
        if not tapo_ip or not tapo_user or not tapo_pass:
            raise ValueError("缺少 TAPO_IP / TAPO_USER / TAPO_PASSWORD，請檢查 .env 設定。")

        return cls(
            tapo_ip=tapo_ip,
            tapo_user=tapo_user,
            tapo_password=tapo_pass,
            tapo_rtsp_port=int(os.getenv("TAPO_RTSP_PORT", "554")),
            tapo_onvif_port=int(os.getenv("TAPO_ONVIF_PORT", "2020")),
            telegram_bot_token=token,
            telegram_chat_id=primary_id,
            allowed_chat_ids=allowed,
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
            clips_dir=os.getenv("CLIPS_DIR", "./clips").strip(),
            data_dir=os.getenv("DATA_DIR", "./data").strip(),
            retention_days=int(os.getenv("RETENTION_DAYS", "14")),
            github_repo=os.getenv("GITHUB_REPO", "s1r2x3-lab/tapo-pet-monitor").strip(),
            github_branch=os.getenv("GITHUB_BRANCH", "main").strip() or "main",
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            tz=os.getenv("TZ", "Asia/Taipei").strip(),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )


@dataclass
class CameraEntry:
    """單台 Tapo 攝影機設定（user/password 留空時自動沿用主帳號密碼）。"""

    key: str
    name: str
    ip: str
    user: str = ""
    password: str = ""
    rtsp_port: int = 554
    onvif_port: int = 2020

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "ip": self.ip,
            "user": self.user,
            "password": self.password,
            "rtsp_port": self.rtsp_port,
            "onvif_port": self.onvif_port,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CameraEntry":
        return cls(
            key=str(data["key"]).strip().lower(),
            name=str(data.get("name") or data["key"]).strip(),
            ip=str(data["ip"]).strip(),
            user=str(data.get("user", "")).strip(),
            password=str(data.get("password", "")).strip(),
            rtsp_port=int(data.get("rtsp_port", 554)),
            onvif_port=int(data.get("onvif_port", 2020)),
        )


@dataclass
class LiteRuntimeConfig:
    """所有可在 Telegram 內點按鈕修改並持久化的設定。"""

    allowed_chat_ids: set[int] = field(default_factory=set)
    tapo_ip: str = ""
    cameras: dict[str, CameraEntry] = field(default_factory=dict)
    motion_threshold: float = 0.035  # 3.5% 像素變化觸發（越低越靈敏）
    cooldown_seconds: int = 20
    auto_record_clip: bool = True
    clip_duration_seconds: int = 12
    gemini_api_key: str = ""
    gemini_model: str = ""
    gemini_filter_pets_only: bool = True
    ignore_when_person_present: bool = True
    burst_analysis_enabled: bool = True
    checkin_interval_minutes: int = 10
    out_of_view_alert_minutes: int = 60
    checkin_send_periodic_photo: bool = False
    daily_report_time: str = "21:00"
    pet_profiles: dict[str, str] = field(default_factory=dict)
    pet_ref_photos: dict[str, str] = field(default_factory=dict)
    zones: dict[str, ZoneRect] = field(default_factory=dict)
    watch_zones: set[str] = field(default_factory=set)  # 空集合代表全畫面偵測
    presence_mode: str = "away"  # "away" 外出警戒 / "home" 在家模式
    bark_detect_enabled: bool = False
    bark_db_threshold: float = -22.0  # -28 靈敏 / -22 標準 / -16 嚴格
    bark_sustained_seconds: int = 8
    danger_cameras: set[str] = field(default_factory=set)
    danger_zones: set[str] = field(default_factory=set)
    daily_highlight_enabled: bool = True
    offline_alert_minutes: int = 3  # 0 代表關閉鏡頭斷線告警
    daily_ai_limit: int = 200  # 每日背景 AI 呼叫上限防爆鎖（0 = 不限）
    ai_usage_date: str = ""
    ai_usage_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed_chat_ids": sorted(self.allowed_chat_ids),
            "tapo_ip": self.tapo_ip,
            "cameras": {k: v.to_dict() for k, v in self.cameras.items()},
            "motion_threshold": self.motion_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "auto_record_clip": self.auto_record_clip,
            "clip_duration_seconds": self.clip_duration_seconds,
            "gemini_api_key": self.gemini_api_key,
            "gemini_model": self.gemini_model,
            "gemini_filter_pets_only": self.gemini_filter_pets_only,
            "ignore_when_person_present": self.ignore_when_person_present,
            "burst_analysis_enabled": self.burst_analysis_enabled,
            "checkin_interval_minutes": self.checkin_interval_minutes,
            "out_of_view_alert_minutes": self.out_of_view_alert_minutes,
            "checkin_send_periodic_photo": self.checkin_send_periodic_photo,
            "daily_report_time": self.daily_report_time,
            "pet_profiles": dict(self.pet_profiles),
            "pet_ref_photos": dict(self.pet_ref_photos),
            "zones": {k: v.to_dict() for k, v in self.zones.items()},
            "watch_zones": sorted(self.watch_zones),
            "presence_mode": self.presence_mode,
            "bark_detect_enabled": self.bark_detect_enabled,
            "bark_db_threshold": self.bark_db_threshold,
            "bark_sustained_seconds": self.bark_sustained_seconds,
            "danger_cameras": sorted(self.danger_cameras),
            "danger_zones": sorted(self.danger_zones),
            "daily_highlight_enabled": self.daily_highlight_enabled,
            "offline_alert_minutes": self.offline_alert_minutes,
            "daily_ai_limit": self.daily_ai_limit,
            "ai_usage_date": self.ai_usage_date,
            "ai_usage_count": self.ai_usage_count,
        }


DEFAULT_PET_PROFILES: dict[str, str] = {
    "Natasha": "白色毛色的狗狗",
    "Wanda": "黃色或米黃色毛色的狗狗",
}

LEGACY_PET_NAME_MAP: dict[str, str] = {
    "白狗": "Natasha",
    "黃狗": "Wanda",
}


class LiteConfigStore:
    def __init__(self, base: BaseSettings, store_path: Path | None = None) -> None:
        self.base = base
        self.store_path = store_path or (Path(base.data_dir) / "lite_settings.json")
        self.config = LiteRuntimeConfig(
            allowed_chat_ids=set(base.allowed_chat_ids),
            tapo_ip=base.tapo_ip,
            cameras={
                "cam1": CameraEntry(
                    key="cam1",
                    name=os.getenv("TAPO_CAM_NAME", "客廳").strip() or "客廳",
                    ip=base.tapo_ip,
                    rtsp_port=base.tapo_rtsp_port,
                    onvif_port=base.tapo_onvif_port,
                )
            },
            motion_threshold=float(os.getenv("MOTION_THRESHOLD", "0.035")),
            cooldown_seconds=int(os.getenv("NOTIFY_COOLDOWN_SECONDS", "20")),
            auto_record_clip=_parse_bool(os.getenv("AUTO_RECORD_CLIP", "true"), True),
            clip_duration_seconds=int(os.getenv("CLIP_DURATION_SECONDS", "12")),
            gemini_api_key=base.gemini_api_key,
            gemini_model=base.gemini_model,
            gemini_filter_pets_only=_parse_bool(
                os.getenv("GEMINI_FILTER_PETS_ONLY", "true"), True
            ),
            ignore_when_person_present=_parse_bool(
                os.getenv("IGNORE_WHEN_PERSON_PRESENT", "true"), True
            ),
            checkin_interval_minutes=int(os.getenv("CHECKIN_INTERVAL_MINUTES", "10")),
            out_of_view_alert_minutes=int(os.getenv("OUT_OF_VIEW_ALERT_MINUTES", "60")),
            checkin_send_periodic_photo=_parse_bool(
                os.getenv("CHECKIN_SEND_PERIODIC_PHOTO", "false"), False
            ),
            daily_report_time=os.getenv("DAILY_REPORT_TIME", "21:00").strip(),
            pet_profiles=dict(DEFAULT_PET_PROFILES),
            pet_ref_photos={},
            zones={
                "left_area": ZoneRect("left_area", "畫面左側", 0.0, 0.0, 0.5, 1.0),
                "right_area": ZoneRect("right_area", "畫面右側", 0.5, 0.0, 1.0, 1.0),
            },
            watch_zones=set(),
        )
        self._load()

    def _load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("讀取 lite_settings.json 失敗：%s", exc)
            return

        migrated = False
        if "allowed_chat_ids" in raw:
            ids = {int(x) for x in raw["allowed_chat_ids"]}
            ids.add(self.base.telegram_chat_id)
            self.config.allowed_chat_ids = ids
        if "tapo_ip" in raw and str(raw["tapo_ip"]).strip():
            self.config.tapo_ip = str(raw["tapo_ip"]).strip()
        if "cameras" in raw and isinstance(raw["cameras"], dict):
            loaded_cams: dict[str, CameraEntry] = {}
            for _, v in raw["cameras"].items():
                if isinstance(v, dict) and v.get("key") and v.get("ip"):
                    ce = CameraEntry.from_dict(v)
                    loaded_cams[ce.key] = ce
            if loaded_cams:
                self.config.cameras = loaded_cams
        elif self.config.tapo_ip and "cam1" in self.config.cameras:
            self.config.cameras["cam1"].ip = self.config.tapo_ip
        if "motion_threshold" in raw:
            self.config.motion_threshold = max(0.005, min(0.30, float(raw["motion_threshold"])))
        if "cooldown_seconds" in raw:
            self.config.cooldown_seconds = max(5, min(3600, int(raw["cooldown_seconds"])))
        if "auto_record_clip" in raw:
            self.config.auto_record_clip = bool(raw["auto_record_clip"])
        if "clip_duration_seconds" in raw:
            self.config.clip_duration_seconds = max(5, min(30, int(raw["clip_duration_seconds"])))
        if "gemini_api_key" in raw:
            self.config.gemini_api_key = str(raw["gemini_api_key"]).strip()
        if "gemini_model" in raw and str(raw["gemini_model"]).strip():
            self.config.gemini_model = str(raw["gemini_model"]).strip()
        if "gemini_filter_pets_only" in raw:
            self.config.gemini_filter_pets_only = bool(raw["gemini_filter_pets_only"])
        if "ignore_when_person_present" in raw:
            self.config.ignore_when_person_present = bool(raw["ignore_when_person_present"])
        if "burst_analysis_enabled" in raw:
            self.config.burst_analysis_enabled = bool(raw["burst_analysis_enabled"])
        if "checkin_interval_minutes" in raw:
            self.config.checkin_interval_minutes = max(0, min(720, int(raw["checkin_interval_minutes"])))
        if "out_of_view_alert_minutes" in raw:
            self.config.out_of_view_alert_minutes = max(0, min(1440, int(raw["out_of_view_alert_minutes"])))
        if "checkin_send_periodic_photo" in raw:
            self.config.checkin_send_periodic_photo = bool(raw["checkin_send_periodic_photo"])
        if "daily_report_time" in raw:
            self.config.daily_report_time = str(raw["daily_report_time"]).strip()
        if "pet_profiles" in raw and isinstance(raw["pet_profiles"], dict):
            loaded_pets: dict[str, str] = {}
            for k, v in raw["pet_profiles"].items():
                key = str(k).strip()
                val = str(v).strip()
                if not key or not val:
                    continue
                if key in LEGACY_PET_NAME_MAP:
                    key = LEGACY_PET_NAME_MAP[key]
                    migrated = True
                loaded_pets[key] = val
            if loaded_pets:
                self.config.pet_profiles = loaded_pets
        if "pet_ref_photos" in raw and isinstance(raw["pet_ref_photos"], dict):
            loaded_refs: dict[str, str] = {}
            for k, v in raw["pet_ref_photos"].items():
                key = LEGACY_PET_NAME_MAP.get(str(k).strip(), str(k).strip())
                val = str(v).strip()
                if key and val:
                    loaded_refs[key] = val
            self.config.pet_ref_photos = loaded_refs
        if "zones" in raw and isinstance(raw["zones"], dict):
            loaded_zones = {}
            for k, v in raw["zones"].items():
                if isinstance(v, dict):
                    zr = ZoneRect.from_dict(v)
                    loaded_zones[zr.key] = zr
            if loaded_zones:
                self.config.zones = loaded_zones
        if "watch_zones" in raw and isinstance(raw["watch_zones"], list):
            self.config.watch_zones = {str(x).strip().lower() for x in raw["watch_zones"] if str(x).strip()}
        if "presence_mode" in raw and str(raw["presence_mode"]).strip() in {"away", "home"}:
            self.config.presence_mode = str(raw["presence_mode"]).strip()
        if "bark_detect_enabled" in raw:
            self.config.bark_detect_enabled = bool(raw["bark_detect_enabled"])
        if "bark_db_threshold" in raw:
            self.config.bark_db_threshold = max(-45.0, min(-5.0, float(raw["bark_db_threshold"])))
        if "bark_sustained_seconds" in raw:
            self.config.bark_sustained_seconds = max(2, min(60, int(raw["bark_sustained_seconds"])))
        if "danger_cameras" in raw and isinstance(raw["danger_cameras"], list):
            self.config.danger_cameras = {
                str(x).strip().lower() for x in raw["danger_cameras"] if str(x).strip()
            }
        if "danger_zones" in raw and isinstance(raw["danger_zones"], list):
            self.config.danger_zones = {
                str(x).strip().lower() for x in raw["danger_zones"] if str(x).strip()
            }
        if "daily_highlight_enabled" in raw:
            self.config.daily_highlight_enabled = bool(raw["daily_highlight_enabled"])
        if "offline_alert_minutes" in raw:
            self.config.offline_alert_minutes = max(0, min(60, int(raw["offline_alert_minutes"])))
        if "daily_ai_limit" in raw:
            self.config.daily_ai_limit = max(0, min(10000, int(raw["daily_ai_limit"])))
        if "ai_usage_date" in raw:
            self.config.ai_usage_date = str(raw["ai_usage_date"]).strip()
        if "ai_usage_count" in raw:
            self.config.ai_usage_count = max(0, int(raw["ai_usage_count"]))
        if migrated:
            self.save()

    def save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.store_path)

    def find_camera(self, query: str) -> CameraEntry | None:
        q = query.strip().lower()
        if not q:
            return None
        if q in self.config.cameras:
            return self.config.cameras[q]
        for cam in self.config.cameras.values():
            if cam.name.strip().lower() == q:
                return cam
        return None

    def upsert_camera(
        self,
        *,
        name: str,
        ip: str,
        key: str | None = None,
        user: str = "",
        password: str = "",
    ) -> CameraEntry:
        clean_name = name.strip()
        clean_ip = ip.strip()
        existing = self.find_camera(key or clean_name)
        if existing is not None:
            existing.name = clean_name or existing.name
            existing.ip = clean_ip
            if user:
                existing.user = user.strip()
            if password:
                existing.password = password.strip()
            if existing.key == "cam1":
                self.config.tapo_ip = clean_ip
            self.save()
            return existing

        idx = 1
        while f"cam{idx}" in self.config.cameras:
            idx += 1
        new_key = (key or f"cam{idx}").strip().lower()
        entry = CameraEntry(
            key=new_key,
            name=clean_name or new_key,
            ip=clean_ip,
            user=user.strip(),
            password=password.strip(),
            rtsp_port=self.base.tapo_rtsp_port,
            onvif_port=self.base.tapo_onvif_port,
        )
        self.config.cameras[new_key] = entry
        if new_key == "cam1":
            self.config.tapo_ip = clean_ip
        self.save()
        return entry

    def rename_camera(self, query: str, new_name: str) -> CameraEntry | None:
        cam = self.find_camera(query)
        if cam is None or not new_name.strip():
            return None
        cam.name = new_name.strip()
        self.save()
        return cam

    def remove_camera(self, query: str) -> CameraEntry | None:
        if len(self.config.cameras) <= 1:
            return None
        cam = self.find_camera(query)
        if cam is None:
            return None
        removed = self.config.cameras.pop(cam.key)
        self.config.danger_cameras.discard(cam.key)
        self.save()
        return removed

    def add_member(self, chat_id: int) -> bool:
        if chat_id in self.config.allowed_chat_ids:
            return False
        self.config.allowed_chat_ids.add(chat_id)
        self.save()
        return True

    def remove_member(self, chat_id: int) -> bool:
        if chat_id == self.base.telegram_chat_id or chat_id not in self.config.allowed_chat_ids:
            return False
        self.config.allowed_chat_ids.remove(chat_id)
        self.save()
        return True

    def upsert_zone(self, zone: ZoneRect) -> None:
        self.config.zones[zone.key] = zone
        self.save()

    def set_pet_profiles(self, profiles: dict[str, str]) -> None:
        self.config.pet_profiles = dict(profiles)
        self.save()

    def set_gemini_model(self, model: str) -> None:
        self.config.gemini_model = model.strip()
        self.save()

    def set_pet_ref_photo(self, pet_name: str, filename: str) -> None:
        self.config.pet_ref_photos[pet_name.strip()] = filename.strip()
        self.save()

    def clear_pet_ref_photos(self, pet_name: str | None = None) -> list[str]:
        removed: list[str] = []
        if pet_name is None:
            removed = list(self.config.pet_ref_photos.values())
            self.config.pet_ref_photos.clear()
        else:
            fn = self.config.pet_ref_photos.pop(pet_name.strip(), None)
            if fn:
                removed.append(fn)
        self.save()
        return removed

    def toggle_watch_zone(self, key: str) -> None:
        if key == "_all_":
            self.config.watch_zones.clear()
        elif key in self.config.watch_zones:
            self.config.watch_zones.remove(key)
        else:
            self.config.watch_zones.add(key)
        self.save()

    def set_presence_mode(self, mode: str) -> None:
        clean = mode.strip().lower()
        if clean in {"away", "home"}:
            self.config.presence_mode = clean
            self.save()

    def toggle_danger_camera(self, cam_key: str) -> bool:
        key = cam_key.strip().lower()
        if key in self.config.danger_cameras:
            self.config.danger_cameras.remove(key)
            enabled = False
        else:
            self.config.danger_cameras.add(key)
            enabled = True
        self.save()
        return enabled

    def toggle_danger_zone(self, zone_key: str) -> bool:
        key = zone_key.strip().lower()
        if key in self.config.danger_zones:
            self.config.danger_zones.remove(key)
            enabled = False
        else:
            self.config.danger_zones.add(key)
            enabled = True
        self.save()
        return enabled

    def set_daily_ai_limit(self, limit: int) -> None:
        self.config.daily_ai_limit = max(0, min(10000, int(limit)))
        self.save()

    def get_today_ai_usage(self, today_str: str) -> int:
        if self.config.ai_usage_date != today_str:
            return 0
        return self.config.ai_usage_count

    def increment_ai_usage(self, today_str: str) -> int:
        if self.config.ai_usage_date != today_str:
            self.config.ai_usage_date = today_str
            self.config.ai_usage_count = 1
        else:
            self.config.ai_usage_count += 1
        self.save()
        return self.config.ai_usage_count
