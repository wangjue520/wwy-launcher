# WWY 啟動器 — ComfyUI / Stable Diffusion WebUI Forge 一鍵部署與啟動工具（Windows）

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · **繁體中文**

**WWY 啟動器**是 Windows 上免費、免安裝、開源（MIT）的 **ComfyUI** 與 **Stable Diffusion WebUI Forge**（Forge Neo / Forge Classic）啟動器、安裝器和工具箱。為不懂 Python 的人設計：不用自己裝 Python 或 Git，環境一鍵部署，出錯有白話說明和「修復」按鈕。

介面支援**繁體中文、简体中文、English、日本語**。第一次開啟時跟隨 Windows 顯示語言，之後可在**啟動器設定 → 介面語言**隨時切換，立即生效。

> 倉庫原名 `forge-webui-launcher`，舊連結和舊版本的「檢查更新」都會自動轉到這裡。

---

## 功能

- **零環境需求**：雙擊 `.bat` 即可，自動下載可攜版 Python 3.13（含雜湊驗證）、建立專屬 `.venv` 並安裝相依套件，完全不動系統裡的 Python。
- **一個啟動器管兩種後端**：ComfyUI 與 Forge WebUI（Neo / Classic），自動辨識安裝類型。
- **一鍵部署**：可攜 Python + Git + 原始碼 + PyTorch 預先下載全自動，斷線後可從中斷處繼續。
- **多實例**：登記或部署多個環境並同時執行（連接埠自動錯開）；只有一個實例時相關介面全部隱藏。
- **共用模型庫**：所有實例共用一份模型（ComfyUI 用 `extra_model_paths`，WebUI 用 `--ckpt-dir` 等），合併時依內容去重，可復原。
- **版本管理**：WebUI / ComfyUI 一鍵更新、任選歷史版本或標籤、一鍵回滾；只換原始碼，不重裝環境。
- **模型下載**：貼上 Civitai / 哩布哩布（LiblibAI）連結即可，支援續傳、SHA-256 校驗、自動存封面與觸發詞。常用模型（Hugging Face）會在 Hugging Face、hf-mirror、**魔搭 ModelScope** 之間測速選最快的線路，4～8 個連線分段下載，持續低速自動換線，下載完核對雜湊。
- **模型管理與 LoRA 整理**：依底模 / 類型自動分資料夾，同步修正已存 ComfyUI 工作流程裡的路徑，可復原。
- **輸出管理**：所有實例的出圖統一瀏覽，可依時間、角色、LoRA、模型、tag、來源實例篩選，支援收藏與多選刪除。
- **圖片資訊**：讀取 / 編輯 A1111、ComfyUI、NovelAI 等來源的生成參數，偵測並下載缺少的模型，一鍵送到 WebUI / ComfyUI。
- **外掛 / 自訂節點**：常用外掛依分支自動配合相容版本，可檢查更新、全部更新、切換版本或回滾。
- **WD14 反推與自然語言描述**（各自獨立環境）。
- **LoRA 訓練器**：[WWY LoRA 訓練器](https://github.com/wangjue520/wwy-lora-trainer) 像其他實例一樣一鍵部署、啟動。
- **報錯診斷**：常見啟動錯誤自動辨識並說明，很多可以一鍵修復。
- **選擇用哪個瀏覽器**：WebUI / ComfyUI / 訓練器頁面可用系統預設瀏覽器、指定瀏覽器（Chrome、Edge…），或開在啟動器自己的視窗裡。
- **網路**：自動偵測正在執行的代理軟體（Clash、v2rayN 等）並使用，關掉後自動改回直連；在中國大陸還會自動使用 GitHub / PyPI / Hugging Face 鏡像。
- **介面風格**：工業終端、新擬物、液態玻璃等多種風格，含淺色 / 深色。

## 快速上手

| | 需求 |
|---|---|
| 系統 | Windows 10（1803 以上）/ 11，64 位元 |
| 顯示卡 | 建議 NVIDIA 6 GB 以上顯存；4 GB 可用低顯存模式；純 CPU 也能跑但很慢 |
| 硬碟 | 至少預留 **25 GB**（Forge 本體與相依套件約 10 GB，一個大模型 2～7 GB） |
| 軟體 | **什麼都不用裝**，Python 和 Git 會自動下載可攜版 |

1. **下載**：倉庫頁面 → **Code → Download ZIP**（或 `git clone`），解壓到**純英文、沒有空格的路徑**，例如 `D:\WWY`。不要在壓縮檔裡直接執行。
2. **第一次啟動**：雙擊 `启动WWY启动器.bat`（「啟動 WWY 啟動器」），命令列視窗會自動準備 Python 與相依套件（第一次約 1～3 分鐘），接著開啟啟動器視窗。
   - 視窗一片白：安裝微軟的 [WebView2 執行階段](https://developer.microsoft.com/microsoft-edge/webview2/)。
   - 介面太大或太小：**Ctrl + 滑鼠滾輪**。
3. **部署**：在**環境部署**頁保持預設的 **Forge Neo**（或選 ComfyUI），選一個空資料夾，按**開始部署**。安裝相依套件可能要 10 分鐘到 1 小時，日誌在動就不是當機。已經有現成安裝（例如整合包）的話跳過這步，直接在**一鍵啟動**頁選它的資料夾。
4. **下載模型**：在**模型下載**頁貼上 [Civitai](https://civitai.com) 模型頁連結 → **取得資訊** → 選檔案 → **下載並放入對應資料夾**，會自動存到對應的資料夾。
5. **啟動**：在**一鍵啟動**頁按**一鍵啟動**，準備好後會自動開啟瀏覽器。關閉時在啟動器按**停止**（會乾淨結束整個行程樹）。

## 文件

- 完整說明（設定檔、模型資料夾對照表、啟動參數、常見問題）在簡體中文 [README](README.md)。
- 圖文教學（PDF，簡體中文，56 頁）：[教程Tutorial/WWY启动器图文教程.pdf](教程Tutorial/WWY启动器图文教程.pdf)

## 隱私

為了知道大約有多少人在用，啟動器會從本倉庫的 `usage-ping` Release 下載幾個位元組的小檔案（每台電腦一次、每個新版本一次、每週與每月各一次），除此之外什麼都不傳（沒有編號、路徑、設定）。不想參與：在 `launcher_config.json` 加上 `"usage_ping": false`。

## 回饋

問題回報與建議請到 [Issues](https://github.com/wangjue520/wwy-launcher/issues)。

## 授權

[MIT](LICENSE)

<sub>關鍵字：ComfyUI 啟動器、Forge 啟動器、Stable Diffusion WebUI Forge 安裝、SD WebUI 一鍵安裝、AI 繪圖本機部署、免安裝可攜版、Windows、整合包、Flux / SDXL / Illustrious、LoRA 訓練、Civitai 下載器、魔搭 ModelScope、Hugging Face、A1111</sub>
