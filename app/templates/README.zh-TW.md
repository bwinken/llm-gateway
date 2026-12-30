# Web UI 前端頁面

[English](README.md)

所有頁面透過 oauth2-proxy + nginx `auth_request` 保護，使用者需先完成 SSO 登入。頁面使用 Jinja2 模板 + Tailwind CSS（已 build 成 `app/static/css/tailwind.css`）+ Chart.js 渲染，全部由本站提供。

## 頁面一覽

```
/                    → 轉到 /dashboard（需 read 或 admin scope）
/dashboard           → 使用者 Dashboard（需 read 或 admin scope）
/admin               → 管理面板（需 admin scope）
/admin/models        → 模型設定（需 admin scope）
/setup               → Claude Code 安裝頁（需 read 或 admin scope；SSO 保護）
disabled.html        → 已停用使用者開啟任何 HTML 路由時，由 AccountDisabledError handler render
/oauth2/sign_out     → 登出（由 oauth2-proxy 處理）
```

---

## `/dashboard` — 使用者 Dashboard

**檔案**：`dashboard.html` ← `dashboard/page.py`（資料：`services/dashboard_view.py`；同一份資料的 JSON：`/dashboard/api/*`）
**權限**：JWT scope 含 `read` 或 `admin`

頁面有淺色與深色兩種主題（`page_themes`；所有顏色都是主題變數，圖表用 `gwColor` 讀顏色，並在 `gw:theme` 時重畫）。左側是側邊導覽（`lg` 以下變成頁面上方的一列區段），列出各區段，由 `gwTabs('dashTabs', 'dashTab')` 一次顯示一個（見 [`base.html`](#basehtml--base-layout)）：**Models**（預設；顯示「N down」/「N queueing」）、**Usage**（本月費用）、**Service accounts**（只有名下有服務帳號的人才有）和 **How to use**。展開中的區段下方列出它的各部分（`data-jump`：開啟該區段並捲到那一部分；捲動時標出目前看到的部分），區段下方另有 *My API key*、*Set up Claude Code* 與 API reference（`/docs`）的連結；最上面的按鈕可以把它收成只剩圖示（`base.html` 的 `gwSideNav`，每個瀏覽器各自記住）。頁首、一張 *Needs your attention* 卡片與預算主卡固定在各區段上方。

### 頁面區塊

| 區塊 | 分頁 | 說明 |
|---|---|---|
| **Header** | — | 「Set up Claude Code」連結（→ `/setup`）與 **My API Key** 按鈕（開啟 key modal） |
| **Needs your attention** | — | 一張卡片，每件事一個項目、左側一條顏色，沒有事就沒有卡片：gateway 換掉的 key、舊格式的 key、client rule 通知、模型更換、自動模式審查的 hook（兩個腳本和 *I don't use auto mode*，hook 來問過之後就消失），以及 *Get started*（帳號本月尚無任何請求時，連到 `/setup`）。client rule 通知（`_client_notices.html`），有未處理項目時才顯示。最上面只有**一組** patch 下載（`.bat` / `.sh`），修正所有腳本能修的項目，並標明哪些通知不在腳本範圍內；有兩則以上時另有 *I've applied everything*。每一列說明一則通知、列出手動設定用的變數，並有 *I've applied it*；各列沒有自己的下載 |
| ↳ **Please regenerate your API key** | — | 使用者自己的 key，或他擁有的服務帳號的 key，早於目前的 256 bits 格式時顯示（`schema.is_legacy_api_key`）。請他在方便更新 client 設定時重新產生；不強制，舊 key 照常可用。使用者重新產生自己的 key 後當場移除 |
| **Spent today（預算主卡）** | — | 今日費用對比 `daily_limit_usd`、Remaining、距重置（當地午夜）時間，以及一條進度條（Remaining 依比例變色：ok < 70 % · warn < 90 % · crit < 100 % · over）。`daily_limit_usd = 0` 時顯示 "No daily budget on this account"。使用者可用任一雲端後端時（token 帶 admin scope 的人一律可用），進度條依後端分段（on-prem 綠、Azure 紫、AWS 橘），下方圖例列出各後端金額，只列使用者有權使用的後端；另有一條細的 **Cloud (Azure + AWS)** 線，顯示今日雲端合計費用對比使用者的雲端上限（`deps.effective_cloud_limit`；無上限時不顯示） |
| **This month** | — | 本月費用、請求數、Tokens in / out（附今日數字） |
| **Base URL** | Models | 所有模型共用的唯一 base URL，不含 `/v1`（每個模型路由有沒有 `/v1` 前綴都能用；由模型名稱決定後端；不再列 `/azure/v1`、`/aws/v1`），附 Copy，以及卡片上能力字母的圖例（T tools、R reasoning、V vision、C prompt cache）與價格的圖例（in / out；模型有自己的 cache 價時加上讀取 / 寫入） |
| **On-Prem Models** | Models | 每個未隱藏的 vLLM 模型一張卡片，依類型分組（各類型並排，一組的寬度等於它的卡片數），順序照唯一的顯示順序：名稱與複製鈕、顯示名稱、實際計費的 in / out 每 1M 價格（per-model → per-type → default，與計費一致）、context 與 max out（`128K · 32K out`）、狀態（available 與 running 數、queued、busy，或 down 與其請求改送的模型）、能力字母；模型有自己的 prompt cache 價或宣告了推理強度等級時多一行（`cache $0.30 read · $3.75 write`、`effort low · medium · xhigh`；*R*、*C* 字母的提示寫出完整規則與價格），都來自 `model_catalog.model_extras`，也就是 `/v1/status` 給的內容。down 或 busy 的卡片為紅色，排隊中為琥珀色。標題列顯示 online / queueing / down 數量 |
| **Azure OpenAI Models** | Models | 僅當 `can_use_azure`，或 token 帶 admin scope 時顯示。未隱藏的 `[azure_models.*]` 以同樣的卡片呈現（價格、cache 價、推理強度等級、context、能力；沒有健康檢查，顯示 *Managed service*）。有權限但尚未設定任何模型時顯示 "Contact your administrator" |
| **AWS Bedrock Models** | Models | 同 Azure，條件為 `can_use_bedrock`（或 token 帶 admin scope）、來源為 `[bedrock_models.*]` |
| **Usage Trend** | Usage | Chart.js 長條圖，近 30 天，依後端（地端 / Azure / AWS）堆疊，可切換 Cost (USD) / Requests |
| **Cost by Model** | Usage | 依後端（On-Prem / Azure / AWS Bedrock）分組的各模型費用，含占比條與甜甜圈圖；This Month / Today 切換與 Refresh 按鈕都會呼叫 `GET /dashboard/api/model-breakdown?period=month\|day` 並原地重繪。使用者無權使用的後端不列入 |
| **Daily Breakdown** | Usage | 近 30 天有請求的日子：請求數、費用、input / output tokens |
| **Connect** | How to use | 唯一的 base URL（根網址：每個模型路由有沒有 `/v1` 都能用，所以 OpenAI SDK、Claude Code、Anthropic SDK 都用它）附 Copy，以及 key 怎麼送（`Authorization: Bearer` 或 `x-api-key`） |
| **Protocols** | How to use | OpenAI 相容、Anthropic Messages、rerank / score，全部用同一個位址：由模型名稱決定後端 |
| **Endpoints** | How to use | 模型 API 的各路由與各自服務的模型類型，以及帳號端點（`/v1/me`、`/v1/status`、`/v1/usage`） |
| **Examples** | How to use | Python（OpenAI SDK）、curl、Anthropic SDK、Claude Code 的 `settings.json`、embeddings 與 rerank，用的是這個帳號自己的第一個 chat / embedding / reranker 模型。範例裡從不放 key：讀 `GATEWAY_API_KEY` |
| **Limits and errors** | How to use | 每日上限與它的 429、並行上限的 429、以 `X-Model-Fallback` 告知的備援、401 / 403 |
| **Service accounts** | Service accounts（獨立區段，只有名下有服務帳號的人看得到） | 每個服務帳號一張卡片：截斷的 API key 與 Copy、Regenerate，每日上限，本月費用 / 請求數 / tokens，以及本月各模型的用量表（後端、請求數、tokens、費用、占該帳號當月的比例） |

### 可執行操作

| 操作 | 路徑 | 說明 |
|---|---|---|
| 查看 API Key | 按鈕 → Modal | 顯示完整 API key，可複製到剪貼簿 |
| Regenerate Key | `POST /dashboard/refresh-key` | 重新產生自己的 API key（舊 key 立即失效）；在 key modal 內操作 |
| Regenerate service account key | `POST /dashboard/app/{id}/refresh-key` | 重新產生所屬服務帳號的 API key（僅 owner 可操作） |
| Copy service account key | 按鈕 | 複製服務帳號的完整 API key |
| Cost by Model 重新整理 | `GET /dashboard/api/model-breakdown?period=` | Cost by Model 卡片用的 JSON（`month` 或 `day`） |
| 頁面資料的 JSON | `GET /v1/me` · `/v1/status` · `/v1/usage` · `/v1/service-accounts` · `/v1/notices`（用 SSO 登入）；完整的 key 是 `GET /dashboard/api/api-key` | 這個頁面本身不使用：給獨立的前端用（見 `docs/architecture.md` 的 *Dashboard*） |
| 下載安裝腳本 | `GET /dashboard/install-claude-code.bat` | 個人化的 Claude Code 安裝腳本（由 `/setup` 連結） |
| 下載設定 patch | `GET /dashboard/client-rules/all/patch.{bat,sh}` | 一個腳本處理帳號所有未處理項目（信件連結指向同一個 URL） |
| I've applied it / everything | `POST /dashboard/client-rules/{id}/resolved` · `/all/resolved` | 隱藏通知；之後整頁重新載入 |
| 下載 key patch | `GET /dashboard/api-key/patch.{bat,sh}` | 從 key 視窗下載：把 `ANTHROPIC_AUTH_TOKEN` 設成目前的 key 並移除 `ANTHROPIC_API_KEY`。*Regenerate* 之後視窗會提示執行它 |

---

## `/admin` — 管理面板

**檔案**：`admin.html` ← `admin/page.py`
**權限**：JWT scope 含 `admin`

淺色、深色兩種主題都支援。左邊是共用的 `_admin_tabs.html` 側邊導覽：**Overview / Users / Clients / Security / Limits / Settings**（透過 `gwSideNav('adminTabs', 'adminTab', 'adminPanels', …)` 在頁內切換，目前分頁的各區塊列在它下面，點了就跳過去），以及 **Models** / **Guide**（連到獨立頁面）；可收成只剩圖示的窄版。各區塊上方只有 **Needs attention** 摘要列：一個 `<details>`，收合時是一行統計（在 Overview 預設展開、其他分頁預設收合，跟著 `gw:tab` 事件切換），所以頁面一打開就看得到目前的區塊。分頁標籤：Users 顯示「N blocked」/「N near limit」（否則顯示帳號總數）；並行上限開啟時 Limits 顯示「limit: monitor|enforce」。

### 頁面區塊

| 區塊 | 分頁 | 說明 |
|---|---|---|
| **Needs attention** | — | 收合時顯示各類數量（模型離線、異常、接近或達到每日上限、被違反的 client rule）；展開後：三欄：gateway 每小時異常掃描（`app/services/anomaly_scan.py`）找出的未結用量異常（嚴重度、使用者/模型、規則、摘要；Ack / Resolve 按鈕）、DOWN 或排隊中的地端模型、今日用量 ≥ 90 % 每日上限的帳號（點擊連到 `?q=<username>#users`）。三欄下方（有才顯示）：被違反的 client rule、待檢視的 service account 擁有者，以及在 Keycloak 已被停用登入、但帳號仍有效的人（offboarding 工作，`app/services/offboarding.py`：點名字開啟帳號，另有連結在 Users 表格列出全部；檢查本身失效時也會在這裡顯示）。都沒有時收合為 "All clear" |
| **關鍵數字** | — | Spend today、Requests today、Active users today、In flight now（並行 lease 數；上限為 `off` 時顯示 "tracking off"）、本月費用 / 請求數 / tokens |
| **DAU Trend** | Overview | Chart.js 柱狀圖，近 30 天 Daily Active Users，右上顯示今日 DAU |
| **Service Account Leaderboard** | Overview | 服務帳號排行榜，按月費用降序 top-10 |
| **User Leaderboard** | Overview | 使用者排行榜，按月費用降序 top-10，顯示 display_name、org_code badge |
| **Department Usage** | Overview | 依 org_code 分組：Users、Cost、Input / Output Tokens、Reqs；超過 15 列時前端分頁 |
| **Export Usage Report** | Overview | 選擇月份區間（最多 24 個月）→ **Download xlsx**（`GET /admin/api/export/usage.xlsx`，4 個工作表）或 **Backend costs (CSV)**（`GET /admin/api/export/user-backend-costs.csv`，每列為「月份 × 帳號」，分 On-prem / Azure / Bedrock 費用欄） |
| **Access review** | Users | 在 *Special access* 列下方：選部門（或全部）→ **Download xlsx**（`GET /admin/api/export/access-review.xlsx`），給主管逐一確認的活頁簿：權限、額度、key 年齡與最後使用時間、擁有者、該確認的事。不含 API key |
| **User Management** | Users | Users / Apps 子切換、後端搜尋（`q`，對 username / display_name / org_code 做 ILIKE）、後端分頁（`limit/offset`、`app_limit/app_offset`）、**Export Users (CSV)**（`GET /admin/api/export/users.csv`）。Users 表格：User、API Key（View Key，下方顯示 *used N d ago* / *never used* — 超過 90 天變琥珀色 — 舊格式 key 另標 *old format*；滑鼠移上去可看 key 的發放與最後使用時間）、Total Spend、Daily Limit（+ *Cloud $*）、Actions。Apps 表格另有可編輯的 Owner 欄。狀態篩選多了 **Older-format API key**（`legacy_key`）與 **Key unused 90+ days**（`stale_key`），供權限審查使用 |
| **Concurrency Limit** | Limits | 模式（`off` / `monitor` / `enforce`）+ 每帳號上限（≥ 1）→ `POST /admin/concurrency-limit`；顯示目前進行中的請求數、帳號數與最忙的帳號。切到 Enforce 前會要求確認 |
| **Default Daily Limit** | Limits | `POST /admin/default-limit` — 寫入 `[app].default_daily_limit_usd`，並批次將 `0 < daily_limit_usd < new_floor` 的使用者拉高到新 floor（`daily_limit_usd = 0` 的使用者是刻意設成 $0，不會被改動） |
| **Cloud Daily Limit** | Limits | `POST /admin/cloud-limit` — 每位使用者每日 Azure + AWS 合計費用的預設上限（`[app].cloud_daily_limit_usd`），套用於有雲端權限且沒有自訂 *Cloud $* 的使用者。留空 = 無預設上限；0 = 拒絕雲端 |
| **Cloud Budget Fallback** | Limits | 勾選框 → `POST /admin/cloud-budget-fallback`。開啟時，超過雲端上限的 `/v1/*` 雲端請求改由地端模型服務，而非回 429（整體每日上限仍然有效；`/azure/v1/*` 與 `/aws/v1/*` 永不 fallback） |
| **Create Service Account** | Users | Name（照輸入的使用，不加前綴）、Daily Limit、Owners（owner 選擇器：輸入即搜尋，從符合的既有使用者中挑選）→ `POST /admin/users/create`，原地處理（錯誤以 toast 顯示，新的一列載入表格）。服務帳號建立時即免除並行上限 |
| **Site Links** | Settings | Support Bot URL（每頁右下角的浮動按鈕）與 Install Guide URL（`/setup` 上的卡片）→ `POST /admin/site-links`。只接受 `http(s)://` 或站內相對路徑；留空則隱藏 |
| **Client rules** | Clients | 內建檢查（`client_checks.py`，CC001…）的設定與違規名單、Claude Code 版本分布、*Mail everyone* 與 *Test the combined mail*（所有開啟中的規則列在同一封信、附一份合併 patch）、寄信紀錄（每一封嘗試寄出的信：收件地址、規則、原因、成功或失敗；可篩選、搜尋、分頁）、淘汰中／已退役規則；見 `docs/architecture.md` 的 Client rules。 |
| **IP Allowlist** | Security | API IP 白名單的模式與規則；見 `docs/architecture.md`。 |
| **Guardrails** | Security | 裁判模型（一般的 LLM 或 VLM）與它的政策。兩組共用的部分：四個範圍（輸入 / 輸出 × 雲端 / 地端）各自讓裁判讀輸入的哪些部分、串流怎麼處理（每 N 個 chunk 邊送邊判斷並截斷、結束後判斷、或整段扣住）。接著每組一塊，**DLP**（資料）與 **Conduct**（行為）：各範圍的模式、fail open / closed 與政策文字，這一組的類別與各範圍的規則，以及這一組的拒絕訊息。裁判是否看圖片、最多幾張，是否先 thinking、回覆是否用 structured output；裁判怎麼被問；*Try a text or an image*。就地儲存；見 `docs/architecture.md`。 |
| **Audit Log** | Security | `audit_log` 最新 20 筆（Asia/Taipei 時間、誰從哪個位址、method + route、狀態碼、對象與送出欄位的一行摘要），以及 **Download CSV (last 365 days)**（`GET /admin/api/export/audit-log.csv`）。`/admin`、`/dashboard` 的每一個寫入、每次顯示完整 key、每次匯出都會記錄；密鑰一律遮蔽 |

### Actions 欄

每筆 user / app 列由左至右有以下按鈕：

| 按鈕 | 路徑 | 顯示於 | 行為 |
|---|---|---|---|
| **Azure** | `POST /admin/users/{id}/toggle-azure` | 每一列 | 翻轉 `can_use_azure`（已授權為紫色，未授權為 ghost）。原地更新 |
| **AWS** | `POST /admin/users/{id}/toggle-bedrock` | 每一列 | 翻轉 `can_use_bedrock`（已授權為橘色，未授權為 ghost）。原地更新 |
| **Waive** | `POST /admin/users/{id}/toggle-concurrency-waive` | 非 admin 列 | 翻轉 `concurrency_waived`（已免除為綠色）。原地更新 |
| **Disable / Enable** | `POST /admin/users/{id}/toggle-disable` | 非 admin 的 user 列、所有 app 列 | 翻轉 `is_disabled`（停用時為警示黃的 "Enable"）。後端禁止停用自己。完整 POST → redirect |
| **Delete** | `POST /admin/users/{id}/delete` | 非 admin 的 user 列、所有 app 列 | 刪除使用者及參照它的資料（擁有關係、異常紀錄、lease）；用量紀錄保留供計費／稽核；不可刪除自己。完整 POST → redirect |

Actions 欄的每個按鈕都會先要求確認。原地更新的切換按鈕（Azure、AWS、Waive）在 bubble 階段處理，排在表單自己的 `onsubmit` 確認之後，所以按取消不會送出任何請求；按確定後以 `Accept: application/json` 送出 POST，取回新的旗標值後只重繪該按鈕；沒有這個 header 時端點仍回傳傳統的 303 → `/admin`。

### 其他操作

| 操作 | 路徑 | 說明 |
|---|---|---|
| Update Daily Limit | `POST /admin/users/{id}/limit` | 修改使用者的每日費用上限（有限值且 ≥ 0；0 代表 $0 預算） |
| Update Cloud $ | `POST /admin/users/{id}/cloud-limit` | 使用者自己的 Azure + AWS 每日上限。只對有 Azure 或 AWS 權限的使用者及 admin 顯示；placeholder 顯示預設值；留空則回到預設，0 為拒絕雲端 |
| Set Owners | `POST /admin/users/{id}/owner` | Apps 表格：替換 App 的 owner（以逗號分隔的 username） |
| View API Key | `GET /admin/users/{id}/api-key` | 清單只帶遮罩後的 key；modal 每次針對單一帳號取得完整 key（會記入稽核紀錄） |
| Regenerate Key | `POST /admin/users/{id}/refresh-key` | 重新產生任意使用者的 API key（在 key modal 內操作） |
| Ack / Resolve 異常 | `POST /admin/api/anomalies/{id}/ack` · `/resolve` | 在 Needs attention 面板操作 |

> Limit 與 Cloud $ 以 `fetch` 送出，成功 / 失敗時輸入框閃綠 / 紅，不重新載入頁面。Cloud Budget Fallback 勾選框送出明確的 `enabled=on|off`（停用中的控制項不會出現在 `FormData` 裡）。會重新載入的操作（Disable、Delete、搜尋、分頁、表單 POST）會從 `sessionStorage` 還原捲動位置與 Users / Apps 子切換；目前分頁則由 `gwTabs` 的 `sessionStorage` 備援還原，因為每個 POST 都會 redirect 到不帶 hash 的 `/admin`。

同一個 router 另提供頁面本身不使用的 JSON 端點：`GET` / `POST /admin/users`、`PATCH /admin/users/{id}`、`GET /admin/api/anomalies`。

---

## `/admin/models` — 模型設定

**檔案**：`admin_models.html` ← `admin/model_config.py`
**權限**：JWT scope 含 `admin`

建構在 `GET` / `PUT /admin/api/config` 之上的主從式（master–detail）編輯器，左邊使用同一個 `_admin_tabs.html` 側邊導覽（Overview / Users / Clients / Security / Limits / Settings 連回 `/admin#<tab>`；Models 為作用中）。刻意做成獨立頁面：它的 URL hash 就是目前選取的項目，而且未儲存變更的離頁警告必須在換頁時觸發。

### 頁面區塊

| 區塊 | 說明 |
|---|---|
| **模型清單**（左） | 可搜尋（alias、real model / deployment / model ID、display name）。分組：On-prem (vLLM)（再依類型分組）、Azure OpenAI、AWS Bedrock，各自顯示數量與 **+ Add**。Badge：`vlm`（雲端）、`think`（`is_reasoning`）、`429→<alias>`（rate-limit fallback）、`hidden`。琥珀色圓點 = 上次儲存後有修改；紅點 = 缺少必填欄位。最上方是 **Fallbacks & pricing** 項目 |
| **模型編輯器**（右） | 標題列顯示後端、類型、服務路徑與「被哪些模型當作 fallback」；**Duplicate** / **Rename** / **Delete**。區段：**Connection**（類型 + vLLM `real_model` / `base_url` / `api_key`；Azure `endpoint` / `deployment` / `api_key`；Bedrock `model_id` / `region` / `api_key` / `endpoint` / IAM 金鑰組，機密欄位遮罩並可 Show）、**Routing & visibility**（是否列在 `/v1/models` ↔ `hidden`；vLLM 與 Bedrock（僅限 Claude）的 `native_messages`；雲端的 `rate_limit_fallback` 與解析後的鏈，最多 3 跳）、**Pricing overrides**（input / output / cached input $/1M；留空 = 類型預設）、**Reasoning**（`is_reasoning`、接受的 `reasoning_efforts`、針對不接受等級的 `reasoning_effort_map`：對應或移除）、**Metadata**（`display_name`、`context_window`、`max_output_tokens`、`supports_tools` / `vision` / `prompt_caching`） |
| **Fallbacks & pricing** | vLLM、Azure、Bedrock 各自的 per-type fallback 下拉選單（`fallback`、`azure_fallback`、`bedrock_fallback`；留空 = 自動），以及類型定價表（Default + 各類型的 input / output $/1M） |
| **未儲存變更列** | config 與上次載入的快照不同時，固定顯示 Discard / Save |

### 行為

- 選取狀態存在 URL hash（`#vllm/<alias>`、`#azure/<alias>`、`#bedrock/<alias>`、`#settings`），重新整理後仍停在原處。
- 已儲存的密鑰（`api_key`、Bedrock 的 `aws_secret_access_key`）不會傳到頁面：`GET /admin/api/config` 送來的是 `<stored:…>` 參照，畫面上顯示成空白輸入框，提示 *saved — type to replace*，也沒有 Show 按鈕。沒有動它時，參照留在 `config` 裡，存檔時伺服器沿用原值（重新命名、複製也一樣）；輸入新值就會取代。
- 每個輸入欄位都透過 `setField` 直接寫入頁面的 `config` 物件（依 `data-kind` / `data-alias` / `data-field` / `data-t` 轉型；選填欄位留空即刪除該 key）。儲存時不會重新從 DOM 收集 — DOM 中只有目前選取模型的表單。
- 是否有未儲存變更以 `JSON.stringify(config)` 與上次儲存的快照比對；Ctrl/Cmd+S 儲存，`beforeunload` 會提出警告。
- Add / Duplicate / Rename 共用同一個對話框，強制 alias 在三種後端間不可重複。Rename 與 Delete 會一併更新或清除類型 fallback 及 `rate_limit_fallback` 的參照。

### 可執行操作

| 操作 | 路徑 | 說明 |
|---|---|---|
| Add Model | 按鈕 → 對話框 | 選擇後端、類型與 alias，建立空白項目後再填寫 |
| Duplicate / Rename / Delete | 編輯器標題列 | 將所有設定複製到新 alias（預設 `<alias>-copy`）/ 改名 / 刪除（儲存後生效） |
| Set Fallback | Fallbacks & pricing | 各後端的 per-type fallback 模型 |
| Edit Pricing | Fallbacks & pricing / 模型編輯器 | 類型定價表，或 per-model 覆寫 |
| Save | `PUT /admin/api/config` | 任何模型缺必填欄位時前端拒絕儲存；後端驗證（含跨後端 alias 衝突）通過後才寫入 `config.toml` 並重新載入 |
| Discard | 按鈕 | 還原為上次載入的設定 |

---

## `/setup` — Claude Code 安裝頁

**檔案**：`setup.html` ← `web_ui.py`
**權限**：JWT scope 含 `read` 或 `admin`（SSO 保護；nginx 不對 `/setup` 跳過 oauth2-proxy）

單一用途頁面，引導使用者安裝 Claude Code CLI：(1) 下載個人化安裝腳本（`GET /dashboard/install-claude-code.bat`，伺服器端把使用者的 API key 填進去；伺服器上缺少 `setup/install-claude-code.bat` 時，頁面改為請使用者聯絡維運人員），(2) 執行，(3) `~/.claude/settings.json` 設定參考，依主題列出支援的 `env` key。下方另有收合的 Troubleshooting 區塊。若 admin 有設定 `install_guide_url`（Admin → Settings → Site Links），步驟上方會多一張醒目的「Step-by-step Install Guide」卡片。

原本的 CA 憑證分頁（以及 `/setup/files/<name>` 下載路由）已移除 — gateway 不再提供憑證安裝程式。

---

## `disabled.html` — 帳號停用頁面

**檔案**：`disabled.html` ← 由 `app/main.py` 內 `AccountDisabledError` 全域 handler render

獨立的樣式化錯誤頁面（不含 `base.html` 框架），當已停用的使用者透過瀏覽器開啟任何路由時，以 HTTP 403 回傳。Handler 依 `Accept` header 區分：

- `Accept` 含 `text/html` → render 此頁（Account Disabled 標題 + 說明 + Sign Out 按鈕，連到 `/oauth2/sign_out`）
- 其他 → JSON 403 `{"detail": "Account disabled. Contact your administrator."}`（SDK 與 curl 用）

Admin 在 auth 階段免檢查停用旗標，因此這頁永遠不會擋到 admin 登入修復狀態。

---

## 共用元件

### `base.html` — Base Layout

所有頁面的共用框架：

- **Navbar** — Logo（App title 首字母）+ App title（→ `/dashboard`）、Setup 連結、Admin 連結（admin scope 時顯示）、顯示名稱 + org_code badge、Logout 按鈕
- **Footer** — Copyright + 年份 + App title
- **Support Bot 按鈕** — 右下角浮動連結，只在有設定 `support_bot_url`（Admin → Site Links）時顯示；透過 `get_site_links` 模板全域函式讀取
- **`gwTabs(barId, storageKey)`** — 頁面分頁：分頁列中的按鈕帶 `data-tab="x"`，面板帶 `data-panel="x"`（多個面板可共用同一名稱）。目前分頁取自 URL hash，否則取 `sessionStorage[storageKey]`（表單 POST 會 redirect 到不帶 hash 的網址），再否則為第一個分頁。每次切換後觸發 `resize` 事件，讓隱藏分頁內的圖表正確計算尺寸
- **Tooltip** — 任何帶 `gw-tip` + `data-tip` 的元素（長文字加 `gw-tip-wide`）
- **前端檔案** — Tailwind CSS、Chart.js、Roboto + Roboto Mono 字型，都在 `app/static/`，用 `static_url(...)` 引用，不再從 CDN 載入。模板加了新的 class 之後，執行 `bash scripts/build_css.sh` 並 commit 樣式表（[docs/frontend-build.md](../../docs/frontend-build.md)）

### `_admin_tabs.html` — 管理側邊導覽

依序是快速搜尋、各分頁、Models 與 Guide，以及 *My dashboard*；可收成只剩圖示（`gwSideNav`，記在 `localStorage` 的 `gw-side`）。由 `admin.html`（`on_admin_page = true`：Overview / Users / Clients / Security / Limits / Settings 為 `data-tab` 按鈕）與 `admin_models.html`（`on_admin_page = false`：改為連到 `/admin#<tab>` 的連結）引入。其後是兩個連到獨立頁面的連結：**Models**（`/admin/models`）與 **Guide**（`/admin/guide`，該頁設定 `admin_section = 'guide'`，讓自己的分頁顯示為作用中）。

### 片段模板（Partials）

| 檔案 | 使用處 | 內容 |
|---|---|---|
| `_client_notices.html` | `dashboard.html` | *Action needed* 面板。通知要改這裡，不是改 `dashboard.html` |
| `_admin_user_table.html` | `admin.html`；`GET /admin/user-table` 單獨回傳 | Users / Apps 表格，共用一個 row macro：欄位改這裡，不要改兩份 |
| `_admin_macros.html` | `admin.html`、`_admin_user_table.html` | 管理頁與其片段共用的 Jinja macro |

### 認證流程

```
Browser → Nginx → auth_request /oauth2/auth → oauth2-proxy 驗證 cookie
                                ↓ 通過
                  Nginx 注入 Authorization: Bearer <JWT>
                                ↓
                  FastAPI → get_web_user() 解析 JWT
                                ↓
                  根據 scopes 決定頁面存取權限
```

| Scope | 可存取頁面 |
|---|---|
| `read` | `/`、`/dashboard`、`/setup` |
| `admin` | `/`、`/dashboard`、`/setup`、`/admin`、`/admin/models` |

### 登出

Logout 按鈕指向 `/oauth2/sign_out`，由 oauth2-proxy 清除 session cookie 並導回登入頁。
