# 🐾 Tapo 監視器 × QNAP TS-131P × Gemini AI × Telegram 寵物監控系統

這是一套專為 **TP-Link Tapo 旋轉機（C200 / C210 / C220 / C225）**、**QNAP TS-131P NAS** 與 **iPhone Telegram 共用** 打造的寵物監控系統。

✨ **直接在 QNAP TS-131P 本機執行，零額外電腦！一次一鍵設定後，所有日常調整與程式更新全都在 Telegram 完成！**

---

## ⭐ 主推模式：直接跑在 QNAP TS-131P 本機（`nas-lite/`）

因為 **QNAP TS-131P** 為 32 位元 ARMv7 + 1 GB RAM（無法跑 Frigate），我們專門打造了極輕量的 **`nas-lite/`** 版本：
- **免 Frigate、免 OpenCV / NumPy**：用 `ffmpeg` 每秒 1 幀灰階比對做區域動態偵測，**記憶體僅佔 ~45 MB、CPU < 10%**。
- **影像零轉碼錄影（`-c:v copy -c:a aac`）**：MP4 短片直接存於 TS-131P 硬碟（支援 iPhone Telegram 播放 + **QNAP Qfile Pro** 遠端瀏覽 + 自動清理過期舊檔）。
- **Gemini Vision 行為辨識**：動態觸發後送截圖給 `gemini-2.5-flash` 判斷「貓／狗在做什麼（吃飯、上貓砂盆、睡覺）」並過濾人影／光影誤報，**完全不吃 TS-131P 算力**。
- **直連 Tapo ONVIF 雲台旋轉（`/ptz`）** + **Telegram 全設定中心（`/settings`）** + **GitHub 一鍵熱更新（`/update`）**。

### 🚀 QNAP TS-131P 一鍵安裝步驟

1. 將此專案的 **`nas-lite`** 資料夾放進 TS-131P 共享資料夾（例如 `/share/PetMonitor/nas-lite`）。
2. 用電腦終端機 SSH 連進你的 TS-131P（`ssh admin@<你的NAS_IP>`），執行一行一鍵精靈：
   ```sh
   cd /share/PetMonitor/nas-lite
   sh qnap_setup.sh
   ```
3. 依照中文提示輸入 Tapo IP/帳密、Telegram Bot Token/Chat ID、Gemini API Key（選填）與每日日報時間。
4. 選擇執行模式：
   - **`1` — Entware 原生背景服務（強烈推薦給 1 GB RAM 的 TS-131P！）**：自動安裝 `python3`、`ffmpeg` 並以背景守護程序啟動（僅佔 ~45 MB RAM）。
   - **`2` — QNAP Container Station（ARMv7 Docker）**：若已安裝 Container Station 也可選此模式，或直接將 `nas-lite/docker-compose.qnap-armv7.yml` 匯入 Container Station。
5. 打開 **iPhone Telegram** 對你的 Bot 傳送 `/start` 或 `/settings` 即可開始使用！

---

## 📱 所有設定與更新，全都在 Telegram 完成

| Telegram 指令 | 功能說明 |
| :--- | :--- |
| **`/settings`** | **全按鈕互動設定中心**：即時調整靈敏度、冷卻秒數、短片秒數、自動錄影開關、AI 防誤報開關、監控區域（立即生效、重開機不遺失） |
| **`/update`** | **GitHub 一鍵雲端更新**：檢查 `s1r2x3-lab/tapo-pet-monitor` 最新版，先做 Python 語法安全驗證，通過後自動重啟並通知「更新完成」 |
| **`/snap`** / **`/clip`** | 立即擷取即時畫面 ／ 觀看最新或立即錄製一段短片 |
| **`/today`** | 查看今日寵物活動次數、各區域統計與 AI 行為紀錄 |
| **`/ptz`** | 方向鍵遠端旋轉 Tapo 雲台鏡頭 |
| **`/daily 21:00`** | 設定每天定時自動傳送寵物活動日報（`/daily off` 關閉） |
| **`/addmember ID`** | 立即將家人 iPhone 或家庭群組加入授權名單；`/members` 查看、`/removemember ID` 移除 |
| **`/setzone`** | 在 Telegram 自訂監控區域，例：`/setzone litter_box:貓砂盆 0,50,40,100` |
| **`/setkey API_KEY`** | 在 Telegram 直接填入或更換 Gemini API Key（原訊息會自動刪除保護金鑰） |
| **`/mute [分鐘]`** / **`/unmute`** | 暫停或恢復通知（靜音期間仍記錄統計） |
| **`/status`** | 檢查 Tapo 串流、Gemini AI 與錄影狀態 |

---

## 💻 進階備選：64 位元主機 + Frigate NVR 模式（根目錄）

若未來升級成 64 位元 x86/ARM64 NAS，或有另一台 PC / Mini PC / 樹莓派想搭配本地 Frigate NVR AI 偵測（並把 TS-131P 當 SMB/NFS 錄影硬碟）：
- **Windows**：點兩下根目錄 **`setup.bat`**
- **Linux / macOS / 樹莓派**：執行 **`./setup.sh`**

---

## 🧪 本機測試

```bash
cd nas-lite && python -m unittest discover -s tests -v
cd ../bot && python -m unittest discover -s tests -v
```
