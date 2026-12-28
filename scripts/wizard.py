"""Tapo + QNAP TS-131P + Telegram 寵物監控系統 一鍵互動設定精靈（僅使用 Python 標準函式庫）。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"

RISKY_RTSP_CHARS = set("@:/#?%")


def _print_banner() -> None:
    print("=" * 66)
    print("  🐾 Tapo × QNAP TS-131P × Telegram 寵物監控系統 — 一鍵設定精靈")
    print("  完成初始化後，之後所有設定調整與系統更新都能在 Telegram 裡完成！")
    print("=" * 66)
    print()


def _load_existing_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def _prompt(label: str, default: str = "", required: bool = False, secret: bool = False) -> str:
    while True:
        hint = ""
        if default:
            hint = f" [預設: {'****' if secret else default}]"
        raw = input(f"{label}{hint}: ").strip()
        val = raw if raw else default
        if required and not val:
            print("  ⚠️ 此欄位為必填，請輸入內容。")
            continue
        return val


def _test_tcp(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _verify_telegram_token(token: str) -> str | None:
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                return str(data["result"].get("username", ""))
    except Exception:
        return None
    return None


def _check_docker() -> bool:
    if shutil.which("docker") is None:
        return False
    proc = subprocess.run(["docker", "compose", "version"], capture_output=True)
    return proc.returncode == 0


def main() -> None:
    _print_banner()
    existing = _load_existing_env()

    if existing:
        print("ℹ️ 偵測到已有 .env 設定檔，直接按 Enter 可沿用原本的設定值。\n")

    # 1. Tapo 監視器設定
    print("【步驟 1/5】TP-Link Tapo 監視器（Tapo App -> 進階設定 -> 攝影機帳號）")
    tapo_ip = _prompt(
        "  Tapo 監視器區網 IP",
        default=existing.get("FRIGATE_TAPO_IP", "192.168.1.100"),
        required=True,
    )
    if _test_tcp(tapo_ip, 554):
        print(f"  ✅ 已連線至 {tapo_ip}:554（Tapo RTSP 埠正常開放）")
    else:
        print(f"  ⚠️ 暫時連不到 {tapo_ip}:554（請確認 IP 正確且與此電腦在同一區網，稍後仍可繼續）")

    tapo_user = _prompt(
        "  Tapo 攝影機帳號",
        default=existing.get("FRIGATE_TAPO_USER", ""),
        required=True,
    )
    tapo_pass = _prompt(
        "  Tapo 攝影機密碼",
        default=existing.get("FRIGATE_TAPO_PASSWORD", ""),
        required=True,
        secret=True,
    )
    if any(ch in RISKY_RTSP_CHARS for ch in tapo_pass):
        print("  ⚠️ 提醒：密碼含有 @ : / # ? % 符號可能造成 go2rtc RTSP 解析失敗，建議改用純英數密碼。")
    print()

    # 2. Telegram 設定
    print("【步驟 2/5】Telegram Bot（@BotFather 取得 Token，@userinfobot 取得 Chat ID）")
    bot_token = _prompt(
        "  Telegram Bot Token",
        default=existing.get("TELEGRAM_BOT_TOKEN", ""),
        required=True,
        secret=True,
    )
    bot_username = _verify_telegram_token(bot_token)
    if bot_username:
        print(f"  ✅ Telegram Token 驗證成功！機器人帳號：@{bot_username}")
    else:
        print("  ⚠️ 無法驗證 Telegram Token（請確認網路正常且 Token 沒有多餘空白）")

    chat_id = _prompt(
        "  主要 Chat ID（個人 ID 或家庭群組負數 ID）",
        default=existing.get("TELEGRAM_CHAT_ID", ""),
        required=True,
    )
    allowed_ids = _prompt(
        "  額外授權家人 iPhone Chat ID（逗號分隔，可留空之後在 Telegram 用 /addmember 加入）",
        default=existing.get("TELEGRAM_ALLOWED_CHAT_IDS", ""),
    )
    print()

    # 3. Gemini AI 行為判讀（選填）
    print("【步驟 3/5】Gemini Vision 寵物行為辨識（選填，之後也能在 Telegram 用 /setkey 設定）")
    gemini_key = _prompt(
        "  Gemini API Key（按 Enter 可先略過）",
        default=existing.get("GEMINI_API_KEY", ""),
        secret=True,
    )
    daily_time = _prompt(
        "  每日定時寵物日報時間（24 小時制 HH:MM，留空代表關閉）",
        default=existing.get("DAILY_REPORT_TIME", "21:00"),
    )
    print()

    # 4. QNAP TS-131P 錄影儲存路徑
    print("【步驟 4/5】QNAP TS-131P 錄影儲存路徑")
    print("  （若已將 TS-131P 的 PetMonitor 掛載為 Z:/ 或 /mnt/qnap-pet 可直接填入；按 Enter 先存本機）")
    media_path = _prompt(
        "  錄影儲存資料夾路徑",
        default=existing.get("FRIGATE_MEDIA_PATH", "./frigate/media"),
    )
    print()

    # 5. GitHub 雲端一鍵更新設定
    print("【步驟 5/5】Telegram /update 一鍵雲端更新設定")
    github_repo = _prompt(
        "  GitHub 儲存庫（owner/repo）",
        default=existing.get("GITHUB_REPO", "s1r2x3-lab/tapo-pet-monitor"),
    )
    github_token = _prompt(
        "  GitHub 唯讀 Token（若儲存庫為 Private 才需填寫；Public 可留空）",
        default=existing.get("GITHUB_TOKEN", ""),
        secret=True,
    )
    print()

    # 寫入 .env
    env_content = f"""# 由 setup 一鍵精靈自動產生（後續日常調整可直接在 Telegram 使用 /settings 完成）
TZ={existing.get("TZ", "Asia/Taipei")}

# Tapo 監視器
FRIGATE_TAPO_IP={tapo_ip}
FRIGATE_TAPO_USER={tapo_user}
FRIGATE_TAPO_PASSWORD={tapo_pass}
FRIGATE_WEB_PORT={existing.get("FRIGATE_WEB_PORT", "5000")}

# Telegram Bot
TELEGRAM_BOT_TOKEN={bot_token}
TELEGRAM_CHAT_ID={chat_id}
TELEGRAM_ALLOWED_CHAT_IDS={allowed_ids}

# 寵物偵測與日報（後續可直接在 Telegram /settings 修改）
DEFAULT_CAMERA={existing.get("DEFAULT_CAMERA", "living_room_cam")}
PET_LABELS={existing.get("PET_LABELS", "cat,dog")}
MIN_CONFIDENCE={existing.get("MIN_CONFIDENCE", "0.60")}
WATCH_ZONES={existing.get("WATCH_ZONES", "")}
ZONE_DISPLAY_NAMES={existing.get("ZONE_DISPLAY_NAMES", "litter_box:貓砂盆,food_bowl:飯碗區,sofa:沙發區,water_fountain:飲水機")}
LABEL_DISPLAY_NAMES={existing.get("LABEL_DISPLAY_NAMES", "cat:貓咪,dog:狗狗,bird:鳥寶")}
NOTIFY_COOLDOWN_SECONDS={existing.get("NOTIFY_COOLDOWN_SECONDS", "60")}
AUTO_SEND_CLIP={existing.get("AUTO_SEND_CLIP", "true")}
MIN_CLIP_DURATION_SECONDS={existing.get("MIN_CLIP_DURATION_SECONDS", "2")}
CLIP_FETCH_DELAY_SECONDS={existing.get("CLIP_FETCH_DELAY_SECONDS", "4")}
DAILY_REPORT_TIME={daily_time}
FRIGATE_PUBLIC_URL={existing.get("FRIGATE_PUBLIC_URL", "")}

# Gemini AI 行為判讀
GEMINI_API_KEY={gemini_key}
GEMINI_MODEL={existing.get("GEMINI_MODEL", "gemini-2.5-flash")}
GEMINI_FILTER_FALSE_POSITIVES={existing.get("GEMINI_FILTER_FALSE_POSITIVES", "true")}

# QNAP TS-131P 錄影儲存路徑
FRIGATE_MEDIA_PATH={media_path}

# GitHub 雲端一鍵更新（Telegram /update）
GITHUB_REPO={github_repo}
GITHUB_BRANCH={existing.get("GITHUB_BRANCH", "main")}
GITHUB_TOKEN={github_token}

LOG_LEVEL={existing.get("LOG_LEVEL", "INFO")}
"""
    ENV_FILE.write_text(env_content, encoding="utf-8")
    (ROOT_DIR / "bot" / "data").mkdir(parents=True, exist_ok=True)
    if media_path.startswith("./"):
        (ROOT_DIR / media_path[2:]).mkdir(parents=True, exist_ok=True)

    print(f"✅ 已成功產生設定檔：{ENV_FILE}")
    print()

    if not _check_docker():
        print("⚠️ 尚未偵測到 Docker / Docker Compose，請先安裝 Docker Desktop（Windows/Mac）或 Docker Engine（Linux/樹莓派），")
        print("   安裝完成後再重新執行一次 setup 腳本即可一鍵啟動！")
        return

    launch = input("🚀 是否立即一鍵啟動所有服務（docker compose up -d --build）？[Y/n]: ").strip().lower()
    if launch in {"", "y", "yes"}:
        print("\n⏳ 正在建置並啟動 Frigate + Mosquitto + Pet Telegram Bot...")
        proc = subprocess.run(["docker", "compose", "up", "-d", "--build"], cwd=ROOT_DIR)
        if proc.returncode == 0:
            print("\n" + "=" * 66)
            print("🎉 一鍵部署完成！")
            print("  1. 打開 iPhone Telegram 對你的 Bot 輸入 /start 或 /settings")
            print("  2. 之後所有設定（冷卻、區域、家人共用、日報、系統更新）皆可在 Telegram 完成")
            print("  3. 若要畫定貓砂盆／飯碗區域，瀏覽器開啟 http://localhost:5000")
            print("=" * 66)
        else:
            print("❌ Docker 啟動過程發生錯誤，請確認 Docker Desktop 已開啟後再重試。")
    else:
        print("ℹ️ 之後隨時執行 docker compose up -d --build 即可啟動。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消設定。")
        sys.exit(0)
