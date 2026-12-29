#!/bin/sh
# ==============================================================================
# QNAP TS-131P 資料救援相片一鍵整理精靈（純標準函式庫、免裝套件、支援 10,000+ 張）
# 先「純掃描預覽」完全不動原檔，看完統計報告確認後再執行整理，並附一鍵還原功能！
# ==============================================================================
set -e

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ORGANIZER_PY="$SCRIPT_DIR/tools/photo_organizer.py"

if [ ! -f "$ORGANIZER_PY" ]; then
    echo "❌ 找不到 $ORGANIZER_PY，請確認已完整下載專案。"
    exit 1
fi

export PATH="/opt/bin:/opt/sbin:/usr/local/bin:$PATH"

PYTHON_BIN=""
for cand in python3 /opt/bin/python3 /usr/local/bin/python3 /share/CACHEDEV1_DATA/.qpkg/Python3/python3/bin/python3; do
    if command -v "$cand" >/dev/null 2>&1; then
        PYTHON_BIN="$(command -v "$cand")"
        break
    elif [ -x "$cand" ]; then
        PYTHON_BIN="$cand"
        break
    fi
done

USE_DOCKER=0
DOCKER_IMAGE=""
if [ -z "$PYTHON_BIN" ]; then
    if command -v docker >/dev/null 2>&1; then
        # 若 TS-131P 本機沒裝 Entware Python3，自動借用已建置的 nas-lite / python 容器執行
        for img in $(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | grep -E 'tapo-pet|nas-lite|python' | head -n 1); do
            DOCKER_IMAGE="$img"
        done
        if [ -n "$DOCKER_IMAGE" ]; then
            USE_DOCKER=1
        fi
    fi
fi

if [ -z "$PYTHON_BIN" ] && [ "$USE_DOCKER" -ne 1 ]; then
    echo "❌ 找不到 python3，也未偵測到可用的 Docker Python 映像檔。"
    echo "   請先安裝 Entware python3（opkg install python3）或確認 Container Station 正常運作。"
    exit 1
fi

run_organizer() {
    if [ "$USE_DOCKER" -eq 1 ]; then
        docker run --rm -v /share:/share -v "$SCRIPT_DIR:/opt/organizer:ro" "$DOCKER_IMAGE" python3 /opt/organizer/tools/photo_organizer.py "$@"
    else
        "$PYTHON_BIN" "$ORGANIZER_PY" "$@"
    fi
}

echo "================================================================"
echo "  📸 QNAP TS-131P 資料救援相片整理精靈（零刪檔・可一鍵還原）"
echo "================================================================"
if [ "$USE_DOCKER" -eq 1 ]; then
    echo "執行環境：Docker 容器 ($DOCKER_IMAGE)"
else
    echo "執行環境：本機 Python ($PYTHON_BIN)"
fi
echo ""

if [ -d /share ]; then
    echo "📁 偵測到的 QNAP 共享資料夾（/share/）："
    ls -1 /share 2>/dev/null | grep -Ev '^(CACHEDEV|MD0_|HDA_|external|homes|\.)' | sed 's/^/  • \/share\//' | head -n 15 || true
    echo ""
fi

printf "1. 請輸入【救回來的雜亂相片】完整路徑（例：/share/Multimedia/救回相片）: "
IFS= read -r SRC_DIR
if [ -z "$SRC_DIR" ] || [ ! -d "$SRC_DIR" ]; then
    echo "❌ 找不到資料夾：$SRC_DIR"
    exit 1
fi

DEFAULT_DEST="${SRC_DIR%/}_已整理"
printf "2. 請輸入【整理後的輸出資料夾】路徑 [預設: %s]: " "$DEFAULT_DEST"
IFS= read -r DEST_DIR
if [ -z "$DEST_DIR" ]; then
    DEST_DIR="$DEFAULT_DEST"
fi

echo ""
echo "🔍 第一步：先進行【純掃描預覽】（完全不會移動或修改任何檔案）..."
echo "   若超過 10,000 張，請耐心等候幾分鐘，過程中會顯示進度。"
echo ""

run_organizer --source "$SRC_DIR" --dest "$DEST_DIR"

echo ""
echo "================================================================"
echo "請先檢視上方預覽統計報告！"
echo "接下來要如何處理這些檔案？"
echo "  1) move     — 直接搬移至新分類資料夾（最快、不佔額外空間，附一鍵還原 manifest.csv）"
echo "  2) hardlink — 同磁碟建立硬連結（不佔額外空間、原資料夾與新分類兩邊同時保留）"
echo "  3) copy     — 完整複製到新資料夾（原資料夾不動，但需要足夠剩餘硬碟空間）"
echo "  0) 先不執行 — 結束（已保留預覽報告於 $DEST_DIR/_整理報告與還原紀錄/）"
printf "請輸入選項 [預設: 1]: "
IFS= read -r CHOICE
if [ -z "$CHOICE" ]; then
    CHOICE="1"
fi

case "$CHOICE" in
    1) MODE="move" ;;
    2) MODE="hardlink" ;;
    3) MODE="copy" ;;
    0)
        echo "👌 已取消實際整理，未更動任何原檔。"
        exit 0
        ;;
    *)
        echo "❌ 無效選項，已中止（未更動原檔）。"
        exit 1
        ;;
esac

echo ""
echo "🚀 正在執行正式整理（模式：$MODE）..."
run_organizer --source "$SRC_DIR" --dest "$DEST_DIR" --apply --mode "$MODE"
echo ""
echo "🎉 全部整理完成！你可以用 QNAP File Station 或手機 Qfile Pro 打開查看："
echo "   $DEST_DIR"
