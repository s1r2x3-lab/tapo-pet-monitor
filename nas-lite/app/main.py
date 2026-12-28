"""nas-lite 進入點：自動載入 .env 並啟動 QNAP TS-131P 寵物監控機器人。"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from app.bot import LitePetMonitorBot
from app.config import BaseSettings


def _load_dotenv_if_present() -> None:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def main() -> None:
    _load_dotenv_if_present()
    try:
        settings = BaseSettings.from_env()
    except Exception as exc:
        print(f"[設定錯誤] {exc}", file=sys.stderr)
        sys.exit(1)

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)

    LitePetMonitorBot(settings).run()


if __name__ == "__main__":
    main()
