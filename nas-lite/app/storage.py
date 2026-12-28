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
                    anomaly_reason TEXT NOT NULL DEFAULT ''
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
            ]:
                if col_name not in cols:
                    self._conn.execute(
                        f"ALTER TABLE lite_events ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_lite_events_ts ON lite_events (timestamp DESC)"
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
    ) -> int:
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO lite_events (
                    timestamp, pet_type, zones_json, activity, summary, clip_path,
                    posture, emotion, is_anomaly, anomaly_reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            return int(cur.lastrowid or 0)

    def update_clip_path(self, event_id: int, clip_path: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE lite_events SET clip_path = ? WHERE id = ?",
                (clip_path, event_id),
            )

    def get_today_events(self, now: datetime | None = None) -> list[LiteEventRecord]:
        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        start_ts = current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        rows = self._conn.execute(
            """
            SELECT id, timestamp, pet_type, zones_json, activity, summary, clip_path,
                   posture, emotion, is_anomaly, anomaly_reason
            FROM lite_events
            WHERE timestamp >= ?
            ORDER BY timestamp DESC
            """,
            (start_ts,),
        ).fetchall()
        return [
            LiteEventRecord(
                id=row["id"],
                timestamp=row["timestamp"],
                pet_type=row["pet_type"],
                zones=json.loads(row["zones_json"]),
                activity=row["activity"],
                summary=row["summary"],
                clip_path=row["clip_path"],
                posture=row["posture"] or "",
                emotion=row["emotion"] or "",
                is_anomaly=bool(row["is_anomaly"]),
                anomaly_reason=row["anomaly_reason"] or "",
            )
            for row in rows
        ]

    def get_latest_clip(self) -> LiteEventRecord | None:
        row = self._conn.execute(
            """
            SELECT id, timestamp, pet_type, zones_json, activity, summary, clip_path,
                   posture, emotion, is_anomaly, anomaly_reason
            FROM lite_events
            WHERE clip_path != ''
            ORDER BY timestamp DESC
            LIMIT 1
            """
        ).fetchone()
        if not row:
            return None
        return LiteEventRecord(
            id=row["id"],
            timestamp=row["timestamp"],
            pet_type=row["pet_type"],
            zones=json.loads(row["zones_json"]),
            activity=row["activity"],
            summary=row["summary"],
            clip_path=row["clip_path"],
            posture=row["posture"] or "",
            emotion=row["emotion"] or "",
            is_anomaly=bool(row["is_anomaly"]),
            anomaly_reason=row["anomaly_reason"] or "",
        )

    def close(self) -> None:
        self._conn.close()
