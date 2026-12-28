"""應用程式進入點。"""

from __future__ import annotations

import logging
import sys

from app.config import Settings
from app.telegram_bot import PetMonitorBot


def main() -> None:
    try:
        settings = Settings.from_env()
    except Exception as exc:
        print(f"[設定錯誤] {exc}", file=sys.stderr)
        sys.exit(1)

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # 降低 httpx / telegram 輪詢雜訊
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)

    bot = PetMonitorBot(settings)
    bot.run()


if __name__ == "__main__":
    main()
