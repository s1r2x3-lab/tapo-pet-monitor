"""輕量 SQLite 儲存模組：記錄寵物活動事件並提供今日統計查詢。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.config import resolve_tz


@dataclass(frozen=True)
class StoredPetEvent:
    event_id: str
    camera: str
    label: str
    zones: list[str]
    top_score: float
    start_time: float
    end_time: float | None
    has_clip: bool
    activity: str = ""
    ai_summary: str = ""


class EventStorage:
    def __init__(self, db_path: str, tz_name: str = "Asia/Taipei") -> None:
        self.db_path = db_path
        self.tz = resolve_tz(tz_name)
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pet_events (
                    event_id TEXT PRIMARY KEY,
                    camera TEXT NOT NULL,
                    label TEXT NOT NULL,
                    zones_json TEXT NOT NULL,
                    top_score REAL NOT NULL,
                    start_time REAL NOT NULL,
                    end_time REAL,
                    has_clip INTEGER NOT NULL DEFAULT 0,
                    activity TEXT NOT NULL DEFAULT '',
                    ai_summary TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                )
                """
            )
            # 相容舊版資料庫欄位升級
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(pet_events)").fetchall()
            }
            if "activity" not in cols:
                self._conn.execute(
                    "ALTER TABLE pet_events ADD COLUMN activity TEXT NOT NULL DEFAULT ''"
                )
            if "ai_summary" not in cols:
                self._conn.execute(
                    "ALTER TABLE pet_events ADD COLUMN ai_summary TEXT NOT NULL DEFAULT ''"
                )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pet_events_start_time
                ON pet_events (start_time DESC)
                """
            )

    def upsert_event(
        self,
        *,
        event_id: str,
        camera: str,
        label: str,
        zones: list[str],
        top_score: float,
        start_time: float,
        end_time: float | None,
        has_clip: bool,
        updated_at: float,
    ) -> None:
        normalized_zones = sorted({z.strip().lower() for z in zones if z.strip()})
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO pet_events (
                    event_id, camera, label, zones_json, top_score,
                    start_time, end_time, has_clip, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    zones_json = excluded.zones_json,
                    top_score = MAX(pet_events.top_score, excluded.top_score),
                    end_time = COALESCE(excluded.end_time, pet_events.end_time),
                    has_clip = MAX(pet_events.has_clip, excluded.has_clip),
                    updated_at = excluded.updated_at
                """,
                (
                    event_id,
                    camera,
                    label,
                    json.dumps(normalized_zones),
                    float(top_score),
                    float(start_time),
                    float(end_time) if end_time is not None else None,
                    1 if has_clip else 0,
                    float(updated_at),
                ),
            )

    def update_ai_analysis(self, event_id: str, activity: str, ai_summary: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE pet_events
                SET activity = ?, ai_summary = ?
                WHERE event_id = ?
                """,
                (activity.strip(), ai_summary.strip(), event_id),
            )

    def get_today_events(self, now: datetime | None = None) -> list[StoredPetEvent]:
        current = now.astimezone(self.tz) if now else datetime.now(self.tz)
        start_of_day = current.replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = start_of_day.timestamp()

        rows = self._conn.execute(
            """
            SELECT event_id, camera, label, zones_json, top_score, start_time, end_time,
                   has_clip, activity, ai_summary
            FROM pet_events
            WHERE start_time >= ?
            ORDER BY start_time DESC
            """,
            (start_ts,),
        ).fetchall()

        return [
            StoredPetEvent(
                event_id=row["event_id"],
                camera=row["camera"],
                label=row["label"],
                zones=json.loads(row["zones_json"]),
                top_score=row["top_score"],
                start_time=row["start_time"],
                end_time=row["end_time"],
                has_clip=bool(row["has_clip"]),
                activity=row["activity"] or "",
                ai_summary=row["ai_summary"] or "",
            )
            for row in rows
        ]

    def get_latest_clip_event(self) -> StoredPetEvent | None:
        row = self._conn.execute(
            """
            SELECT event_id, camera, label, zones_json, top_score, start_time, end_time,
                   has_clip, activity, ai_summary
            FROM pet_events
            WHERE has_clip = 1
            ORDER BY start_time DESC
            LIMIT 1
            """
        ).fetchone()
        if not row:
            return None
        return StoredPetEvent(
            event_id=row["event_id"],
            camera=row["camera"],
            label=row["label"],
            zones=json.loads(row["zones_json"]),
            top_score=row["top_score"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            has_clip=bool(row["has_clip"]),
            activity=row["activity"] or "",
            ai_summary=row["ai_summary"] or "",
        )

    def close(self) -> None:
        self._conn.close()
