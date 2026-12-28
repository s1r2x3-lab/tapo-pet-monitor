# 🐾 Tapo 監視器 × QNAP TS-131P × Gemini AI × Telegram 寵物監控系統

這是一套專為 **TP-Link Tapo 旋轉機（C200 / C210 / C220 / C225）**、**QNAP TS-131P NAS（作為錄影與截圖儲存空間）** 與 **iPhone Telegram 共用介面** 打造的本地端 + AI 混合寵物追蹤系統。

> 💡 **為什麼這樣分工？**
> QNAP **TS-131P** 為 32 位元 ARMv7 + 1 GB RAM，不適合直接執行 Frigate AI 推論容器；因此採用「**64 位元電腦／Mini PC／樹莓派跑 Frigate + Bot，TS-131P 專責 SMB/NFS 錄影儲存**」的黃金架構，既穩定又不拖垮 NAS！

---

## ✨ 核心功能

- **Frigate 本地貓狗偵測 + 區域追蹤**：先在本地端篩出 `cat` / `dog` 與進入區域（貓砂盆、飯碗區、沙發區），自動前後各預錄 5 秒剪輯 MP4 短片。
- **Gemini Vision 行為判讀與二次防誤報（選配）**：填入 `GEMINI_API_KEY` 後，自動辨識寵物當下在做什麼（如「正在吃飯」、「上貓砂盆」、「沙發睡覺」），並把抱枕、衣物等誤判自動過濾掉！
- **iPhone 完美共用**：
  - 錄影為標準 **H.264 / AAC MP4**，iPhone Telegram 直接原生播放。
  - 可透過 **Telegram 家庭群組** 或多組 `TELEGRAM_ALLOWED_CHAT_IDS` 讓全家人 iPhone 同步收圖看片與控制。
  - 錄影存於 QNAP TS-131P 共享資料夾，iPhone 也可透過 **QNAP Qfile Pro** App 隨時瀏覽歷史影片。
- **Telegram 互動指令**：
  - `/snap` — 立即擷取監視器即時畫面
  - `/clip` — 取得最近一次寵物活動短片
  - `/today` — 查看今日各區域活動次數與 AI 行為紀錄
  - `/ptz` — 遠端旋轉 Tapo 雲台鏡頭（需開啟 ONVIF）
  - `/mute [分鐘]` / `/unmute` — 暫停或恢復通知
  - `/status` — 檢查 Frigate、MQTT、Gemini AI 與鏡頭狀態

---

## 🏗️ 系統架構

```mermaid
flowchart LR
    Tapo["TP-Link Tapo 旋轉機\n(RTSP stream1+stream2 / ONVIF)"] --> Frigate["運算主機：Frigate NVR\n(PC / Mini PC / 樹莓派)"]
    Frigate -->|SMB / NFS 存錄影與截圖| QNAP["QNAP TS-131P NAS\n(/PetMonitor 共享資料夾)"]
    Frigate -->|frigate/events| MQTT["Mosquitto MQTT"]
    MQTT --> Bot["Pet Telegram Bot"]
    Bot <-->|選配：行為判讀 & 防誤報| Gemini["Gemini Vision API\n(gemini-2.5-flash)"]
    Bot <-->|即時推播 & 指令| iPhone["iPhone Telegram\n(個人或家庭群組)"]
    QNAP -.->|瀏覽歷史錄影| Qfile["iPhone Qfile Pro App"]
```

---

## 🚀 完整部署步驟

### 步驟 1：TP-Link Tapo 監視器開啟 RTSP 帳號

1. 打開手機 **Tapo App** → 點選攝影機 → 右上角 **齒輪（裝置設定）**。
2. 進入 **進階設定 → 攝影機帳號（Camera Account）**，建立專屬帳密（⚠️ 不是 TP-Link 雲端帳密；密碼請避免 `@ : / # ? %` 等特殊符號）。
3. 記下攝影機的 **區網 IP**（例如 `192.168.1.100`），建議於路由器設定 DHCP 固定 IP。

---

### 步驟 2：在 QNAP TS-131P 建立錄影共享資料夾

1. 登入 QNAP QTS 網頁介面 → **控制台 → 權限 → 共用資料夾 → 建立**，新增資料夾命名為 `PetMonitor`。
2. 幫這支資料夾設定一個可讀寫的帳號（或在「網路與檔案服務 → Win/Mac/NFS/WebDAV」啟用 **SMB** 或 **NFS**）。
3. 在**執行 Docker 的運算主機**上將 TS-131P 的 `PetMonitor` 掛載起來：
   - **Windows 電腦（Docker Desktop）**：
     1. 在檔案總管「對應網路磁碟機」，將 `\\<TS-131P的IP>\PetMonitor` 對應成 `Z:`（勾選登入時重新連線）。
     2. 在 `.env` 將 `FRIGATE_MEDIA_PATH` 設為 `Z:/`（或先保留 `./frigate/media` 測試成功後再切換）。
   - **Linux / 樹莓派 / Mini PC**：
     - 透過 `/etc/fstab` 將 `//<TS-131P的IP>/PetMonitor`（SMB）或 `<TS-131P的IP>:/PetMonitor`（NFS）掛載至 `/mnt/qnap-pet`，並在 `.env` 設 `FRIGATE_MEDIA_PATH=/mnt/qnap-pet`；或直接取消 `docker-compose.yml` 底部 `qnap_media` NFS 區塊註解。

> ⚠️ **重要提醒**：`frigate/config`（內含 `frigate.db` SQLite 資料庫）**務必留在運算主機本機硬碟**，僅將 `/media/frigate` 掛載到 QNAP TS-131P，可避免網路斷線造成資料庫損毀！

---

### 步驟 3：建立 Telegram Bot 與設定 iPhone 共用

1. 在 iPhone Telegram 搜尋 **`@BotFather`**，傳送 `/newbot` 取得 **`TELEGRAM_BOT_TOKEN`**。
2. 搜尋 **`@userinfobot`** 取得你的 **`TELEGRAM_CHAT_ID`**，並對新建立的 Bot 按一次 **Start**。
3. **跟家人 iPhone 共用**：
   - **方式 A（推薦・家庭群組）**：開一個 Telegram 群組把家人與這個 Bot 拉進去，取得群組 ID（通常為 `-100xxxxxxxxxx` 負數）填入 `TELEGRAM_CHAT_ID`。
   - **方式 B（各自私訊）**：將多位家人的 Chat ID 以逗號填入 `TELEGRAM_ALLOWED_CHAT_IDS=你的ID,家人ID`。

---

### 步驟 4：申請 Gemini API Key（選配，開啟行為判讀）

1. 前往 [Google AI Studio](https://aistudio.google.com/apikey) 建立一組免費／低成本的 API Key。
2. 填入 `.env` 的 `GEMINI_API_KEY=...`（預設使用輕量快速的 `gemini-2.5-flash`）。
3. 啟用後，每次寵物被拍到時，Telegram 通知會多出一行例如：`🤖 AI 行為：上貓砂盆 — 橘貓正在貓砂盆裡如廁`，若畫面其實是衣服或陰影則會自動攔截不打擾！

---

### 步驟 5：啟動 Docker Compose 並畫定區域

1. 複製設定檔並填入參數：
   ```bash
   cp .env.example .env
   ```
2. 啟動服務：
   ```bash
   docker compose up -d --build
   ```
3. 在 iPhone Telegram 對 Bot 傳送 `/status` 與 `/snap` 確認運作正常。
4. 瀏覽器開啟 `http://<運算主機IP>:5000` → **Settings → Masks / Zones Editor**，用滑鼠畫出 `litter_box`（貓砂盆）、`food_bowl`（飯碗區）、`sofa`（沙發區）等區域，存檔重啟 Frigate 即可！
5. 若想在 iPhone 隨時遠端瀏覽 TS-131P 裡的歷史錄影，於 App Store 安裝 **QNAP Qfile Pro**，開啟 `PetMonitor/recordings` 或 `PetMonitor/clips` 即可觀看。

---

## 🧪 本機測試指令

```bash
cd bot
python -m unittest discover -s tests -v
```
