# LLM Gateway 部署指南

[English](README.md)

## 前置需求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) 套件管理工具
- Docker（PostgreSQL + oauth2-proxy）
- rsync、openssl（`setup.sh` 會檢查）
- Nginx（範例的 HTTP/2 寫成 `listen 443 ssl http2;`，每個版本都認得；nginx ≥ 1.25.1 會警告這個寫法已 deprecated，照常服務。`http2 on;` 是那個版本才有的指令：較舊的 nginx（例如 Ubuntu 24.04 內建的 1.24）遇到它，`nginx -t` 會以 `unknown directive "http2"` 失敗）
- sudo 權限，用於啟用 lingering 與安裝 nginx 設定
- Keycloak 的 realm，以及 gateway 登入用的 client（[docs/keycloak-setup.zh-TW.md](../docs/keycloak-setup.zh-TW.md)）

## 架構

```
API client          → Nginx (:80)   → Gateway（模型 API，和 :443 相同，給 base URL 還是 http:// 的 client；明文）
瀏覽器              → Nginx (:80)   → 308 轉到 https://（保留 method 與 body）；/healthz、/readyz 在 HTTP 直接服務
瀏覽器 / API client → Nginx (:443, TLS)
               ├─ /oauth2/*            → oauth2-proxy (:4180)  ← 處理登入/登出
               ├─ /v1/*, = /me         → Gateway               ← API key 認證（統一分派：vLLM / Azure / Bedrock）
               ├─ /azure/*             → Gateway               ← API key 認證（Azure OpenAI 後端）
               ├─ /aws/*               → Gateway               ← API key 認證（AWS Bedrock 後端）
               ├─ /auth/*              → Gateway               ← 帶 Keycloak token 換 API key（terminal 工具）
               ├─ /healthz, /readyz    → Gateway               ← 免認證（健康檢查）
               ├─ /static/             → 磁碟上的靜態檔案
               └─ /*                   → auth_request → oauth2-proxy 驗證
                                       → Gateway               ← JWT header 認證
```

Web UI 只走 HTTPS；模型 API 兩種都收。範例 nginx 設定（`deploy/llm-gateway-example.nginx.conf`）把所有 location 都放在 `:443` server。`:80` server 也把模型 API 轉給 gateway（`/v1/`、`/azure/`、`/aws/`、不帶 `/v1` 前綴的路由、`/me`：chat、messages、responses、embeddings、rerank、score、tokenize 都一樣），給 base URL 還是 `http://` 的 client；其他一律做 **308** 轉址，保留原本的 method 與 body（301 會讓很多 client 把 POST 改成 GET）。API 不用轉址，是因為有些 client 被轉址時會丟掉 `Authorization` header，或不跟隨 POST 的轉址。代價：走 `http://` 的請求，API key 和內容在網路上是明文，所以這些請求有自己的 access log（`/var/log/nginx/llm-gateway-http-api.log`），admin 的 *Clients* 分頁也會列出這些帳號（`CC002`）；等這份 log 不再有新請求，刪掉那一段，API 就和其他路徑一樣被轉址。帶登入 token 的路徑不會出現在 `:80`：網頁、`/oauth2/`、`/auth/`、`/mcp`。API 路徑（`/v1/`、`/azure/`、`/aws/`、`= /me`，以及模型 API 不帶 `/v1` 前綴的路由：`/models`、`/chat/completions`、`/messages` ...）不經 oauth2-proxy，直接保留客戶端的 `Authorization: Bearer <api_key>` 轉發給 gateway。`/docs` 和它的 `/openapi.json` 也不經 oauth2-proxy，所以 API 文件不用登入就能開。`/auth/` 也一樣不經 oauth2-proxy：terminal 工具把 Keycloak 的 access token 送到 `POST /auth/api-key`，換回該帳號的 API key；在這個 location 出現之前就部署的 nginx 設定，要照範例補上 `location /auth/`，否則這些請求會被導到瀏覽器登入頁。登入 cookie 設為 `Secure`（`OAUTH2_PROXY_COOKIE_SECURE`，`docker-compose.yml` 預設 `true`），不會在明文 HTTP 上傳送。它的有效期是 168 小時（7 天，和 oauth2-proxy 自己的預設相同），過了瀏覽器就要重新登入；要改就在 `deploy/.env` 設 `OAUTH2_COOKIE_EXPIRE`（例如 `24h`），而且必須長於 `OAUTH2_COOKIE_REFRESH`，否則 oauth2-proxy 起不來。SSO 那邊的 session 先結束的話，還是以它為準。

Dashboard 的獨立前端（不是 gateway 自己繪製的頁面，那個頁面不需要多做任何事）會從瀏覽器讀帳號端點（`/v1/me`、`/v1/usage` ...）。瀏覽器只有登入 cookie、沒有 token，所以要多一段 `location /dashboard/v1/`：先向 oauth2-proxy 確認登入，把 access token 放進 `Authorization`，再轉給 gateway 的 `/v1/`（`/dashboard/v1/me` 到 gateway 時是 `/v1/me`）。範例設定裡已經有這一段，預設是註解掉的；`location /v1/` 不要動，那是 API key 的入口，client 自己帶的 `Authorization` 必須原樣送到 gateway。

- **Gateway**：同一份 user-level systemd unit 的四個 instance（Python/FastAPI，`127.0.0.1:8050` ～ `:8053`，各一個行程；nginx 分流，部署時一次重啟一個，見 *重啟不中斷*）。週期性工作（用量彙總、異常掃描、選用的 usage log 保留期清理）在 gateway 內執行，不需要 timer
- **PostgreSQL + oauth2-proxy**：Docker Compose（`deploy/docker-compose.yml`，兩者都只綁 `127.0.0.1`）
- **Nginx**：system service，反向代理 + auth_request

---

## 首次部署

```bash
git clone https://github.com/bwinken/llm-gateway.git
cd llm-gateway
cp deploy/llm-gateway-example.nginx.conf deploy/llm-gateway.nginx.conf   # 你的站台副本（gitignored），見「Nginx 設定」
bash deploy/setup.sh
```

腳本會互動式引導完成所有設定。一開始先做 **pre-flight 檢查**（uv、docker、rsync、openssl、Docker daemon 是否在跑；有設定 `http_proxy` 就會套用），接著：

1. **rsync 程式碼** 到 `~/opt/llm-gateway`（排除設定檔、金鑰、各 `.env` 與 pgdata）
2. **`deploy/.env`**：提示輸入 PostgreSQL 使用者/密碼/資料庫/port、OIDC issuer URL（Keycloak 的 realm 網址）、OAuth2 client ID/secret 與網域（callback 會是 `https://<domain>/oauth2/callback`，請在 Keycloak 的 client 允許它）；自動產生 cookie secret
3. **docker compose up**：啟動 PostgreSQL + oauth2-proxy 並等待 PostgreSQL 就緒（檢查點：可在此停下）
4. **uv sync** `--frozen --no-dev`：安裝 Python 依賴
5. **應用程式設定檔**：複製 `config.toml.example` → `config.toml`、`.env.example` → `.env`，並從 `deploy/.env` 自動填入 `DATABASE_URL`、`KEYCLOAK_ISSUER_URL`（取自 `OIDC_ISSUER_URL`）與 `KEYCLOAK_CLIENT_ID`（取自 `OAUTH2_CLIENT_ID`）
6. **alembic upgrade head**：遷移失敗時腳本會停止且**不會**重啟 gateway，線上維持舊版運行（檢查點）
7. **systemd**：安裝 `llm-gateway@.service` 並一次一個（重新）啟動它的四個 instance（`rolling-restart.sh`；舊版安裝的單一 `llm-gateway.service` 會被換掉）、停用並移除舊版留下的 scan / cleanup timer（這些工作改由 gateway 執行）、啟用 lingering（檢查點）
8. **Nginx**：把 `deploy/llm-gateway.nginx.conf` 套用到 `/etc/nginx/sites-available/llm-gateway`，再 `nginx -t` 並 reload（未安裝 nginx，或該檔不存在、內容為空時略過）

最後顯示**部署狀態摘要**：各服務狀態與待辦事項。

> 已存在的 `deploy/.env`、`config.toml`、`guardrails.toml`、`.env` 會原樣保留、不會被覆蓋，所以在檢查點停下後再重新執行腳本是安全的。

如需設定 proxy：

```bash
export http_proxy=http://proxy.example.com:8080
bash deploy/setup.sh
```

## 更新程式碼

```bash
cd /path/to/llm-gateway   # 原始 clone 目錄
git pull
bash deploy/backup-db.sh  # 先備份資料庫（線上執行，見「資料庫備份」）
bash deploy/setup.sh      # 保留既有設定；更新程式碼 + 依賴、遷移、重啟
```

快速更新（沒有新依賴時）：

```bash
git pull
rsync -a --exclude='.git' --exclude='.venv' --exclude='__pycache__' \
    --exclude='config.toml' --exclude='guardrails.toml' --exclude='.env' --exclude='keys/' --exclude='.cache/' \
    ./ ~/opt/llm-gateway/
(cd ~/opt/llm-gateway && uv run alembic upgrade head)   # 重啟前一定要先遷移
bash deploy/rolling-restart.sh                          # 一次重啟一個 instance
```

> 不需要 build：網頁的樣式表、Chart.js 和字型都已 commit 在 `app/static/`，會跟著一起複製。只有改了模板的人要在 commit 前重新產生樣式表（[docs/frontend-build.md](../docs/frontend-build.md)）。`setup.sh` 的 Step 1 也會問要不要重新 build，預設不要。
>
> `config.toml`、`guardrails.toml`、`.env`、`keys/`、`deploy/.env` 不會被覆蓋。若 `deploy/` 下的 systemd unit 或 timer 有變動，請改跑 `setup.sh`，它會重新安裝。
>
> **重啟之前，`setup.sh` 會列出 preflight 的結果。** 資料庫遷移之後它會執行 `scripts/preflight_all.py --before-restart`：Keycloak 登入、MCP gateway、AD detector 三個模組各自有沒有開、preflight 通過還是失敗，以及失敗的項目。只讀取，不寫入任何東西；沒開的模組不跑（Keycloak 登入一律算開：它是 gateway 唯一的登入方式）。沒有失敗就照原本的流程往下走。有開的模組失敗（或檢查沒有跑完）時會多問一次要不要繼續，預設不繼續：這時 gateway 不會重啟，程式碼與資料庫 schema 已經更新，修正後重新執行 `setup.sh` 即可。`SKIP_PREFLIGHT=1 bash deploy/setup.sh` 可以略過這張表。上面的快速更新不會跑它：重啟前自己執行 `(cd ~/opt/llm-gateway && uv run python scripts/preflight_all.py --before-restart)` 就是同一張表。

### 重啟不中斷

Gateway 跑成同一份 unit 的四個 instance：`llm-gateway@8050` ～ `llm-gateway@8053`（`deploy/llm-gateway@.service`，instance 名稱就是 port），nginx 的 `upstream llm_gateway` 把請求分給它們。`setup.sh` 的 Step 8 呼叫 `deploy/rolling-restart.sh`，一次重啟一個：

1. 重啟中的 instance 不再接新連線。nginx 連不上，就把那個請求改送別的 instance，client 看不到。它手上的請求（串流）會跑完，最多等 unit 的 `TimeoutStopSec`（300 秒），到時還沒結束的會被切斷。
2. 腳本等新的行程在自己的 port 回答 `/readyz`，才重啟下一個。
3. 新的行程在 `GATEWAY_READY_TIMEOUT`（120 秒）內沒有就緒：腳本把它停掉（nginx 就不會再送請求給它），以錯誤結束（`setup.sh` 也跟著停）。還沒輪到的 instance 沒有被動過，繼續用原來的版本服務。

之後每次重啟都用這支腳本（改了 `.env`、手動改了 `config.toml`）：`systemctl --user restart 'llm-gateway@*'` 是全部一起重啟，會中斷。

實測（兩個 gateway 接 nginx，用範例裡的 `upstream` 與 `/v1/` 區塊，流量中由腳本重啟）：1905 個短請求全部 200，最慢 0.05 秒；29 條各 8 秒的串流全部完整；兩個 instance 共 20 秒。第二個 instance 起不來時：腳本以錯誤結束，1509 個請求全部由另一個回答。

**既有的主機換過來（只做一次）：**

1. 在你自己的 `deploy/llm-gateway.nginx.conf`，把範例裡的 `upstream llm_gateway { ... }` 區塊加在第一個 `server` 之前，並把每一個 `proxy_pass http://127.0.0.1:8050` 改成 `proxy_pass http://llm_gateway`（帶路徑的也一樣：`http://llm_gateway/v1/`）。
2. 對已安裝的 `/etc/nginx/sites-available/llm-gateway` 做同樣的修改，然後 `sudo nginx -t && sudo systemctl reload nginx`。這時只有舊的 unit 在跑也沒問題：先連到其他 port 的請求被拒，nginx 會一路改送到 `:8050`。
3. `bash deploy/setup.sh`。Step 7 先啟動 `llm-gateway@8051`、`@8052`、`@8053`，停掉並移除舊的 `llm-gateway.service`，再啟動 `llm-gateway@8050`；Step 8 會再安裝一次 nginx 設定。

這一次不是完全不中斷：舊的 unit 是兩個 worker，它們收尾期間 nginx 仍以為那個 port 活著（實測：約 1000 個請求中 8 個收到 502，發生在舊 worker 收尾的那幾秒）。請挑離峰時間做。跳過第 2 步也可以，那次會像以前每次重啟一樣中斷幾秒，Step 9 之後才把 nginx 設定裝上。只要已安裝的 nginx 設定沒有列出每個 instance 的 port，`rolling-restart.sh` 就會先提醒。

**已經是兩個 instance 的主機**（在範例還是兩個的時候安裝的）：在你的 `deploy/llm-gateway.nginx.conf` 和已安裝的站台設定裡，替 `upstream llm_gateway` 加上 `:8052` 與 `:8053` 兩行，`sudo nginx -t && sudo systemctl reload nginx`（它們啟動之前，先連到它們的請求會被拒、再改送），然後 `bash deploy/setup.sh`：Step 8 會重啟 `@8050`、`@8051`，並啟動新的兩個。想維持兩個，就每次執行都帶 `GATEWAY_PORTS="8050 8051"`，並保留原本的兩行。

**需要知道的事：**

- 四個行程：四個 instance 各一個行程（之前的單一 unit 是 `--workers` 寫幾個就幾個 worker，安裝時是兩個）。其中一個重啟時，其餘三個繼續服務。一個 instance 只能是一個行程：多個 worker 時 uvicorn 的父行程在 worker 收尾期間仍開著 port，送進去的請求會失敗。要更多或更少行程就改 instance 的數量，兩個地方要一致：nginx `upstream` 的 `server` 行，以及**每一次**執行 `setup.sh` 和這支腳本時的 `GATEWAY_PORTS`（兩個就是 `GATEWAY_PORTS="8050 8051"`）。腳本只重啟它被告知的 port：nginx 會送、腳本卻不知道的 instance，會留在舊版繼續服務。每個行程有自己的資料庫連線池（最多 35 條），四個最多用到 140 條，`docker-compose.yml` 給 PostgreSQL 的上限是 200：要比四個多很多之前，先調高 `max_connections`。
- 最後一個 instance 重啟之前，舊版的程式跑在已經遷移過的 schema 上。以前從遷移到重啟之間也是這樣，現在會多出前面幾個 instance 的串流跑完所需的時間。所以 migration 必須讓上一版還能運作：先加，移除留到下一個版本。
- 重啟期間 nginx 的 error log 會有 `connect() failed (111: Connection refused) while connecting to upstream`，每個被改送的請求一行。每個 server 的 `max_fails=0` 要留著，區塊裡不要加 `keepalive`：範例的註解寫了各自的代價。
- 這台主機自己對 unit 的設定（Proxy 的 `Environment=`）放在 drop-in：`systemctl --user edit llm-gateway@.service`。unit 檔本身每次 `setup.sh` 都會覆蓋。
- `/metrics` 是每個 instance 自己的數字：Prometheus 每一個都要抓（見 *Prometheus 指標*）。

## 服務管理

```bash
# Gateway（systemd）：四個 instance，llm-gateway@8050 ～ llm-gateway@8053
systemctl --user status 'llm-gateway@*'     # 查看狀態
bash deploy/rolling-restart.sh              # 重啟，一次一個（不中斷）
journalctl --user -u 'llm-gateway@*' -f     # 查看服務輸出（應用程式日誌：~/opt/llm-gateway/logs/）

# PostgreSQL + oauth2-proxy（Docker Compose）
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml logs -f
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml restart
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml down
```

## 以容器執行 gateway、搬到新主機

相關的東西都在 [`deploy/migration/`](migration/README.zh-TW.md)，有自己的 README：gateway 映像與它的 compose 檔、搬到新主機的步驟，以及演練搬遷的腳本。systemd 部署完全用不到那裡的東西：`deploy/docker-compose.yml` 沒有改，gateway 容器定義在另一個檔案，只有 `deploy/migration/compose.sh` 會載入它。

## 排程任務與腳本

週期性工作由 gateway 自己執行，不需要安裝 systemd timer 或 cron。每個 worker 都會跑這些迴圈，由資料庫保證每個工作在所有 worker、所有主機之間每個週期只執行一次（`scheduled_jobs` 認領；彙總則用 advisory lock）。工作失敗會記錄 log（`Scheduled job ... failed`、`Usage rollup failed`），下個週期重試，絕不影響請求。

| 工作 | 頻率 | 內容 | 預設 | 設定（`.env`） |
|---|---|---|---|---|
| 用量彙總 | 每 10 分鐘 | 把已結束的台北日 `usage_logs` 彙總進 `usage_daily`，管理頁面、dashboard 與匯出都讀它。遷移後第一次啟動會自動回填。 | 開 | `USAGE_ROLLUP_INTERVAL_S`（`0` = 關） |
| 異常掃描 | 每小時 | 把異常使用記到 `anomaly_events`，供管理頁面檢視。只偵測，絕不封鎖任何人。 | 開 | `ANOMALY_SCAN_INTERVAL_S`（`0` = 關） |
| 離職與調職檢查 | 每小時 | 向 Keycloak 查詢哪些使用者被停用，列給 admin（`monitor`）或直接停用帳號（`enforce`）；設了 `OFFBOARDING_KEYCLOAK_ORG_ATTR` 還會更新換部門的人。見[離職者的帳號](#離職者的帳號) | **關** | `OFFBOARDING_MODE`、`OFFBOARDING_KEYCLOAK_*`、`OFFBOARDING_INTERVAL_S` |
| 狀態檢查 | 每 5 分鐘 | 對每個有設定的外部服務各做一次讀取，看它在不在：Keycloak 的公開簽章金鑰（不帶任何憑證、不登入）、Langfuse、guard 伺服器、每個 Azure endpoint 的模型清單。不寫入任何東西、不呼叫模型；結果就是 **Admin → Status** 上的燈號。 | 開 | `STATUS_PROBE_INTERVAL_S`（`0` = 關） |
| usage log 保留期 | 每天 | **刪除** N 天前的 `usage_logs`，只刪整天，且絕不刪還沒彙總進 `usage_daily` 的日子（報表仍保有） | **關** | `USAGE_LOG_RETENTION_DAYS`（不設 = 永久保留） |

`usage_logs` 是計費與稽核的底帳，PostgreSQL 存放多年資料也毫無壓力，所以保留期清理刻意預設關閉：要不要刪除是治理決定。刪除使用者時也會保留其用量紀錄。`scheduled_jobs` 資料表記錄每個工作最近一次的開始、結束時間與結果。下列腳本執行相同的程式，不加 `--execute` 都只是 dry run：

```bash
cd ~/opt/llm-gateway
uv run python scripts/rollup_usage_daily.py              # 彙總進度與待處理日期
uv run python scripts/cleanup_usage_logs.py              # 保留期預覽：截止點與筆數
uv run python scripts/cleanup_usage_logs.py --days 180   # 自訂保留天數
uv run python scripts/scan_anomalies.py                  # 只列出結果
uv run python scripts/offboarding_check.py               # Keycloak 回報誰被停用；加 --apply 立刻跑一次
uv run python scripts/keycloak_preflight.py              # 用 Keycloak 登入所依賴的全部檢查；只讀
```

資料修正後用 `scripts/rollup_usage_daily.py --recompute FROM TO --execute` 重算指定日期。詳見 [docs/architecture.md](../docs/architecture.md#daily-usage-rollup-appservicesusage_rolluppy)。

從仍有舊 `llm-gateway-scan` / `llm-gateway-cleanup` timer 的版本升級：重新執行 `setup.sh` 會移除它們，或手動執行：

```bash
systemctl --user disable --now llm-gateway-scan.timer llm-gateway-cleanup.timer
```

另一個腳本，需要時在 `~/opt/llm-gateway` 手動執行：`scripts/azure_latency_probe.py`（把 Azure 延遲拆成各階段，比較直連與經過 gateway；見 `--help`）。

## 健康檢查

Gateway 自身提供兩個免認證端點：

| 路徑 | 意義 | 狀態碼 |
|---|---|---|
| `/healthz` | Liveness — process 還活著、event loop 還在轉。不做任何 I/O。 | 永遠 `200` |
| `/readyz` | Readiness — 資料庫能回應 `SELECT 1`。同時附上 vLLM 健康快取的統計供人閱讀。 | `200` / `503` |

```bash
curl -s localhost:8050/healthz
# {"status":"ok","app":"LLM Gateway"}

curl -s localhost:8050/readyz
# {"status":"ok","database":"ok","downstreams":{"alive":3,"total":4}}
```

`/readyz` 刻意**不會**因為下游 vLLM 全掛而失敗。健康快取是每個 worker 各自持有、開機後約 30 秒內還是空的（剛啟動的 worker 會把自己判成 not ready）；而且下游全域故障時，這樣會一次把所有 Gateway 實例踢出負載平衡 —— 把「降級」（Azure/Bedrock 仍可路由、client 至少拿得到真正的錯誤訊息）變成「全斷」。

範例 nginx 設定已讓這兩個路徑不經 `auth_request`，外部監控可以直接輪詢；本機的探針則建議直接打 instance（`127.0.0.1:8050` ～ `127.0.0.1:8053`），不必繞 nginx。經過 nginx 時回答的是接到請求的那一個 instance，所以它說明的是 gateway 有回應，不是每個 instance 都正常。

## Prometheus 指標（選用）

預設關閉，在 `.env` 設 `METRICS_ENABLED=true` 並重啟（`bash deploy/rolling-restart.sh`）後啟用：`GET /metrics` 提供請求數、token、花費、延遲 / TTFT、429 拒絕、進行中請求與地端伺服器健康。每個 instance 回的是自己的數字（容器裡跑多個 worker 時，是那個 instance 所有 worker 的加總）。可選 `METRICS_DIR`（預設 `<tmp>/llm-gateway-metrics`）存放各行程的檔案。

請在主機上直接抓每一個 instance，不經 nginx（範例設定對 `/metrics` 回 404，而且經過 nginx 時一次只會抓到其中一個）。總數在查詢裡用 `sum by (...)`；某個 instance 重啟時它的 counter 從零開始，`rate()` 會處理：

```yaml
scrape_configs:
  - job_name: llm-gateway
    static_configs:
      - targets: ["127.0.0.1:8050", "127.0.0.1:8051", "127.0.0.1:8052", "127.0.0.1:8053"]   # 容器部署的主機只有 :8050
```

## 日誌隱私

有兩個設定決定使用者的 prompt 會不會落到永久儲存：

| 設定 | 預設 | 開啟時的效果 |
|---|---|---|
| `LANGFUSE_CAPTURE_IO` | 關 | 每個請求的 prompt / 回應內容都會送到 Langfuse |
| `LOG_REQUEST_BODIES` | 關 | Azure / Bedrock 回 4xx/5xx 時，原始請求內容會寫進 `LOG_DIR` |

兩者都關閉時，失敗的請求只會記錄請求的**結構** —— 有哪些欄位、訊息的 role 順序、content block 型別、各字串長度 —— 這些足以診斷下游的 400，但不包含內容本身。要追特定問題時再開 `LOG_REQUEST_BODIES`，追完關掉；它寫下的東西會保留 `LOG_RETENTION`（預設 14 天），且任何有主機存取權的人都讀得到。

## 安全相關設定

- **稽核紀錄。** 每個 admin / dashboard 的變更、每次顯示完整 API key、每次匯出，都會在 `audit_log` 留一列（admin *Security* → *Audit Log*，可下載 CSV）。只能新增：PostgreSQL 的 trigger 會拒絕 UPDATE、DELETE 和 TRUNCATE，要刪資料必須由 DBA 刻意拿掉 trigger。每一筆也會寫成 `Audit | {...}` log（含使用者名稱、位址、送出的欄位；密鑰已遮蔽）。
- **驗證失敗節流。** `AUTH_FAIL_DISTINCT_KEYS` / `AUTH_FAIL_WINDOW_S` / `AUTH_LOCKOUT_S`（預設 600 秒內 10 把不同的錯誤 key → 封鎖 900 秒，回 429）。依來源位址判斷，所以 uvicorn 必須信任 nginx 轉送的 header；loopback 永不封鎖，若沒設定好，所有請求都會變成 loopback，節流也就形同關閉。
- **套件與密鑰掃描** 在 GitHub Actions 執行（`.github/workflows/security.yml`）。要讓 Dependabot 自動開安全修補 PR，需到 repo 的 Settings → Code security 打開 *Dependabot security updates*。

## 用 Keycloak 登入

**從 Keycloak 管理介面第一步開始的逐步說明：[docs/keycloak-setup.zh-TW.md](../docs/keycloak-setup.zh-TW.md)。** `uv run python scripts/keycloak_preflight.py` 不改任何東西，會檢查登入所依賴的每一件事：這台主機信不信任 Keycloak 的憑證（不信任時缺的是哪個 CA）、realm 的 issuer 與簽章金鑰、哪些帳號在 Keycloak 對不上、client 的 role 與 redirect URI，以及一個真人的 token（`--token`）。這一節是精簡的參考。

Keycloak 是 gateway 唯一的 SSO：Web UI 的 access token 就是 gateway 登入用 client 的 Keycloak access token，沒有 `KEYCLOAK_ISSUER_URL` 的話 gateway 不會啟動。登入分兩半，兩邊要指向同一個 realm、同一個 client：oauth2-proxy（`deploy/.env`）與 gateway（`.env`）；兩邊不一致的期間 Web UI 會回 401。使用 API key 的 client 完全不受影響。

> **從還在用 AuthCenter 登入的版本升級？** 那一套 token 檢查已經拿掉了。先把 realm 與 `KEYCLOAK_*` 設好（第 1、3 步）、跑 preflight、把 oauth2-proxy 指到 realm（第 2 步），從 `.env` 刪掉 `SSO_PROVIDER`、`AUTH_BASE_URL`、`AUTH_CENTER_APP_ID`、`AUTH_CENTER_PUBLIC_KEY_PATH`，再兩邊一起套用（第 4 步）。`SSO_PROVIDER` 還寫著別的提供者時 gateway 不會啟動（不設或 `keycloak` 都可以）；三個 `AUTH_*` 只會在啟動時多一行警告，`keys/public.pem` 也不再被讀取。帳號、API key、額度與用量都不動：帳號靠 username 對回來。

**1. Keycloak 端（realm 管理員）**

| 項目 | 設定 |
|---|---|
| Client | OpenID Connect，開啟 *Client authentication*，使用 *Standard flow*；valid redirect URI 填 `https://<domain>/oauth2/callback`。它的 ID 就是 `KEYCLOAK_CLIENT_ID` / `OAUTH2_CLIENT_ID` |
| 權限 | 在這個 client 上建兩個 **client role**：`read`（可以用 Web UI、可以從終端機工具登入）與 `admin`（管理頁）。要讓所有人都有 `read`，把它加進 realm 的 default roles。gateway 不讀 realm role。要用別的名稱、改名過渡期同時認新舊名稱，或給子公司的人自己的角色，是 `.env` 裡的三份清單（`KEYCLOAK_ADMIN_ROLES`、`KEYCLOAK_USER_ROLES`、`KEYCLOAK_SUBSIDIARY_ROLES`）：見 [docs/keycloak-setup.zh-TW.md](../docs/keycloak-setup.zh-TW.md#換角色名稱子公司的人過渡期) |
| 使用者名稱 | 每個人在 Keycloak 的 username 必須和在 gateway 的 username 相同，帳號就是靠它對應的。Keycloak 會把 username 轉成小寫，請先檢查：`SELECT username FROM users WHERE username <> lower(username) AND NOT is_service_account;`。名稱不同的人登入後會是一個全新的空帳號。`uv run python scripts/offboarding_check.py --everyone` 會列出在 Keycloak 找不到同名使用者的帳號（見[離職者的帳號](#之後要把登入換成-keycloak)） |
| 誰能決定 username | 只有目錄服務：*Realm settings* → *Login* 的 *User registration* 與 *Edit username* 都保持關閉。能拿到某個 username 的人，就拿到那個帳號，包含它的 API key |
| 部門代碼（選用） | 在 client 的 dedicated scope 加一個 *User Attribute* mapper：token claim 名稱 `org_code`，加進 access token。以部門代碼設的 IP 白名單規則需要它 |
| Access token 壽命 | 記下來（*Realm settings* → *Tokens*，預設 5 分鐘）：第 2 步的更新間隔要比它短 |

**2. oauth2-proxy（`deploy/.env`）**

```bash
OIDC_ISSUER_URL=https://keycloak.company.com/realms/company
OAUTH2_CLIENT_ID=llm_gateway
OAUTH2_CLIENT_SECRET=<client 的 secret>
# 要比 access token 的壽命短，否則第一張 token 過期後 Web UI 就會變成 401。
#（不設 = 1h，oauth2-proxy 的預設值。）
OAUTH2_COOKIE_REFRESH=4m
# 登出時連 Keycloak 的登入一起結束，不只刪掉 gateway 的 cookie
#（{id_token} 照寫：oauth2-proxy 會自己填入）。完整步驟和驗證方式見下面的
#「讓登出也結束 Keycloak 的登入」。
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://keycloak.company.com/realms/company/protocol/openid-connect/logout?id_token_hint={id_token}
```

**3. Gateway（`.env`）**

```bash
KEYCLOAK_ISSUER_URL=https://keycloak.company.com/realms/company   # 同一個 realm 網址（必填）
KEYCLOAK_CLIENT_ID=llm_gateway
# KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem     # Keycloak 的憑證由內部 CA 簽發時
# KEYCLOAK_JWKS_URL=...                        # gateway 連 Keycloak 的位址和 issuer 不同時
```

Gateway 會直接向 Keycloak 讀取 realm 的簽章金鑰（`<issuer>/protocol/openid-connect/certs`），所以 gateway 主機必須連得到 Keycloak；不需要複製金鑰檔。沒有 `KEYCLOAK_ISSUER_URL` 時，gateway 不會啟動。

**4. 兩邊一起套用**

```bash
docker compose -f deploy/docker-compose.yml up -d    # 容器部署的主機：bash deploy/migration/compose.sh up -d
bash deploy/rolling-restart.sh
```

所有人都要重新登入。接著確認：儀表板是你原本的帳號（API key 沒變）；有 `admin` client role 的帳號打得開 `/admin`，沒有的帳號得到 403。

- **oauth2-proxy 指到 realm 之後每個網頁都回 500**，nginx error log 有 `auth request unexpected status: 502`：oauth2-proxy 沒在跑，`docker logs llm-gateway-oauth2-proxy --tail 20` 會說原因。`x509: certificate signed by unknown authority`：Keycloak 的憑證是內部 CA 簽的，而容器只認公開的 CA，看不到主機的信任清單。在 `deploy/.env` 設 `OAUTH2_PROXY_PROVIDER_CA_FILES=<主機上 CA 憑證（PEM）的絕對路徑>`（要讓其他使用者讀得到；compose 檔會把它掛進容器），再跑一次 `docker compose up -d`。`issuer did not match`：`OIDC_ISSUER_URL` 跟 realm 自稱的不是一字不差。`no such host`：容器解析不到 Keycloak 的網域（compose 檔裡的 `extra_hosts`）。
- **在 Keycloak 登入成功，回來卻是 502（或又被要求登入）**，nginx error log 有 `upstream sent too big header`：Keycloak 的 session 一個 cookie 放不下（oauth2-proxy 的 log 會有 *Multiple cookies are required*），nginx 預設的緩衝區裝不下 oauth2-proxy 的回應，cookie 送不到瀏覽器。在網站設定檔的 `location /oauth2/` 和 `location = /oauth2/auth` **兩個都**加上 `proxy_buffer_size 16k; proxy_buffers 8 16k; proxy_busy_buffers_size 32k;`（範例檔已經有），然後 `nginx -t` 並 reload。只加第一個的話，登入會成功，之後每一頁都是 500。
- **登入後出現 `400 Request Header Or Cookie Too Large`**：瀏覽器把那幾個 cookie 放在同一行 `Cookie` header 送回來，超過 nginx 預設的 8k。在網站設定檔的 `server` 區塊加 `large_client_header_buffers 4 32k;`（範例檔已經有）。
- **按 Logout 沒反應**（下一頁不用輸密碼又登入了）：Keycloak 的登入還在。見[讓登出也結束 Keycloak 的登入](#讓登出也結束-keycloak-的登入)。改過 `OAUTH2_COOKIE_NAME` 之後留在瀏覽器裡的舊名稱 cookie，oauth2-proxy 不會讀，不會讓任何人保持登入。
- **幾分鐘後每一頁都變成 401**：`OAUTH2_COOKIE_REFRESH` 沒有比 access token 的壽命短。
- **一登入就是 401**：gateway 的 log 會寫原因（`JWT issuer mismatch`：`KEYCLOAK_ISSUER_URL` 和 token 的 `iss` 不同；`Keycloak signing keys not read`：gateway 連不到 Keycloak 或不信任它的憑證；`JWT audience mismatch`：`KEYCLOAK_CLIENT_ID` 不是 oauth2-proxy 用的那個 client）。
- **403 `Insufficient scope`**：這個帳號沒有 client role `read`（`KEYCLOAK_USER_ROLES` / `KEYCLOAK_SUBSIDIARY_ROLES` 列了別的名稱時，是清單裡的角色一個都沒有）。
- **終端機工具**（`POST /auth/api-key`）送的是 Keycloak 的 access token。工具若用自己的（public）client，需要一個 *Audience* mapper 把 gateway 的 client 加進 `aud`，並讓它的 token 帶有 gateway client 的 role。

### 讓登出也結束 Keycloak 的登入

*Logout*（`/oauth2/sign_out`）刪掉的是 oauth2-proxy 的 cookie，它在 gateway 的網域上。Keycloak 自己的登入是 Keycloak 網域上的 cookie，gateway 碰不到，所以沒設這個的話，下一頁會被送去 Keycloak，不用輸密碼就直接登回來：看起來像按了 Logout 沒反應。設了 `OAUTH2_PROXY_BACKEND_LOGOUT_URL` 之後，oauth2-proxy 會再從伺服器端帶著這個 session 的 ID token 呼叫 Keycloak 的登出端點，由 Keycloak 結束它的登入。同一個瀏覽器裡、經由同一個 Keycloak 登入的其他系統也會一起登出。

**誰需要：** 希望登出時連 Keycloak 的登入一起結束的站。不設的話，登出只刪 gateway 的 cookie。

**會動到什麼：** 只有 oauth2-proxy 容器。gateway、nginx 和 Keycloak 主控台都不用改，沒有資料庫 migration，套用時也不會有人被登出：登入狀態存在 cookie 裡，用 `OAUTH2_COOKIE_SECRET` 加密，而這個值不變。

**檔案在哪裡。** 用 `setup.sh` 安裝的主機，實際運作的 compose 檔和 `deploy/.env` 在安裝目錄 **`~/opt/llm-gateway/deploy/`**，不在 git clone 的目錄：只跑 `git pull` 兩個都不會變。以容器執行 gateway 的主機（`deploy/migration/`）用的是 checkout 目錄裡的 `deploy/`。下面的步驟用 `$DEPLOY` 代表這個目錄：

```bash
DEPLOY=~/opt/llm-gateway/deploy        # setup.sh 安裝的主機
# DEPLOY=/path/to/checkout/deploy      # 容器部署的主機（deploy/migration/）
```

**1. 先拿到會把設定傳進容器的 compose 檔。** 照[更新程式碼](#更新程式碼)更新（`git pull`，再跑 `setup.sh` 或快速更新；容器部署的主機在 checkout 目錄 `git pull`）。然後確認運作中的 compose 檔有這一行；沒有的話，設定永遠進不了容器：

```bash
grep -n OAUTH2_PROXY_BACKEND_LOGOUT_URL "$DEPLOY/docker-compose.yml"   # 一定要印出一行
```

**2. 算出網址。** 就是 realm 的登出端點，加上 ID token 當提示：`$DEPLOY/.env` 裡 `OIDC_ISSUER_URL` 的值，後面接 `/protocol/openid-connect/logout?id_token_hint={id_token}`。preflight 會印出你這個 realm 的那一行（*oauth2-proxy* → *Logout*）：

```bash
grep '^OIDC_ISSUER_URL=' "$DEPLOY/.env"
cd ~/opt/llm-gateway && uv run python scripts/keycloak_preflight.py   # 看 "Logout" 那一行
```

**3. 寫進 `$DEPLOY/.env`**，`{id_token}` 照原樣寫（每次登出時由 oauth2-proxy 填入），不要加引號：

```bash
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://keycloak.company.com/realms/company/protocol/openid-connect/logout?id_token_hint={id_token}
```

**4. 套用。** 因為 oauth2-proxy 的設定變了，`up -d` 會重建它；PostgreSQL 不受影響。不要用 `restart`：它不會重新讀 `.env`。

```bash
docker compose -f "$DEPLOY/docker-compose.yml" up -d    # setup.sh 安裝的主機
# bash deploy/migration/compose.sh up -d               # 容器部署的主機，在 checkout 目錄執行
```

**5. 確認容器裡有這個設定**，而且正常啟動：

```bash
docker exec llm-gateway-oauth2-proxy env | grep BACKEND_LOGOUT    # 印出網址，含 {id_token}
docker logs llm-gateway-oauth2-proxy --tail 20                    # 重啟後沒有錯誤
```

**6. 用瀏覽器試：** 登入、按 *Logout*，再打開 `/dashboard`。Keycloak 一定要要求輸入密碼。試的時候開著 `docker logs -f llm-gateway-oauth2-proxy`：呼叫成功時不會有任何 log。

**沒有作用的話：**

| 看到的現象 | 原因 | 怎麼處理 |
|---|---|---|
| 直接又登入了，oauth2-proxy 的 log 什麼都沒有 | 容器裡沒有這個設定 | 第 5 步印不出東西：回到第 1 步（compose 檔是舊的），或那一行寫到了別的目錄的 `deploy/.env` |
| `error while calling backend logout: ... x509: certificate signed by unknown authority` | 容器不信任 Keycloak 的憑證 | 照[用 Keycloak 登入](#用-keycloak-登入)第 2 步設 `OAUTH2_PROXY_PROVIDER_CA_FILES`；登出的呼叫和登入用同一套信任設定 |
| `error while calling backend logout: ... no such host` | 容器解析不到 Keycloak 的網域 | compose 檔裡的 `extra_hosts` |
| `error while calling backend logout url, returned error code 400`（或 404） | 不是這個 realm 的登出網址，或少了 `{id_token}` | 跟第 2 步比對；preflight 的 *Logout* 那一行會說哪裡不對 |
| 登出成功（沒有錯誤 log），但下次在 Keycloak 登入還是不用輸密碼 | Keycloak 自己幫人登入：Windows 整合登入（Kerberos / SPNEGO），或 Keycloak 後面接的其他身分提供者自己的登入還在 | Keycloak 的設定（realm 的驗證流程、身分提供者的登出）；跟 gateway 無關 |

**退回：** 從 `$DEPLOY/.env` 刪掉那一行，再做一次第 4 步。登出就回到只刪 gateway 的 cookie。

## 離職者的帳號

在 Keycloak 停用一個人的登入，擋不住他的 API key：gateway 只拿 key 比對自己的帳號，不會去問身分系統。offboarding 這個工作補上這一段：它向 Keycloak 查詢哪些使用者被停用了。要在 `.env` 開啟才會執行，而且用的是它自己的 client，不是大家登入用的那一個：只要 Keycloak 裡的 username 跟 gateway 上的帳號名稱一致。

| `OFFBOARDING_MODE` | Keycloak 回報「已停用」的人會怎樣 |
|---|---|
| `off`（預設） | 不處理，也不會查詢 Keycloak |
| `monitor` | 列在 admin 頁面的 *Needs attention*，以及 Users 表格的篩選 *Sign-in disabled, account still active*。由你停用帳號（勾選後按 *Disable*）。先從這個開始 |
| `enforce` | 同上，另外 gateway 會自己停用帳號，並寫一筆稽核紀錄（actor 是 `job:offboarding`） |

**1. Keycloak 端（realm 管理員）**：建一個專用的 client，例如 `llm-gateway-directory`（gateway 用來唯讀查詢 realm 使用者的 client：這個檢查和 preflight 都用它；之前以 `llm-gateway-offboarding` 建好的可以直接改名，見 [docs/keycloak-setup.zh-TW.md](../docs/keycloak-setup.zh-TW.md#6-建立檢查用的-client)）：OpenID Connect，開啟 *Client authentication* 與 *Service accounts roles*，其他 flow 都關閉。在 *Service accounts roles* → *Assign role* → 選 client roles，搜尋角色名稱 `view-users`（它屬於 `realm-management` 這個 client；搜尋框找不到 client 的名稱），只要這一個：它只能讀，不能改任何使用者。

**2. Gateway（`.env`）**

```bash
OFFBOARDING_MODE=monitor
OFFBOARDING_KEYCLOAK_URL=https://keycloak.company.com/realms/company
OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory
OFFBOARDING_KEYCLOAK_CLIENT_SECRET=<這個 client 的 secret>
# OFFBOARDING_KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem    # Keycloak 憑證由內部 CA 簽發時
```

**3. 重啟前先試。** 這個指令會讀 Keycloak，印出哪些人在那邊被停用、在 gateway 上卻還有效；不會寫入任何東西，模式還是 `off` 時也能跑：

```bash
uv run python scripts/offboarding_check.py
```

拿名單跟你知道的情況對一下：上個月離職的人應該在上面。如果有離職的人不在名單上，多半是他在 Keycloak 被刪除而不是停用，或是 username 不一樣；這個工作只認明確的「已停用」，那樣的帳號找不到。

**4. 重啟**（`bash deploy/rolling-restart.sh`）。工作每小時跑一次（`OFFBOARDING_INTERVAL_S`）。`scheduled_jobs` 記錄最近一次的結果（`name = 'offboarding'`），找到新的人時 log 會有一行 `Offboarding | ...`。

**換成 `enforce`**：名單準確一段時間後，把 `OFFBOARDING_MODE` 改成 `enforce` 再重啟。還在名單上的人會在下一次檢查時被停用。

- **只認明確的「已停用」。** 讀取失敗、空的回應，或 Keycloak 不認識的人，都不會讓任何人被停用。檢查本身壞掉時（連不上 Keycloak、secret 換了），*Needs attention* 會顯示。
- **單次上限。** `enforce` 一次最多停用 `OFFBOARDING_MAX_PER_RUN`（20）個帳號。超過就一個都不停用，只列出來：一次這麼多，比較可能是來源出錯。
- **回任的人**要等 Keycloak 先恢復，再由 admin 手動啟用帳號；這個工作不會啟用任何帳號。`enforce` 模式下，Keycloak 還回報停用的人，就算你手動啟用，下一次檢查也會再被停用：例外請在 Keycloak 處理。
- **Service account** 不受影響。擁有者被停用後，該 service account 會列在 *Needs attention* 的「擁有者待檢視」；如果那個人不該再持有 key，請重新產生。
- **`the client sees no users`**：client 只有 `query-users`，沒有 `view-users`。client 登入回 **`HTTP 401`**：secret 不對，或沒開 *Service accounts roles*。讀使用者清單回 **`HTTP 403`**：沒有指派角色。登入成功、讀使用者清單卻回 **`HTTP 401`**：Keycloak 26.8 以上要在 client 上加 client scope `kc-admin-api`（Default），見 [docs/keycloak-setup.zh-TW.md](../docs/keycloak-setup.zh-TW.md)；和角色無關。

### 換部門的人

一個人的部門（`org_code`）原本只在登入時更新，所以換部門的人在下次打開網頁之前，gateway 上都還是舊部門。部門會決定哪些 IP allowlist 規則適用，以及他還看不看得到屬於某部門的 service account。指定 Keycloak 上存放部門代碼的使用者欄位，同一個檢查就會順便更新：

```bash
OFFBOARDING_KEYCLOAK_ORG_ATTR=department
```

正式設定前，先找出欄位名稱、看看誰會被改。這個指令會印出有哪些欄位（只印名稱，不印內容），設定指定了欄位之後還會列出部門不一樣的帳號：

```bash
uv run python scripts/offboarding_check.py --everyone
```

- 欄位的值必須是**登入時給的同一種代碼**（現在 Users 表格上看到的那種）。如果列出來幾乎每個人都不一樣，那是另一種值，不要開啟。
- `monitor` 和 `enforce` 都會更新：模式管的是停用帳號，而這裡寫入的就是本人下次登入時會寫入的值。每一筆異動都有稽核紀錄（`job:offboarding`）。
- 空值不會覆蓋原有的部門；只有大小寫不同不算異動。
- 一次檢查要異動超過 `OFFBOARDING_MAX_PER_RUN`（20）人時，**一個都不改**，並顯示在 *Needs attention*：那是組織調整，或欄位設錯。真的是組織調整時，暫時把數字調高跑一次。
- 設了欄位之後，每小時的檢查會列出 realm 的全部使用者，而不只是被停用的人。

### 之後要把登入換成 Keycloak

對於要從別的 SSO 把[登入換到 Keycloak](#用-keycloak-登入) 的站，這個檢查適合當作第一步：它用自己的 client、完全不動登入，並且先證明 gateway 主機連得到 Keycloak、信任它的憑證。`scripts/offboarding_check.py --everyone` 還會列出 gateway 上**在 Keycloak 找不到同名使用者**的帳號。切換前要把這份名單清乾淨：切換之後，這些人登入會進到一個新的空帳號。登入用的是另一個 client（standard flow，client role `read` / `admin`）；這個 client 留著繼續做檢查。

## 很久沒用的 API key

key 沒有到期日，留在舊設定檔或舊腳本裡的那一份，只要帳號還在就一直能用。gateway 可以找出個人帳號裡超過 90 天沒用的 key 並換掉。預設關閉，在 `.env` 開啟（改完要重啟）：

```bash
UNUSED_KEY_MODE=monitor      # off（預設）| monitor | enforce
# UNUSED_KEY_DAYS=90         # 最少 30
# UNUSED_KEY_MAX_PER_RUN=20  # enforce：每天最多換這麼多把，最久沒用的先換
# UNUSED_KEY_MAIL=on         # 同時寄信通知本人（預設關閉；需要 EXCHANGE_* 的寄信設定）
```

1. 先用 `monitor`。admin 頁的 *Needs attention* 會列出這些 key（*API keys unused for 90 days or more*），個人帳號和 service account 分開；Users 表格有篩選 *Unused key, due to be replaced*。這個模式不會改任何東西。
2. 清單看起來合理後改成 `enforce`。gateway 每天換掉清單上個人帳號的 key：舊 key 失效，帳號本身不變，本人在 dashboard 看到新 key（頁面上會說明發生了什麼），或在終端工具重新登入時拿到。一開始累積的清單會以每天 20 把的速度消化。
3. 每一次更換都會寫進稽核紀錄，執行者是 `job:unused_keys`。
4. 要同時寄信通知本人，設 `UNUSED_KEY_MAIL=on`。這是獨立的開關，預設關閉：只開換 key 不會寄任何信。信裡不會有 key，只說明發生了什麼、新 key 在哪裡；走寄信工作的批次，在 *Mail log* 裡的類型是 `key_replaced`。之後才開啟的話，只會補寄最近 7 天內的更換。

service account 的 key 不會被換，只會列出：和擁有者確認後，從它的 drawer 手動重新產生。如果某個帳號的 key「最後使用時間」很舊，但用量紀錄裡期間內有它自己 key 的請求，gateway 不會動它，並在 *Needs attention* 說明兩者不一致。

## 資料庫備份

`deploy/backup-db.sh` 做線上備份：`pg_dump` 在一個快照裡讀完整個資料庫，備份內容一致，gateway 不用停。它只會擋住改表結構的動作，所以不要和 `alembic upgrade` / `setup.sh` 同時跑（偵測到 `alembic upgrade` 正在執行時，腳本會拒絕執行）。

```bash
bash ~/opt/llm-gateway/deploy/backup-db.sh                  # → ~/backup/llm-gateway
bash ~/opt/llm-gateway/deploy/backup-db.sh /mnt/nas/llmgw   # 指定其他目錄
bash ~/opt/llm-gateway/deploy/backup-db.sh --check FILE     # 檢查備份檔能否讀取（.gpg 需要私鑰）
bash ~/opt/llm-gateway/deploy/restore-drill.sh              # 把最新一份備份還原到一次性容器演練
```

腳本會從 `deploy/.env` 讀 `PG_USER` / `PG_DB`，先確認剩餘空間大於資料庫大小，經由暫存檔寫出 `daily/llm-gateway-<日期>_<時間>.dump`（`pg_dump -Fc`），用 `pg_restore --list` 驗證通過才保留；每個月的第一份另存到 `monthly/`，並只保留 `KEEP_DAILY`（30）份每日、`KEEP_MONTHLY`（12）份每月備份。檔案權限 `600`、目錄 `700`：備份裡有所有人的 API key。設 `BACKUP_COPY_TO=user@host:/path/` 會把每份備份 rsync 到主機以外的地方；沒設時腳本會提醒備份只在本機。成功回傳 0；失敗時不會留下不完整的檔案。

### 加密

設定 `BACKUP_GPG_RECIPIENT_FILE` 指向一把 GnuPG **公鑰**，每份備份就會寫成 `llm-gateway-<日期>_<時間>.dump.gpg`。gateway 主機上只放公鑰，私鑰由備份負責人離線保管，所以就算磁碟、NAS 或異地備份被拿走，也讀不到內容。備份會先驗證再加密，未加密的暫存檔驗證完立刻刪除（只在 `700` 的備份目錄裡存在幾秒，和資料庫本身在同一顆磁碟上）；只有加密檔會被保留、另存到 `monthly/`、複製到 `BACKUP_COPY_TO`。公鑰無法加密（檔案錯誤、已過期）時，在開始 dump 之前就會失敗。沒設公鑰時資料庫照常備份，但會提醒備份沒有加密；設定檔則不備份（見下一節）。

金鑰在負責人的電腦上產生一次，不要在 gateway 主機上產生：

```bash
gpg --quick-gen-key "LLM Gateway backup <dba@your-company.com>" default default never   # 設定密碼
gpg --armor --export dba@your-company.com > llm-gateway-backup.pub.asc                     # → 放到 gateway 主機
gpg --armor --export-secret-keys dba@your-company.com > llm-gateway-backup.key.asc          # → 離線保存
```

把 `.pub.asc` 複製到 gateway 主機（例如 `~/opt/llm-gateway/keys/backup.pub.asc`），再加進 cron。公鑰已經匯入該使用者的 keyring 時，也可以改用 `BACKUP_GPG_RECIPIENT=<指紋>`。私鑰遺失等於所有加密備份都無法還原：請在兩個不同地方各存一份。手動解密：`gpg --decrypt FILE.dump.gpg > FILE.dump`。

每次升版前跑一次，平常用 cron 在離峰時段每天跑。資料庫備份是主機層級的工作，不是 gateway 程式內的定期工作（那些不會碰 Docker）：

```bash
30 2 * * * BACKUP_GPG_RECIPIENT_FILE=$HOME/opt/llm-gateway/keys/backup.pub.asc BACKUP_COPY_TO=user@nas:/backup/llmgw/ bash $HOME/opt/llm-gateway/deploy/backup-db.sh >> $HOME/backup/llm-gateway/backup.log 2>&1
```

### 設定檔

同一支腳本在資料庫之後，把設定檔也備份成 `daily/config-<同一個日期>_<時間>.tar.gz.gpg`，和那一次的 dump 是一對；每月另存、保留份數、`BACKUP_COPY_TO` 都一樣，cron 不用改。裡面是：

| 解開後的位置 | 來源 |
|---|---|
| `config/` | gateway 實際讀的 `CONFIG_DIR` 裡的 `config.toml`、`guardrails.toml`、`client_settings.json`、`mcp_servers.toml` |
| `.env`、`deploy/.env` | gateway 的環境變數；PostgreSQL 與 oauth2-proxy 的設定 |
| `deploy/llm-gateway.nginx.conf` | 這個站的 nginx 設定（有的話） |

- **一定要設公鑰**：這些檔有下游的金鑰與所有密碼，所以沒設 `BACKUP_GPG_RECIPIENT_FILE`（或 `BACKUP_GPG_RECIPIENT`）時不備份設定檔，只在輸出裡提醒。明文不會寫到磁碟，連暫存檔都沒有。
- `config.toml` 和 `.env` 一定要有，其他的沒有就略過並列出來。設定檔備份失敗時，資料庫的備份照樣完成、照樣複製到異地，但腳本最後以非 0 結束。
- 目錄是自動找的：執行中的 gateway 容器掛載的目錄、`.env` 的 `CONFIG_DIR`、安裝目錄的 `config/`、安裝目錄，依這個順序；用了哪一個寫在輸出裡。這台主機只有資料庫、沒有 gateway 時設 `BACKUP_CONFIG=0`。
- **不在裡面的**：TLS 憑證與私鑰（重新簽發，或另外保管）、公司 CA 的憑證檔、程式本身（在 git）。一天只有一份：同一天改了兩次，中間那一版找不回來。

取回舊的設定（在有私鑰的電腦上做；解出來的是明文，用完刪掉）：

```bash
gpg --decrypt config-<日期>_<時間>.tar.gz.gpg | tar -tzf -                                   # 看裡面有什麼
gpg --decrypt config-<日期>_<時間>.tar.gz.gpg | tar -xzOf - config/config.toml > config.toml  # 只取一個檔
mkdir -m 700 restored && gpg --decrypt config-<日期>_<時間>.tar.gz.gpg | tar -xzf - -C restored # 全部，解到空目錄
```

把要的檔放回原位（`config/` 裡的放到 `CONFIG_DIR`；沒設時就是安裝目錄），再重啟 gateway。

### 還原演練

`pg_restore --list` 只證明檔案讀得出來，不證明還原得回來。`deploy/restore-drill.sh` 會真的還原一次：建議每季跑一次，以及每次改動備份方式之後。它不會連線到正式資料庫。

```bash
bash ~/opt/llm-gateway/deploy/restore-drill.sh                     # <BACKUP_DIR>/daily 裡最新的一份
bash ~/opt/llm-gateway/deploy/restore-drill.sh FILE                # 指定 .dump 或 .dump.gpg
DRILL_GPG_KEY=/media/usb/llm-gateway-backup.key.asc \
    bash ~/opt/llm-gateway/deploy/restore-drill.sh                 # 加密備份：帶私鑰來
```

它用和 `llm-gateway-pg` **相同的映像**（或 `DRILL_IMAGE`）起一個沒有網路的一次性容器，解密後以 `pg_restore --exit-on-error` 還原，再檢查 schema 版本、`users` / `usage_logs` / `usage_daily` / `audit_log` 的筆數、最新一筆用量時間，以及 `audit_log` 的防竄改觸發器是否一起還原。接著打開同一次備份的設定檔：確認 `config.toml` 與 `.env` 都在、每個 TOML / JSON 都解析得了（只在記憶體裡讀，不寫到磁碟、不顯示內容）；紀錄裡是 `config=<檔案數>files`，那次備份沒有設定檔時是 `config=missing`。不論成功或失敗，容器都會連同資料 volume 一起刪除。`DRILL_GPG_KEY` 會匯入一個暫時的 GnuPG 目錄，結束時刪除，私鑰不會留在主機上；沒設時用目前使用者的 keyring。gpg 會在終端機詢問私鑰密碼。

每次演練（成功或失敗）都會在 `<BACKUP_DIR>/restore-drill.log`（`DRILL_LOG`）附加一行：時間、結果、檔案與 SHA-256 前綴、執行者、還原與整體耗時、schema 版本與筆數。這個檔案就是稽核要的證據（ISO 27001 A.8.13），還原耗時也是 RTO 的實測數字。只有還原和每項檢查都通過時才回傳 0。

真的遺失資料時，還原到一個新的資料庫（加密檔先解密：`gpg --decrypt FILE.dump.gpg | ...`）：

```bash
docker exec -i llm-gateway-pg pg_restore -U "$PG_USER" --create -d postgres < FILE
```

## 主機檢查

`deploy/host-check.sh` 檢查會讓服務停掉、或讓資料救不回來的幾件事，有問題就通知：

| 檢查 | 什麼時候算問題 |
|---|---|
| gateway | 某個 instance 的 `/readyz` 連問三次（隔 5 秒）都不是 200；正在跑 `rolling-restart.sh` 時不算，除非全部都不在 |
| 容器 | `llm-gateway-pg`、`llm-gateway-oauth2-proxy` 沒在執行，或 Docker 沒回應 |
| TLS 憑證 | nginx **現在送出**的憑證剩不到 `CERT_WARN_DAYS`（30）天，或本機的 443 沒回應 |
| 磁碟 | 系統、`PGDATA_DIR`、備份、log、Docker 所在的磁碟用了 `DISK_WARN_PCT`（85）% 以上 |
| 備份 | 最近一份資料庫備份或設定檔備份超過 `BACKUP_MAX_AGE_H`（26）小時，或根本沒有 |
| log | 上次檢查之後，又有用量沒寫進資料庫（`Failed to log usage`）或排程工作失敗 |

先手動跑一次，每一項的結果都會列出來（只讀，不寫任何檔案）；確認它看的 port、網域、目錄都對：

```bash
bash ~/opt/llm-gateway/deploy/host-check.sh
```

再加進 cron。`--notify` 平常安靜，只在出現新問題、問題恢復、log 有新的失敗時輸出一次；沒解決的每 `REMIND_HOURS`（24）小時再提醒一次。cron 會把輸出寄給 `MAILTO`（主機要有能寄信的 MTA）：

```bash
MAILTO=ops@your-company.com
*/10 * * * * bash $HOME/opt/llm-gateway/deploy/host-check.sh --notify
```

主機不能寄信，或要送到聊天室時，把 `HOST_CHECK_NOTIFY` 設成一行指令，通知的內容會從它的 stdin 進去；它失敗時，下一次會重送。指令長的話寫成自己的腳本，crontab 裡的 `%` 有特別的意思：

```bash
*/10 * * * * HOST_CHECK_NOTIFY="$HOME/bin/notify-team" bash $HOME/opt/llm-gateway/deploy/host-check.sh --notify >> $HOME/backup/llm-gateway/host-check.log 2>&1
```

- 和其他腳本共用的設定要一致：改過 `GATEWAY_PORTS`、`BACKUP_DIR`、`BACKUP_CONFIG` 的話，這裡也要帶。TLS 在別台機器上時設 `CHECK_TLS=0`，備份在別台做時設 `CHECK_BACKUP=0`；其他的變數在腳本開頭。
- 通知裡只有主機名稱、路徑和數字，沒有使用者、金鑰或 log 原文。
- **它看不到的**：它跑在同一台主機上，整台關機或斷網時也發不出通知。請另一台機器定期問 `https://<gateway>/readyz`。vLLM 主機 DOWN、5xx 比例、延遲也不在這裡（見 Prometheus 指標與 admin 的 *Status*）。

結束碼：0 沒有問題，1 有問題，2 用法錯誤、通知送不出去，或上一次還沒跑完。

## PostgreSQL 資料遷移（更換 Volume）

當需要將 PG 資料搬移到其他 volume（例如掛錯磁碟、擴容）時，使用 `pg_dumpall` 邏輯備份最安全，不受檔案系統或權限差異影響。

```bash
# 1. 匯出整個資料庫（容器還在跑的時候執行）
docker exec llm-gateway-pg pg_dumpall -U "$PG_USER" > /tmp/pg_backup.sql

# 2. 停掉所有服務
docker compose -f deploy/docker-compose.yml down

# 3. 修改 deploy/.env，將 PGDATA_DIR 指向新 volume
#    例如: PGDATA_DIR=/mnt/new-volume/pgdata

# 4. 啟動 PG（會在新 volume 初始化空資料庫）
docker compose -f deploy/docker-compose.yml up -d postgres

# 5. 等 PG 就緒後匯入備份
docker exec -i llm-gateway-pg psql -U "$PG_USER" -d "$PG_DB" < /tmp/pg_backup.sql

# 6. 確認資料正確後，啟動其餘服務
docker compose -f deploy/docker-compose.yml up -d
```

> **注意**：執行前請確認新 volume 已掛載且空間足夠。`$PG_USER` / `$PG_DB` 對應 `deploy/.env` 中的設定值。

## 目錄結構

```
~/opt/llm-gateway/
├── app/                      # 應用程式碼
├── scripts/                  # 異常掃描、usage log 清理、一次性工具
├── .venv/                    # uv 管理的虛擬環境
├── config.toml               # 模型路由設定
├── guardrails.toml           # Guardrails 的設定（admin 頁面存檔後才有）
├── .env                      # 應用環境變數
├── logs/                     # 應用程式日誌，每個 worker 一個檔（LOG_DIR）
└── deploy/
    ├── docker-compose.yml    # PG + oauth2-proxy
    ├── .env                  # Docker 服務環境變數（範本：.env.example）
    ├── pgdata/               # PostgreSQL 資料
    ├── setup.sh              # 部署腳本
    ├── backup-db.sh          # 線上備份：資料庫（pg_dump、驗證、加密、保留期）與設定檔（只有加密時）
    ├── host-check.sh         # 主機檢查：gateway、容器、憑證、磁碟、備份、log，有變化就通知（cron）
    ├── restore-drill.sh      # 把備份還原到一次性容器演練，留下紀錄
    ├── migration/            # gateway 容器、搬到新主機與演練（有自己的 README）
    ├── gen-selfsigned-cert.sh               # 產生 :443 用的自簽 TLS 憑證
    ├── llm-gateway@.service                 # Gateway systemd unit，每個 port 一個 instance（@8050 ～ @8053）
    ├── rolling-restart.sh                   # 一次重啟一個 instance（setup.sh 的 Step 7 呼叫它）
    ├── llm-gateway-example.nginx.conf       # Nginx 範本
    └── llm-gateway.nginx.conf               # 你的站台副本（gitignored）
```

## 設定檔說明

| 檔案 | 用途 |
|---|---|
| `deploy/.env` | Docker 服務設定：PG 帳密/port/`PGDATA_DIR`、OIDC issuer、oauth2-proxy client、redirect URL、cookie |
| `.env` | Gateway 應用環境變數，見下方 |
| `config.toml` | 模型路由（vLLM、Azure、Bedrock）、定價、fallback、`[app]` 執行期設定 |
| `guardrails.toml` | Guardrails 的設定：裁判模型、兩組政策（DLP、Conduct）、類別。由管理面板的 *Guardrails* 卡片寫入，和 `config.toml` 放在同一個目錄；沒有這個檔時 Guardrails 是關閉的。`backup-db.sh` 會把它和 `config.toml` 一起備份；裡面有裁判模型的 API key 與政策內容。每個欄位的說明在 [`guardrails.toml.example`](../guardrails.toml.example) |

`.env` 由 systemd unit 讀入（`EnvironmentFile`），修改後要重啟 gateway。[`.env.example`](../.env.example) 說明了每個變數，根目錄 [README](../README.zh-TW.md) 的環境變數表列有預設值。摘要如下：

- **核心**：`DATABASE_URL`、`APP_TITLE`，以及 Web UI 的登入設定 `KEYCLOAK_ISSUER_URL`（必填）與 `KEYCLOAK_CLIENT_ID`（見[用 Keycloak 登入](#用-keycloak-登入)）
- **雲端網路**：`AZURE_HTTP_PROXY` / `BEDROCK_HTTP_PROXY` 與 `AZURE_INSECURE` / `BEDROCK_INSECURE`（見「Proxy 設定」）
- **Bedrock 共用憑證**：`BEDROCK_REGION`、`BEDROCK_AWS_ACCESS_KEY_ID`、`BEDROCK_AWS_SECRET_ACCESS_KEY`，供沒有自行設定的 `[bedrock_models.*]` 使用。放在這裡是為了讓 secret 永遠不會進到 `config.toml` 或管理頁面。
- **預算**：`ENFORCE_DAILY_LIMIT=false` 是整個 gateway 的寬鬆模式（超支只記 log、不擋請求）。沒有單一使用者的「無上限」：使用者額度設 `0` 就是 $0 預算。
- **日誌**：`LOG_DIR`、`LOG_LEVEL`、`LOG_ROTATION`、`LOG_RETENTION`、`SLOW_REQUEST_WARN_S`、`LOG_REQUEST_BODIES`（見「日誌隱私」）
- **Langfuse**（選用）：`LANGFUSE_HOST` + `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY`（三者都設才會啟用）、`LANGFUSE_SAMPLE_RATE`、`LANGFUSE_CAPTURE_IO`
- **連線池**：`DOWNSTREAM_MAX_CONNECTIONS`（預設 1000；每條進行中的串流佔用一條連線）

## Nginx 設定

`setup.sh` 以 **`deploy/llm-gateway.nginx.conf`**（你從 `deploy/llm-gateway-example.nginx.conf` 複製的副本）產生站台設定，並替換 `__APP_DIR__` 與 `llm-gateway.your-domain.com`。請在 step 9 之前建立這份副本，並把修改都留在這裡：每次執行到 step 9 都會重寫 `/etc/nginx/sites-available/llm-gateway`。

範例的 `:443` 區塊指向 Let's Encrypt 路徑（`/etc/letsencrypt/live/<domain>/`），在這些檔案存在之前 `nginx -t` 會失敗。所有頁面都由這個區塊服務，所以安裝前要先準備憑證：Let's Encrypt、公司 CA，或執行 `bash deploy/gen-selfsigned-cert.sh`（離線環境適用；預設寫到 `/etc/nginx/ssl/llm-gateway.{crt,key}`，並列出要修改的設定；自簽憑證瀏覽器會警告）。

範例在兩個 server 區塊都設了 `server_tokens off;`：回應的 header 只寫 `Server: nginx`、不帶版本，nginx 自己的錯誤頁也不印版本。從舊範例複製的站台副本沒有這一行：請加在每個 `server_name` 下面，或在 `/etc/nginx/nginx.conf` 的 `http {}` 裡寫一次，主機上所有站台都適用。

gateway 的每一條模型 API 路由都有不帶 `/v1` 前綴的別名（`/v1/chat/completions` 之外還有 `/chat/completions`），給 base URL 沒寫 `/v1` 的 client 用。範例用一個 location 放行它們：`location ~ ^/(models|chat/completions|...)(/|$)`；在範例有這個 location 之前複製的站台副本，這些請求會落到 `location /`，帶 API key 的 client 拿到的是瀏覽器登入頁而不是回應。請從範例把這一段複製到 `location /auth/` 前面。`location ~ ^/(docs|openapi\.json)$` 也一樣：要讓 `/docs` 不用登入就能開就複製它（想讓它留在登入後面，就不要這一段）。gateway 新增了範例沒放行的無前綴路由時，`tests/test_nginx_example.py` 會失敗。

手動調整已安裝的站台設定：

```bash
sudo nano /etc/nginx/sites-available/llm-gateway
sudo nginx -t && sudo systemctl reload nginx
```

Let's Encrypt 憑證（可選）：

```bash
sudo certbot --nginx -d your-domain.com
```

### 既有的 HTTP 部署改為全站 HTTPS

舊版的 Web UI 走 HTTP，只有 API 走 `:443`。既有安裝要切換時：

> **先更新程式、之後才切換？** `docker-compose.yml` 現在把 SSO cookie 設為 `Secure`，瀏覽器不會在純 HTTP 下送出它，Web UI 會登入不了。在做到第 5 步之前，跑 `setup.sh` 前先在 `deploy/.env` 加上 `OAUTH2_COOKIE_SECURE=false`，切換時再拿掉。


1. **憑證。** 現在整個站都需要瀏覽器信任的憑證：Let's Encrypt、公司 CA，或 `deploy/gen-selfsigned-cert.sh`（自簽憑證每個瀏覽器都會警告；內網建議用公司 CA）。
2. **Keycloak。** 在登入用的 client 允許 `https://<domain>/oauth2/callback`（*Valid redirect URIs*）。切換完成前先保留舊的 `http://` callback。
3. **`deploy/.env`。** 手動把 `OAUTH2_REDIRECT_URL` 改成 `https://<domain>/oauth2/callback`：`setup.sh` 不會覆蓋已存在的 `deploy/.env`。
4. **Nginx。** 把新範例合併進你的 `deploy/llm-gateway.nginx.conf`（所有 location 放在 `:443`；`:80` 留著模型 API，其餘 308），再執行 `setup.sh` 或 `sudo nginx -t && sudo systemctl reload nginx`。如果 `:443` 有 `allow` / `deny`，現在也會擋到 Web UI 與登入；它們管不到 `:80` 那個 server，同樣的幾行要在那邊再寫一次，否則在 `:443` 被擋的網段改用 `http://` 就進得來。
5. **oauth2-proxy。** 執行 `docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml up -d`，以新的 https callback 與 `Secure` cookie 重建容器。所有人需要重新登入一次：舊的 cookie 不是 `Secure`。
6. **Client。** 把所有 base URL 改成 `https://`：Claude Code 的 `ANTHROPIC_BASE_URL`、SDK 的 `base_url`、`setup/install-claude-code.bat` 的 `GATEWAY_URL`。改完之前，`:80` server 會以明文回應它們（下一步）。
7. **API 留在 HTTP。** 範例的 `:80` server 讓模型 API 繼續走 HTTP，並記在獨立的 access log：切換時沒有 client 會斷，也看得到還有誰在用 `http://`（*Clients* 分頁的 `CC002` 會列出這些帳號，並可以通知他們）。等這份 log 不再有新請求，刪掉那個 location，API 就和其他路徑一樣被 308 轉址。
8. **之後再開 HSTS。** 全站 https 都正常後，取消 `Strict-Transport-Security` 那行的註解，先用短的 `max-age`，過一陣子再拉長。

確認：

```bash
curl -sI http://your-domain.com/dashboard | head -3      # 應為 308，Location: https://...
curl -s https://your-domain.com/v1/models -H "Authorization: Bearer <key>" | head -c 200
```

## Proxy 設定

`setup.sh` 不會詢問 proxy。它會把 shell 中的 `http_proxy` 匯出給它執行的指令（例如 `uv sync`），並設定 `no_proxy=localhost,127.0.0.1,*.company.local`；Docker daemon 拉取 image 需要另外設定它自己的 proxy：

```bash
export http_proxy=http://proxy.example.com:8080
```

`llm-gateway@.service` 中被註解的 `HTTP_PROXY` / `HTTPS_PROXY` **不會**影響 gateway 的下游流量：它的 httpx client 都以明確指定的 transport 建立，因此 httpx 會忽略 proxy 環境變數。請改用下方各雲端專用的設定。

### 僅雲端的 HTTP proxy（Azure、Bedrock）

若 Azure OpenAI 或 AWS Bedrock 只能透過企業 HTTP proxy 連線，而內部 vLLM 下游必須直連，請在 Gateway 的 `.env` 設定 `AZURE_HTTP_PROXY` 和/或 `BEDROCK_HTTP_PROXY`。只有該雲端的下游呼叫（來自 `/azure/v1/*`、`/aws/v1/*`，以及路由到該雲端的 `/v1/*` 別名）會走此 proxy；vLLM 流量永遠直連。支援內嵌帳密（`AZURE_HTTP_PROXY=http://user:pass@proxy.company.local:8080`）。若 TLS 檢查 proxy 以主機不信任的 CA 重新簽署雲端憑證，可設 `AZURE_INSECURE=true` / `BEDROCK_INSECURE=true`，只關閉該雲端 client 的憑證驗證。
