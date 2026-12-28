"""RuntimeConfigStore 與 GitHubUpdater 的單元測試。"""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.event_processor import PetEventProcessor
from app.runtime_config import RuntimeConfigStore
from app.storage import EventStorage
from app.updater import GitHubUpdater


def _make_settings(db_path: str = ":memory:") -> Settings:
    return Settings(
        telegram_bot_token="test-token",
        telegram_chat_id=10001,
        allowed_chat_ids={10001},
        pet_labels={"cat", "dog"},
        min_confidence=0.60,
        watch_zones=set(),
        zone_display_names={"litter_box": "貓砂盆", "food_bowl": "飯碗區"},
        label_display_names={"cat": "貓咪", "dog": "狗狗", "bird": "鳥寶"},
        notify_cooldown_seconds=60,
        auto_send_clip=True,
        db_path=db_path,
        tz="Asia/Taipei",
    )


def _build_tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"owner-repo-abc1234/{rel_path}")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class TestRuntimeConfigAndUpdater(unittest.TestCase):
    def test_runtime_config_persists_and_affects_processor_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "runtime_settings.json"
            base = _make_settings()

            store1 = RuntimeConfigStore(base, store_path=str(store_path))
            self.assertTrue(store1.add_member(20002))
            self.assertFalse(store1.remove_member(10001))  # 不能移除主管理員
            store1.set_cooldown(180)
            store1.set_min_confidence(0.75)
            store1.toggle_watch_zone("litter_box")
            store1.set_zone_display_name("balcony", "陽台區")
            store1.set_daily_report_time("21:30")
            self.assertFalse(store1.toggle_auto_send_clip())

            # 重新建立 store 驗證重啟後設定完整保留
            store2 = RuntimeConfigStore(base, store_path=str(store_path))
            self.assertEqual(store2.config.allowed_chat_ids, {10001, 20002})
            self.assertEqual(store2.config.notify_cooldown_seconds, 180)
            self.assertEqual(store2.config.min_confidence, 0.75)
            self.assertEqual(store2.config.watch_zones, {"litter_box"})
            self.assertEqual(store2.config.display_zone("balcony"), "陽台區")
            self.assertEqual(store2.config.daily_report_time, "21:30")
            self.assertFalse(store2.config.auto_send_clip)

            # 驗證 PetEventProcessor 即時套用動態設定（信心度 0.70 < 0.75 會被過濾）
            storage = EventStorage(":memory:")
            try:
                processor = PetEventProcessor(base, storage, runtime_store=store2)
                low_conf = {
                    "type": "new",
                    "after": {
                        "id": "e-1",
                        "camera": "living_room_cam",
                        "label": "cat",
                        "top_score": 0.70,
                        "start_time": 1_750_000_000.0,
                        "entered_zones": ["litter_box"],
                        "has_clip": True,
                    },
                }
                self.assertEqual(processor.process_payload(low_conf), [])

                # 透過 Telegram 調降門檻到 0.65 後立即生效
                store2.set_min_confidence(0.65)
                actions = processor.process_payload(low_conf)
                self.assertEqual(len(actions), 1)
                self.assertIn("貓砂盆", actions[0].caption_html)
            finally:
                storage.close()

    def test_github_updater_applies_valid_tarball_and_rejects_broken_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
            req_file = root / "requirements.txt"
            req_file.write_text("httpx==0.28.1\n", encoding="utf-8")
            state_file = root / "data" / "update_state.json"

            updater = GitHubUpdater(
                repo="s1r2x3-lab/tapo-pet-monitor",
                app_dir=app_dir,
                state_file=state_file,
                requirements_file=req_file,
            )

            # 1. 壞掉的語法必須被攔截，原有檔案絕對不能被破壞
            bad_tar = _build_tarball({"bot/app/sample.py": "def broken(:\n    pass\n"})
            with self.assertRaises(Exception):
                updater.apply_tarball_bytes(bad_tar, new_sha="bad0001")
            self.assertEqual((app_dir / "sample.py").read_text(encoding="utf-8"), "VALUE = 1\n")

            # 2. 正確的程式碼封包會順利套用，並偵測 requirements.txt 變更與開機通知旗標
            good_tar = _build_tarball(
                {
                    "bot/app/sample.py": "VALUE = 2\n",
                    "bot/requirements.txt": "httpx==0.28.1\nnewpkg==1.0.0\n",
                }
            )
            result = updater.apply_tarball_bytes(good_tar, new_sha="1234567abcdef")
            self.assertEqual(result.updated_files, ["sample.py"])
            self.assertTrue(result.requirements_changed)
            self.assertEqual((app_dir / "sample.py").read_text(encoding="utf-8"), "VALUE = 2\n")

            # 3. 重啟後讀取並消費更新完成通知（僅通知一次）
            self.assertEqual(updater.consume_just_updated_notice(), "1234567")
            self.assertIsNone(updater.consume_just_updated_notice())


if __name__ == "__main__":
    unittest.main()
