"""Frigate MQTT 事件解析、區域過濾、通知防洗版與訊息組裝邏輯。"""

from __future__ import annotations

import html
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from app.config import Settings, resolve_tz
from app.runtime_config import RuntimeConfig, RuntimeConfigStore
from app.storage import EventStorage, StoredPetEvent


@dataclass(frozen=True)
class NotificationAction:
    kind: Literal["snapshot", "clip"]
    event_id: str
    camera: str
    label: str
    zones: list[str]
    new_zones: list[str]
    score: float
    start_time: float
    end_time: float | None
    caption_html: str


@dataclass
class _TrackedEventState:
    notified_snapshot: bool = False
    suppressed_by_ai: bool = False
    notified_zones: set[str] = field(default_factory=set)
    last_seen: float = 0.0


class PetEventProcessor:
    """處理 Frigate `frigate/events` payload 並決定是否推播截圖或短片。"""

    def __init__(
        self,
        settings: Settings,
        storage: EventStorage,
        clock: Any = time.time,
        runtime_store: RuntimeConfigStore | None = None,
    ) -> None:
        self.settings = settings
        self.runtime_store = runtime_store
        self.storage = storage
        self._clock = clock
        self._tz = resolve_tz(settings.tz)
        self._muted_until: float = 0.0
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._tracked_events: dict[str, _TrackedEventState] = {}

    @property
    def _cfg(self) -> RuntimeConfig | Settings:
        return self.runtime_store.config if self.runtime_store is not None else self.settings

    def mute(self, minutes: int) -> datetime:
        until_ts = self._clock() + max(1, minutes) * 60
        self._muted_until = until_ts
        return datetime.fromtimestamp(until_ts, tz=self._tz)

    def unmute(self) -> None:
        self._muted_until = 0.0

    def mark_ai_rejected(self, event_id: str) -> None:
        """若 Gemini Vision 判斷此事件非真實寵物，標記抑制後續短片推播。"""
        state = self._tracked_events.get(event_id)
        if state is not None:
            state.suppressed_by_ai = True

    def is_muted(self) -> bool:
        return self._clock() < self._muted_until

    def muted_until_datetime(self) -> datetime | None:
        if not self.is_muted():
            return None
        return datetime.fromtimestamp(self._muted_until, tz=self._tz)

    def process_payload(self, payload: dict[str, Any]) -> list[NotificationAction]:
        event_type = str(payload.get("type", "")).lower()
        after = payload.get("after") or payload.get("before")
        if not isinstance(after, dict):
            return []

        if after.get("false_positive"):
            return []

        label = str(after.get("label", "")).strip().lower()
        if label not in self._cfg.pet_labels:
            return []

        score = float(after.get("top_score") or after.get("score") or 0.0)
        if score < self._cfg.min_confidence:
            return []

        event_id = str(after.get("id", "")).strip()
        camera = str(after.get("camera", self.settings.default_camera)).strip()
        if not event_id:
            return []

        now = float(self._clock())
        start_time = float(after.get("start_time") or now)
        end_time_raw = after.get("end_time")
        end_time = float(end_time_raw) if end_time_raw is not None else None
        has_clip = bool(after.get("has_clip", False))

        raw_zones = after.get("entered_zones") or after.get("current_zones") or []
        zones = sorted({str(z).strip().lower() for z in raw_zones if str(z).strip()})

        # 不論是否靜音，都將合格的寵物事件寫入 SQLite，確保 /today 統計完整
        self.storage.upsert_event(
            event_id=event_id,
            camera=camera,
            label=label,
            zones=zones,
            top_score=score,
            start_time=start_time,
            end_time=end_time,
            has_clip=has_clip,
            updated_at=now,
        )

        self._cleanup_stale_states(now)

        # 若有設定 WATCH_ZONES，僅關注目標區域
        if self._cfg.watch_zones:
            relevant_zones = [z for z in zones if z in self._cfg.watch_zones]
            if not relevant_zones:
                return []
        else:
            relevant_zones = zones

        state = self._tracked_events.setdefault(event_id, _TrackedEventState(last_seen=now))
        state.last_seen = now

        actions: list[NotificationAction] = []

        if event_type in {"new", "update"}:
            if not self.is_muted():
                unnotified_zones = [z for z in relevant_zones if z not in state.notified_zones]
                should_notify = False

                if not state.notified_snapshot:
                    cooldown_key = (
                        camera,
                        label,
                        ",".join(relevant_zones) if relevant_zones else "_any_",
                    )
                    if self._check_and_set_cooldown(cooldown_key, now):
                        should_notify = True
                elif unnotified_zones:
                    # 同一事件中，寵物新進入了先前未通知過的區域
                    cooldown_key = (camera, label, ",".join(unnotified_zones))
                    if self._check_and_set_cooldown(cooldown_key, now):
                        should_notify = True

                if should_notify:
                    state.notified_snapshot = True
                    state.notified_zones.update(relevant_zones)
                    caption = self.format_snapshot_caption(
                        camera=camera,
                        label=label,
                        zones=relevant_zones,
                        new_zones=unnotified_zones,
                        score=score,
                        event_time=start_time,
                        event_id=event_id,
                    )
                    actions.append(
                        NotificationAction(
                            kind="snapshot",
                            event_id=event_id,
                            camera=camera,
                            label=label,
                            zones=relevant_zones,
                            new_zones=unnotified_zones,
                            score=score,
                            start_time=start_time,
                            end_time=end_time,
                            caption_html=caption,
                        )
                    )

        elif event_type == "end":
            final_end = end_time or now
            duration = max(0.0, final_end - start_time)
            if (
                not self.is_muted()
                and self._cfg.auto_send_clip
                and state.notified_snapshot
                and not state.suppressed_by_ai
                and has_clip
                and duration >= self.settings.min_clip_duration_seconds
            ):
                caption = self.format_clip_caption(
                    camera=camera,
                    label=label,
                    zones=relevant_zones,
                    start_time=start_time,
                    end_time=final_end,
                    event_id=event_id,
                )
                actions.append(
                    NotificationAction(
                        kind="clip",
                        event_id=event_id,
                        camera=camera,
                        label=label,
                        zones=relevant_zones,
                        new_zones=[],
                        score=score,
                        start_time=start_time,
                        end_time=final_end,
                        caption_html=caption,
                    )
                )
            self._tracked_events.pop(event_id, None)

        return actions

    def _check_and_set_cooldown(self, key: tuple[str, str, str], now: float) -> bool:
        last_sent = self._cooldowns.get(key)
        if last_sent is not None and (now - last_sent) < self._cfg.notify_cooldown_seconds:
            return False
        self._cooldowns[key] = now
        return True

    def _cleanup_stale_states(self, now: float) -> None:
        cutoff = now - 3600
        stale_ids = [eid for eid, st in self._tracked_events.items() if st.last_seen < cutoff]
        for eid in stale_ids:
            self._tracked_events.pop(eid, None)

    def format_snapshot_caption(
        self,
        *,
        camera: str,
        label: str,
        zones: list[str],
        new_zones: list[str],
        score: float,
        event_time: float,
        event_id: str,
    ) -> str:
        pet_name = html.escape(self._cfg.display_label(label))
        cam_name = html.escape(camera)
        time_str = datetime.fromtimestamp(event_time, tz=self._tz).strftime("%H:%M:%S")

        if new_zones:
            zone_names = "、".join(
                html.escape(self._cfg.display_zone(z)) for z in new_zones
            )
            title = f"🐾 <b>偵測到{pet_name}進入【{zone_names}】</b>"
        elif zones:
            zone_names = "、".join(
                html.escape(self._cfg.display_zone(z)) for z in zones
            )
            title = f"🐾 <b>偵測到{pet_name}出現在【{zone_names}】</b>"
        else:
            title = f"🐾 <b>偵測到{pet_name}出現！</b>"

        lines = [
            title,
            f"📷 鏡頭：<code>{cam_name}</code>",
            f"🕒 時間：{time_str}　🎯 信心度：{score * 100:.0f}%",
        ]
        if self.settings.frigate_public_url:
            review_url = html.escape(f"{self.settings.frigate_public_url}/#events?id={event_id}")
            lines.append(f'🔗 <a href="{review_url}">開啟 Frigate 網頁回放</a>')
        return "\n".join(lines)

    def format_clip_caption(
        self,
        *,
        camera: str,
        label: str,
        zones: list[str],
        start_time: float,
        end_time: float,
        event_id: str,
    ) -> str:
        pet_name = html.escape(self._cfg.display_label(label))
        cam_name = html.escape(camera)
        duration = max(1, int(round(end_time - start_time)))
        start_str = datetime.fromtimestamp(start_time, tz=self._tz).strftime("%H:%M:%S")
        zone_text = (
            "、".join(html.escape(self._cfg.display_zone(z)) for z in zones)
            if zones
            else "一般畫面"
        )
        lines = [
            f"🎬 <b>{pet_name}活動短片</b>（{zone_text}）",
            f"📷 鏡頭：<code>{cam_name}</code>",
            f"🕒 開始：{start_str}　⏱ 停留約 {duration} 秒",
        ]
        if self.settings.frigate_public_url:
            review_url = html.escape(f"{self.settings.frigate_public_url}/#events?id={event_id}")
            lines.append(f'🔗 <a href="{review_url}">開啟 Frigate 網頁回放</a>')
        return "\n".join(lines)

    def format_today_summary(self, events: list[StoredPetEvent], now: datetime | None = None) -> str:
        current = now.astimezone(self._tz) if now else datetime.now(self._tz)
        date_str = current.strftime("%Y-%m-%d")

        if not events:
            return f"📊 <b>今日寵物活動統計（{date_str}）</b>\n\n目前還沒有偵測到任何寵物活動紀錄。"

        label_counts: Counter[str] = Counter()
        zone_counts: Counter[str] = Counter()
        for ev in events:
            label_counts[self._cfg.display_label(ev.label)] += 1
            if ev.zones:
                for z in ev.zones:
                    zone_counts[self._cfg.display_zone(z)] += 1
            else:
                zone_counts["未劃分區域"] += 1

        lines = [
            f"📊 <b>今日寵物活動統計（{date_str}）</b>",
            f"總計偵測：<b>{len(events)}</b> 次",
            "",
            "<b>🐾 依寵物統計：</b>",
        ]
        for name, count in label_counts.most_common():
            lines.append(f"• {html.escape(name)}：{count} 次")

        lines.append("")
        lines.append("<b>📍 依區域統計：</b>")
        for z_name, count in zone_counts.most_common():
            lines.append(f"• {html.escape(z_name)}：{count} 次")

        lines.append("")
        lines.append("<b>🕒 最近 5 筆活動：</b>")
        for ev in events[:5]:
            t_str = datetime.fromtimestamp(ev.start_time, tz=self._tz).strftime("%H:%M")
            pet_name = html.escape(self._cfg.display_label(ev.label))
            z_str = (
                "、".join(html.escape(self._cfg.display_zone(z)) for z in ev.zones)
                if ev.zones
                else "畫面內"
            )
            dur_str = ""
            if ev.end_time and ev.end_time >= ev.start_time:
                dur_str = f"（{max(1, int(round(ev.end_time - ev.start_time)))}秒）"
            act_str = f" — {html.escape(ev.activity)}" if ev.activity else ""
            lines.append(f"• {t_str} {pet_name} @ {z_str}{act_str}{dur_str}")

        return "\n".join(lines)
