# Endpoint 盤點

Gateway 目前註冊的每一條路由：誰在呼叫、用什麼驗證、要不要留。日期：2026-12-30，共 **164** 條（另有 `/static` 靜態檔掛載，不算在內）。

這份清單和程式是對齊的：`tests/test_endpoint_inventory.py` 會比對這裡每一列和實際註冊的路由，新增或刪除路由而沒改這份文件，測試會失敗。

各群組的行為細節在 [architecture.md](architecture.md)；給 client 作者看的格式與範例在 [client-guide.zh-TW.md](client-guide.zh-TW.md)。

## 結論

| 類別 | 條數 | 處理 |
|---|---|---|
| 已刪除 | 12 | `POST /admin/guardrail`、`POST /admin/guardrail/test`（Qwen3Guard guardrail 移除，由 Guardrails 取代）、`GET /redoc`、`GET /docs/oauth2-redirect`、`GET /v1/model-changes`、`GET /dashboard/client-notices`、`GET /dashboard/model-changes`，以及併入帳號端點的 `GET /dashboard/api/me`、`status`、`usage`、`service-accounts`、`notices` |
| 新增 | 23 | `GET /v1/version`，dashboard 上看完整 key 的兩條（`/dashboard/api/api-key`、`/dashboard/api/service-accounts/{id}/api-key`），MCP gateway（beta，預設關閉）的三條：`POST /mcp` 和兩條登入資訊（`/.well-known/oauth-protected-resource`），以及 admin 的 MCP gateway 面板六條（`GET /admin/mcp` 和 `/admin/mcp-servers...`：登記表的新增 / 修改、開關、移除、測試連線，和卡片本身），和 Guardrails 卡片的兩條（`POST /admin/guardrails` 儲存、`POST /admin/guardrails/test` 試一段文字），以及 AD 偵測服務的 webhook `POST /v1/webhooks/ad-detector`（預設關閉），和 admin 的 AD detector 頁面兩條（`GET /admin/ad-detector`、`POST /admin/ad-detector/resync`），以及自動模式審查（預設關閉）的五條：`POST /v1/hooks/tool-review`、`GET /dashboard/auto-mode-review/hook.{fmt}`、`POST /dashboard/auto-mode-review/dismissed`、`POST /admin/tool-review`、`POST /admin/tool-review/test`，以及存取審查報表 `GET /admin/api/export/access-review.xlsx` |
| 保留，曾列為刪除候選（見「決定保留」） | 25 | 頁面沒在用，但有 client 或之後的工作會用：owner 決定不刪（2026-12-03） |
| 保留 | 其餘 | 有頁面、文件或 client 在用 |

**判斷「不必要」的標準**：頁面沒有呼叫，**而且**外部也不可能有人呼叫。只符合前一半的不刪：使用者或腳本可能直接打 API。照這個標準，確定可以刪的是兩條重複的文件頁，和兩條只回傳 HTML 片段、只有現有頁面在用的路由。`GET /v1/model-changes` 是另一種情況：內容已經在 `GET /v1/notices` 裡，由 owner 決定拿掉。

### 已刪除

| 路由 | 原因 |
|---|---|
| `GET /redoc` | 和 `/docs` 是同一份 OpenAPI 的第二種呈現，沒有文件或頁面連到它 |
| `GET /docs/oauth2-redirect` | Swagger UI 的 OAuth2 登入流程用的轉址頁；gateway 的 `/docs` 沒有這個流程 |
| `GET /v1/model-changes` | 內容已經在 `GET /v1/notices` 的 `model_changes` 區塊裡，問一個地方就好。**還在讀這一條的工具會收到 404，要改讀 `/v1/notices`** |
| `GET /dashboard/client-notices` | 只回傳通知面板的 HTML 片段，只有 dashboard 頁面在按下 *I've applied it* 後用它重畫。頁面改成整頁重新載入 |
| `GET /dashboard/model-changes` | 同上，模型汰換面板的 HTML 片段（按下 *I've switched* 之後）。`/dashboard/model-changes/patch.{bat,sh}` 與 `.../applied` 不受影響 |
| `POST /admin/guardrail`、`POST /admin/guardrail/test` | Qwen3Guard guardrail 整個移除（2026-12-14，owner 決定），內容檢查只剩 Guardrails：設定與試跑是 `POST /admin/guardrails`、`POST /admin/guardrails/test`。只有 admin 頁面的 Guardrail 卡片呼叫過這兩條，卡片也一起拿掉 |
| `GET /dashboard/api/me`、`status`、`usage`、`service-accounts`、`notices` | 和同名的帳號端點（`GET /v1/me` ...）回一樣的內容，只是登入方式不同。帳號端點現在兩種登入都收（API key 或 SSO），所以只留 `/v1` 那一條；登入者原本多看到的部分也搬過去：遮罩的 key、`site`、service account 的 `id` 等兩種登入都給，只有 admin 的 `is_admin` 和 `sent_for` 只給 SSO 登入。刪的時候還沒有任何頁面或前端在用這五條 |

### 決定保留（2026-12-03）

這三組在 repo 裡找不到呼叫者，2026-11-23 列為刪除候選；2026-12-03 由 owner 決定全部保留，不再列為候選。要重提刪除，請先有新的理由（例如正式環境一段時間內沒有請求），而不只是「repo 裡沒人呼叫」。

| 組別 | 條數 | 為什麼留 |
|---|---|---|
| 根目錄無 `/v1` 前綴的別名 | 11 | 有不少 client 的 base URL 沒寫 `/v1`，刪掉它們會變 404。範例 nginx（`deploy/llm-gateway-example.nginx.conf`）用一個正規表示式 location 把這 11 條直接轉給 gateway（`/me` 是 `= /me`），`tests/test_nginx_example.py` 檢查每一條都有被放行。在範例有這個 location 之前複製的站台設定沒有它：這 11 條會落到走 SSO 的 `location /`，帶 API key 的 client 打不到，要照範例補上 |
| `/azure`、`/aws` 無 `/v1` 的別名 | 9 | base URL 設成 `https://host/azure`（沒有 `/v1`）的 OpenAI 相容 client 會用到；`docs/client-guide` 與 README 也寫了「不加 `/v1` 也可以」 |
| admin 的 JSON API | 5 | 要帶 admin scope 的 SSO token 才能用，不增加風險；測試大量使用（約 45 處）。之後 admin 也要前後端分離的話，JSON API 才是要留的那一邊，被取代的反而是表單路由 |

想知道實際有沒有人在打，有兩個地方可以查：Langfuse 的 generation `name` 是 client 實際打的路徑（沒有改寫，只記錄送到後端的請求，`LANGFUSE_SAMPLE_RATE` 小於 1 時是抽樣），nginx access log 則是完整的：

```bash
# 根目錄、沒有 /v1 前綴的別名
grep -cE '"(GET|POST) /(models|chat/completions|responses|messages|embeddings|tokenize|score|rerank|systemone)[ /?]' /var/log/nginx/access.log
# /azure、/aws 底下沒有 /v1 的別名
grep -cE '"(GET|POST) /(azure|aws)/(models|chat/completions|responses|messages)[ /?]' /var/log/nginx/access.log
# admin 的 JSON API
grep -cE '"(GET|POST|PATCH) /admin/(users(/[0-9]+)?|api/anomalies|api/audit-log)[ ?]' /var/log/nginx/access.log
```

## 給前端 / 工具的 API（之後前後端分離的對象）

### 版本與健康檢查（不需驗證）

`GET /v1/version` 是新的：回傳這台 gateway 支援的 API 版本與各自的狀態（`stable` / `deprecated` / `nightly`）。清單在 `app/core/api_versions.py`。其餘三條給 nginx、load balancer、Prometheus 用。

兩條 `/.well-known/oauth-protected-resource` 是 MCP gateway 的登入資訊（RFC 9728）：MCP client 收到 `POST /mcp` 的 401 之後來這裡問「要去哪裡登入」，答案是 Keycloak realm 的位址，所以不需要憑證，也不含任何帳號或站內資訊。兩條回一樣的內容（規格的路徑是帶 `/mcp` 的那一條，另一條給只問根路徑的 client）。MCP gateway 關閉時（預設）兩條都是 404。

| 端點 | Handler |
|---|---|
| `GET /healthz` | `health_api.healthz` |
| `GET /readyz` | `health_api.readyz` |
| `GET /metrics` | `health_api.prometheus_metrics` |
| `GET /v1/version` | `health_api.api_version` |
| `GET /.well-known/oauth-protected-resource/mcp` | `health_api.mcp_resource_metadata` |
| `GET /.well-known/oauth-protected-resource` | `health_api.mcp_resource_metadata` |

### Dashboard 上只給登入者的 API（SSO）

Dashboard 的資料（`me`、`status`、`usage`、`service-accounts`、`notices`）不在這裡：它們就是下面的帳號端點，瀏覽器用 SSO 登入去讀同一條 `/v1` 路由。

留在 `/dashboard/api` 的是 API key 不能做的事：兩條 `api-key` 各回傳一把完整的 key，會記在稽核紀錄。它們留在 `/dashboard` 前綴下，沒登入的請求在 proxy 那一層就被擋掉，不只靠 gateway 的程式。`model-breakdown` 是原本就有的，給現有頁面的 Cost by Model 卡片用。

| 端點 | Handler |
|---|---|
| `GET /dashboard/api/api-key` | `dashboard.api.own_api_key` |
| `GET /dashboard/api/service-accounts/{app_id}/api-key` | `dashboard.api.service_account_api_key` |
| `GET /dashboard/api/model-breakdown` | `dashboard.api.model_breakdown_api` |

### Dashboard 的動作與下載（SSO）

原本就有，從 `web_ui.py` 搬到 `app/routers/dashboard/actions.py`。帶 `Accept: application/json` 就回 JSON，所以現有頁面和之後的獨立前端共用。

兩條 `resolved` 是現有頁面的表單在用的。獨立前端改打 `POST /v1/notices/resolved`（同一個動作，SSO 登入也收），所以這兩條會跟著頁面一起退場。現在不能先刪：瀏覽器的登入 cookie 只有經過 `location /` 才會換成 token，頁面的表單打不到 `/v1/`。

| 端點 | Handler |
|---|---|
| `POST /dashboard/refresh-key` | `dashboard.actions.refresh_own_key` |
| `POST /dashboard/app/{app_id}/refresh-key` | `dashboard.actions.refresh_owned_app_key` |
| `GET /dashboard/model-changes/patch.{fmt}` | `dashboard.actions.model_changes_patch` |
| `POST /dashboard/model-changes/{change_id}/applied` | `dashboard.actions.model_change_applied` |
| `GET /dashboard/client-rules/all/patch.{fmt}` | `dashboard.actions.client_rules_patch_all` |
| `POST /dashboard/client-rules/all/resolved` | `dashboard.actions.client_rules_resolved_all` |
| `POST /dashboard/client-rules/{rule_id}/resolved` | `dashboard.actions.client_rule_resolved` |
| `GET /dashboard/api-key/patch.{fmt}` | `dashboard.actions.api_key_patch` |
| `GET /dashboard/auto-mode-review/hook.{fmt}` | `dashboard.actions.auto_mode_review_hook` |
| `POST /dashboard/auto-mode-review/dismissed` | `dashboard.actions.auto_mode_review_dismissed` |
| `GET /dashboard/install-claude-code.bat` | `dashboard.actions.personalized_claude_installer` |
| `POST /dashboard/mcp-servers/{server_id}/test` | `dashboard.mcp.test_owned_mcp_server` |
| `POST /dashboard/mcp-servers/{server_id}/contract` | `dashboard.mcp.check_owned_mcp_contract` |

### 帳號端點（API key 或 SSO）

帳號查詢自己的資訊。兩種 client 打同一條路由：repo 以外的程式（terminal 工具、狀態列、設定 client 的桌面程式）帶帳號的 API key；瀏覽器（dashboard 的獨立前端）帶 SSO 登入，由前面的 proxy 把登入 cookie 換成 token 再轉進來（範例見 `deploy/llm-gateway-example.nginx.conf` 的 `/dashboard/v1/`）。只增不改，不能刪。

兩種登入拿到的回應相同（`/v1/me` 都有 `org_code`、遮罩的 `api_key`、`site`；`/v1/service-accounts` 都有每個帳號的 `id`、`api_key_masked`，以及 `withheld`），只有兩件事只告訴 SSO 登入的人：`is_admin`（true 或 false；用 key 時沒有這個欄位，因為 key 不帶管理員權限），以及 `/v1/service-accounts` 的 `sent_for` 和 `top_users`（這個帳號替誰送過請求：外洩的個人 key 不應該說出誰在用某個應用程式）。兩種登入都拿不到完整的 key。回應只關於憑證自己的帳號：`X-On-Behalf-Of` 只對模型請求有效，帶著它打帳號端點會回 403。

路徑雖然也在 `/v1` 底下，但和下面的「模型 API」是兩回事：這裡不呼叫模型、不計費、額度用完照樣回應。程式上也分開，在 `app/routers/account_api.py`；模型 API 在 `app/routers/v1_api.py`。

| 端點 | Handler |
|---|---|
| `GET /me` | `account_api.account_info` |
| `GET /v1/me` | `account_api.account_info` |
| `GET /v1/status` | `account_api.model_status` |
| `GET /v1/usage` | `account_api.usage_history` |
| `GET /v1/service-accounts` | `account_api.owned_service_accounts` |
| `GET /v1/notices` | `account_api.client_notices` |
| `POST /v1/notices/resolved` | `account_api.client_notices_resolved` |
| `POST /v1/events` | `account_api.client_event` |
| `GET /v1/settings` | `account_api.client_settings_fields` |

### 登入（SSO token）

| 端點 | Handler |
|---|---|
| `POST /auth/api-key` | `auth_api.api_key_for_token` |

### MCP gateway（beta；Keycloak token）

給 MCP client（Claude Code、Claude Desktop、自己寫的 agent）的單一入口。**預設關閉**（`MCP_GATEWAY_ENABLED`，而且登入要已經切到 Keycloak），關閉時是 404。只收 Keycloak 發給 gateway 自己那個 client（`KEYCLOAK_CLIENT_ID`，例如 `llm_gateway`）的 access token，也就是網頁登入用的同一種 token；MCP 沒有自己的 client。API key 是 401，別的 client 的 token 也是，401 會帶 `WWW-Authenticate` 指向上面的登入資訊。這個人還要有 gateway 的 `read` 角色（和 dashboard 同一個條件），沒有就是 403，也不會替他建帳號。client 看到的工具固定是三個（`gateway__search_tools`、`gateway__list_sources`、`gateway__call_tool`）：資料來源的工具不直接列出，要先找、再經它呼叫。資料來源有兩種：gateway 自己（兩個診斷用的工具 `gateway__whoami`、`gateway__exchange_check`，用來驗證 Keycloak 的設定），以及 admin 在登記表（`mcp_servers.toml`，或 admin → Settings 的 *MCP servers* 卡片）登記的下游 MCP server：這個人在該應用程式的 Keycloak client 有角色才找得到、叫得動。beta，不在 `v1` 的「只增不改」承諾內。設定步驟、連線方式、設計與分階段計畫見 [mcp-gateway/](mcp-gateway/README.md)。

| 端點 | Handler |
|---|---|
| `POST /mcp` | `mcp_api.mcp_endpoint` |

### Webhook（別的服務送進來的事件；HMAC 簽章）

AD 偵測服務（目錄的異動偵測，在這個 repository 之外）把 AD 的每一筆異動送到這裡：停用、刪除、重新啟用、換部門、改名。**預設關閉**（`AD_DETECTOR_ENABLED`，而且要設好 `AD_DETECTOR_WEBHOOK_SECRET`），關閉時是 404。不收 API key、SSO token 或 cookie：送的一方用雙方共用的密鑰對 body 的原始 bytes 算 HMAC-SHA256（小寫 hex），放在 `X-Detector-Signature`，簽章就是登入；簽章不對是 401，而且 body 完全不會被讀。所以它在自己的 router（`app/routers/webhooks_api.py`），不在模型 API 或帳號端點裡，也不過 IP 白名單（要限制來源位址，在 nginx 為這條路徑加 `location`）。只有帶 `/v1` 的這一條，沒有不帶前綴的別名；路徑的 `v1` 是 gateway 的 API 版本，body 裡的 `version` 是事件格式的版本，兩者各自獨立。事件依 `id` 只處理一次，重送回 200；gateway 不處理的類型（群組、role）也回 200。沒被接受的投遞依拒絕的原因計數（不留內容），admin 的 Status 分頁會說最近被拒絕了幾筆、為什麼、怎麼處理。行為見 [architecture.md](architecture.md#ad-detector-appservicesad_detectorpy)，上線前的檢查是 `uv run python scripts/ad_detector_preflight.py`。

| 端點 | Handler |
|---|---|
| `POST /v1/webhooks/ad-detector` | `webhooks_api.ad_detector_event` |

### Hook（使用者機器上的程式來問；API key）

Claude Code 的自動模式在執行 shell 指令或抓網頁之前，由使用者機器上的 `PreToolUse` hook 送到這裡，地端模型決定可以直接執行、要問本人、還是拒絕。**預設關閉**（admin → Security 的 *Auto mode review* 卡片），關閉時是 404。用帳號的 API key 登入（SSO token 也可以），不計費，額度用完也照樣回答；它不送請求到模型 API，也不是帳號端點，所以在自己的 router（`app/routers/hooks_api.py`），只有帶 `/v1` 的這一條。回應是 Claude Code 的 hook 格式，沒有決定時是 `{}`。行為見 [architecture.md](architecture.md#auto-mode-review-appservicestool_reviewpy)。

| 端點 | Handler |
|---|---|
| `POST /v1/hooks/tool-review` | `hooks_api.review_tool` |

## 模型 API（API key）

SDK、Claude Code 與其他 client 呼叫的推論 API：會送到後端模型、會計費、受額度與併發限制。全部保留。在 `app/routers/v1_api.py`。

登入用帳號的 API key。站台開啟 API token 時（`API_KEYCLOAK_TOKEN_ENABLED=true`，而且登入已經是 Keycloak；預設關閉），也可以在放 key 的位置改送這個人登入 gateway 的 Keycloak 短期 access token（gateway 自己那個 client，`KEYCLOAK_CLIENT_ID`，不另外開 client）：請求算在這個人自己的帳號上，額度、IP 白名單、帳單都和用 key 一樣；別的網站的網頁送來的寫入請求會被拒絕。帳號端點本來就收這張 token 當登入，行為不變。別的 client 的 token（例如 MCP 的）在這裡仍然是 401。沒有新增任何路由。說明見 [architecture.md](architecture.md#authentication)，怎麼取得 token 見 [keycloak-setup.zh-TW.md](keycloak-setup.zh-TW.md#11-api-token選用)。

### `/v1`

| 端點 | Handler |
|---|---|
| `GET /v1/models` | `v1_api.list_models` |
| `POST /v1/chat/completions` | `v1_api.chat_completions` |
| `POST /v1/chat/completions/render` | `v1_api.chat_completions_render` |
| `POST /v1/responses` | `v1_api.responses` |
| `POST /v1/messages` | `v1_api.messages` |
| `POST /v1/messages/count_tokens` | `v1_api.messages_count_tokens` |
| `POST /v1/tokenize` | `v1_api.tokenize` |
| `POST /v1/embeddings` | `v1_api.embeddings` |
| `POST /v1/score` | `v1_api.rerank` |
| `POST /v1/rerank` | `v1_api.rerank` |
| `POST /v1/systemone` | `v1_api.systemone` |

### `/azure/v1`

| 端點 | Handler |
|---|---|
| `GET /azure/v1/models` | `azure_api.list_azure_models` |
| `POST /azure/v1/chat/completions` | `azure_api.azure_chat_completions` |
| `POST /azure/v1/responses` | `azure_api.azure_responses` |
| `POST /azure/v1/messages` | `azure_api.azure_messages` |
| `POST /azure/v1/messages/count_tokens` | `azure_api.azure_count_tokens` |

### `/aws/v1`

| 端點 | Handler |
|---|---|
| `GET /aws/v1/models` | `aws_api.list_bedrock_models` |
| `POST /aws/v1/chat/completions` | `aws_api.bedrock_chat_completions` |
| `POST /aws/v1/messages` | `aws_api.bedrock_messages` |
| `POST /aws/v1/messages/count_tokens` | `aws_api.bedrock_count_tokens` |

### 無 `/v1` 前綴的別名：根目錄

和上面 `/v1` 的同名路由是同一個 handler。見「決定保留」。

| 端點 | Handler |
|---|---|
| `GET /models` | `v1_api.list_models` |
| `POST /chat/completions` | `v1_api.chat_completions` |
| `POST /chat/completions/render` | `v1_api.chat_completions_render` |
| `POST /responses` | `v1_api.responses` |
| `POST /messages` | `v1_api.messages` |
| `POST /messages/count_tokens` | `v1_api.messages_count_tokens` |
| `POST /tokenize` | `v1_api.tokenize` |
| `POST /embeddings` | `v1_api.embeddings` |
| `POST /score` | `v1_api.rerank` |
| `POST /rerank` | `v1_api.rerank` |
| `POST /systemone` | `v1_api.systemone` |

### 無 `/v1` 前綴的別名：`/azure`、`/aws`

| 端點 | Handler |
|---|---|
| `GET /azure/models` | `azure_api.list_azure_models` |
| `POST /azure/chat/completions` | `azure_api.azure_chat_completions` |
| `POST /azure/responses` | `azure_api.azure_responses` |
| `POST /azure/messages` | `azure_api.azure_messages` |
| `POST /azure/messages/count_tokens` | `azure_api.azure_count_tokens` |
| `GET /aws/models` | `aws_api.list_bedrock_models` |
| `POST /aws/chat/completions` | `aws_api.bedrock_chat_completions` |
| `POST /aws/messages` | `aws_api.bedrock_messages` |
| `POST /aws/messages/count_tokens` | `aws_api.bedrock_count_tokens` |

## gateway 自己繪製的頁面（SSO）

前後端分離之後會被獨立前端取代的部分。

### Dashboard 頁面

`GET /dashboard`，整頁由 gateway 繪製。獨立前端上線後可以刪，`/dashboard/api/model-breakdown` 和兩條 `/dashboard/client-rules/.../resolved` 也可以跟著刪（只有這個頁面在用）。

| 端點 | Handler |
|---|---|
| `GET /dashboard` | `dashboard.page.dashboard` |

### 其他頁面

`GET /` 不再是頁面：它把登入的人轉到 `/dashboard`（302），原本歡迎頁的使用說明在 dashboard 的 *How to use* 區段。路由留著，書籤和舊連結照樣能用。

| 端點 | Handler |
|---|---|
| `GET /` | `web_ui.index` |
| `GET /setup` | `web_ui.setup_page` |

### API 文件

| 端點 | Handler |
|---|---|
| `GET /openapi.json` | `fastapi.applications.openapi` |
| `GET /docs` | `fastapi.applications.swagger_ui_html` |

範例 nginx 把這兩條不經 oauth2-proxy 直接轉給 gateway，所以不用登入就能開（內容只有路由、參數與說明）；要讓它留在登入後面，刪掉範例裡 `location ~ ^/(docs|openapi\.json)$` 那一段。兩條要一起放行或一起不放行：`/docs` 頁面自己會去抓 `/openapi.json`。

## Admin（SSO，admin scope）

除了下面「頁面不使用的 JSON API」那 5 條，每一條都有 admin 頁面的表單或 script 在呼叫。

### 頁面不使用的 JSON API

見「決定保留」。

| 端點 | Handler |
|---|---|
| `GET /admin/api/audit-log` | `admin.security.audit_log_api` |
| `GET /admin/users` | `admin.users.list_users_api` |
| `POST /admin/users` | `admin.users.create_user_api` |
| `PATCH /admin/users/{user_id}` | `admin.users.update_user_api` |
| `GET /admin/api/anomalies` | `admin.overview.list_anomalies` |

### Overview

| 端點 | Handler |
|---|---|
| `GET /admin` | `admin.page.admin_page` |
| `POST /admin/api/anomalies/{event_id}/ack` | `admin.overview.ack_anomaly` |
| `POST /admin/api/anomalies/{event_id}/resolve` | `admin.overview.resolve_anomaly` |
| `GET /admin/api/export/usage.xlsx` | `admin.overview.export_usage_report` |
| `GET /admin/api/export/user-backend-costs.csv` | `admin.overview.export_user_backend_costs_csv` |

### Users

| 端點 | Handler |
|---|---|
| `GET /admin/user-table` | `admin.users.user_table_panel` |
| `GET /admin/users/{user_id}/detail` | `admin.users.user_detail_panel` |
| `GET /admin/api/owner-search` | `admin.users.search_owners` |
| `GET /admin/api/account-search` | `admin.users.search_accounts` |
| `POST /admin/users/bulk-update` | `admin.users.bulk_update_users` |
| `POST /admin/users/create` | `admin.users.create_app_account_web` |
| `POST /admin/users/{user_id}/owner` | `admin.users.update_user_owner` |
| `POST /admin/users/{user_id}/limit` | `admin.users.update_user_limit` |
| `POST /admin/users/{user_id}/cloud-limit` | `admin.users.update_user_cloud_limit` |
| `POST /admin/users/{user_id}/toggle-disable` | `admin.users.toggle_disable` |
| `POST /admin/users/{user_id}/toggle-azure` | `admin.users.toggle_azure` |
| `POST /admin/users/{user_id}/toggle-bedrock` | `admin.users.toggle_bedrock` |
| `POST /admin/users/{user_id}/toggle-concurrency-waive` | `admin.users.toggle_concurrency_waive` |
| `POST /admin/users/{user_id}/toggle-overflow` | `admin.users.toggle_overflow` |
| `POST /admin/users/{user_id}/department` | `admin.users.update_user_department` |
| `POST /admin/users/{user_id}/description` | `admin.users.update_user_description` |
| `POST /admin/users/{user_id}/delete` | `admin.users.delete_user` |
| `GET /admin/users/{user_id}/api-key` | `admin.users.reveal_user_key` |
| `POST /admin/users/{user_id}/refresh-key` | `admin.users.refresh_user_key` |
| `GET /admin/api/export/users.csv` | `admin.users.export_users_csv` |
| `GET /admin/api/export/access-review.xlsx` | `admin.users.export_access_review` |

### Clients

| 端點 | Handler |
|---|---|
| `POST /admin/client-rules/monthly-mail` | `admin.clients.set_client_rules_monthly_mail` |
| `POST /admin/client-rules/mail-all` | `admin.clients.send_client_rules_mail_all` |
| `GET /admin/client-rules/mail-log` | `admin.clients.client_rules_mail_log` |
| `POST /admin/client-rules/mail-test-all` | `admin.clients.test_client_rules_mail_all` |
| `POST /admin/client-rules/{rule_id}/mail-test` | `admin.clients.test_client_rule_mail` |
| `POST /admin/client-rules/{rule_id}` | `admin.clients.save_client_rule` |
| `POST /admin/client-rules/{rule_id}/reset` | `admin.clients.reset_client_rule` |
| `POST /admin/client-settings` | `admin.clients.save_client_settings` |
| `POST /admin/client-settings/check` | `admin.clients.check_client_settings` |
| `POST /admin/client-settings/reset` | `admin.clients.reset_client_settings` |
| `POST /admin/client-rules/{rule_id}/mail` | `admin.clients.send_client_rule_mail` |
| `GET /admin/client-rules/{rule_id}/patch.{fmt}` | `admin.clients.preview_client_rule_patch` |
| `POST /admin/model-changes` | `admin.clients.create_model_change` |
| `POST /admin/model-changes/{change_id}` | `admin.clients.save_model_change` |
| `POST /admin/model-changes/{change_id}/shown` | `admin.clients.set_model_change_shown` |
| `POST /admin/model-changes/{change_id}/mail` | `admin.clients.send_model_change_mail` |
| `GET /admin/model-changes/{change_id}/mail-preview` | `admin.clients.preview_model_change_mail` |
| `GET /admin/model-changes/{change_id}/patch.{fmt}` | `admin.clients.preview_model_change_patch` |

### Security

| 端點 | Handler |
|---|---|
| `POST /admin/ip-allowlist` | `admin.security.update_ip_allowlist` |
| `POST /admin/ip-allowlist/rules` | `admin.security.add_ip_allow_rule` |
| `POST /admin/ip-allowlist/rules/{rule_id}/who` | `admin.security.set_ip_allow_rule_who` |
| `POST /admin/ip-allowlist/rules/{rule_id}/end` | `admin.security.end_ip_allow_rule` |
| `POST /admin/guardrails` | `admin.security.update_guardrails` |
| `POST /admin/guardrails/test` | `admin.security.test_guardrails` |
| `POST /admin/tool-review` | `admin.security.update_tool_review` |
| `POST /admin/tool-review/test` | `admin.security.test_tool_review` |
| `GET /admin/api/export/audit-log.csv` | `admin.security.export_audit_log_csv` |

### Limits 與 Settings

| 端點 | Handler |
|---|---|
| `POST /admin/default-limit` | `admin.settings.update_default_limit` |
| `POST /admin/cloud-limit` | `admin.settings.update_cloud_limit` |
| `POST /admin/reports/{name}` | `admin.settings.save_report_schedule` |
| `GET /admin/reports/{name}/preview` | `admin.settings.preview_report` |
| `POST /admin/reports/{name}/send` | `admin.settings.send_report_now` |
| `POST /admin/site-links` | `admin.settings.update_site_links` |
| `POST /admin/cloud-budget-fallback` | `admin.settings.update_cloud_budget_fallback` |
| `POST /admin/concurrency-limit` | `admin.settings.update_concurrency_limit` |
| `POST /admin/concurrency-offpeak` | `admin.settings.update_concurrency_offpeak` |
| `POST /admin/overflow` | `admin.settings.update_overflow` |

### MCP gateway 的管理面板

管理介面分成兩個面板：LLM gateway 的（`/admin` 與 Models）和 MCP gateway 的（`/admin/mcp`）。這一頁是 MCP gateway 管理者要設定的全部：它的狀態燈、它跟 Keycloak 的連線、登記在後面的 MCP server，以及新增、編輯、開關、移除、測試連線。都要 admin scope；帳號、登入與稽核紀錄是兩個 gateway 共用的，留在 `/admin`。

| 端點 | Handler |
|---|---|
| `GET /admin/mcp` | `admin.mcp_panel.mcp_panel` |
| `GET /admin/mcp-servers/card` | `admin.mcp_panel.mcp_servers_card` |
| `POST /admin/mcp-servers` | `admin.mcp_panel.save_mcp_server` |
| `POST /admin/mcp-servers/{server_id}/enabled` | `admin.mcp_panel.switch_mcp_server` |
| `POST /admin/mcp-servers/{server_id}/delete` | `admin.mcp_panel.delete_mcp_server` |
| `POST /admin/mcp-servers/{server_id}/test` | `admin.mcp_panel.test_mcp_server` |
| `POST /admin/mcp-servers/{server_id}/contract` | `admin.mcp_panel.check_mcp_contract` |
| `POST /admin/mcp-check/setup` | `admin.mcp_panel.check_mcp_setup` |
| `POST /admin/mcp-check/token` | `admin.mcp_panel.check_mcp_token` |

### AD detector 頁面

AD 偵測服務（目錄的異動偵測）在管理介面上的一頁，和 Models、Guide 一樣是 LLM gateway 面板裡自己的頁面：webhook 有沒有在服務、目前是 `monitor` 還是 `enforce`（`AD_DETECTOR_MODE`）、Status 分頁上同樣的兩列狀態、上一次 resync 有沒有完整對齊、目錄回報已停用或刪除而這裡還有帳號的人，以及人員異動清單（收到的事件：誰、哪一種異動、和 gateway 原本記的狀態差在哪）。`GET` 只讀模組自己的資料表，不問偵測服務也不問 Keycloak；`show=accounts|people|all` 篩選異動清單。`POST .../resync` 是頁面上「Ask for everybody again」按鈕：以模組自己的 Keycloak client 向偵測服務的 API 要求把所有人重送一次，和 `scripts/ad_detector_resync.py` 做的是同一件事，會寫稽核紀錄；偵測服務拒絕時只回狀態碼（webhook 沒在服務或設定不齊是 409，偵測服務或 Keycloak 拒絕是 502）。行為見 [architecture.md](architecture.md#ad-detector-appservicesad_detectorpy)。

| 端點 | Handler |
|---|---|
| `GET /admin/ad-detector` | `admin.ad_detector_panel.ad_detector_page` |
| `POST /admin/ad-detector/resync` | `admin.ad_detector_panel.ask_for_resync` |

### Models 與 Guide

| 端點 | Handler |
|---|---|
| `GET /admin/models` | `admin.model_config.admin_models_page` |
| `GET /admin/api/config` | `admin.model_config.get_config_api` |
| `POST /admin/api/test-model` | `admin.model_config.test_model_connection` |
| `PUT /admin/api/config` | `admin.model_config.save_config_api` |
| `GET /admin/guide` | `admin.guide.admin_guide_page` |
