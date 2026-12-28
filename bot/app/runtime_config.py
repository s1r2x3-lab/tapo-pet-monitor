"""可在 Telegram 即時修改並持久化保存的執行期設定模組。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)


@dataclass
class RuntimeConfig:
    """支援在 Telegram 內動態調整的設定狀態（覆寫 .env 預設值並存入 JSON）。"""

    allowed_chat_ids: set[int] = field(default_factory=set)
    pet_labels: set[str] = field(default_factory=lambda: {"cat", "dog"})
    min_confidence: float = 0.60
    watch_zones: set[str] = field(default_factory=set)
    zone_display_names: dict[str, str] = field(default_factory=dict)
    label_display_names: dict[str, str] = field(default_factory=dict)
    notify_cooldown_seconds: int = 60
    auto_send_clip: bool = True
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_filter_false_positives: bool = True
    daily_report_time: str = ""  # 例如 "21:00"，空字串代表關閉

    def display_label(self, label: str) -> str:
        key = label.strip().lower()
        return self.label_display_names.get(key, label)

    def display_zone(self, zone: str) -> str:
        key = zone.strip().lower()
        return self.zone_display_names.get(key, zone)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed_chat_ids": sorted(self.allowed_chat_ids),
            "pet_labels": sorted(self.pet_labels),
            "min_confidence": self.min_confidence,
            "watch_zones": sorted(self.watch_zones),
            "zone_display_names": dict(self.zone_display_names),
            "label_display_names": dict(self.label_display_names),
            "notify_cooldown_seconds": self.notify_cooldown_seconds,
            "auto_send_clip": self.auto_send_clip,
            "gemini_api_key": self.gemini_api_key,
            "gemini_model": self.gemini_model,
            "gemini_filter_false_positives": self.gemini_filter_false_positives,
            "daily_report_time": self.daily_report_time,
        }


class RuntimeConfigStore:
    """將 Telegram 內修改的設定以原子寫入方式保存在 /app/data/runtime_settings.json。"""

    def __init__(self, base_settings: Settings, store_path: str | None = None) -> None:
        self.base_settings = base_settings
        if store_path is not None:
            self.store_path = Path(store_path)
        elif base_settings.db_path == ":memory:":
            self.store_path = None  # type: ignore[assignment]
        else:
            self.store_path = Path(base_settings.db_path).parent / "runtime_settings.json"

        self.config = RuntimeConfig(
            allowed_chat_ids=set(base_settings.allowed_chat_ids),
            pet_labels=set(base_settings.pet_labels),
            min_confidence=base_settings.min_confidence,
            watch_zones=set(base_settings.watch_zones),
            zone_display_names=dict(base_settings.zone_display_names),
            label_display_names=dict(base_settings.label_display_names),
            notify_cooldown_seconds=base_settings.notify_cooldown_seconds,
            auto_send_clip=base_settings.auto_send_clip,
            gemini_api_key=base_settings.gemini_api_key,
            gemini_model=base_settings.gemini_model,
            gemini_filter_false_positives=base_settings.gemini_filter_false_positives,
            daily_report_time=base_settings.daily_report_time,
        )
        self._load()

    def _load(self) -> None:
        if self.store_path is None or not self.store_path.exists():
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("讀取 runtime_settings.json 失敗，改用 .env 預設值：%s", exc)
            return

        if "allowed_chat_ids" in raw:
            ids = {int(x) for x in raw["allowed_chat_ids"]}
            ids.add(self.base_settings.telegram_chat_id)
            self.config.allowed_chat_ids = ids
        if "pet_labels" in raw and isinstance(raw["pet_labels"], list):
            parsed_labels = {str(x).strip().lower() for x in raw["pet_labels"] if str(x).strip()}
            if parsed_labels:
                self.config.pet_labels = parsed_labels
        if "min_confidence" in raw:
            self.config.min_confidence = max(0.3, min(0.95, float(raw["min_confidence"])))
        if "watch_zones" in raw and isinstance(raw["watch_zones"], list):
            self.config.watch_zones = {
                str(x).strip().lower() for x in raw["watch_zones"] if str(x).strip()
            }
        if "zone_display_names" in raw and isinstance(raw["zone_display_names"], dict):
            self.config.zone_display_names.update(
                {str(k).strip().lower(): str(v).strip() for k, v in raw["zone_display_names"].items() if k and v}
            )
        if "label_display_names" in raw and isinstance(raw["label_display_names"], dict):
            self.config.label_display_names.update(
                {str(k).strip().lower(): str(v).strip() for k, v in raw["label_display_names"].items() if k and v}
            )
        if "notify_cooldown_seconds" in raw:
            self.config.notify_cooldown_seconds = max(5, min(3600, int(raw["notify_cooldown_seconds"])))
        if "auto_send_clip" in raw:
            self.config.auto_send_clip = bool(raw["auto_send_clip"])
        if "gemini_api_key" in raw:
            self.config.gemini_api_key = str(raw["gemini_api_key"]).strip()
        if "gemini_model" in raw and str(raw["gemini_model"]).strip():
            self.config.gemini_model = str(raw["gemini_model"]).strip()
        if "gemini_filter_false_positives" in raw:
            self.config.gemini_filter_false_positives = bool(raw["gemini_filter_false_positives"])
        if "daily_report_time" in raw:
            self.config.daily_report_time = str(raw["daily_report_time"]).strip()

    def save(self) -> None:
        if self.store_path is None:
            return
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.store_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.store_path)

    def add_member(self, chat_id: int) -> bool:
        if chat_id in self.config.allowed_chat_ids:
            return False
        self.config.allowed_chat_ids.add(chat_id)
        self.save()
        return True

    def remove_member(self, chat_id: int) -> bool:
        if chat_id == self.base_settings.telegram_chat_id:
            return False
        if chat_id not in self.config.allowed_chat_ids:
            return False
        self.config.allowed_chat_ids.remove(chat_id)
        self.save()
        return True

    def toggle_pet_label(self, label: str) -> bool:
        key = label.strip().lower()
        if key in self.config.pet_labels:
            if len(self.config.pet_labels) <= 1:
                return False  # 至少保留一種寵物標籤
            self.config.pet_labels.remove(key)
        else:
            self.config.pet_labels.add(key)
        self.save()
        return True

    def toggle_watch_zone(self, zone: str) -> None:
        key = zone.strip().lower()
        if key == "_all_":
            self.config.watch_zones.clear()
        elif key in self.config.watch_zones:
            self.config.watch_zones.remove(key)
        else:
            self.config.watch_zones.add(key)
        self.save()

    def set_zone_display_name(self, zone_key: str, display_name: str) -> None:
        self.config.zone_display_names[zone_key.strip().lower()] = display_name.strip()
        self.save()

    def set_cooldown(self, seconds: int) -> None:
        self.config.notify_cooldown_seconds = max(5, min(3600, int(seconds)))
        self.save()

    def set_min_confidence(self, value: float) -> None:
        self.config.min_confidence = max(0.3, min(0.95, round(float(value), 2)))
        self.save()

    def toggle_auto_send_clip(self) -> bool:
        self.config.auto_send_clip = not self.config.auto_send_clip
        self.save()
        return self.config.auto_send_clip

    def toggle_gemini_filter(self) -> bool:
        self.config.gemini_filter_false_positives = not self.config.gemini_filter_false_positives
        self.save()
        return self.config.gemini_filter_false_positives

    def set_gemini_api_key(self, api_key: str) -> None:
        self.config.gemini_api_key = api_key.strip()
        self.save()

    def set_daily_report_time(self, hhmm: str) -> None:
        self.config.daily_report_time = hhmm.strip()
        self.save()
