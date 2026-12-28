# 🐾 Tapo 監視器 × QNAP TS-131P × Gemini AI × Telegram 寵物監控系統

這是一套專為 **TP-Link Tapo 旋轉機（C200 / C210 / C220 / C225）**、**QNAP TS-131P NAS（作為錄影儲存空間）** 與 **iPhone Telegram 共用** 打造的智慧寵物監控系統。

✨ **一次點兩下完成初始安裝，之後所有設定調整與系統更新全部在 Telegram 裡完成！**

---

## 🚀 3 分鐘一鍵完成所有設定

只要在跑 Docker 的電腦（Windows / Mac / Linux / 樹莓派）執行一次一鍵精靈，就會自動問答產生 `.env`、測試 Tapo 與 Telegram 連線並啟動所有容器：

- **Windows**：直接滑鼠點兩下 **`setup.bat`**
- **Linux / macOS / 樹莓派**：執行 **`chmod +x setup.sh && ./setup.sh`**

精靈會引導你輸入：
1. **Tapo 監視器 IP、攝影機帳號與密碼**（自動測試 RTSP 554 埠）
2. **Telegram Bot Token 與 Chat ID**（自動驗證 Bot 是否有效）
3. **Gemini API Key（選填）與每日定時日報時間**（例如 `21:00`）
4. **QNAP TS-131P 掛載路徑**（如 Windows `Z:/` 或 Linux `/mnt/qnap-pet`，按 Enter 先存本機）
5. **GitHub 儲存庫資訊**（用於 Telegram `/update` 一鍵線上更新）

---

## 📱 所有設定與更新，全都在 Telegram 完成

系統啟動後，**不需要再回電腦改設定檔或下指令**，直接用 iPhone Telegram 操作即可：

| Telegram 指令 | 功能說明 |
| :--- | :--- |
| **`/settings`** | **全按鈕互動設定中心**：即時切換自動短片、防洗版冷卻秒數（15~300秒）、AI 信心度、追蹤寵物種類、監控區域過濾、AI 防誤報開關、重啟 Frigate（立即生效並永久保存） |
| **`/update`** | **GitHub 一鍵雲端更新**：檢查 `s1r2x3-lab/tapo-pet-monitor` 最新版本，點按鈕自動下載並先做 Python 語法安全驗證，通過後自動重啟並回報「更新完成」 |
| **`/daily 21:00`** | 設定每天晚上 9 點自動傳送今日寵物活動與 AI 行為日報（輸入 `/daily off` 關閉） |
| **`/addmember ID`** | 立即將家人的 iPhone（或家庭群組）加入授權名單，免重啟立即共用；`/members` 查看名單、`/removemember ID` 移除 |
| **`/setzone key:中文`** | 新增或修改自訂區域的中文顯示名稱（例：`/setzone balcony:陽台區`） |
| **`/setkey API_KEY`** | 在 Telegram 直接啟用或更換 Gemini API Key（機器人會自動刪除你的原訊息以保護金鑰安全） |
| **`/snap`** / **`/clip`** | 立即擷取監視器即時畫面 ／ 取得最近一次寵物活動短片 |
| **`/today`** | 立即查看今日各區域進出次數、停留時間與 AI 行為紀錄（吃飯／上貓砂盆／睡覺等） |
| **`/ptz`** | 透過方向鍵或預設點遠端旋轉 Tapo 雲台鏡頭（需開啟 `config.yml` 的 `onvif` 區塊） |
| **`/mute [分鐘]`** / **`/unmute`** | 暫停或恢復通知（靜音期間仍持續記錄統計） |
| **`/status`** | 一鍵檢查 Frigate、MQTT、Gemini AI 與鏡頭狀態 |

---

## 🏗️ 系統架構（專為 QNAP TS-131P 最佳化）

> 💡 QNAP **TS-131P** 為 32 位元 ARMv7 + 1 GB RAM，因此將 AI 運算放在 64 位元主機（電腦 / Mini PC / 樹莓派），讓 TS-131P 專職當穩定的錄影與截圖儲存空間。

```mermaid
flowchart LR
    Tapo["TP-Link Tapo 旋轉機\n(RTSP stream1+stream2 / ONVIF)"] --> Frigate["運算主機：Frigate NVR\n(PC / Mini PC / 樹莓派)"]
    Frigate -->|SMB / NFS 存錄影與截圖| QNAP["QNAP TS-131P NAS\n(/PetMonitor 共享資料夾)"]
    Frigate -->|frigate/events| MQTT["Mosquitto MQTT"]
    MQTT --> Bot["Pet Telegram Bot\n(動態設定中心 + 線上熱更新)"]
    Bot <-->|選配：行為判讀 & 防誤報| Gemini["Gemini Vision API\n(gemini-2.5-flash)"]
    Bot <-->|即時推播、設定與更新| iPhone["iPhone Telegram\n(個人或家庭群組)"]
    Bot -.->|一鍵檢查與套用更新| GitHub["GitHub Repository"]
    QNAP -.->|瀏覽歷史錄影| Qfile["iPhone Qfile Pro App"]
```

---

## 📋 事前準備清單

1. **Tapo App**：裝置設定 → 進階設定 → **攝影機帳號**，建立專屬帳密（密碼請避開 `@ : / # ? %`），並記下攝影機區網 IP。
2. **QNAP TS-131P**：建立共享資料夾 `PetMonitor`，掛載到運算主機（Windows 對應成 `Z:` 或 Linux 掛載至 `/mnt/qnap-pet`）。iPhone 可安裝 **QNAP Qfile Pro** 瀏覽歷史影片。
   - ⚠️ `frigate/config`（SQLite 資料庫）會自動留在運算主機本機，不會放到 SMB/NFS，避免資料庫損毀。
3. **Telegram**：向 `@BotFather` 申請 Bot Token，向 `@userinfobot` 取得 Chat ID，並先對新 Bot 按一次 **Start**。
4. **畫定區域（一次性）**：啟動後開瀏覽器至 `http://<主機IP>:5000` → **Settings → Masks / Zones Editor** 框出 `litter_box`、`food_bowl`、`sofa`，之後要在 Telegram 篩選區域只要點 `/settings` → `📍 監控區域` 即可！
5. **Private GitHub 線上更新提示**：若此 Repo 維持 Private，請到 GitHub → Settings → Developer settings → Fine-grained tokens 產生一組僅勾選此 Repo `Contents: Read-only` 的 Token，填入 `setup` 精靈或 `.env` 的 `GITHUB_TOKEN`，即可在 Telegram 一鍵 `/update`！若將 Repo 設為 Public 則無需 Token。

---

## 🧪 本機測試

```bash
cd bot
python -m unittest discover -s tests -v
```
