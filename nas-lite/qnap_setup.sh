#!/bin/sh
# ==============================================================================
# QNAP TS-131P（ARMv7 / 1GB RAM）一鍵互動安裝與啟動腳本
# 支援兩種模式：
#   1) Entware 原生背景服務（僅佔 ~45 MB RAM，最推薦給 1GB RAM 的 TS-131P！）
#   2) QNAP Container Station Docker（ARMv7 容器，記憶體上限 256 MB）
# ==============================================================================
set -e

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "================================================================"
echo "  🐾 Tapo × QNAP TS-131P 本機直跑寵物監控 — 一鍵設定精靈"
echo "  完成後所有設定、家人共享與系統更新都直接在 Telegram 裡完成！"
echo "================================================================"
echo ""

prompt_var() {
    var_name="$1"
    label="$2"
    default_val="$3"
    if [ -n "$default_val" ]; then
        printf "%s [預設: %s]: " "$label" "$default_val"
    else
        printf "%s: " "$label"
    fi
    IFS= read -r input_val
    if [ -z "$input_val" ]; then
        input_val="$default_val"
    fi
    eval "$var_name=\$input_val"
}

prompt_var TAPO_IP "1. Tapo 監視器區網 IP" "192.168.1.100"
prompt_var TAPO_USER "2. Tapo 攝影機帳號（Tapo App 進階設定）" ""
prompt_var TAPO_PASSWORD "3. Tapo 攝影機密碼" ""
prompt_var TELEGRAM_BOT_TOKEN "4. Telegram Bot Token（@BotFather）" ""
prompt_var TELEGRAM_CHAT_ID "5. 主要 Chat ID（@userinfobot 或群組 ID）" ""
prompt_var GEMINI_API_KEY "6. Gemini API Key（強烈建議填寫辨識寵物行為，可先按 Enter 略過）" ""
prompt_var DAILY_REPORT_TIME "7. 每日定時寵物日報時間（HH:MM，留空關閉）" "21:00"
prompt_var GITHUB_TOKEN "8. GitHub 唯讀 Token（Private 庫用 /update 才需填，可留空）" ""

mkdir -p "$SCRIPT_DIR/data" "$SCRIPT_DIR/clips"

cat > "$SCRIPT_DIR/.env" <<EOF
TZ=Asia/Taipei
TAPO_IP=${TAPO_IP}
TAPO_USER=${TAPO_USER}
TAPO_PASSWORD=${TAPO_PASSWORD}
TAPO_RTSP_PORT=554
TAPO_ONVIF_PORT=2020
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}
TELEGRAM_ALLOWED_CHAT_IDS=
GEMINI_API_KEY=${GEMINI_API_KEY}
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FILTER_PETS_ONLY=true
IGNORE_WHEN_PERSON_PRESENT=true
QNAP_CLIPS_HOST_PATH=${SCRIPT_DIR}/clips
CLIPS_DIR=${SCRIPT_DIR}/clips
DATA_DIR=${SCRIPT_DIR}/data
RETENTION_DAYS=14
MOTION_THRESHOLD=0.035
NOTIFY_COOLDOWN_SECONDS=60
AUTO_RECORD_CLIP=true
CLIP_DURATION_SECONDS=12
DAILY_REPORT_TIME=${DAILY_REPORT_TIME}
GITHUB_REPO=s1r2x3-lab/tapo-pet-monitor
GITHUB_BRANCH=main
GITHUB_TOKEN=${GITHUB_TOKEN}
LOG_LEVEL=INFO
EOF

echo ""
echo "✅ 已產生設定檔：$SCRIPT_DIR/.env"
echo ""

HAS_OPKG=0
HAS_DOCKER=0
if [ -x /opt/bin/opkg ] || command -v opkg >/dev/null 2>&1; then
    HAS_OPKG=1
fi
if command -v docker >/dev/null 2>&1; then
    HAS_DOCKER=1
fi

echo "請選擇在 QNAP TS-131P 上的執行方式："
echo "  1) Entware 原生背景服務（極省資源 ~45MB RAM，最推薦給 TS-131P）"
echo "  2) QNAP Container Station（Docker ARMv7 容器）"
prompt_var RUN_MODE "請輸入 1 或 2" "1"

if [ "$RUN_MODE" = "2" ]; then
    if [ "$HAS_DOCKER" -ne 1 ]; then
        echo "❌ 找不到 docker 指令，請先到 QNAP App Center 安裝並開啟 Container Station。"
        exit 1
    fi
    echo "🚀 正在建置並啟動 ARMv7 Docker 容器..."
    if docker compose version >/dev/null 2>&1; then
        docker compose -f docker-compose.qnap-armv7.yml up -d --build
    else
        docker-compose -f docker-compose.qnap-armv7.yml up -d --build
    fi
    echo "🎉 啟動完成！請打開 iPhone Telegram 對你的 Bot 輸入 /start 或 /settings"
    exit 0
fi

# Entware 原生輕量模式
export PATH="/opt/bin:/opt/sbin:$PATH"
if [ "$HAS_OPKG" -ne 1 ]; then
    echo "⚠️ 未偵測到 Entware（opkg）。"
    echo "   請先於 QNAP App Center 手動安裝 Entware-std（ARMv7），或改選方式 2（Container Station）。"
    exit 1
fi

echo "📦 正在透過 Entware 安裝 python3、pip 與 ffmpeg..."
opkg update
opkg install python3 python3-pip ffmpeg

echo "📦 正在安裝輕量 Python 套件（免編譯、免 OpenCV）..."
python3 -m pip install --no-cache-dir -r "$SCRIPT_DIR/requirements.txt"

# 建立自動重啟守護腳本（配合 Telegram /update 退出碼 42 自動重啟生效！）
cat > "$SCRIPT_DIR/run_loop.sh" <<'EOF'
#!/bin/sh
export PATH="/opt/bin:/opt/sbin:$PATH"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"
while true; do
    python3 -m app.main >> "$SCRIPT_DIR/data/bot.log" 2>&1
    EXIT_CODE=$?
    echo "$(date) pet-bot exited with code $EXIT_CODE, restarting in 3s..." >> "$SCRIPT_DIR/data/bot.log"
    sleep 3
done
EOF
chmod +x "$SCRIPT_DIR/run_loop.sh"

# 停止舊程序（若存在）並背景啟動
if [ -f "$SCRIPT_DIR/data/bot.pid" ]; then
    OLD_PID="$(cat "$SCRIPT_DIR/data/bot.pid" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ]; then
        kill "$OLD_PID" 2>/dev/null || true
    fi
fi

nohup "$SCRIPT_DIR/run_loop.sh" >/dev/null 2>&1 &
echo $! > "$SCRIPT_DIR/data/bot.pid"

echo ""
echo "================================================================"
echo "🎉 QNAP TS-131P 本機直跑版已成功啟動！"
echo "  • 日誌檔：$SCRIPT_DIR/data/bot.log"
echo "  • 錄影存於：$SCRIPT_DIR/clips（可用 iPhone Qfile Pro 隨時瀏覽）"
echo "  • 現在打開 iPhone Telegram 對你的 Bot 傳送 /start 或 /settings 即可！"
echo "================================================================"
