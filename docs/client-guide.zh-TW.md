# Client 使用指南

[English](client-guide.md) · [回到 README](../README.zh-TW.md)

說明各種 client 怎麼接上 gateway：base URL、SDK 範例、各 client 的 tool calling 設定，以及會收到哪些回應需要處理。

所有請求都用你的 gateway API key 認證，可以放在 `Authorization: Bearer <key>` 或 `x-api-key: <key>` 標頭。API key 在 Web 儀表板上取得。

請使用 `https://`。打到 `http://` 的請求會被轉址（308），但有些 client 在轉址時會丟掉 API key 或 request body，所以請直接把 base URL 設成 `https://`，不要依賴轉址。

## Base URL

| Base URL | 服務範圍 | 列出的模型 |
|---|---|---|
| `https://your-gateway/v1` | 全部：地端 vLLM，加上你有權限的 Azure / AWS Bedrock 模型 | vLLM 模型；帳號有授權時另含 Azure、Bedrock 模型 |
| `https://your-gateway/azure/v1` | 只有 Azure OpenAI | 只有 Azure 模型 |
| `https://your-gateway/aws/v1` | 只有 AWS Bedrock | 只有 Bedrock 模型 |

**沒有特殊理由就用 `/v1`。** 選模型名稱就等於選後端，一個 base URL 全部涵蓋。只有在某個 client 絕對不能碰到其他後端時，才用 `/azure/v1` 或 `/aws/v1`。

所有路由也都接受不帶 `/v1` 的路徑（`/chat/completions`、`/messages`…），base URL 少寫 `/v1` 的 client 一樣能用。

模型名稱打錯在任何介面上都不會報錯：請求會由該介面的預設模型回答，回應帶 `X-Model-Fallback` 標頭說明。

## OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(base_url="https://your-gateway/v1", api_key="sk-your-api-key")

resp = client.chat.completions.create(
    model="my-model",              # GET /v1/models 列出的任一 alias
    messages=[{"role": "user", "content": "Hello!"}],
)

emb = client.embeddings.create(model="bge-m3", input=["The quick brown fox"])
```

## Anthropic SDK 與 Claude Code

```python
from anthropic import Anthropic

client = Anthropic(base_url="https://your-gateway", api_key="sk-your-api-key")  # gateway 的 key，不是 Anthropic 的
resp = client.messages.create(
    model="my-model",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}],
)
```

```bash
ANTHROPIC_BASE_URL=https://your-gateway \
ANTHROPIC_AUTH_TOKEN=sk-your-api-key \
claude
```

`/v1/messages` 適用所有後端：vLLM 模型會轉成 OpenAI chat completions，Azure 模型走 Responses API，Bedrock 模型走 Converse。串流、tool use、圖片、推理內容（`thinking` block）在每個後端都支援。下游長時間沒有輸出時，gateway 每 10 秒送一次 `ping`，Claude Code 不會因此斷線。串流若在生成途中被切斷，會以可重試的 `overloaded_error` 結束，不會假裝這一輪已經完成。

Windows 使用者可以在 Web UI 的 **Setup** 頁面下載已經設定好的 Claude Code 安裝程式（使用者不在 Windows 上的站台可能已關閉這個頁面）。

## 其他端點

| 端點 | 用途 |
|---|---|
| `GET /v1/models` | 你的帳號可以用的模型 |
| `GET /v1/me`、`/me` | 你的權限（地端 / Azure / AWS）和今日額度：上限、已用、剩餘、重置時間。額度用完時一樣可以查。見[查詢額度](#查詢額度) |
| `GET /v1/status` | 你可以用的模型，以及每個模型是否正常、目前負載和價格。見[模型狀態](#模型狀態) |
| `GET /v1/usage` | 你每天的用量，以及今天和本月各模型的用量。見[用量紀錄](#用量紀錄) |
| `GET /v1/service-accounts` | 你名下的服務帳號，以及各自的上限和本月用量。見[服務帳號](#服務帳號) |
| `GET /v1/notices` | dashboard 要你修正的 client 設定。見[通知](#通知) |
| `POST /v1/notices/resolved` | 告訴 gateway 你已經套用修正，全部或指定的通知。見[通知](#通知) |
| `GET /v1/settings` | 工具可以幫你設定的 client 設定，每項都帶有說明、對你的帳號的建議值和其他選項。見[設定](#設定) |
| `POST /v1/events` | 安裝工具回報它幫你安裝、更新或移除了什麼。見[安裝事件](#安裝事件) |
| `POST /auth/api-key` | 用你在 Keycloak 登入拿到的 access token 換你的 API key，terminal 工具的登入方式。見[從 terminal 工具登入](#從-terminal-工具登入) |
| `POST /v1/embeddings` | Embeddings（僅 vLLM） |
| `POST /v1/rerank`、`/v1/score` | Rerank |
| `POST /v1/messages/count_tokens` | 計算 Anthropic 請求的 token 數（不計費） |
| `POST /v1/tokenize` | vLLM tokenizer pass-through（不計費） |
| `POST /v1/chat/completions/render` | 查看模型實際收到的內容：套用 chat template 後的 prompt，不做生成，不計費。用法寫在 `/docs` |
| `POST /azure/v1/responses` | Azure Responses API 原生 pass-through，需要 `previous_response_id`、`store` 等功能時使用 |
| `POST /v1/systemone` | 型別化決策，見 [System One](#system-one) |

```bash
curl https://your-gateway/v1/rerank \
  -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "bge-reranker-v2-m3", "query": "What is AI?", "documents": ["AI is...", "Machine learning is..."]}'
```

## 為你的應用命名

Gateway 會記錄每個請求來自哪個程式，讓維運的人看得到實際有哪些工具在用。現成的工具靠它本來就會送的資訊辨識（Claude Code、Roo Code、OpenAI 和 Anthropic SDK、`curl`…）。你自己寫的程式看起來就是它用的 SDK，例如 `openai-python`，除非它在 `X-Title` 標頭裡報上名字：

```python
client = OpenAI(
    base_url="https://your-gateway/v1",
    api_key="sk-your-api-key",
    default_headers={"X-Title": "invoice-bot"},
)
```

Anthropic SDK 一樣用 `default_headers`；建立在 Claude Code 或 Claude Agent SDK 上的應用則設定 `ANTHROPIC_CUSTOM_HEADERS="X-Title: invoice-bot"`。名稱請簡短而且固定：存下來時會轉成小寫，英數字、`.` 和 `-` 以外的字元都變成 `-`，超過 40 個字元會截斷。這個標頭可以不送，它只是標示請求，不影響權限、上限或計費。無人值守的程式仍然應該有自己的[服務帳號](#服務帳號)。

## 查詢額度

```bash
curl https://your-gateway/v1/me -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "account",
  "username": "alice",
  "display_name": "Alice",
  "legacy_key": false,
  "org_code": "RD1",
  "api_key": {"masked": "sk-xxxxxxxx…xxxx", "created_at": "2026-09-02T10:15:00+08:00"},
  "site": {
    "title": "LLM Gateway", "api_base": "https://your-gateway/v1",
    "links": {"docs": "https://wiki.example/llm-gateway"},
    "setup_page": true, "installer": true
  },
  "daily": {
    "limit_usd": 10.0, "used_usd": 3.25, "remaining_usd": 6.75,
    "requests": 42, "input_tokens": 120000, "output_tokens": 18000,
    "enforced": true, "timezone": "Asia/Taipei",
    "resets_at": "2026-10-14T00:00:00+08:00", "resets_in_seconds": 30120
  },
  "backends": {
    "onprem": {"access": true,                        "used_usd": 1.25, "remaining_usd": 6.75},
    "azure":  {"access": true,  "used_usd": 2.0,  "remaining_usd": 0.5},
    "aws":    {"access": false,                       "used_usd": 0.0,  "remaining_usd": 0.0}
  },
  "cloud": {"limit_usd": 2.5, "used_usd": 2.0, "remaining_usd": 0.5},
  "cloud_budget_fallback": false,
  "concurrency": {"mode": "enforce", "limit": 8}
}
```

- `daily` 是今日的總額度，所有後端的花費都算在裡面。一天以 `Asia/Taipei` 的日曆日計算。
- 每個帳號都有每日上限，沒有「不限」。上限為 `0` 代表額度是 $0，所有請求都會被拒絕。
- `backends.<name>.remaining_usd` 是今天在該後端還能花多少：Azure / AWS 取雲端額度剩餘和總額度剩餘中較小的那個，地端就是總額度剩餘；沒有權限時為 `0`。各後端的剩餘共用同一份額度，不能相加：以上面的例子，在 Azure 花掉 $0.50 之後，地端只剩 $6.25。
- `cloud` 只在你有雲端權限、且有雲端每日上限（管理員設的預設值，或單獨為你設的值）時才會出現：今天 Azure 和 AWS 合計還能花多少，兩邊自由分配。它也會限制兩個雲端後端的 `remaining_usd`（以上面的例子，雲端只剩 $0.50）。沒有這個欄位時，雲端只受 `daily` 總額度約束。地端沒有自己的上限。
- 只有在 `used_usd` 已達上限時才會拒絕請求，所以當天最後一個請求可能會稍微超出上限。
- `enforced: false` 代表超額時 gateway 只記 log，不會回 429。
- `cloud_budget_fallback: true` 代表雲端每日上限用完時，`/v1/*` 的請求會改由地端模型回答，而不是回 429。
- 用 API key 呼叫時回應裡沒有 `is_admin`：key 不帶管理員權限，也無法說明持有人是不是管理員。只有改帶 SSO 的 access token（見下）時才會有這個欄位，值是 `true` 或 `false`。沒有這個欄位就當作「不知道」。
- `legacy_key: true` 代表你的 key 是較舊、較弱的格式，方便時請到 dashboard 重新產生。任何端點都不會回傳 key 本身。
- `api_key.masked` 足以認出是哪一把 key（開頭和最後四碼），但不能拿來用；`created_at` 是發出的時間。`org_code` 是你的部門，登入資料沒有部門時不會有這個 key。`site` 是工具在數字周圍要顯示的東西：站台的 `title`、範例裡要印的 `api_base`、管理員設定的 `links`（只有有設定的），以及 Setup 頁和 Windows 安裝檔是否可用。
- 程式也可以改用登入時拿到的 SSO access token 來打這些帳號端點（`/v1/me`、`/v1/status`、`/v1/usage`、`/v1/service-accounts`、`/v1/notices`、`/v1/settings`）：`Authorization: Bearer <access token>`。回應相同，只多兩件事：`is_admin`（`true` 或 `false`），以及 `/v1/service-accounts` 會說出每個應用程式替誰送過請求（`sent_for`）。token 會過期、key 不會，所以多數工具只用 token 換一次 key（見「從 terminal 工具登入」），之後都用 key。模型 API（chat、messages、embeddings）只收 key。
- `concurrency.limit` 是你的 key 同時可以進行幾個請求。`"mode": "off"` 代表不限，此時不帶 `limit`。

## 模型狀態

```bash
curl https://your-gateway/v1/status -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "status",
  "onprem": {"total": 3, "up": 2, "down": ["glm-4.6"]},
  "models": [
    {"id": "qwen3-coder", "backend": "onprem", "type": "llm", "state": "up",
     "running": 2, "waiting": 0, "display_name": "Qwen3 Coder", "context_window": 131072,
     "is_reasoning": true, "input_price_per_1m": 0.5, "output_price_per_1m": 1.5,
     "cached_input_price_per_1m": 0.05,
     "reasoning_efforts": ["low", "medium", "xhigh"], "reasoning_effort_rewrites": {"high": "xhigh"}},
    {"id": "glm-4.6", "backend": "onprem", "type": "llm", "state": "down",
     "input_price_per_1m": 0.5, "output_price_per_1m": 1.5},
    {"id": "bge-m3", "backend": "onprem", "type": "embedding", "state": "up",
     "input_price_per_1m": 0.02, "output_price_per_1m": 0.0},
    {"id": "gpt-5", "backend": "azure", "type": "llm", "state": "unchecked",
     "context_window": 400000, "input_price_per_1m": 1.25, "output_price_per_1m": 10.0,
     "cached_input_price_per_1m": 0.125}
  ]
}
```

- `models` 列出你的 key 看得到的每個模型，所有類型都有（`/v1/models` 只列對話模型）：先是地端，再來是你有權限的雲端後端，順序和 dashboard 一樣。
- `backend` 是 `onprem`、`azure` 或 `aws`，和 `/v1/me` 用的名稱相同。
- `state`：地端模型是 `up` 或 `down`，也就是 gateway 健康檢查最近一次看到的狀態；雲端模型是 `unchecked`，因為 gateway 不探測雲端。
- `running` / `waiting` 是地端伺服器正在處理和排隊中的請求數，只有伺服器有回報時才會出現。
- `input_price_per_1m` / `output_price_per_1m` 是實際計費的價格，單位是每 100 萬 token 的美元。
- `cached_input_price_per_1m` / `cache_write_input_price_per_1m` 是 input 中由 prompt cache 提供（讀取）或寫進 cache（寫入）那部分的計費價格，單位同上。管理員有設定才會出現；沒有時那些 token 照 `input_price_per_1m` 計費。價格只套用在後端回報為 cache 讀取或寫入的 token 上（即 `/v1/usage` 的 `cached_input_tokens` / `cache_write_input_tokens`）；地端伺服器要用 `--enable-prompt-tokens-details` 啟動才會回報。
- `reasoning_efforts` 列出 gateway 會原樣轉送給模型的推理強度等級，由弱到強；`reasoning_effort_rewrites` 列出會改送另一個等級的（`{"high": "xhigh"}`：要求 `high` 的請求送到模型時是 `xhigh`）。兩者都沒列到的等級會從請求中拿掉（不會被拒絕），模型改用它自己的預設值。`reasoning_efforts: []` 表示這個模型不吃 effort，這個欄位一律會被拿掉。管理員沒替模型宣告時兩個 key 都不會出現，gateway 會照你送的轉送。
- `display_name`、`context_window`、`max_output_tokens` 和能力旗標（`supports_tools`、`supports_vision`、`supports_prompt_caching`、`is_reasoning`）在管理員有設定時才會出現，和 `/v1/models` 相同。欄位不會是 `null`：沒有值時就沒有這個 key。
- `onprem` 是地端模型的統計：總數、正常的數量、以及離線模型的名稱。
- 指定的模型離線時，只要同類型還有模型正常，請求會由那個模型回答（回應會帶 `X-Model-Fallback`）。

## 用量紀錄

```bash
curl "https://your-gateway/v1/usage?days=3" -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "usage",
  "timezone": "Asia/Taipei",
  "days": [
    {"date": "2026-10-11", "requests": 0,  "input_tokens": 0,      "output_tokens": 0,     "cost_usd": 0.0},
    {"date": "2026-10-12", "requests": 31, "input_tokens": 98000,  "output_tokens": 12500, "cost_usd": 4.1},
    {"date": "2026-10-13", "requests": 42, "input_tokens": 120000, "output_tokens": 18000, "cost_usd": 3.25}
  ],
  "today": {
    "date": "2026-10-13",
    "requests": 42, "input_tokens": 120000, "output_tokens": 18000, "cost_usd": 3.25,
    "models": [
      {"model": "qwen3-coder", "backend": "onprem", "type": "llm",
       "requests": 30, "input_tokens": 90000, "output_tokens": 13000, "cost_usd": 1.25},
      {"model": "gpt-5", "backend": "azure", "type": "llm",
       "requests": 12, "input_tokens": 30000, "output_tokens": 5000, "cost_usd": 2.0}
    ]
  },
  "month": {
    "month": "2026-10",
    "requests": 412, "input_tokens": 1310000, "output_tokens": 164000, "cost_usd": 42.1,
    "models": [
      {"model": "qwen3-coder", "backend": "onprem", "type": "llm",
       "requests": 380, "input_tokens": 1200000, "output_tokens": 150000, "cost_usd": 30.0},
      {"model": "gpt-5", "backend": "azure", "type": "llm",
       "requests": 32, "input_tokens": 110000, "output_tokens": 14000, "cost_usd": 12.1}
    ],
    "sources": [
      {"source": "own_key",
       "requests": 372, "input_tokens": 1190000, "output_tokens": 148000, "cost_usd": 38.6,
       "models": [
         {"model": "qwen3-coder", "backend": "onprem", "type": "llm",
          "requests": 340, "input_tokens": 1080000, "output_tokens": 134000, "cost_usd": 26.5},
         {"model": "gpt-5", "backend": "azure", "type": "llm",
          "requests": 32, "input_tokens": 110000, "output_tokens": 14000, "cost_usd": 12.1}
       ]},
      {"source": "service_account", "service_account": "hr-chat", "description": "HR 問答頁面",
       "requests": 40, "input_tokens": 120000, "output_tokens": 16000, "cost_usd": 3.5,
       "models": [
         {"model": "qwen3-coder", "backend": "onprem", "type": "llm",
          "requests": 40, "input_tokens": 120000, "output_tokens": 16000, "cost_usd": 3.5}
       ]}
    ],
    "rank": {"by_cost": 5, "by_tokens": 8, "of": 120}
  }
}
```

- `days` 每個 `Asia/Taipei` 日曆日一筆，由舊到新，最後一筆是今天（仍在累計）。沒有用量的日子也會出現，數值為 0。`?days=` 決定回傳幾天：1 到 90，預設 7。
- `today` 和 `month` 分別是今天和本月到目前為止的合計，`models` 依模型和後端分列，順序和 dashboard 一樣。
- 和 dashboard 一樣，`today` 和 `month` 不包含你已經沒有權限的雲端後端；`days` 則全部都算，和每日額度的算法一致。
- `today` 和 `month` 裡的 `sources`（範例只列出本月的）是同一份用量依「從哪裡進來」拆開，也就是 dashboard 的 *Usage Flow* 卡片。`own_key` 是你用自己的 API key 送的；每個 `service_account` 是一個你登入過、替你送請求的應用（見[下方](#有自己使用者的應用x-on-behalf-of)），名稱在 `service_account`，管理員有寫說明時會附上 `description`。每一筆都有自己的合計和 `models`。它們是該期間用量的一部分，不是額外的，加總等於該期間的合計。沒有用量的來源不會出現，所以完全沒用量時是空陣列。之後可能新增其他 `source` 值：遇到不認得的請略過。
- 模型列可能帶有 `"overflow": true`：你指定的是地端模型，但地端壅塞時 gateway 改由這個雲端模型服務。
- `month.rank` 是你本月在所有有用量的人當中的名次，也就是 dashboard 的 *Your rank this month*。`by_cost` 依金額排，`by_tokens` 依 token（輸入加輸出）排；第 1 名是用最多的人，數字相同的人名次相同。`of` 是本月有用量的人數，包含你自己。只有你自己的名次：不會出現其他人的名字或數字。它計入你本月的全部用量，只排「人」（服務帳號沒有 `rank`），最多落後 5 分鐘；本月還沒有用量時不會出現這個欄位。

## 服務帳號

```bash
curl https://your-gateway/v1/service-accounts -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "service_accounts",
  "month": "2026-10",
  "service_accounts": [
    {"id": 41, "username": "billing-etl", "description": "每晚的帳務匯出", "department": "FIN2",
     "daily_limit_usd": 50.0, "legacy_key": false, "api_key_masked": "sk-xxxxxxxx…xxxx",
     "month": {"requests": 1200, "input_tokens": 4100000, "output_tokens": 380000, "cost_usd": 61.5,
               "models": [
                 {"model": "qwen3-coder", "backend": "onprem", "type": "llm",
                  "requests": 1100, "input_tokens": 3700000, "output_tokens": 340000, "cost_usd": 21.5},
                 {"model": "gpt-5", "backend": "azure", "type": "llm",
                  "requests": 100, "input_tokens": 400000, "output_tokens": 40000, "cost_usd": 40.0}
               ]}}
  ],
  "withheld": [{"username": "hr-chat", "department": "HR1"}]
}
```

- 服務帳號是給程式用的帳號（批次工作、服務），由管理員指派給你。它以前叫 app 帳號：舊的帳號名稱是 `app_...`，新的可以是任何名稱。
- `service_accounts` 列出你名下的服務帳號（沒有的話是空陣列），各自有自己的每日上限和本月用量：就是 dashboard 的 *Service accounts* 分頁。
- `description` 是管理員寫的一行說明，講這個帳號是什麼；`department` 是它所屬的部門。沒有設定時不會有對應的 key。
- 所屬部門和你不同的服務帳號不會列出來（dashboard 也一樣），即使它仍然指派給你：`withheld` 會列出它的名稱和部門（沒有的話是空陣列），和 dashboard 的 *Service accounts* 分頁一樣。如果這不對，請找管理員。
- `month.models` 是當月依模型拆開的用量：每個模型和後端一列，順序和 dashboard 相同，加總等於當月合計。服務帳號用過的後端都會列出，和你自己的權限無關。
- 不包含服務帳號的 API key，任何端點都不會回傳 key：`api_key_masked` 足以認出是哪一把，但不能拿來用。要查看或重新產生，請到 dashboard 的 *Service accounts* 分頁。`id` 是這個帳號在那裡的編號。
- 改帶 SSO access token（而不是 key）呼叫時，這個月替使用者送過請求的帳號會多一個 `sent_for`（`users` 是幾位使用者；每位使用者每個後端一列，有請求數、token 和費用；費用最高的十位列出名字，其餘合併成每個後端一列、以 `others` 表示人數），回應另有 `top_users`。用 key 不會拿到這些：外洩的 key 不應該說出誰在用某個應用程式。
- `on_behalf` 是給「替自己的使用者送請求」的應用用的（見下一節）：它本月替使用者送了多少（`users` 是幾位使用者）。這些用量記在使用者頭上，所以不在 `month` 裡。`acts_for_users` 一律是 `true`：每個服務帳號都可以這樣做。

### 有自己使用者的應用（`X-On-Behalf-Of`）

讓人登入使用的應用（聊天頁面、內部工具）只持有一把服務帳號的 key。為了讓 gateway 知道一個請求是替誰送的，並把費用記在那個人而不是應用頭上，應用要在 header 裡寫出使用者：

```bash
curl https://your-gateway/v1/chat/completions \
  -H "Authorization: Bearer $SERVICE_ACCOUNT_KEY" \
  -H "X-On-Behalf-Of: alice" \
  -H "Content-Type: application/json" \
  -d '{"model": "qwen3-coder", "messages": [{"role": "user", "content": "Hello"}]}'
```

- **由每個請求決定記在誰頭上。** 帶這個 header，請求就是該使用者的；不帶，就是服務帳號自己的：記在它的帳上，用它自己的每日額度和雲端權限。每個服務帳號兩種都可以用，不需要先開啟什麼；dashboard 的 *Service accounts* 分頁兩種都附上可以直接執行的測試。
- 值是使用者在 gateway 的帳號名稱（登入名稱），一個請求一個。不是 email，也不是顯示名稱。
- 帶 header 的請求就是該使用者的：用他的每日額度和雲端上限、他的雲端權限，記在他的帳上，出現在他的 dashboard。服務帳號不會被扣款。
- 屬於使用者的請求每一個都要帶這個 header。gateway 分辨不出是不是漏帶，漏帶就會記在服務帳號帳上。帶著它呼叫 `GET /v1/models` （或 `/models`）會列出該使用者可用的模型，和他用自己的 key 看到的一樣。
- 這個 header 只對模型請求有效。帳號端點（`/v1/me`、`/v1/status`、`/v1/usage` ...）只回答這把 key 所屬的帳號：不帶 header 會回服務帳號自己的資料（可以用來確認 key 有效），帶了會回 403。應用讀不到使用者的額度或其他任何資料；使用者自己在 dashboard 或用自己的 key 看，而替額度已用完的使用者送請求時會收到 429。
- 可以替為使用者送的請求加上自己的標籤，之後用來查詢（哪個功能模組送的、工單編號等）：`-H "X-Gateway-Tags: module=invoice-ocr,ticket=4821"`。以逗號分隔的 `key=value`，最多 16 個；key 由英數字和 `_` 組成（最多 40 字元），值最多 200 字元，非 ASCII 的值要 percent-encode（`team=%E8%B2%A1%E5%8B%99`）。格式不對會回 400。標籤只會跟著請求被記錄，不影響任何判斷，也不會轉送給模型。使用 SDK 時，兩個 header 都用 `default_headers` 或單次請求的 `extra_headers` 帶。
- 會被拒絕的情況：header 是空的或寫了多個名稱（400）；該名稱在 gateway 沒有帳號、帳號已停用、或是服務帳號（403；使用者打開一次 dashboard 就會有帳號）；使用者額度用完（429）。
- 使用者的身分由你的應用擔保：先讓使用者登入再送出名稱，從你的伺服器送，key 也只放在伺服器上。拿到服務帳號 key 的人可以花任何使用者的額度。

## 通知

```bash
curl https://your-gateway/v1/notices -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "notices",
  "window_days": 15,
  "quiet_days": 14,
  "notices": [
    {"id": "CC001", "title": "Auto mode needs a setting on this gateway",
     "message": "Claude Code is waiting for a server-side check this gateway does not provide.",
     "last_seen_at": "2026-10-13T09:12:00+08:00", "client_version": "2.1.280",
     "patch": {"set": {"CLAUDE_CODE_AUTO_MODE_SERVER": "0", "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"},
               "unset": []}},
    {"id": "CC003", "title": "Update Claude Code",
     "message": "Your Claude Code is older than this gateway supports.",
     "last_seen_at": "2026-10-12T17:40:00+08:00", "client_version": "2.1.280"}
  ],
  "patch": {
    "set": {"CLAUDE_CODE_AUTO_MODE_SERVER": "0", "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"},
    "unset": [],
    "covers": ["CC001"],
    "manual": ["CC003"]
  },
  "model_changes": {
    "changes": [
      {"id": "MC3", "title": "qwen-coder is being replaced by qwen-coder-2",
       "message": "The old model is switched off on the 30th.",
       "models": {"qwen-coder": "qwen-coder-2"}, "applied": false}
    ],
    "retiring": ["qwen-coder"],
    "patch": {"models": {"qwen-coder": "qwen-coder-2"}}
  }
}
```

- `notices` 就是 dashboard 通知區塊顯示的內容：最近 `window_days` 天內 gateway 在你的 client 請求裡看到、而你還沒回報已修正的問題。沒有待辦時是空陣列。
- 通知的 `patch` 是它的修正方式（前提是能靠設定修正）：要在 `~/.claude/settings.json` 的 `env` 區塊裡設定的變數（`set`），和要從裡面移除的變數（`unset`）。沒有 `patch` 的通知要用別的方式處理（更新 Claude Code、申請權限）。
- 最上層的 `patch` 是實際要套用的那一份：把所有未處理的項目合併，再加上每個帳號都該有的設定。`covers` 是它能修正的通知，`manual` 是它修不了的。沒有待辦時不會出現。patch 裡不會有 key。
- `model_changes` 是另一類通知，放在自己的區塊裡：管理員正在汰換的模型，依你的帳號列出。`retiring` 是即將下架的模型名稱，`patch.models` 是每個要改成什麼；`changes` 逐一列出公告（`applied` 表示你是否已在 dashboard 按過 *I've switched*）。套用方式：在 `~/.claude/settings.json` 裡指定模型的地方（`model` 設定，以及 `env` 裡名稱含 `MODEL` 的變數），只在值完全等於舊名稱時換成新名稱，保留中括號後綴（`old[1m]`），不新增任何設定。沒有模型在汰換時三者都是空的。這不是你的 client 有問題：它不會出現在 `notices` 或最上層的 `patch` 裡，`POST /v1/notices/resolved` 也不會動到它。
- 套用修正後要回報：在 dashboard 按 *I've applied it*，或由程式呼叫：

```bash
# 所有未處理的通知
curl -X POST https://your-gateway/v1/notices/resolved -H "Authorization: Bearer sk-your-api-key"

# 只回報其中幾項
curl -X POST https://your-gateway/v1/notices/resolved -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" -d '{"ids": ["CC001"]}'
```

```json
{"object": "notices.resolved", "resolved": ["CC001"]}
```

- `resolved` 是原本未處理、現在已清掉的通知。沒有未處理項目的 id 不會出現，重複呼叫會回空陣列，兩者都不算錯誤。`400`：`ids` 不是 id 的陣列。
- gateway 看不到你的設定檔，所以相信你說的。如果它又看到同樣的問題（另一台機器、patch 沒套成功），通知會在一小時內回來。gateway 連續 `window_days` 天沒再看到同樣的問題時，通知也會自己消失。
- 這些呼叫會記在 gateway 的稽核紀錄裡，和 dashboard 的按鈕一樣。

## 設定

```bash
curl https://your-gateway/v1/settings -H "Authorization: Bearer sk-your-api-key"
```

```json
{
  "object": "settings",
  "client": "claude-code",
  "fields": [
    {"name": "ANTHROPIC_MODEL", "label": "Default model",
     "description": "The model Claude Code starts a session with.",
     "type": "model", "default": "qwen3-coder",
     "options": [
       {"value": "qwen3-coder", "label": "Qwen3 Coder", "backend": "onprem"},
       {"value": "qwen3-small", "label": "qwen3-small", "backend": "onprem"},
       {"value": "gpt-5", "label": "GPT-5", "backend": "azure"}
     ]},
    {"name": "CLAUDE_CODE_AUTO_MODE_SERVER", "label": "Auto mode safety check",
     "description": "No model behind this gateway reviews auto mode's actions, so Claude Code has to run that check itself.",
     "type": "choice", "default": "0",
     "options": [{"value": "0", "label": "Run by Claude Code"}]},
    {"name": "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", "label": "Model list from the gateway",
     "description": "Fill Claude Code's /model picker with this gateway's models at startup.",
     "type": "choice", "default": "1",
     "options": [{"value": "1", "label": "On"}, {"value": "0", "label": "Off"}]}
  ]
}
```

- 這是給幫你設定 Claude Code 的工具用的：它可以直接套用每一項的 `default`，也可以讓你自己選。每個 field 是 `~/.claude/settings.json` 的 `env` 區塊裡的一個變數（`client` 說明這些欄位是給哪個 client 的）。有哪些欄位由 gateway 的管理員決定。
- `description` 說明這個變數的用途。它和 `label` 一定都有。
- `default` 是對**你的**帳號的建議值。它不會是空的，而且一定是 `options` 其中一項的 `value`，所以可以直接套用或當預選項。
- `options` 是所有可選的值。`model` 類欄位的選項是你的帳號能用的對話模型，各自帶有 `backend`；`choice` 類欄位則是固定的幾個值。選項本身也可能有 `description`。只有一個選項的欄位沒有別的可選：要問的只有「要不要套用」。
- 兩者都依你的 tier 而定，也就是你的雲端權限（沒有、Azure、AWS、兩者都有）：別的帳號可能拿到不同的預設值、不同的選項，或是你沒有的欄位。你不能用的模型不會出現在選項裡。
- gateway 不知道你目前設了什麼：請和自己的 settings.json 比對。
- 欄位會隨 gateway 的設定和你的權限改變，需要時再讀，不要留副本。回應裡不會有 key，而且這個端點只能讀：要不要套用、怎麼套用由工具決定。
- 設定和[通知](#通知)回答的是兩個不同的問題。`/v1/settings` 是設定 client 時該設什麼；通知的 `patch` 是修正 gateway 看到的問題所需的最小改動。要把所有設定調成建議值，就先套用各項 default，再把通知最上層的 `patch` 疊上去；只想修正問題、不動使用者自己選過的值，就只套用 `patch`。gateway 不會替你合併，因為它不知道使用者選了哪些值。

## 安裝事件

幫你安裝或設定東西的工具（terminal 工具、桌面程式）可以把它做了什麼告訴 gateway，讓管理員看得到大家在用哪些工具、哪些版本、在哪種作業系統上。一次回報一筆：

```bash
curl -X POST https://your-gateway/v1/events -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" -d '{
    "event": "installed", "tool": "gateway-tui", "tool_version": "0.3.1",
    "component": "claude-code", "component_version": "2.1.310", "method": "npm",
    "os": "windows", "os_version": "10.0.22631", "arch": "x64", "hostname": "pc-0421"
  }'
```

```json
{"object": "event", "recorded": true}
```

| 欄位 | | 說明 |
|---|---|---|
| `event` | 必填 | `installed`、`updated`、`uninstalled` 或 `settings_applied` |
| `ok` | 選填 | 這次嘗試失敗時送 `false`（預設 `true`）。安裝失敗就是 `"event": "installed", "ok": false` |
| `tool`、`tool_version` | 必填 | 回報的程式 |
| `component` | 必填 | 這件事的對象，用它自己的名字：`claude-code`、`codex`、`vscode`、`claude-desktop`、`@modelcontextprotocol/server-github`、`anthropic-skills:pdf` |
| `kind` | 選填 | 它是哪一類：`app`（獨立的程式，預設值）、`skill`、`mcp` 或 `plugin` |
| `client` | 選填 | `skill`、`mcp`、`plugin` 是裝進哪個程式的，例如 `claude-code` |
| `component_version`、`previous_version` | 選填 | 機器上現在的版本；更新時的前一個版本 |
| `method` | 選填 | 安裝方式：`npm`、`native`、`offline` |
| `os` | 必填 | `windows`、`linux` 或 `macos` |
| `os_version`、`arch` | 選填 | 例如 `10.0.22631`、`Ubuntu 22.04 (WSL2)`；`x64`、`arm64` |
| `hostname` | 選填 | 機器名稱。請一律送：沒有的話，你同一種 OS 的機器會被算成同一台 |
| `message` | 選填 | 失敗原因或備註（保留 500 字） |

skill、MCP server 或 plugin 要說明它是裝進哪個程式的：

```json
{"event": "installed", "tool": "gateway-tui", "tool_version": "0.3.1",
 "kind": "mcp", "component": "@modelcontextprotocol/server-github", "component_version": "1.2.0",
 "client": "claude-desktop", "os": "windows", "hostname": "pc-0421"}
```

- 名稱（`tool`、`client`、`method`、`arch`）只能用字母、數字、`.`、`_`、`-`，最長 40 字；`hostname` 用同樣的字元，最長 100 字；`component` 另外可以用 `@`、`/`、`:`、`+`，最長 100 字。版本最長 40 字，不能有空白。名稱會存成小寫。
- 帳號就是 key 所屬的帳號。gateway 不認得的欄位會被忽略，所以新版工具可以送比舊版 gateway 會保留的更多。
- `400`：有欄位不合格（`detail` 會說是哪一個）。`429`：你的帳號一小時內超過 300 筆。`503`：沒能存下來。
- 這只是回報：不會改變帳號的任何東西，不論回應是什麼，工具都該繼續做它的事。它不會清掉通知，那是 `POST /v1/notices/resolved`。
- 事件裡不要放 key。你自己的 key 出現在 `message` 和 `os_version` 時會被拿掉，出現在其他欄位則整筆被拒絕。

狀態列、terminal 工具或腳本要讀的就是 `/v1/me`、`/v1/status`、`/v1/usage`、`/v1/service-accounts`、`/v1/notices`、`/v1/settings`，合起來就是 dashboard 上看得到的資訊，加上工具設定 client 所需要的資料。`POST /v1/notices/resolved` 和 `POST /v1/events` 則是工具用來回報的兩支。它們在額度用完時一樣可以用，都不計費，也都不會回傳 API key：key 只會在登入之後交出（見下一節，或 dashboard）。

## API 版本

和 gateway 分開發佈的程式（前端、terminal 工具）在登入之前先問這一支。不需要 key：

```bash
curl https://your-gateway/v1/version
```

```json
{
  "object": "version",
  "gateway": "0.1.0",
  "stable": "v1",
  "statuses": ["stable", "deprecated", "nightly"],
  "versions": [{"version": "v1", "status": "stable"}]
}
```

在 `versions` 裡找自己的版本：

- `stable`：正常提供，之後只會新增、不會改動既有的欄位。最上面的 `stable` 就是它：要開發就對這個版本。
- `deprecated`：還在提供，到 `sunset`（日期，最後一天）為止；請改用 `successor`。這時該提醒使用者更新。
- `nightly`：提供試用，可能隨時改動或拿掉，正式發佈的東西不要對它開發。
- 清單裡沒有：這台 gateway 不提供這個版本。請停下來告訴使用者，不要去呼叫已經不存在的 API。

遇到不認得的狀態，當成 `nightly` 處理。`gateway` 是 gateway 自己的發佈版號，回報問題時用：不要拿它判斷支援什麼。目前 `v1` 就是這份文件描述的全部。

## 從 terminal 工具登入

不是瀏覽器的程式（terminal 工具、TUI）可以直接取得你的 API key，不用你到 dashboard 複製：

1. 它讓你在 Keycloak 登入（透過站台的 realm 裡給個人電腦上的程式用的 public client），拿到給 gateway 的 access token，也就是你在網頁登入時 Web UI 拿到的那一種 token。
2. 它拿這個 token 換你的 API key，只換一次：

```bash
curl -X POST https://your-gateway/auth/api-key -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN"
```

```json
{"object": "api_key", "username": "alice", "api_key": "sk-your-api-key", "legacy_key": false}
```

3. 之後它就和其他 client 一樣用 API key：呼叫模型，以及使用 `/v1/me`、`/v1/status`、`/v1/usage`、`/v1/service-accounts`、`/v1/notices`、`/v1/settings`、`/v1/events`。access token 不會再用到，其他端點也不接受它，用完就丟。

- 拿到的永遠是你現有的 key。在第二台機器登入，不會讓第一台的 key 失效。
- 第一次登入會建立帳號，和第一次開 dashboard 一樣。
- 之後如果 API 回 401，代表 key 被重新產生過：重新登入、再換一次即可。
- `401`：token 沒帶、過期，或不是發給 gateway 的。`403`：token 沒有 `read` scope、帳號被停用（且 token 沒有 `admin` scope），或你的位址不允許使用 API（訊息會說明是哪一種）。`429`：你的位址送出太多錯誤的 token 或 key，請等 `Retry-After` 之後再試。
- 每一次這樣交出 key，都會記在 gateway 的稽核紀錄裡。

## 用短期 token 代替 key

只有站台開啟這個功能時才能用（請問管理員）。讓你在 Keycloak 登入的程式，呼叫模型 API 時可以在放 API key 的位置改送它拿到的 **access token**，完全不需要保存 key：

```bash
curl https://your-gateway/v1/chat/completions \
  -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model": "your-model", "messages": [{"role": "user", "content": "hi"}]}'
```

- 所有模型路由（`/v1/*`、`/azure/v1/*`、`/aws/v1/*`）都收，放在 `Authorization: Bearer` 或 `x-api-key` 都可以。你的 API key 照常可用，兩種擇一。
- 請求算在你自己的帳號上，和用 key 完全一樣：同樣的模型、每日額度、IP 規則和帳單。
- 這張 token 就是你登入 gateway 用的那一種：gateway 自己那個 Keycloak client 的 access token（管理員會告訴你是哪一個）。帳號端點（`/v1/me`、`/v1/usage` 等）把它當登入，`POST /auth/api-key` 也是用它換 key。別的應用程式的 token 不收。
- 它幾分鐘就過期。程式向 Keycloak 換新（用 refresh token）後送新的；已經在串流的請求不會被中斷。Claude Code 可以改成執行你指定的指令來取得目前的 token（設定裡的 `apiKeyHelper`），不必寫死一把 key。
- `401` `Invalid or expired access token.`：換新的 token。`403`：你沒有 gateway 的 `read` 角色、帳號被停用、你的位址不允許，或請求是從別的網站的網頁送來的（訊息會說明是哪一種）。
- 第一次請求會建立帳號，和第一次開 dashboard 一樣。

## 連接 MCP gateway（beta）

只有站台開啟這個功能時才能用（請問管理員）。gateway 有一個 MCP 端點 `https://your-gateway/mcp`，MCP client（Claude Code、自己寫的聊天網頁等）連上它，就能用公司各個應用程式提供的工具，看到的資料是你自己在那些應用程式裡能看的。

和模型 API 不一樣的地方：

- **這裡不收 API key**，只收你在 Keycloak 登入後拿到的 access token。放 key 會得到 401。
- 你要有 gateway 的使用權限（`read` 角色，和開 dashboard 是同一個）。
- 不計費，也不佔每日額度。
- beta：可能會改，不在 `v1` 的保證裡。

Claude Code 加一筆設定、登入一次就能用（client id 以管理員給的為準）：

```bash
claude mcp add --scope user --transport http --client-id llm_gateway_tools company https://your-gateway/mcp; claude mcp login company --no-browser
```

它會印出一個網址：在自己電腦的瀏覽器打開並登入。在遠端主機（SSH）上，瀏覽器最後會停在打不開的 `localhost` 頁面，把那一頁的網址貼回終端機。

完整的說明在 [mcp-gateway/](mcp-gateway/README.md)，依你要做的事分成幾份：

| 你要做的事 | 看哪一份 |
|---|---|
| 用 Claude Code（或 Claude Desktop）連上、登入，連不上時怎麼辦 | [connect-claude-code.md](mcp-gateway/connect-claude-code.md) |
| 自己寫的網頁或後端程式呼叫 `/mcp`（curl 與 Python 範例），或接別人做的網頁型 client | [connect-web.md](mcp-gateway/connect-web.md) |
| 想知道登入、找工具、呼叫工具實際怎麼走，出錯時會看到什麼 | [how-it-works.md](mcp-gateway/how-it-works.md) |
| 管理員：Keycloak 與 gateway 的設定步驟 | [keycloak.md](mcp-gateway/keycloak.md)、[setup.md](mcp-gateway/setup.md) |
| 把自己應用程式的 MCP server 接到 gateway 後面 | [downstream.md](mcp-gateway/downstream.md) |

## Claude Code 自動模式：由地端模型審查

站台開啟後，Claude Code 的自動模式在執行 shell 指令或抓網頁之前，會先問 gateway，由地端模型決定：直接執行、問你，或拒絕。沒有開啟時這個端點是 404，dashboard 也看不到下面的腳本。

從 2027-02-16（18:00 UTC）起，Claude Code 2.1.345 以上的版本會忽略 `CLAUDE_CODE_AUTO_MODE_SERVER=0`，不再自己執行自動模式的檢查。沒有這個審查，自動模式會在執行前問你，`claude -p` 則會拒絕，所以請在那之前裝好。

用 Claude Code 但還沒裝的人，dashboard 最上方的 *Needs your attention* 會有下載按鈕，裝好並執行過一次指令後就會消失；用不到自動模式的人可以按 *I don't use auto mode*。*My API Key* 視窗裡一直都能下載，給其他機器用。

下載腳本後，每台機器跑一次，再重新啟動 Claude Code：Windows 跑 `.bat`，Linux / macOS 執行 `sh claude-code-auto-mode-review.sh`。它只在 `~/.claude/settings.json` 加一個 hook，其他設定不動，原檔備份成 `settings.json.bak`。腳本裡沒有 key：hook 用的是 Claude Code 現有的網址和 key，之後重新產生 key 不用重跑。

用 Setup 頁的 Windows 安裝檔安裝的人，如果站台的安裝檔有包含這一步，安裝時就會一起裝好，不用再跑這個腳本。

- 一般開發工作（包括普通的 `git push`、刪除 build 目錄）通常直接放行。強制推送、發佈套件、部署、刪除整個目錄樹（根目錄、家目錄、整個專案）、`git reset --hard`、`sudo`、`ssh`、執行剛下載的東西，一律會問你。
- 模型沒有回應或回覆讀不懂時不會放行：會改成問你；`claude -p` 沒有人可以問，那個動作就不會執行。
- 模型看不到你和 Claude 的對話，只看得到指令、網址和工作目錄。
- 只是讀取密碼、key 或 `.env` 會問你；把它們送到別的地方通常直接拒絕。
- 你自己設定的 `deny` 和 `ask` 規則仍然優先。
- 不計費，指令內容不會寫進 gateway 的 log。站台有接 Langfuse 時，每次審查會記下帳號、Claude Code 的 session、工具、決定、觸發的內建規則和時間；只有站台也開啟記錄 prompt 內容（`LANGFUSE_CAPTURE_IO`）時，才會一併記下指令或網址與理由。

## Tool calling：選對 client 模式

兩條路徑對 tool call 的檢查嚴格程度不同。

### 地端 vLLM 模型：寬鬆

Gateway 直接轉送 chat completions，不檢查 tool call 和 tool result 是否配對。重點在**模型**：要用結構化 tool call，模型必須支援 native function calling（Qwen 2.5 以上、Llama 3.1 以上、Hermes、Mistral Large…）。

| Client | 模型支援 function calling | 模型不支援 |
|---|---|---|
| Roo Code | **OpenAI** provider，base URL `https://your-gateway/v1` | **OpenAI Compatible** provider，同一個 base URL |
| Cline / Continue.dev / Cursor | OpenAI provider | 多數沒有 XML 備案，請用支援 tool calling 的模型 |
| Claude Code | `ANTHROPIC_BASE_URL=https://your-gateway` | 同左 |

### Azure 模型：嚴格

所有 Azure 呼叫都走 Responses API，只要有 `function_call` 沒有對應的 `function_call_output` 就回 400。把結構化 tool call 和 inline 文字結果混在一起的 client 在這裡會出錯。Gateway 會記一筆 `Dropping N orphan function_call(s)` 並降級處理，讓對話還能繼續，但真正的解法是改 client 設定。

| Client | 設定方式 | 端點 |
|---|---|---|
| Claude Code / Anthropic SDK | `ANTHROPIC_BASE_URL=https://your-gateway`（或 `/azure`） | `/v1/messages` |
| Roo Code **OpenAI** provider（推薦） | Base URL `https://your-gateway/v1`，Custom Model ID 填 Azure alias | `/v1/chat/completions` |
| Roo Code Anthropic provider | Base URL 指向 gateway | `/v1/messages` |
| Roo Code **OpenAI Compatible** | ⚠️ **避免使用**：會混用 native tool call 和 inline 結果 | — |
| Cursor / Continue.dev / OpenAI SDK | `base_url=https://your-gateway/v1` | `/v1/chat/completions` |
| OpenAI SDK Responses API | 在 `/azure/v1` 上呼叫 `client.responses.create(...)` | `/azure/v1/responses`（這條路徑不會移除 sampling 參數） |

**原則：** Anthropic 風格的 client 打 `/messages`；OpenAI 風格的 client 打 `/chat/completions`；接 Azure 時絕對不要用混合 tool calling 風格的模式。

## 可能收到的回應

| 狀態碼 / 標頭 | 意思 | 怎麼處理 |
|---|---|---|
| `X-Model-Fallback` 標頭 | 實際回答的模型和你要求的不同（alias 不存在、伺服器離線，或雲端模型被限流） | 檢查模型名稱 |
| `X-Budget-Fallback` 標頭 | 你的雲端每日額度用完，改由地端模型回答（需管理員開啟此功能） | — |
| `429` "Daily spending limit … exceeded" | 今日額度已用完，`Retry-After` 指向當地午夜 | 等明天，或請管理員調高額度 |
| `429` "Daily spending limit is $0" | 你的帳號額度是 $0，等明天也沒用 | 請管理員設定額度 |
| `429` "Too many concurrent requests" | 你的帳號同時進行中的請求已達上限，`Retry-After: 5` | 稍後重試，Claude Code 會自動重試 |
| `403` "Azure / Bedrock access not granted" | 你的帳號沒有開通這個後端 | 請找管理員 |
| `403` "Account disabled" | 帳號已被停用 | 請找管理員 |
| `429` "Too many failed authentication attempts from this address" | 你的位址送出太多把不同的錯誤 key，被暫時封鎖（見 `Retry-After`），期間連正確的 key 也會被拒絕 | 先修正 client 裡的 key，再等封鎖結束 |
| `502` "Downstream error (ConnectError)"（或其他錯誤類型） | 連不上模型伺服器或它出錯；細節記在 gateway 的 log，不會出現在回應裡 | 重試；持續發生請把時間與模型告訴管理員 |

## System One

`systemone` 模型（例如 [Mapika 的 decider](https://huggingface.co/Mapika/decider-4b)）針對一段文字回答型別化的問題（`choice`、`score` 或是非題 `noul`），一次 forward pass 就回傳校準過的機率，不生成文字。Gateway 在 `/v1/systemone` 提供 TypeSafe 的格式，所以 [TypeSafe Python SDK](https://docs.typesafe.ai/sdk/python/) 不用改就能用：

```bash
pip install typesafe-sdk
export TYPESAFE_BASE_URL=https://your-gateway     # gateway 根網址，不要加 /v1（SDK 會自己補 /v1/systemone）
export TYPESAFE_API_KEY=sk-your-api-key
export TYPESAFE_DEFAULT_MODEL=decider-4b         # [models.systemone.*] 底下的 alias
```

```python
from typesafe_sdk import Choice, Noul, Score, TypeSafeClient

with TypeSafeClient() as client:
    result = client.system_one(
        state="I was charged twice for order A-104. Please refund the duplicate.",
        questions={
            "department": Choice(instructions="Which team should handle this?",
                                 criteria={"billing": "Charges, invoices", "returns": "Exchanges, refunds", "other": None}),
            "refund_requested": Noul(instructions="Does the customer ask for a refund?"),
            "frustration": Score(instructions="How frustrated is the customer?",
                                 criteria=["calm", "frustrated", "very frustrated"]),
        },
    )
    print(result.choices["department"].choice, result.nouls["refund_requested"].noul)
```

- 沒設 `TYPESAFE_DEFAULT_MODEL` 時，SDK 會要求 `jev-latest`。Gateway 仍會用 systemone 的預設模型回答，但每次回應都會帶 `X-Model-Fallback`，並記一筆 warning。
- `/v1/models` 只列聊天模型，所以不支援 `client.models.list()`。
- 直接打 HTTP 也可以，而且 `model` 可以省略：

```bash
curl https://your-gateway/v1/systemone \
  -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" \
  -d '{"state": "I was charged twice.", "questions": {"refund": {"type": "noul", "instructions": "Does the customer ask for a refund?"}}}'
```

只依 input token 計費。
