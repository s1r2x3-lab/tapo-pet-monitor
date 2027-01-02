"""nas-lite 輕量 SQLite 寵物活動紀錄模組。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.config import resolve_tz


@dataclass(frozen=True)
class LiteEventRecord:
    id: int
    timestamp: float
    pet_type: str
    zones: list[str]
    activity: str
    summary: str
    clip_path: str
    posture: str = ""
    emotion: str = ""
    is_anomaly: bool = False
    anomaly_reason: str = ""
    behavior_tag: str = ""


VALID_BEHAVIOR_TAGS = {
    "eat",
    "drink",
    "toilet",
    "sleep",
    "play",
    "bark",
    "vomit",
    "lick_excess",
    "danger",
    "normal",
}


def classify_behavior_tag(
    *,
    activity: str = "",
    summary: str = "",
    posture: str = "",
    zones: list[str] | None = None,
    is_anomaly: bool = False,
    anomaly_reason: str = "",
    explicit_tag: str = "",
) -> str:
    """從 Gemini 標籤與文字描述歸類健康行為類別（進食／飲水／如廁／吠叫／嘔吐／危險／睡眠／活動）。"""
    clean = explicit_tag.strip().lower()
    if clean in VALID_BEHAVIOR_TAGS and clean != "normal":
        return clean
    blob = " ".join([activity, summary, posture, anomaly_reason, *(zones or [])]).lower()
    if any(k in blob for k in ("嘔吐", "乾嘔", "吐", "vomit", "拉肚子", "腹瀉")):
        return "vomit"
    if any(k in blob for k in ("欄杆", "危險", "窗台", "高處", "電線", "攀爬", "圍籬")):
        return "danger"
    if any(k in blob for k in ("過度舔", "舔腳", "啃咬爪", "抓癢", "跛行")):
        return "lick_excess"
    if any(k in blob for k in ("吠叫", "狂吠", "哀鳴", "哭叫", "嚎叫", "bark")):
        return "bark"
    if any(k in blob for k in ("喝水", "飲水", "水碗", "舔水", "drink")):
        return "drink"
    if any(k in blob for k in ("吃飯", "進食", "飯碗", "飼料", "吃東西", "啃骨頭", "eat")):
        return "eat"
    if any(
        k in blob
        for k in (
            "尿尿",
            "小便",
            "大便",
            "撒尿",
            "亂尿",
            "抬腳",
            "尿漬",
            "蹲尿",
            "便便",
            "如廁",
            "尿布",
            "尿墊",
            "上廁所",
            "排便",
            "排尿",
            "貓砂",
            "便盆",
            "toilet",
            "pee",
            "urinat",
            "poop",
        )
    ):
        return "toilet"
    if any(k in blob for k in ("睡覺", "趴睡", "休息", "打盹", "閉眼", "sleep")):
        return "sleep"
    if any(k in blob for k in ("玩", "奔跑", "追逐", "走動", "跳躍", "打鬧", "play")):
        return "play"
    if is_anomaly:
        return "danger"
    return "normal"


class LiteEventStorage:
    def __init__(self, db_path: str, tz_name: str = "Asia/Taipei") -> None:
        self.tz = resolve_tz(tz_name)
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lite_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    pet_type TEXT NOT NULL,
                    zones_json TEXT NOT NULL,
                    activity TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    clip_path TEXT NOT NULL DEFAULT '',
                    posture TEXT NOT NULL DEFAULT '',
                    emotion TEXT NOT NULL DEFAULT '',
                    is_anomaly INTEGER NOT NULL DEFAULT 0,
                    anomaly_reason TEXT NOT NULL DEFAULT '',
                    behavior_tag TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(lite_events)").fetchall()
            }
            for col_name, col_def in [
                ("posture", "TEXT NOT NULL DEFAULT ''"),
                ("emotion", "TEXT NOT NULL DEFAULT ''"),
                ("is_anomaly", "INTEGER NOT NULL DEFAULT 0"),
                ("anomaly_reason", "TEXT NOT NULL DEFAULT ''"),
                ("behavior_tag", "TEXT NOT NULL DEFAULT ''"),
            ]:
                if col_name not in cols:
                    self._conn.execute(
                        f"ALTER TABLE lite_events ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_lite_events_ts ON lite_events (timestamp DESC)"
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> LiteEventRecord:
        zones = json.loads(row["zones_json"])
        tag = (row["behavior_tag"] or "").strip()
        if not tag:
            tag = classify_behavior_tag(
                activity=row["activity"] or "",
                summary=row["summary"] or "",
                posture=row["posture"] or "",
                zones=zones,
                is_anomaly=bool(row["is_anomaly"]),
                anomaly_reason=row["anomaly_reason"] or "",
            )
        return LiteEventRecord(
            id=row["id"],
            timestamp=row["timestamp"],
            pet_type=row["pet_type"],
            zones=zones,
            activity=row["activity"],
            summary=row["summary"],
            clip_path=row["clip_path"],
            posture=row["posture"] or "",
            emotion=row["emotion"] or "",
            is_anomaly=bool(row["is_anomaly"]),
            anomaly_reason=row["anomaly_reason"] or "",
            behavior_tag=tag,
        )

    def add_event(
        self,
        *,
        timestamp: float,
        pet_type: str,
        zones: list[str],
        activity: str = "",
        summary: str = "",
        clip_path: str = "",
        posture: str = "",
        emotion: str = "",
        is_anomaly: bool = False,
        anomaly_reason: str = "",
        behavior_tag: str = "",
    ) -> int:
        resolved_tag = classify_behavior_tag(
            activity=activity,
            summary=summary,
            posture=posture,
            zones=zones,
            is_anomaly=is_anomaly,
            anomaly_reason=anomaly_reason,
            explicit_tag=behavior_tag,
        )
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO lite_events (
                    timestamp, pet_type, zones_json, activity, summary, clip_path,
                    posture, emotion, is_anomaly, anomaly_reason, behavior_tag
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    pet_type,
                    json.dumps(zones, ensure_ascii=False),
                    activity,
                    summary,
                    clip_path,
                    posture,
                    emotion,
                    1 if is_anomaly else 0,
                    anomaly_reason,
                    resolved_tag,
                ),
            )
            return int(cur.lastrowid or 0)

    def update_clip_path(self, event_id: int, clip_path: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE lite_events SET clip_path = ? WHERE id = ?",
                (clip_path, event_id),
            )

    def get_events_since(self, start_ts: float) -> list[LiteEventRecord]:
        rows = self._conn.execute(
            """
            SELECT id, timestamp, pet_type, zones_json, activity, summary, clip_path,
                   posture, emotion, is_anomaly, anomaly_reason, behavior_tag
            FROM lite_events
            WHERE timestamp >= ?
            ORDER BY timestamp DESC
            """,
            (start_ts,),
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def get_today_events(self, now: datetime | None = None) -> list[LiteEventRecord]:
        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        start_ts = current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.get_events_since(start_ts)

    def get_recent_events(
        self, days: int = 7, now: datetime | None = None
    ) -> list[LiteEventRecord]:
        from datetime import timedelta

        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        start_day = current.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=max(0, days - 1)
        )
        return self.get_events_since(start_day.timestamp())

    def compute_health_summary(
        self,
        pet_names: list[str],
        now: datetime | None = None,
        days: int = 7,
    ) -> dict[str, object]:
        """計算今日與近 N 天（預設 7 天）每隻寵物的飲食、飲水、如廁、吠叫、睡眠與異常趨勢。"""
        from app.config import LEGACY_PET_NAME_MAP

        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        today_str = current.strftime("%Y-%m-%d")
        events = self.get_recent_events(days=days, now=current)

        def _empty_counts() -> dict[str, int]:
            return {
                "eat": 0,
                "drink": 0,
                "toilet": 0,
                "bark": 0,
                "sleep": 0,
                "play": 0,
                "anomaly": 0,
                "total": 0,
            }

        pets = list(pet_names) if pet_names else ["寵物"]
        today_stats: dict[str, dict[str, int]] = {p: _empty_counts() for p in pets}
        hist_stats: dict[str, dict[str, int]] = {p: _empty_counts() for p in pets}
        hist_days: set[str] = set()
        anomaly_records: list[LiteEventRecord] = []

        for ev in events:
            ev_day = datetime.fromtimestamp(ev.timestamp, tz=self.tz).strftime("%Y-%m-%d")
            is_today = ev_day == today_str
            if not is_today:
                hist_days.add(ev_day)
            if ev.is_anomaly or ev.behavior_tag in {"vomit", "lick_excess", "danger"}:
                anomaly_records.append(ev)

            matched: list[str] = []
            raw_parts = [p.strip() for p in ev.pet_type.split("、") if p.strip()]
            for rp in raw_parts:
                mapped = LEGACY_PET_NAME_MAP.get(rp, rp)
                for target in pets:
                    if target.lower() == mapped.lower() or target.lower() in mapped.lower():
                        if target not in matched:
                            matched.append(target)
            if not matched:
                # 若無法歸類到單一寵物，計入符合關鍵字的或略過
                continue

            tag = ev.behavior_tag or classify_behavior_tag(
                activity=ev.activity,
                summary=ev.summary,
                posture=ev.posture,
                zones=ev.zones,
                is_anomaly=ev.is_anomaly,
                anomaly_reason=ev.anomaly_reason,
            )
            bucket = today_stats if is_today else hist_stats
            for p in matched:
                c = bucket[p]
                c["total"] += 1
                if tag in c:
                    c[tag] += 1
                if ev.is_anomaly or tag in {"vomit", "lick_excess", "danger"}:
                    c["anomaly"] += 1

        baseline_days = max(1, len(hist_days))
        has_baseline = len(hist_days) >= 2
        per_pet: dict[str, dict[str, object]] = {}
        warnings: list[str] = []

        for p in pets:
            t = today_stats[p]
            h = hist_stats[p]
            avg = {k: round(h[k] / baseline_days, 1) for k in t} if hist_days else {k: 0.0 for k in t}
            per_pet[p] = {"today": t, "avg_7d": avg}

            if has_baseline:
                if avg["drink"] >= 1.0 and t["drink"] >= max(4, avg["drink"] * 2.0):
                    warnings.append(
                        f"⚠️ <b>{p}</b> 今日飲水明顯偏多（今日 {t['drink']} 次 vs 7日均 {avg['drink']} 次），建議留意腎臟或內分泌狀態"
                    )
                if avg["toilet"] >= 1.0 and t["toilet"] >= max(4, avg["toilet"] * 2.0):
                    warnings.append(
                        f"⚠️ <b>{p}</b> 今日如廁偏頻繁（今日 {t['toilet']} 次 vs 7日均 {avg['toilet']} 次），建議留意泌尿或腸胃狀態"
                    )
                if current.hour >= 18 and avg["eat"] >= 1.5 and t["eat"] == 0:
                    warnings.append(
                        f"⚠️ <b>{p}</b> 今日尚未紀錄到進食（7日均 {avg['eat']} 次），請確認食慾是否正常"
                    )
                if current.hour >= 18 and avg["drink"] >= 1.5 and t["drink"] == 0:
                    warnings.append(
                        f"⚠️ <b>{p}</b> 今日尚未紀錄到飲水（7日均 {avg['drink']} 次），請確認飲水狀況"
                    )
                if avg["bark"] >= 0.5 and t["bark"] >= max(3, avg["bark"] * 2.5):
                    warnings.append(
                        f"⚠️ <b>{p}</b> 今日吠叫／哀鳴偏多（今日 {t['bark']} 次 vs 7日均 {avg['bark']} 次），留意是否焦慮或不適"
                    )
            if t["anomaly"] > 0:
                warnings.append(f"🚨 <b>{p}</b> 今日有 <b>{t['anomaly']}</b> 筆異常行為紀錄，請檢視影片或就醫參考")

        return {
            "days": days,
            "baseline_days": len(hist_days),
            "per_pet": per_pet,
            "warnings": warnings,
            "anomaly_records": anomaly_records[:10],
            "total_events": len(events),
        }

    def get_latest_clip(self) -> LiteEventRecord | None:
        row = self._conn.execute(
            """
            SELECT id, timestamp, pet_type, zones_json, activity, summary, clip_path,
                   posture, emotion, is_anomaly, anomaly_reason, behavior_tag
            FROM lite_events
            WHERE clip_path != ''
            ORDER BY timestamp DESC
            LIMIT 1
            """
        ).fetchone()
        if not row:
            return None
        return self._row_to_record(row)

    def close(self) -> None:
        self._conn.close()
