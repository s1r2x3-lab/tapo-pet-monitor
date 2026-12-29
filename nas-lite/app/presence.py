"""寵物在鏡現況追蹤與離鏡提醒判斷模組（純標準函式庫、極低記憶體）。"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime, tzinfo


@dataclass
class PetPresence:
    name: str
    last_seen_ts: float = 0.0
    in_view_now: bool = False
    posture: str = ""
    emotion: str = ""
    activity: str = ""
    summary: str = ""
    location_hint: str = ""
    out_of_view_alerted: bool = False


class PetPresenceTracker:
    """維護每一隻目標寵物的在鏡狀態、最後出現時間與離鏡警示防洗版狀態。"""

    def __init__(self, pet_names: list[str] | set[str] | tuple[str, ...], started_ts: float) -> None:
        self.started_ts = started_ts
        self._pets: dict[str, PetPresence] = {}
        self.sync_profiles(pet_names)

    def sync_profiles(self, pet_names: list[str] | set[str] | tuple[str, ...]) -> None:
        ordered = [str(n).strip() for n in pet_names if str(n).strip()]
        existing = self._pets
        self._pets = {
            name: existing.get(name, PetPresence(name=name))
            for name in ordered
        }

    def seed_last_seen(
        self,
        pet_name: str,
        *,
        timestamp: float,
        posture: str = "",
        emotion: str = "",
        activity: str = "",
        summary: str = "",
    ) -> None:
        """開機時從 SQLite 今日歷史紀錄回填最後出現時間（不覆蓋較新資料）。"""
        name = pet_name.strip()
        if not name or name not in self._pets:
            return
        cur = self._pets[name]
        if timestamp > cur.last_seen_ts:
            cur.last_seen_ts = timestamp
            cur.posture = posture
            cur.emotion = emotion
            cur.activity = activity
            cur.summary = summary

    def record_observation(
        self,
        *,
        matched_pets: list[str],
        now_ts: float,
        mark_missing_out_of_view: bool = True,
        posture: str = "",
        emotion: str = "",
        activity: str = "",
        summary: str = "",
        location_hint: str = "",
    ) -> None:
        matched_set = {p.strip() for p in matched_pets if p.strip()}
        for name, state in self._pets.items():
            if name in matched_set:
                state.last_seen_ts = now_ts
                state.in_view_now = True
                state.posture = posture or state.posture
                state.emotion = emotion or state.emotion
                state.activity = activity or state.activity
                state.summary = summary or state.summary
                if location_hint:
                    state.location_hint = location_hint
                state.out_of_view_alerted = False
            elif mark_missing_out_of_view:
                state.in_view_now = False

    def get_all(self) -> list[PetPresence]:
        return list(self._pets.values())

    def find_out_of_view_alerts(
        self,
        *,
        now_ts: float,
        threshold_minutes: int,
    ) -> list[tuple[PetPresence, int]]:
        """找出超過離鏡門檻且尚未提醒過的目標寵物，回傳 (PetPresence, 離鏡分鐘數)。"""
        if threshold_minutes <= 0:
            return []
        threshold_sec = threshold_minutes * 60
        alerts: list[tuple[PetPresence, int]] = []
        for state in self._pets.values():
            if state.in_view_now or state.out_of_view_alerted:
                continue
            ref_ts = state.last_seen_ts if state.last_seen_ts > 0 else self.started_ts
            elapsed = now_ts - ref_ts
            if elapsed >= threshold_sec:
                alerts.append((state, max(1, int(elapsed // 60))))
        return alerts

    def mark_alerted(self, pet_names: list[str]) -> None:
        for name in pet_names:
            if name in self._pets:
                self._pets[name].out_of_view_alerted = True

    def format_html(self, *, now_ts: float, tz: tzinfo) -> str:
        if not self._pets:
            return "• 尚未設定目標寵物"
        lines: list[str] = []
        for st in self._pets.values():
            safe_name = html.escape(st.name)
            tags = [x for x in (st.posture, st.emotion, st.activity) if x]
            tag_str = f"・{'／'.join(html.escape(x) for x in tags)}" if tags else ""
            loc_str = f"（{html.escape(st.location_hint)}）" if st.location_hint else ""
            if st.last_seen_ts <= 0:
                lines.append(f"• <b>{safe_name}</b>：⚪ 目前尚未在鏡頭內出現")
                continue

            age_sec = max(0, int(now_ts - st.last_seen_ts))
            t_str = datetime.fromtimestamp(st.last_seen_ts, tz=tz).strftime("%H:%M")
            if age_sec < 90:
                age_desc = "剛剛"
            elif age_sec < 3600:
                age_desc = f"{age_sec // 60} 分鐘前"
            else:
                hrs = age_sec // 3600
                mins = (age_sec % 3600) // 60
                age_desc = f"{hrs} 小時 {mins} 分前" if mins else f"{hrs} 小時前"

            if st.in_view_now and age_sec <= 60 * 65:
                lines.append(
                    f"• <b>{safe_name}</b>：🟢 在鏡頭內{loc_str}（{age_desc}{tag_str}）"
                )
            elif age_sec >= 60 * 60:
                lines.append(
                    f"• <b>{safe_name}</b>：🔴 已離鏡 {age_desc}（最後出現 {t_str}{tag_str}）"
                )
            else:
                lines.append(
                    f"• <b>{safe_name}</b>：🟡 最後出現 {age_desc}（{t_str}{tag_str}）"
                )
        return "\n".join(lines)
