"""nas-lite（QNAP TS-131P 直跑版）單元測試。"""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.config import BaseSettings, LiteConfigStore, ZoneRect, resolve_tz
from app.media import LiteGeminiAnalyzer
from app.motion import FRAME_BYTES, FRAME_HEIGHT, FRAME_WIDTH, evaluate_motion
from app.storage import LiteEventStorage
from app.updater import LiteGitHubUpdater


def _make_frame(fill: int = 20, box: tuple[int, int, int, int] | None = None, box_val: int = 220) -> bytes:
    buf = bytearray([fill] * FRAME_BYTES)
    if box is not None:
        x1, y1, x2, y2 = box
        for y in range(y1, y2):
            for x in range(x1, x2):
                buf[y * FRAME_WIDTH + x] = box_val
    return bytes(buf)


def _make_tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"owner-repo-sha1234/{rel_path}")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class TestNasLite(unittest.TestCase):
    def test_motion_detection_full_frame_and_specific_zone(self) -> None:
        base_frame = _make_frame(fill=20)
        # 在畫面左側放置一塊明顯變動（模擬貓咪走進左側貓砂盆）
        moved_left = _make_frame(fill=20, box=(10, 20, 60, 80), box_val=220)

        zones = {
            "litter_box": ZoneRect("litter_box", "貓砂盆", 0.0, 0.0, 0.5, 1.0),
            "food_bowl": ZoneRect("food_bowl", "飯碗區", 0.5, 0.0, 1.0, 1.0),
        }

        # 無變動 -> None
        self.assertIsNone(
            evaluate_motion(base_frame, base_frame, threshold=0.05, zones=zones, watch_zones=set())
        )

        # 全畫面模式下，觸發並標出 litter_box
        match = evaluate_motion(
            base_frame, moved_left, threshold=0.05, zones=zones, watch_zones=set()
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIn("litter_box", match.triggered_zones)

        # 若只監控右側 food_bowl，左側變動不應觸發
        self.assertIsNone(
            evaluate_motion(
                base_frame, moved_left, threshold=0.05, zones=zones, watch_zones={"food_bowl"}
            )
        )

        # 若監控左側 litter_box，應該觸發
        match_zone = evaluate_motion(
            base_frame, moved_left, threshold=0.05, zones=zones, watch_zones={"litter_box"}
        )
        self.assertIsNotNone(match_zone)
        assert match_zone is not None
        self.assertEqual(match_zone.triggered_zones, ["litter_box"])

    def test_lite_config_storage_and_gemini_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = BaseSettings(
                tapo_ip="192.168.1.100",
                tapo_user="cam",
                tapo_password="p@ss/word",
                telegram_bot_token="tok",
                telegram_chat_id=1001,
                allowed_chat_ids={1001},
                data_dir=tmp,
                clips_dir=tmp,
            )
            # 驗證 RTSP 特殊字元自動 URL 編碼
            self.assertIn("p%40ss%2Fword", base.rtsp_url("stream1"))

            store = LiteConfigStore(base)
            self.assertIn("白狗", store.config.pet_profiles)
            self.assertIn("黃狗", store.config.pet_profiles)
            store.set_pet_profiles({"小白": "白色狗狗", "小黃": "黃色狗狗"})
            self.assertTrue(store.add_member(2002))
            store.upsert_zone(ZoneRect("sofa", "沙發區", 0.2, 0.2, 0.8, 0.6))
            store.toggle_watch_zone("sofa")

            reloaded = LiteConfigStore(base)
            self.assertEqual(reloaded.config.allowed_chat_ids, {1001, 2002})
            self.assertEqual(reloaded.config.pet_profiles, {"小白": "白色狗狗", "小黃": "黃色狗狗"})
            self.assertIn("sofa", reloaded.config.zones)
            self.assertEqual(reloaded.config.watch_zones, {"sofa"})

            parsed = LiteGeminiAnalyzer.parse_response(
                '{"has_pet": true, "matched_pets": ["白狗", "黃狗"], "pet_type": "白狗、黃狗", '
                '"posture": "奔跑打鬧", "emotion": "焦慮", "activity": "互相追逐咬沙發", '
                '"is_anomaly": true, "anomaly_reason": "疑似咬沙發邊角", "summary": "白狗和黃狗正在客廳追逐並啃咬沙發"}'
            )
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertTrue(parsed.has_pet)
            self.assertEqual(parsed.matched_pets, ["白狗", "黃狗"])
            self.assertEqual(parsed.pet_type, "白狗、黃狗")
            self.assertEqual(parsed.posture, "奔跑打鬧")
            self.assertEqual(parsed.emotion, "焦慮")
            self.assertTrue(parsed.is_anomaly)
            self.assertEqual(parsed.anomaly_reason, "疑似咬沙發邊角")

            storage = LiteEventStorage(":memory:")
            try:
                now_ts = 1_750_000_000.0
                eid = storage.add_event(
                    timestamp=now_ts,
                    pet_type=parsed.pet_type,
                    zones=["沙發區"],
                    activity=parsed.activity,
                    summary=parsed.summary,
                    posture=parsed.posture,
                    emotion=parsed.emotion,
                    is_anomaly=parsed.is_anomaly,
                    anomaly_reason=parsed.anomaly_reason,
                )
                storage.update_clip_path(eid, "/share/PetMonitor/clips/pet.mp4")
                events = storage.get_today_events(datetime.fromtimestamp(now_ts, tz=resolve_tz("Asia/Taipei")))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].clip_path, "/share/PetMonitor/clips/pet.mp4")
                self.assertEqual(events[0].posture, "奔跑打鬧")
                self.assertEqual(events[0].emotion, "焦慮")
                self.assertTrue(events[0].is_anomaly)
            finally:
                storage.close()

    def test_lite_updater_validates_syntax_before_applying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "bot.py").write_text("X = 1\n", encoding="utf-8")

            updater = LiteGitHubUpdater(
                repo="s1r2x3-lab/tapo-pet-monitor",
                app_dir=app_dir,
                state_file=root / "data" / "update_state.json",
            )

            bad = _make_tarball({"nas-lite/app/bot.py": "def broken(:\n"})
            with self.assertRaises(Exception):
                updater.apply_tarball_bytes(bad, new_sha="badsha")
            self.assertEqual((app_dir / "bot.py").read_text(encoding="utf-8"), "X = 1\n")

            good = _make_tarball({"nas-lite/app/bot.py": "X = 2\n"})
            res = updater.apply_tarball_bytes(good, new_sha="abcdef123456")
            self.assertEqual(res.updated_files, ["bot.py"])
            self.assertEqual((app_dir / "bot.py").read_text(encoding="utf-8"), "X = 2\n")
            self.assertEqual(updater.consume_just_updated_notice(), "abcdef1")
            self.assertIsNone(updater.consume_just_updated_notice())


if __name__ == "__main__":
    unittest.main()
