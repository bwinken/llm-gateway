# Roadmap

未來要做、但還沒排進開發的事項。和 [tech-debt.md](tech-debt.md) 的分別：tech debt 是「已經上線、但做得不夠好」的東西；這裡是「還沒有的能力」。

每一項寫明：

- **現況**：今天的行為，附程式或文件的位置
- **缺口**：為什麼還不夠
- **方向**：可行做法（不是定案）
- **階段**：1（文件與設定，不改程式）/ 2（小改動）/ 3（較大的改動）/ 等待（有外部條件，括號內是條件）。階段內的先後見「執行順序」
- **決定**：已經定案的做法與日期（沒有這一行表示還沒決定）
- **狀態**：`未開始` / `評估中` / `進行中` / `完成`

各框架與面向的逐項盤點（有沒有漏）在 [checklists/](checklists/README.md)。盤點時新發現的缺口已排進來（REL-1 ~ REL-6、CMP-7 ~ CMP-11、AUD-5）。

新增項目放在所屬主題下；主題完成後整段移到最下方的「已完成」。標示 **⚠ 牽動規則** 的項目會改變規則檔（[AGENTS.md](../AGENTS.md)、[`.claude/rules/`](../.claude/rules/)）裡的某一條，動工前要先決定是否修改那條規則，並同步更新文件與釘住它的測試。

## 現況（2026-11-14）

排序依據。現況改變時先改這裡，再調整「執行順序」。

- **部署**：單台主機（gateway 與 PostgreSQL），沒有備機、沒有 replica。很多人每天依賴，停機很難接受。沒有 DBA，還沒有 k8s。
- **硬體**：server 集群還沒到。HA 等它到位才開始，在那之前不投入。
- **合規**：沒有認證時程；要能回應內部稽核（控制項對照、證據）。
- **雲端資料**：公司有規定，允許部分資料送往 Azure / AWS；目前只靠使用者自律。
- **費用**：預算在本部門，只看報表、不向其他部門收費（showback）；未來可能 by BU。
- **內容檢查**：只有 Guardrails（一般的 LLM / VLM 當裁判，依 admin 的政策判斷輸入與輸出），程式已完成、預設關閉，有每週報告。原本在地端以 monitor 模式開著的 Qwen3Guard guardrail 已於 2026-12-14 移除（owner 決定）。
- **Guardrails**（2026-12-14）：程式已完成，預設全部關閉；裁判模型（一般的 LLM 或 VLM）與政策還沒在正式環境設定。見「2026-12-14 的更新」。
- **離職、調職與角色**（2026-12-18）：程式都已完成，預設全部關閉：每小時的離職檢查（`OFFBOARDING_MODE`）、AD 偵測服務的 webhook（`AD_DETECTOR_ENABLED`，v0.6.0，2026-12-17：目錄的異動幾分鐘內送到 gateway，每小時的檢查留作備援）、角色檢查（`AD_DETECTOR_ROLE_CHECK_ENABLED`：失去 gateway 角色的人暫停帳號）。長期未用的 key（`UNUSED_KEY_MODE`，CMP-3）也一樣。正式環境各自開了沒有、webhook 接上了沒有，還沒確認；確認的方法在 CMP-7「剩下的」第 (7) 點。

## 已定的決策（2026-11-14）

| 項目 | 決策 |
|---|---|
| HA-1 | PostgreSQL 用 streaming replication（一主一備、人工切換），備機放在**另一台**主機 B。暫不做 Patroni |
| HA-3 | 現在做冷備：B 裝好但平常不接流量，故障時手動切換。流量用浮動 IP（VIP）轉移。多 gateway、多 PG 是之後的事（HA-11） |
| HA-2 | 冷備階段用定時 rsync 把設定檔從 A 同步到 B。設定改存資料庫留到 HA-11 |
| HA-4 | 單機上的重啟不中斷：先決定等 HA 一起做，同一天 owner 改為現在就做（2026-12-18），用做法 3（兩個 instance、nginx `upstream`、輪流重啟）。程式已完成，待正式環境切換一次。跨主機的 drain（LB 摘除）仍等 HA；三種做法與實測結果記在 HA-4 |
| GRD-1、GRD-2 | 個資與機密偵測第一版只做 monitor（記錄類型與數量），觀察後再決定對雲端開 mask / block |
| GRD-3 | 雲端內容過濾用供應商原生功能（Azure 內容篩選、Bedrock Guardrails）；不把 Qwen3Guard 加到雲端路徑，不改規則 |
| GRD-4 | 間接 prompt injection 先靠 client 端（Claude Code 權限設定 + client rules）；gateway 端偵測往後放 |
| GRD-8 | Guardrail 維持 fail-open，寫成風險接受 |
| CMP-2 | API key 維持明文，寫成風險接受；下游金鑰（Azure / AWS）先做加密存放 |
| CMP-3 | 先做「長期未用的 key 自動停用」，不做強制效期。做法（2026-12-01）：換掉 key、不停用帳號；90 天；service account 只列出、不換 |
| CMP-6 | `usage_logs` 明細保存 1 年；`usage_daily` 彙總永久保存 |
| BIL-1 | `org_code` → BU 用另外維護的對照表 |
| 順序 | HA 整個主題等 server 集群到位才開始；在那之前先做不需要大改動的項目（文件、設定、小改動），依改動大小排序 |

### 2026-12-14 的更新：Guardrails 改由一般的 LLM / VLM 判斷

Owner 的方向（2026-12-14）：guardrail 之後的 Guardrails 後端直接用一般的 LLM 或 VLM；輸入、輸出都檢查；輸入著重在送往雲端的資料，地端可以有不同的標準；輸出也檢查（雲端與地端），包含危險指令與 tool call；政策與判斷機制在 admin panel 編輯；fail-open / fail-closed 可以設定。實作在 `app/services/guardrails.py`（`docs/architecture.md` *Guardrails*）。同一天 owner 再決定把原本的 Qwen3Guard guardrail 整個拿掉（「之前殘留在裡面的 qwenguard 可以拿掉」）：`guardrail.py`、admin 的 Guardrail 卡片、`[guardrail]` 設定與 `X-Guardrail` header 都移除，Guardrails 是唯一的內容檢查；guardrail 週報改成 Guardrails 週報，異常掃描的 `guardrail_unsafe` 改成 `guardrails_violations`。接著 owner 決定 Guardrails 也要涵蓋使用者行為（「放在一個請求但是可以分開設定」），第二組取名 Conduct：政策分 **DLP**（資料）與 **Conduct**（行為）兩組，各組在各範圍有自己的模式、失敗處理、政策與拒絕訊息，同一次裁判請求一起判斷；`dangerous_command` 移到 Conduct，並加上 `jailbreak`、`harmful_content` 兩個內建類別（預設只 flag）。Qwen3Guard 固定的安全類別沒有照搬，Conduct 的類別是 admin 可以改寫的一般描述。使用者請求裡的 system prompt 不送裁判（owner 決定不做）。偵測核心程式碼這類用途，owner 也決定不在政策裡放 few-shot 範例，gateway 自己比對固定標記（字串或 regex，不經裁判）先不做，擔心誤報太多：先把判斷條件寫進類別描述與政策、開 Monitor 觀察，之後要不要做看 Langfuse 的資料。同一天 owner 再決定 Guardrails 的設定不和 `config.toml` 放在同一個檔：改放在同目錄的 `guardrails.toml`（admin 卡片存檔只寫這個檔；沒有這個檔就是全部關閉；`guardrails.toml.example` 只是參考，gateway 不讀），備份與搬移時要和 `config.toml` 一起帶走。它改動了上表的三項：

| 項目 | 2026-11-14 的決策 | 2026-12-14 之後 |
|---|---|---|
| GRD-1、GRD-2 | 規則式（regex / gitleaks 規則 / NER）偵測，第一版只做 monitor | 改由裁判模型依 admin 寫的政策判斷（個資、機密各是一個類別）；每個範圍自己選 `off` / `monitor` / `block`，預設 `off`。「先 monitor、看過資料再開 block」仍是建議的啟用方式，但由 admin 在卡片上決定，不再寫死 |
| GRD-3 | 雲端內容過濾用供應商原生功能；不把 Qwen3Guard 加到雲端路徑 | Qwen3Guard 已移除，這條規則跟著消失。gateway 用 Guardrails 的 `input_cloud` / `output_cloud` 範圍自己判斷雲端流量；供應商原生過濾仍可另外開，兩者不衝突 |
| GRD-8 | Guardrail 維持 fail-open | Qwen3Guard 已移除。Guardrails 的每個範圍各自設定 `on_failure`：`open`（預設）或 `closed`（裁判沒有回應、或回覆讀不懂時以 503 拒絕）。設成 `closed` 的範圍，裁判模型就成了那段流量的相依服務，沒有 HA 時要算進風險（AUD-3） |

同一天稍後 owner 補充的兩點也已完成：(1) streaming 的輸出每 N 個 chunk 判定一次、每次把之前的內容一起送給裁判（context 一直累加）、有問題立刻截斷（`stream = "live"`，block 模式下的預設）；(2) 輸入支援圖片：使用者貼的圖與 tool result 裡的圖（例如截圖），在裁判是 VLM（`vision`）時和文字一起送給裁判，最多 `max_images` 張（預設 4），沒送給裁判看的張數記在判定上（`images_unjudged`）；卡片的 *Try a text* 也可以附一張圖。(3) 裁判模型的請求預設關閉 thinking（`thinking = false`，送 `chat_template_kwargs.enable_thinking = false`）並使用 structured output（`structured_output = true`，把回覆的 JSON schema 當 `response_format` 送出，類別只能是該範圍列出的名稱）；裁判的 server 不認得這些欄位時會自動拿掉重問並記住。(4) Owner 確認：裁判模型的呼叫不計費、也不在 Langfuse 留自己的 trace；中途截斷的串流不計費。

還沒做、或還要決定的：正式環境用哪個模型當裁判（要在公司內：它會讀到被判斷的內容）、各範圍的政策文字與啟用順序；遮罩（`mask`）沒有做，只有 `flag` / `block`。Guardrails 的每週報告（`weekly_reports.py` 的 `guardrails`）與「同一帳號一再違規」的異常偵測（每小時異常掃描的 `guardrails_violations`，從 Langfuse 讀判定）已經完成；這一行原本把兩者列為還沒做，2026-12-18 對照程式更正。

## 執行順序

排序原則（2026-11-14 調整）：**改動小的先做**。先是只要寫文件或改設定的，再來是小的加法改動，最後才是新的子系統。HA 等 server 集群到位。

### 階段 1　文件與設定：不改 gateway 程式

| 順序 | 編號 | 做什麼 | 工作性質 |
|---|---|---|---|
| 1 | CMP-1 | 把清單上標 ❓ 的項目問清楚（正式環境的設定值、異地備份、NTP、branch 保護、公司有沒有 AI 使用政策） | 詢問、查設定 |
| 2 | AUD-3 | 風險登錄表：先記錄已決定的三項風險接受，再加上清單裡的 ⬜ | 文件 |
| 3 | CMP-6 | `usage_logs` 保存 1 年（一個設定值）+ 資料保存期限表 | 設定 + 文件 |
| 4 | CMP-10 | 開啟 HSTS | nginx 設定一行 |
| 5 | REL-5 | 設定檔納入備份 | 主機 cron；程式已完成，待確認正式環境設了公鑰 |
| 6 | REL-4 | TLS 憑證到期監控 | 主機 cron；程式已完成（`host-check.sh`），待正式環境加進 cron |
| 7 | REL-2 | 訂出 SLO、RTO、RPO 的目標值 | 文件 |
| 8 | AUD-5 | 模型上架 / 下架檢查清單 | 文件 |
| 9 | AUD-4 | AI 系統清冊與影響評估，人工整理第一版 | 文件 |
| 10 | CMP-11 | 使用者回報管道（信箱 + dashboard 連結） | admin 設定 |
| 11 | CMP-5 | 事件處理流程，先寫成文件 | 文件 |
| 12 | GRD-7 | Guardrails 各範圍從 monitor 切到 block 的條件 | 文件 |
| 13 | REL-6 | 故障排除文件（出事時先看這裡） | 文件 |
| 14 | CMP-1 | 對照標準原文核對四份清單，補完 🏢 的項目 | 文件 |

### 階段 2　小改動：加法，不碰請求路徑

| 順序 | 編號 | 做什麼 | 工作性質 |
|---|---|---|---|
| 15 | REL-1 | 告警規則（gateway 不 ready、5xx、PG、vLLM DOWN、備份失敗、磁碟） | 主機層已完成（`host-check.sh`），待加進 cron；Prometheus 規則未做 |
| 16 | CMP-9 | CI 加上映像掃描與 SAST | workflow |
| 17 | AUD-2 | 存取審查報表 | 唯讀匯出已完成（2026-12-30）；寄給主管、確認結果回寫未做 |
| 18 | CMP-3 | 長期未用的 key 自動停用 | 一個排程工作；程式已完成（做法是換掉 key），待正式環境開啟（先 `monitor`，穩定後 `enforce`） |
| 19 | CMP-7 | 離職者帳號自動停用、調職者部門更新、失去角色的人暫停 | 一個排程工作，向 Keycloak 查詢；加上 AD 偵測服務的 webhook 與角色檢查（v0.6.0）。程式都已完成，待正式環境接上與開啟（先 `monitor`，穩定後 `enforce`） |
| 20 | GRD-3 | 供應商原生的內容過濾：在 Azure / AWS 端設定，gateway 記錄結果 | 雲端設定 + 小改動 |
| 21 | AUD-1 | 稽核證據包：把現有的匯出打包 | 腳本 |

### 階段 3　較大的改動：新的子系統

| 順序 | 編號 | 做什麼 | 備註 |
|---|---|---|---|
| 22 | GRD-2 | 提示中的機密偵測（雲端） | 程式已完成（Guardrails，2026-12-14），待正式環境設定裁判模型與政策後開啟（先 `monitor`） |
| 23 | GRD-1 | PII 偵測（雲端） | 同上，同一套 Guardrails |
| 24 | CMP-2 | 下游金鑰加密存放 | 動到設定的讀寫 |
| 25 | CMP-4 | 設定變更歷史（含舊值、可回滾） | 動到設定的讀寫；和 CMP-2 一起設計 |
| – | MCP-1 | MCP gateway（beta）：單一 MCP 入口，分階段做 | 獨立於上面的順序，照自己的階段與通過條件走：[mcp-gateway/design.md](mcp-gateway/design.md#分階段執行) |
| – | PRJ-1 ~ PRJ-3 | 共用 Linux server 上的 Claude Code，以 project 為單位：狀態放在 project 目錄、流量歸到 project | 獨立於上面的順序；server 端不改 gateway，gateway 端分階段：[design/shared-server-projects.md](design/shared-server-projects.md) |

公司對雲端資料有規定，所以 GRD-2、GRD-1 是階段 3 的第一順位；2026-12-14 起由 Guardrails（裁判模型）涵蓋，程式已完成，剩下正式環境的設定與啟用。

### 等待　有外部條件

| 條件 | 項目 |
|---|---|
| **server 集群到位** | HA 整個主題（HA-1 ~ HA-11），加上 REL-3（壓力測試）、CMP-8（測試環境）。到位時先重新檢視 HA 的決策：當初選冷備是因為只有一台，有集群後可能直接做多台 |
| Guardrails 的 monitor 累積數週資料（GRD-1 / GRD-2） | 決定哪些範圍、哪些類別改成 block，以及要不要 fail-closed |
| 確定要 by BU 看費用 | BIL-1，接著 BIL-3 |
| 確定要向其他部門收費 | BIL-2、BIL-4 ~ BIL-7 |
| 有 GPU 與人力可用 | GRD-4；GRD-5、GRD-6 的程式已由 Guardrails 涵蓋（2026-12-14），裁判模型需要 GPU 才能開啟 |
| 離線工作開始互相搶資源（條件見 BAT-2） | BAT-2 |

---

## 主題：高可用（HA）

**目標**：任何一台 gateway host 或 PostgreSQL 節點故障時，服務在不需人工介入（或只需極短的人工切換）下持續可用。

**狀態（2026-11-14）**：整個主題等 server 集群到位才開始。下面的決策是在「只有一台、再加一台」的前提下做的；集群到位時先重新檢視（可能直接做多台，跳過冷備）。

**分兩個階段**：先做**冷備**（第二台主機 B 裝好、PG 持續複寫，故障時手動切換：HA-1、HA-2、HA-3、HA-10、HA-9）；之後再做**多 gateway、多 PG**（HA-11，連同 HA-4 ~ HA-8）。

**已經具備的基礎**（不需再做，做 HA 時別破壞）：

- 定時工作以 `scheduled_jobs` 的 conditional UPDATE 搶執行權，跨 worker、跨 host 每週期只跑一次（`app/services/scheduler.py`）。
- 每日用量彙總以 `pg_try_advisory_xact_lock` 鎖每一天，只有一台在算（`app/services/usage_rollup.py`）。
- 週報以 `report_schedules.last_period` 搶執行權，每週只寄一次（`app/services/weekly_reports.py`）。
- 併發限制的 lease 存在 PostgreSQL（`concurrency_leases`），`worker_id` 含 hostname。
- `/readyz` 只檢查資料庫，下游掛掉不會讓 LB 把所有 instance 一起拿掉（`docs/architecture.md`，*Runtime patterns*）。
- vLLM request-time failover 與 health hysteresis；雲端模型的 `rate_limit_fallback`。

### HA-1　PostgreSQL 高可用 — 等待（server 集群） · 未開始

- **決定（2026-11-14）**：streaming replication：非同步、一主一備、人工 promote；備機放在**另一台主機** B（VM 的話要在不同的實體 hypervisor 與儲存上，同一台的備機防不了主機、硬碟、電源故障）。暫不做 Patroni：沒有 DBA，而且未來若上 k8s 會改用 operator（例如 CloudNativePG）。複寫要監控延遲與中斷（備機默默停止複寫是最典型的陷阱），並設定 `max_slot_wal_keep_size`，避免 B 停機時 A 的 WAL 把磁碟塞滿。非同步複寫在切換時可能遺失最後幾秒的寫入（幾筆用量紀錄），可以接受。
- **現況**：`deploy/docker-compose.yml` 只有一個 `postgres:16` 容器，資料在本機 `pgdata`。有備份（`deploy/backup-db.sh`）與還原演練（`deploy/restore-drill.sh`），那是災難復原，不是 HA。
- **缺口**：PostgreSQL 是整套系統的單點故障。它掛掉時，API-key 認證、計費、併發 lease 全部失敗，所有 gateway instance 一起不能用；`/readyz` 也會全部變成 not ready。
- **方向**（已選 3；1 與 2 留作日後參考）：
  1. 公司既有的託管 / DBA 維運的 PostgreSQL 叢集。
  2. Patroni + etcd + HAProxy（或 VIP），自動切換。
  3. Streaming replication 一主一備 + 人工 promote（最簡單，RTO 以分鐘計）。
- **要一起確認的事**：
  - Gateway 只吃一個 `DATABASE_URL`：需要一個會跟著 primary 走的端點（HAProxy / VIP / pgbouncer），而不是寫死節點位址。
  - 切換瞬間進行中的 transaction 會失敗：確認 `_log_usage` 等副作用的 `except` 能吸收、連線池（`pool_pre_ping` 等）能自己恢復，不需重啟 gateway。
  - Advisory lock 都是 transaction-scoped（`pg_try_advisory_xact_lock`），切換後不會殘留；確認沒有 session-level lock。
  - `audit_log` 的 append-only trigger、`alembic upgrade` 只對 primary 執行。
  - `backup-db.sh` 改對 replica（或 primary）備份的取捨；`restore-drill.sh` 照舊可用。
  - `max_connections=200` 要能容納「host 數 × worker 數 × pool 大小」。

### HA-2　多台 host 共用設定檔 — 等待（server 集群） · 未開始

- **決定（2026-11-14）**：冷備階段由 A 上的 cron 定時 rsync（走 SSH）`CONFIG_DIR`（`config.toml`、`client_settings.json`）、`.env` 到 B；`.env` 含機密，B 上的檔案權限要和 A 相同。B 的 gateway 平常停著，不會有兩邊同時寫入。切換後方向要反過來（B → A），寫進 HA-10 的 runbook。方向 2（設定改存資料庫）留到 HA-11。
- **現況**：`config.toml` 與 `client_settings.json` 放在各 host 自己的 `CONFIG_DIR`。Admin 在 `/admin/models` 或 *Client setup* 存檔，只寫到處理該請求的那台 host；同 host 的其他 worker 靠 mtime 自動重新載入（`app/core/config.py` `_check_auto_reload`、`client_settings.load`），**其他 host 不會**。
- **缺口**：多台 host 時，模型路由、價格、client settings 會因「這個請求落在哪台」而不同，計費與路由不一致。
- **方向**：
  1. 共用 `CONFIG_DIR`（NFS / 共享磁碟）。`save_config` 是同目錄 temp file + `os.replace`，在 NFS 上仍是原子替換；需確認 NFS 的 mtime 精度與 attribute cache 不會讓重新載入延遲太久。
  2. 或：設定改存 PostgreSQL（較大的改動，牽涉 `save_config`、`reload_config`、測試的 patch 方式，以及多條規則）。
  3. 短期權宜：只在一台 host 上編輯，以部署工具同步到其他 host；並在 Admin 頁面上標示「這台的設定版本」。
- 登入用的簽章金鑰沒有檔案要同步：每台 host 各自向 Keycloak 的 realm 讀取（`KEYCLOAK_ISSUER_URL` 要一致）。

### HA-3　前端拓樸：LB → 各 host nginx → gateway — 等待（server 集群） · 未開始

- **決定（2026-11-14）**：分兩步。**現在（冷備）**：服務名稱指向浮動 IP（VIP），切換時把 VIP 移到 B；B 上裝好 nginx、oauth2-proxy、gateway，gateway 的 systemd unit 設為 disable（B 本機的 PG 是唯讀備機，而且 gateway 一連上可寫的資料庫就會開始跑排程工作、寄信）。VIP 需要 A、B 在同一個網段；如果 B 在另一個機房，要改用 DNS 或既有的 LB。B 的出口 IP 要事先加進所有檢查來源的地方（Azure OpenAI 防火牆 / private endpoint、vLLM 主機、Keycloak、Exchange EWS、Langfuse），TLS 憑證與 `OAUTH2_COOKIE_SECRET` 和 A 相同。**之後（HA-11）**：VIP 改接 LB，兩台同時服務；下面的 LB 相關事項屬於那個階段。
- **現況**：`deploy/llm-gateway-example.nginx.conf` 是單機架構，`proxy_pass http://127.0.0.1:8050`。容器版綁 `127.0.0.1` 並用 `network_mode: host`（刻意如此，見 `.claude/rules/deploy.md` *Containers*）。
- **缺口**：沒有多台 host 的參考架構與設定範例。
- **方向**：
  - 每台 host 保留自己的 nginx + oauth2-proxy + gateway；前面一層 LB 以 `/readyz` 做健康檢查。
  - LB 的位址加進 `--forwarded-allow-ips` / `FORWARDED_ALLOW_IPS`，否則所有請求的來源 IP 都變成 LB，IP allowlist、failed-auth throttle、audit `client`、`CC002` 全部錯（`docs/architecture.md`，*API IP allowlist*）。nginx 那層也要設定 `real_ip` 相關信任。
  - 各 host 的 oauth2-proxy 使用相同的 `OAUTH2_COOKIE_SECRET`，否則換一台就要重新登入；確認 session 存在 cookie 而非單機 store。
  - LB 的 idle / read timeout 要大於 nginx 的 300 s，且不能 buffer SSE。
  - 整理成 `deploy/` 下的一份多 host 說明與 nginx / LB 範例（依 `.claude/rules/deploy.md`，不得改動既有的 `deploy/docker-compose.yml` 與 `.env.example`）。

### HA-4　優雅下線（drain） — 等待（server 集群） · 進行中（單機的重啟不中斷已完成，待正式環境切換；跨主機的 drain 未做）

- **現況**：單機上重啟已不中斷（2026-12-18，下面的做法 3）：gateway 跑成 `llm-gateway@8050` ～ `llm-gateway@8053` 四個 instance（`deploy/llm-gateway@.service`，各一個行程；做的時候是兩個，2026-12-20 owner 改成四個，和這台主機原本的 worker 數相同），nginx 的 `upstream` 分流，`deploy/rolling-restart.sh` 一次重啟一個並等它的 `/readyz`；unit 設了 `TimeoutStopSec=300`，舊的串流有 5 分鐘可以跑完。見 [architecture.md 的 *Restarting without an interruption*](architecture.md#restarting-without-an-interruption-deployrolling-restartsh) 與 deploy/README 的同名段落（含既有主機怎麼換過來）。還沒有的是給**外部 LB** 的 drain：`/readyz` 在關機過程中不會先變成 not ready。
- **缺口**：滾動更新或下線一台 host 時，LB 仍會送新請求進來，正在跑的 stream 可能被砍斷；Claude Code 會重試，但其他 client 未必。
- **方向**：收到 SIGTERM 後先讓 `/readyz` 回 503，等 LB 摘除（數秒），再等進行中的 stream 結束（設上限）才退出；systemd 的 `TimeoutStopSec` 與 uvicorn 的 `--timeout-graceful-shutdown` 配合調整。要遵守 AGENTS.md *Streams* 與 *DB connections* 的規則（不在 stream 期間持有 DB 連線、teardown 要 shield）。
- **決定（2026-12-18）**：原本決定單機上的「重啟不中斷」不單獨做、等 HA 一起做（理由：到時 instance 怎麼分、入口用什麼都會重新決定）。同一天 owner 改為**現在就做**，選做法 3。已完成的部分：兩個 instance 的 unit、nginx 範例的 `upstream`（`max_fails=0`）、輪流重啟的腳本、`setup.sh` 的 Step 8 改用它、從舊的單一 unit 換過來的步驟。用真的 gateway 接 nginx 實測：流量中輪流重啟，1905 筆短請求全部 200、最慢 0.05 s，29 條 8 s 的串流全部完整；新的 instance 起不來時腳本停手，1509 筆請求全部由另一個回答。待辦：正式環境切換一次（那一次不是零失敗：舊 unit 是兩個 worker，實測約 1000 筆中 8 筆 502，挑離峰做）；Prometheus 改成兩個 instance 都抓。實測環境沒有 systemd，unit 只用 `systemd-analyze verify` 檢查過，重啟是用替身的 `systemctl` 停、啟真的行程。
- **單機上的三種做法**（2026-12-18 討論並實測；後來選了做法 3，其餘留作紀錄）。開源版 nginx 不會替**唯一**一個連不上的後端排隊（立刻回 502）；它能做的是在兩個後端之間改送（做法 3）。能把連線留住的是 systemd 的 socket unit：由 systemd 持有 `127.0.0.1:8050` 的 listening socket，gateway 改用 `uvicorn --fd 3` 繼承它（`fastapi run` 沒有這個選項），重啟期間新連線留在 kernel 的佇列裡。做法 1、2 用它，nginx 不用改，也不用多開 port。
  1. **單一 instance，收進來先留住**：新請求不會失敗，但要等舊 process 結束加新 process 啟動。舊的長 stream 要設上限（uvicorn 的 `--timeout-graceful-shutdown`，`TimeoutStopSec` 比它略大），上限越長新請求等越久；nginx 對後端的送出逾時預設 60 s，再長會開始出現 504。實測：重啟中間空 3 s，424 筆請求 0 筆失敗，最慢 3.3 s；同樣的情境用現在的方式（process 自己綁 port）660 筆中 256 筆失敗（連線被拒或重設）。
  2. **兩個 instance 共用同一個 socket，輪流重啟**：新請求不會失敗也不用等（另一個 instance 立刻接），舊的長 stream 可以放著跑完。實測：972 筆短請求 0 筆失敗、最慢 0.01 s，重啟當下在跑的 6 個 8 s 長回應 0 個被切。代價：`.service` 變成 template unit 兩份、`setup.sh` 的重啟改成一個一個來（第一個起不來就停手，第二個還在跑舊版），輪流期間只剩一半容量，兩個 instance 的 worker 數與資料庫連線數要重新分配。這是 process 層級的備援與不停機部署，不是 HA：主機、PostgreSQL、nginx、oauth2-proxy 仍是單點。實測時每個 instance 是單一 process；每個 instance 多個 worker 的情形沒有測。
  3. **nginx 的 `upstream` 列兩個 instance（各一個 port），輪流重啟**：連不上其中一個（connection refused，請求還沒送出，POST 也會改送）就送另一個；效果和做法 2 相同，差別是由 nginx 而不是共用的 socket 分流。gateway 的啟動方式不用改、不需要 socket unit；要改的是 nginx 設定（`upstream` 區塊，各個 `proxy_pass` 指向它）和兩份 service。照預設值寫**不是**零失敗（nginx 1.24 實測），兩個條件缺一不可：(a) `server ... max_fails=0`：預設被拒一次的後端會被標成失效 10 s（`fail_timeout`），輪到第二個重啟時兩個都被標掉，nginx 直接回 502（error log 是 `no live upstreams`；1124 筆中 69 筆）；(b) 每個 instance 只跑一個 worker：`--workers 2` 時 uvicorn 的父 process 在 worker 收尾期間仍開著 listening socket，nginx 連得上、請求卻沒有人處理，等 process 結束才失敗（589 筆中 7 筆 502，被卡住的請求最慢 6.8 s）。兩個條件都滿足時：1123 筆短請求 0 筆失敗、最慢 0.02 s，6 個長回應 0 個被切。對照：nginx 前面只有一個 instance 時，同樣的重啟 328 筆中 16 筆 502。
  - 實測的範圍：uvicorn 0.41，以另一個 process 持有 listening socket 來代替 systemd；真正的 socket unit 沒有跑過，兩個 service 共用一個 socket unit（`Sockets=`）是依 systemd 文件、未實測。第一次切換時 8050 還被舊 process 占著，要先停 gateway、啟用 socket、再啟動，那一次仍有數秒空窗。
  - 當時的建議：長請求可能跑到一分鐘，做法 1 會讓新請求等同樣久，做法 2 或 3 比較符合需求。兩者都要兩個 instance 與輪流重啟的腳本，到 HA-11 可以沿用（instance 分散到不同主機）。做法 3 是較常見的寫法、不動 gateway 的啟動方式，但要改 nginx 設定並守住上面兩個條件；做法 2 不動 nginx，但要改啟動指令並加 socket unit。

### HA-5　跨 instance 的 failed-auth throttle — 等待（server 集群） · 未開始

- **現況**：`app/services/auth_throttle.py` 以每個 worker 的記憶體計數（`AUTH_FAIL_DISTINCT_KEYS` 預設 10）。
- **缺口**：H 台 host × W 個 worker 時，猜 key 的人實際可試約 H×W 倍次數才全部鎖住。256-bit key 下暴力猜測本身不可行，所以風險低，但數字和設定值不一致。
- **方向**：(a) 接受並在文件寫明，必要時把門檻除以 instance 數；或 (b) 改存 PostgreSQL（注意：throttle 在 key lookup 之前檢查，每個請求多一次 DB 存取要評估；需維持「計 distinct key、鎖住後不做 lookup」的規則）。

### HA-6　Host 故障後的併發 lease 回收 — 等待（server 集群） · 未開始

- **現況**：同 host 死掉的 worker 由 heartbeat 以 pid 判斷清掉；**別台 host** 的 lease 只能等 `LEASE_TTL`（180 s）過期（`app/services/concurrency.py`）。
- **缺口**：一台 host 整台掛掉時，它手上的 lease 會在最多 3 分鐘內持續佔用那些使用者的額度（只在 `enforce` 模式下有感）。
- **方向**：評估縮短 TTL（heartbeat 間隔要跟著縮）或接受現況並寫進文件。

### HA-7　每 worker 狀態的一致性說明 — 等待（server 集群） · 未開始

- **現況**：vLLM health cache、IP allowlist snapshot（15 s）、client rules snapshot（15 s）都是各 worker 各自維護。
- **缺口**：多 host 時不同 instance 可能短暫看到不同狀態（例如一台認為某 vLLM DOWN、另一台認為 UP）。屬於設計上可接受的最終一致，但沒有寫成一處說明。
- **方向**：在 `docs/architecture.md` 加一節「多 instance 部署」，列出哪些狀態共享（PG）、哪些每 worker、最大落後時間；HA-3 的部署說明連過去。

### HA-8　Prometheus 指標的多 host 收集 — 等待（server 集群） · 未開始

- **現況**：`METRICS_ENABLED` 時以 multiprocess 模式在 `METRICS_DIR` 加總**同一台 host** 的 worker。
- **缺口**：多 host 時每台各有一份 `/metrics`。
- **方向**：Prometheus 對每台 host 各自 scrape（以 `instance` label 區分），dashboard / alert 的查詢改成 `sum by (...)`；寫進部署說明。`/metrics` 不要經過 LB（會隨機打到某一台）。

### HA-9　HA 演練 — 等待（server 集群） · 未開始（依賴 HA-1 ~ HA-3、HA-10）

- **決定（2026-11-14）**：第一次演練的對象是冷備切換（HA-10 的 runbook）：A → B，再把 A 重建成備機。多 gateway 的故障演練等 HA-11。
- **現況**：有搬遷演練（`deploy/migration/` 的 1 ~ 7 步）與備份還原演練，沒有故障演練。
- **方向**：在非正式環境以兩台 gateway host + PG HA 做一次：停掉一台 gateway、切換 PG primary、滾動更新，各自記錄 client 看到的錯誤與恢復時間（RTO），並留下紀錄檔（比照 `drill.log` / `restore-drill.log`）。

### HA-10　冷備切換 runbook — 等待（server 集群） · 未開始

- **現況**：沒有。
- **方向**：一份照著做就能完成的文件（放在 `deploy/`），並用腳本包住容易出錯的步驟：
  1. 判斷要不要切：A 的 gateway / PG 是否真的無法在短時間內恢復。
  2. **隔離 A**：確認 A 的 PG 與 gateway 已停，並設為開機不自動啟動。A 之後修好開機時，兩者都不能自己起來，否則會有兩個主資料庫、兩邊都在跑排程工作與寄信（split-brain）。
  3. 在 B 上 promote PG，檢查資料新舊（最後一筆 `usage_logs` 的時間）。
  4. 清掉 A 的 worker 留下的 `concurrency_leases`（比照 `load-backup.sh`；否則要等 180 秒 TTL）。
  5. 啟動 B 的 gateway，確認 `/readyz`，把 VIP 移到 B。
  6. 驗證：SSO 登入、一個地端請求、一個 Azure 與一個 AWS 請求（確認白名單）、admin 頁面。
  7. 切換後要搬的東西：`backup-db.sh` 的 cron 改在 B 上跑（它是主機 cron，不是 gateway 內的工作）；設定檔 rsync 的方向反過來。
  8. A 修好後：用 `pg_rewind` 或 `pg_basebackup` 重建成 B 的備機，再決定要不要切回來。
- 每次上版要兩台都更新程式；`alembic upgrade` 只在主資料庫執行。這一條寫進部署流程。
- 要遵守 `deploy/` 的既有規則：不改動 `deploy/docker-compose.yml` 與 `.env.example`。

### HA-11　多 gateway、多 PG — 等待（server 集群） · 未開始

- **現況**：冷備（HA-1 ~ HA-3、HA-10 完成後）。
- **觸發條件**：冷備的手動切換時間不夠快，或確定要上 k8s。多台 gateway 不一定需要 k8s，兩台主機前面放 LB 就做得到。
- **方向**：VIP 改接 LB，兩台 gateway 同時服務（HA-3 的後半）；設定檔不能再用單向 rsync，要改成共用或存資料庫（HA-2 的方向 1 / 2）；PG 改成自動切換（Patroni 可以接管既有的複寫；上 k8s 的話用 operator）。HA-4（drain）、HA-5 ~ HA-8 都屬於這個階段。

## 主題：可靠度（HA 以外）

**目標**：在還是單台的期間，把「出事時知道、知道後有文件可以照做、資料救得回來」先做好。這些大多不需要新硬體。逐項盤點在 [checklists/reliability.md](checklists/reliability.md)。

### REL-1　告警規則 — 階段 2 · 進行中（主機層已完成，待正式環境加進 cron；Prometheus 規則未做）

- **現況**：主機層有 `deploy/host-check.sh`（2026-12-30，見 deploy/README 的 *Host Check*）：每個 instance 的 `/readyz`、PostgreSQL 與 oauth2-proxy 容器、TLS 憑證、磁碟、備份多久以前、log 裡新的 `Failed to log usage` 與排程工作失敗。由主機的 cron 跑，有變化才通知。Prometheus 指標有（要設 `METRICS_ENABLED=true`），還沒有規則。
- **剩下的**：(1) 正式環境手動跑一次確認它看的東西對，再加進 cron，並決定通知送到哪裡（`MAILTO` 或 `HOST_CHECK_NOTIFY`）；(2) 它在同一台主機上，整台停掉時說不出來：要有另一台機器定期問 `/readyz`；(3) 5xx 比例、`llm_gateway_rejections_total` 異常、vLLM 主機 DOWN、連線池 ≥ 80%：放一份 Prometheus 告警規則範例，先確認公司有沒有現成的監控平台可以接。

### REL-2　SLO、RTO、RPO — 階段 1 · 未開始

- **現況**：沒有任何目標值。延遲與錯誤率有量測（Langfuse、週報）。
- **方向**：一頁文件：可用率目標、錯誤率與 TTFT 的目標、可接受的停機時間（RTO）與資料遺失（RPO：現在是最多一天，因為每日備份）。這些數字也是之後 HA 要做到什麼程度的依據。

### REL-3　容量規劃與壓力測試 — 等待（server 集群） · 未開始

- **現況**：不知道單台能撐多少並行 stream。連線池上限（每個 worker 35 條 DB 連線，PG `max_connections=200`）沒有對照過實際尖峰。
- **方向**：有測試環境後做壓測；在那之前先從現有資料看尖峰（Langfuse、`pool_snapshot` 的 log、vLLM 排隊數）。

### REL-4　憑證到期監控 — 階段 1 · 進行中（程式已完成，待正式環境加進 cron）

- **現況**：`deploy/host-check.sh` 檢查 nginx 現在送出的憑證（不是磁碟上的檔案，所以換了檔案卻沒 reload 也看得出來），剩不到 30 天就通知，每天再提醒一次（2026-12-30）。登入的簽章金鑰由 gateway 自己向 Keycloak 讀取，輪替時不需要人工步驟。
- **剩下的**：和 REL-1 的第 (1) 點是同一件事。

### REL-5　設定檔納入備份 — 階段 1 · 進行中（程式已完成，待確認正式環境設了公鑰）

- **現況**：`backup-db.sh` 在資料庫之後，把 `CONFIG_DIR` 裡的四個檔（`config.toml`、`guardrails.toml`、`client_settings.json`、`mcp_servers.toml`）、`.env`、`deploy/.env` 與站上的 nginx 設定打包成 `config-<時間>.tar.gz.gpg`（2026-12-30），用同一把 GPG 公鑰、同樣的保留份數與異地複製；`restore-drill.sh` 會打開它檢查。見 deploy/README 的 *Settings files*。
- **剩下的**：(1) 確認正式環境的 cron 有設 `BACKUP_GPG_RECIPIENT_FILE`：沒設時設定檔不會備份，只在 `backup.log` 裡提醒；(2) 升版後跑一次 `backup-db.sh`，再帶私鑰跑一次 `restore-drill.sh`，紀錄要有 `config=<檔案數>files`。
- **限制**：一天一份，同一天改兩次時中間那一版找不回來；要等 CMP-4。TLS 私鑰不在裡面。

### REL-6　故障排除文件 — 階段 1 · 未開始

- **現況**：知識散在 `docs/architecture.md` 和規則檔，沒有一份「出事時先看這裡」。
- **方向**：一份 runbook：vLLM 主機 DOWN、連線池滿、雲端 429、登入失敗、磁碟滿、gateway 起不來（設定檔改壞）、憑證與公鑰更換。每一種寫明症狀、怎麼確認、怎麼處理。

---

## 主題：合規框架對應

**目標**：說得清楚這個 gateway 在 ISO/IEC 27001:2022、ISO/IEC 42001:2023、NIST AI RMF 1.0（含生成式 AI profile NIST AI 600-1）、OWASP Top 10 for LLM Applications（2025）裡負責哪些控制、能提供什麼證據、缺什麼。

**現況**：沒有認證時程，目標是能回應內部稽核。所以先做對照表（CMP-1）與風險登錄表（AUD-3），程式改動依對照出來的缺口排。

**範圍提醒**：這些框架大多是**組織層級**的管理系統（政策、角色、風險評估、管理審查、適用性聲明 SoA）。Gateway 只是其中一個系統，能做的是「實作一部分技術控制」和「產出證據」；政策文件和管理流程由組織負責，不在這個 repo 裡。

**已經具備、可當證據的部分**：

| 能力 | 位置 |
|---|---|
| SSO（Keycloak 的 access token，唯一的登入方式）、admin 權限只來自 token scope | `app/core/auth.py`、`app/core/keycloak.py` |
| 每人 API key（256 bit）、失敗認證 throttle、IP allowlist | `schema._generate_api_key`、`auth_throttle.py`、`ip_allowlist.py` |
| 每人每日預算、雲端上限、併發上限 | `deps.py`、`concurrency.py` |
| 稽核紀錄（append-only，PG trigger 拒絕修改），CSV 匯出 | `audit.py` |
| key 發行時間與最後使用時間 | `users.api_key_created_at` / `api_key_last_used_at` |
| 離職、調職、失去角色的人的帳號跟著目錄走；長期未用的 key 換掉（都預設關閉，待正式環境開啟） | `offboarding.py`、`ad_detector.py`、`ad_detector_roles.py`、`unused_keys.py` |
| Log 不記 prompt（只記形狀）、client 看不到內部錯誤 | `redact.py` |
| Langfuse I/O 擷取預設關閉 | `LANGFUSE_CAPTURE_IO` |
| 每小時異常偵測（成本暴增、非上班時間、爆量、行為變化） | `anomaly_scan.py` |
| 內容檢查（Guardrails：輸入與輸出、雲端與地端各一個範圍；預設關閉）、Guardrails 週報 | `guardrails.py`、`weekly_reports.py` |
| 加密備份、還原演練與紀錄 | `deploy/backup-db.sh`、`deploy/restore-drill.sh` |
| 相依套件弱點掃描、secret 掃描 | `.github/workflows/security.yml`（pip-audit、gitleaks） |
| CORS 不帶 credentials、跨站寫入防護 | `browser_security.py` |

### CMP-1　控制項對照表 — 階段 1 · 進行中

- **進度（2026-11-14）**：初版已盤點，在 [checklists/](checklists/README.md)：ISO 27001、ISO 42001、NIST AI RMF、OWASP LLM Top 10 各一份。剩下的工作是補上標為 🏢（組織層級）與 ❓（待確認）的項目，以及對照標準原文核對編號與名稱。

- **方向**：在 `docs/checklists/` 下各框架一份對照表，每列：控制項 → gateway 的做法（程式 / 設定位置）→ 證據（哪個報表、log、表格）→ 缺口（連到本 roadmap 的編號）。初步對照：
  - **ISO 27001:2022 Annex A**：5.15 / 5.18 存取控制與存取權（SSO、API key、AUD-2）、5.17 認證資訊（CMP-3）、8.2 特權存取（admin scope）、8.8 技術弱點（pip-audit）、8.10 資訊刪除（CMP-6）、8.11 資料遮罩（GRD-1，未做）與 8.12 資料外洩防護（Guardrails：GRD-1、GRD-2，程式已完成、待開啟）、8.13 備份（已有）、8.14 備援（HA 主題）、8.15 日誌與 8.16 監控（audit log、異常偵測、Prometheus）、8.24 密碼學（CMP-2）、8.32 變更管理（CMP-4）、5.24 ~ 5.27 事件管理（CMP-5）、5.30 營運持續（HA、還原演練）。
  - **ISO 42001 Annex A**：A.4 AI 系統資源（模型與後端清冊，AUD-4）、A.5 影響評估（AUD-4）、A.6 生命週期中的運作與監控（Langfuse、週報）、A.8 對利害關係人的資訊（dashboard 公告、client notices）、A.9 AI 系統的使用（預算、Guardrails、使用政策）、A.10 第三方（Azure、AWS 供應商管理）。
  - **NIST AI RMF**：GOVERN（角色與權限、政策）、MAP（AI 系統清冊與使用情境，AUD-4）、MEASURE（Guardrails 判定、錯誤率、延遲：週報）、MANAGE（block 模式、模型下架、事件處理 CMP-5）。
  - **OWASP LLM Top 10（2025）**：LLM01 Prompt Injection（部分：Qwen3Guard guardrail 已移除，直接攻擊由 Guardrails 的 Conduct 組內建的 `jailbreak` 類別判斷，預設關閉；間接注入沒有內建類別 → GRD-4）、LLM02 Sensitive Information Disclosure（部分：log 已遮蔽；請求內容由 Guardrails 判斷，程式已完成、待開啟 → GRD-1、GRD-2）、LLM03 Supply Chain（pip-audit、gitleaks；模型來源未記錄 → AUD-4）、LLM04 Data and Model Poisoning（gateway 不訓練模型，記錄模型來源即可）、LLM05 Improper Output Handling（Guardrails 的輸出範圍檢查回覆與 tool call，程式已完成、待開啟 → GRD-5；實際的輸出處理在 client 端）、LLM06 Excessive Agency（tool 執行在 client 端，gateway 看不到，寫明不在範圍）、LLM07 System Prompt Leakage（gateway 不注入 system prompt，風險低）、LLM08 Vector and Embedding Weaknesses（embeddings / rerank 直接轉送，RAG 在 client 端）、LLM09 Misinformation（不在 gateway 範圍）、LLM10 Unbounded Consumption（已涵蓋：每日預算、雲端上限、併發限制、throttle）。
- 對照表要隨程式變更維護：可以在 AGENTS.md 加一條「改到對照表引用的控制，要同步更新 `docs/checklists/`」。

### CMP-2　機密資料加密 — 階段 3 · 未開始

- **決定（2026-11-14）**：API key 維持明文（dashboard 與安裝程式要讀得回來），寫成風險接受放進 AUD-3，補償控制是主機與資料庫的存取控制、加密備份。先做方向 (b)：下游金鑰（Azure / AWS）加密存放，它們外洩的影響最大。
- **現況**：API key 以明文存在 `users` 表（`docs/architecture.md` *API key exposure* 已說明這是刻意保留的 UX 決定：dashboard 和安裝程式要讀得回來）。下游金鑰（Azure、Bedrock）以明文存在 `config.toml`；admin 介面只送 `<stored:...>` 參照，但磁碟上是明文。
- **缺口**：ISO 27001 8.24 的稽核常會問到；資料庫備份或 `config.toml` 外洩就等於所有 key 外洩。
- **方向**：(a) API key 改存 hash，dashboard 只在發行當下顯示一次，安裝程式改用 `POST /auth/api-key` 的 SSO 登入流程取得 key；需要決定既有使用者的轉換方式。(b) 下游金鑰移到 secret manager 或以主機金鑰加密存放。(c) 至少先寫成風險接受（risk acceptance）放進 AUD-3。

### CMP-3　API key 期限與輪替政策 — 階段 2 · 進行中

- **決定（2026-11-14）**：先做「長期未用自動停用」（例如 90 天；service account 另訂或排除），不做強制效期。天數由 AUD-2 的實際資料決定。
- **決定（2026-12-01）**：「停用」的做法是**換掉 key**，不是停用帳號：舊 key 失效，帳號照常，本人登入 dashboard（或終端工具重新登入）就拿到新 key，不需要 admin。天數 90（`UNUSED_KEY_DAYS`，可在 `.env` 調整，低於 30 不接受）。service account 排除：只列給 admin 看，不會被換。
- **已完成**：`app/services/unused_keys.py` 的排程工作（每天；`UNUSED_KEY_MODE=off|monitor|enforce`，預設 `off`）。`monitor` 時列在 admin 頁的 *Needs attention* 與 Users 表格的篩選「Unused key, due to be replaced」；`enforce` 時每次最多換 `UNUSED_KEY_MAX_PER_RUN`（20）把，最久沒用的先換，寫稽核紀錄（`job:unused_keys`，不含 key）。key 的「最後使用時間」寫入失敗時不會誤換：用量紀錄裡期間內有自己 key 的請求的帳號一律不動，並通知 admin。被換掉的人在 dashboard 看到說明，`GET /v1/me` 也有（`api_key.replaced_at`）。說明見 `docs/architecture.md` 的 *Unused API keys*。
- **決定（2026-12-01）**：換 key 和寄信都是可以設定的開關，預設都不開啟。寄信是另一個開關 `UNUSED_KEY_MAIL=on`：被換掉 key 的人會收到一封信（不含 key，說明發生了什麼、新 key 在哪裡），走既有寄信工作的批次，寫進 mail log（`key_replaced`）；超過 7 天的更換不補寄。
- **剩下的**：(1) 正式環境先開 `monitor`，看清單合不合理；(2) 再改 `enforce`，要通知本人的話同時設 `UNUSED_KEY_MAIL=on`；(3) 強制效期仍然不做。
- **現況**：key 沒有到期日；有發行與最後使用時間，舊格式 key 有 dashboard 提醒。
- **方向**：可設定的最長效期（到期前 dashboard 與信件提醒）、長期未用 key 自動停用（例如 90 天，service account 另訂）、輪替紀錄進稽核。要遵守 AGENTS.md「不得依格式拒絕舊 key」與「只透過 `schema.issue_api_key` 發行」兩條規則。

### CMP-4　設定變更歷史 — 階段 3 · 未開始

- **現況**：`PUT /admin/api/config` 的稽核只記 `config_changes`，也就是**欄位名稱**，不記改前改後的值；`config.toml` 本身沒有版本。
- **缺口**：變更管理（ISO 27001 8.32）問「誰在什麼時候把價格 / 路由從 A 改成 B」時答不出來，也沒辦法回滾到某個版本。
- **方向**：每次 `save_config` 保留一份版本（排除 `SECRET_FIELDS`），稽核紀錄指向版本號；admin 頁面可比對、回滾。和 BIL-5、HA-2（如果設定改存 DB）一起設計。

### CMP-5　AI 事件處理流程與紀錄 — 階段 1 · 未開始

- **分兩步**：先把流程寫成文件、事件用表格記錄（階段 1）；admin 裡的事件紀錄功能留到之後。

- **現況**：異常偵測只偵測、不阻擋（`anomaly_events`）；Guardrails 判定在 Langfuse；沒有「事件」的概念（開立、指派、處置、結案）。
- **方向**：定義什麼算事件（Guardrails 重複違規、異常偵測高嚴重度、key 外洩、模型輸出造成問題的通報），在 admin 開一個事件紀錄（append-only，比照 `audit_log`），可以從異常偵測和 Guardrails 週報的「要注意的帳號」一鍵開立；處置動作（停用帳號、撤銷 key、模型下架）連到稽核紀錄。

### CMP-6　資料保存政策 — 階段 1 · 未開始

- **決定（2026-11-14）**：`usage_logs` 明細保存 1 年（`USAGE_LOG_RETENTION_DAYS=365`）；`usage_daily` 彙總永久保存，報表數字不受影響。其他資料（log、Langfuse、備份）的期限還沒訂。
- **現況**：`usage_logs` 保存預設關閉（`USAGE_LOG_RETENTION_DAYS`，刻意不預設）；`audit_log` 不刪；應用程式 log 保存 `LOG_RETENTION`（預設 14 天）；Langfuse 的保存由 Langfuse 端設定；備份有自己的保留期。
- **方向**：一份保存期限表（每種資料：內容、是否含個資、保存期限、依據、刪除方式），由組織決定期限；gateway 端照表設定。注意 `.claude/rules/periodic-jobs.md` 的規則：retention 不得刪到 rollup watermark 之後，`usage_logs` 是計費紀錄。

### CMP-7　離職者帳號自動停用 — 階段 2 · 進行中

- **決定（2026-11-26）**：名單來源是 Keycloak（離職者在那裡會被停用），用一個專用的唯讀 client 查詢，和登入用的 client 分開。先跑 `monitor`（只通知 admin，由 admin 手動停用），名單穩定後改 `enforce`（gateway 自己停用）。回任的人由 admin 手動恢復。
- **已完成**：`app/services/offboarding.py` 的排程工作（每小時；`OFFBOARDING_MODE=off|monitor|enforce`，預設 `off`）。Keycloak 回報停用的人會標記 `users.sso_disabled_at`；`monitor` 時列在 admin 頁的 *Needs attention*，並可用 Users 表格的篩選一次停用；`enforce` 時直接停用並寫稽核紀錄（`job:offboarding`）。只認明確的「已停用」：讀取失敗或 Keycloak 不認識的人不會被停用；一次超過 `OFFBOARDING_MAX_PER_RUN`（20）就一個都不停用。不刪除帳號，service account 不受影響（擁有者被停用時，原有的「擁有者待檢視」會提醒 admin）。設定步驟見 `deploy/README.zh-TW.md` 的「離職者的帳號」。
- **調職**：同一個工作也能更新換部門的人。在 `.env` 用 `OFFBOARDING_KEYCLOAK_ORG_ATTR` 指定 Keycloak 上存放部門代碼的欄位後，部門不一樣的人會被更新（等同本人下次登入時的同步，寫稽核紀錄）；空值不覆蓋，一次超過上限就一個都不改並通知 admin。預設不讀。
- **和登入的關係**：從別的 SSO 把登入換到 Keycloak 的站，這是可以先做的一步：用自己的 client，不動登入，先確認 gateway 連得到 Keycloak、帳號名稱對得上（`scripts/offboarding_check.py --everyone` 會列出 Keycloak 找不到的帳號）。
- **AD 偵測服務（2026-12-17，v0.6.0）**：每小時的檢查之外多了兩個機制，程式都已完成、預設關閉，行為在 `docs/architecture.md` 的 *AD detector*，規則在 `.claude/rules/ad-detector.md`。(a) **異動事件**：目錄的偵測服務（在這個 repo 之外）把 AD 的每一筆異動簽章後送到 `POST /v1/webhooks/ad-detector`（`AD_DETECTOR_ENABLED` 加上 `AD_DETECTOR_WEBHOOK_SECRET`，否則是 404），停用、刪除、重新啟用、換部門在幾分鐘內反映到帳號，不必等每小時的檢查。`AD_DETECTOR_MODE=monitor`（預設）只標記給 admin，`enforce` 才停用；模式是這個模組自己的設定，和 `OFFBOARDING_MODE` 各自獨立，而且沒有「一次太多就不動」的上限（owner 的決定，2026-12-17）。標記是同一個（`users.sso_disabled_at`），所以 `OFFBOARDING_MODE=enforce` 時每小時的檢查會停用所有被標記的人，不論是誰標的。目錄列為啟用、有 gateway 的角色、還沒有帳號的人，在 resync 或角色檢查讀到時會先建好帳號（登入是 Keycloak 時才做）。每小時的檢查留作事件沒送到時的備援。(b) **角色檢查**：見「剩下的」第 (6) 點。
- **剩下的**：(1) 申請 Keycloak client，正式環境開啟 `monitor`；(2) 名單準確一段時間後改成 `enforce`；(3) 確認部門欄位名稱與代碼格式後設定 `OFFBOARDING_KEYCLOAK_ORG_ATTR`；(4) 在 Keycloak 被**刪除**而不是停用的人，每小時的檢查找不到；AD 偵測服務會回報刪除（事件，或一次看得完整的 resync 裡不見的人），webhook 接上之後由它處理，接上之前仍是缺口；(5) 沒有主動通知（信件），admin 要打開 admin 頁才看得到（AD 偵測服務也一樣）；(6) **角色被拿掉的人還能用**（2026-12-10 決定要做）：程式已完成（v0.6.0），待開啟；做法和當時寫的不同。原本的問題：`read` 角色只在登入、建帳號的那一刻檢查，之後在 Keycloak 拿掉某人的角色，他的 API key 和 `X-On-Behalf-Of` 都照常可用。做成的不是讓每小時的離職檢查去問 Keycloak（所以它的 client 不需要多 `view-clients`），而是 AD 偵測服務的角色檢查（`app/services/ad_detector_roles.py`，`AD_DETECTOR_ROLE_CHECK_ENABLED`；要 webhook 已開、登入是 Keycloak、偵測服務的 API 設定齊全才會跑）：每小時從偵測服務的 API 讀所有人的角色，哪些角色算數照樣走 `keycloak.access_of`。它只對**變化**動作：看過有角色、現在沒有的人才處理，第一次看到是基準，所以開啟之前就已經失去角色的人不會被找出來。`monitor` 時列在 admin 的 Status 分頁，`enforce` 時停用帳號，角色回來後由檢查自己恢復（只恢復它自己停用的）。讀到的內容不可靠（某一頁失敗、回應裡沒有名單、整份名單沒有任何人有角色）時什麼都不改，並算成這次工作失敗；沒有「一次超過上限就一個都不動」。帳號是登入建的還是 on-behalf 查詢建的沒有分別。剩下的是：偵測服務那邊要讓這個模組的 client 讀得到 gateway client 的角色，然後正式環境開啟（先 `monitor`）；(7) **確認 webhook 有沒有接上**（2026-12-18：還沒確認）：在 gateway 主機跑 `uv run python scripts/ad_detector_preflight.py --url <偵測服務送的完整網址>`（只讀；設定、簽章檢查、對外網址有沒有通到 gateway、模組的 Keycloak client、偵測服務的 API、資料表），再看 admin → Status 的兩列（v0.6.2 起一個方向一列）：`ad-detector` 是偵測服務送進來的（最後一筆事件；最近被拒絕的投遞、原因與處理方式，例如簽章不符就是兩邊密鑰不同），`ad-detector-api` 是 gateway 去問偵測服務 API 的（設定齊不齊、背景檢查不帶 token 問它的位址有沒有回應）。事件一筆都沒到、也沒有被拒絕的投遞時，第一列是 *On, no event yet*，表示偵測服務根本沒送到；第一次接上後要跑一次 `scripts/ad_detector_resync.py`，讓偵測服務把所有人送一遍。

### CMP-8　測試環境 — 等待（server 集群） · 未開始

- **現況**：改動直接上正式環境；只有搬遷演練用的環境。
- **方向**：集群到位後留一組做 staging，資料用 `deploy/migration/` 的演練流程載入（已經會剝除寄信、Langfuse 等對外設定）。

### CMP-9　弱點掃描擴充 — 階段 2 · 未開始

- **現況**：只有 Python 相依套件（pip-audit、dependabot）和機密（gitleaks）。
- **方向**：`security.yml` 加上容器映像掃描（基底映像與 OS 套件）和 SAST。每個忽略項目要寫理由，比照現有 `--ignore-vuln` 的規定。滲透測試由資安單位排（🏢）。

### CMP-10　開啟 HSTS — 階段 1 · 未開始

- **現況**：nginx 範例裡是註解掉的，`deploy/README.md` 寫的是全站 https 正常後再開。
- **方向**：照文件做：先用短的 `max-age`，確認沒問題後拉長。

### CMP-11　使用者回報管道 — 階段 1 · 未開始

- **現況**：模型輸出有問題、被 Guardrails 誤擋、發現安全疑慮時，沒有固定的回報入口。
- **方向**：一個信箱或表單，連結放在 admin 可編輯的 site links（導覽列）與 Guardrails 的拒絕訊息裡（`block_message` 由 admin 編輯）。收到的回報接到 CMP-5 的事件流程。

---

## 主題：稽核與風險文件產出

**目標**：稽核時需要的文件和證據，可以從系統直接產出，不靠人工截圖、整理。

### AUD-1　稽核證據包一鍵產出 — 階段 2 · 未開始

- **方向**：一支 `scripts/` 腳本（和 admin 頁面上的對應按鈕），指定期間後產出一個壓縮檔：
  - 帳號與權限清單（含 service account 與擁有者）、AUD-2 的存取審查報表
  - 期間內的 `audit_log`（現有 CSV 匯出）
  - 設定變更歷史（CMP-4 完成後）
  - 備份紀錄、`restore-drill.log`、`drill.log`
  - IP allowlist 規則與期間內的變更
  - Guardrails 週報、異常偵測結果
  - 最近一次 pip-audit / gitleaks 結果（從 CI 取得）
  - 一份索引頁：每個檔案對應 CMP-1 對照表的哪個控制項
- 匯出要進稽核紀錄（`audit._AUDITED_READS`），檔案內不得含 API key 或下游金鑰。

### AUD-2　存取審查報表 — 階段 2 · 進行中（唯讀匯出已完成；寄送與回寫未做）

- **現況**：admin 的 Users 分頁可以下載 xlsx（*Access review*，`GET /admin/api/export/access-review.xlsx`，2026-12-30），全部部門或單一部門：每個帳號的權限、額度、和預設不同的設定、key 年齡與最後使用時間、service account 的擁有者，以及該確認的事（key 太久沒用、舊格式 key、登入已停用、沒有擁有者、擁有者不在部門或已停用）。不含 API key。每次下載都進稽核紀錄。程式與說明見 [architecture.md](architecture.md#admin-users-tab-apptemplates_admin_user_tablehtml) 的 *Access review*。
- **缺口**：gateway 沒有 admin 名單（那是 Keycloak 的角色），審查時要另外從 Keycloak 取得；*Keep / remove* 欄是給主管填的，gateway 不讀回來，要由 admin 手動處理。
- **方向**：寄給各部門主管確認（照 *Weekly reports* 的寄信規則：一封信、公司網域收件人、寫入 mail log）。確認結果（保留 / 移除）回寫並進稽核紀錄。要先有「哪個部門由誰確認」的名單，並決定多久審查一次。

### AUD-3　風險登錄表 — 階段 1 · 未開始

- **方向**：`docs/checklists/risk-register.md`（或組織既有的風險管理工具）：每項風險的描述、可能性、衝擊、現有控制（連到程式）、殘餘風險、處置（降低 / 接受 / 移轉）、負責人、檢視日期。初始內容可以從本 roadmap 的缺口和規則檔的 *Rules* 整理而來，例如：PG 單點故障（HA-1）、明文 key（CMP-2）、guardrail fail-open（GRD-8）、雲端流量未篩檢（GRD-3）、資料送往境外雲端（GRD-1）。

### AUD-4　AI 系統清冊與影響評估 — 階段 1 · 未開始

- **分兩步**：先人工整理第一版（階段 1，模型不多，一張表就夠）；從設定自動產出留到之後。

- **現況**：模型清單在 `config.toml`（`[models.*]`、`[azure_models.*]`、`[bedrock_models.*]`），對使用者的檢視在 `model_catalog`；沒有記錄模型來源、授權、用途限制、資料所在區域。
- **方向**：從設定自動產出清冊（別名、實際模型、後端、區域、上線日期、使用量），再加上人工維護的欄位（供應商、授權條款、資料是否離開公司、允許 / 禁止的用途、評估日期）。影響評估（ISO 42001 A.5、NIST MAP）以每個模型或每種用途一份，範本放在 `docs/checklists/`。

### AUD-5　模型上架 / 下架檢查清單 — 階段 1 · 未開始

- **現況**：新模型改個設定就上線，沒有評估與核准紀錄。
- **方向**：一份清單，上架前逐項確認並留存：來源與授權、資料會不會離開公司與所在區域、供應商的資料保存與訓練條款、價格設定、Guardrails 的範圍是否涵蓋、基本的品質與安全測試、核准人。下架時：通知使用者、fallback 設定、清冊更新。結果記進 AUD-4 的清冊。

---

## 主題：用量計費與 chargeback

**目標**：每月可以依部門（成本中心）分攤 LLM 費用，數字可對帳、出帳後不會變。

**現況**：預算在本部門，只看報表、不向其他部門收費（showback），未來可能 by BU。所以整個主題在階段 3：確定要 by BU 看費用時先做 BIL-1 與 BIL-3（本部門付的是實際雲端帳單，估算與實際的差距值得先知道）；月結封帳、GPU 分攤、幣別換算等到確定要收費再做。

**已經具備的部分**：每個 `usage_logs` 列在請求當下就寫入 `cost_usd` 與 `backend`（地端 / Azure / AWS），之後改價格不影響已記錄的費用；`usage_daily` 彙總；admin 匯出 `usage.xlsx`（Summary、By Department（`org_code`）、By Service Account、Top 10 Users、Cost by Backend）與 `user-backend-costs.csv`；報表日與月都是 Asia/Taipei。

### BIL-1　成本中心對應 — 等待（by BU 看費用） · 未開始

- **決定（2026-11-14）**：`org_code` → BU 用另外維護的對照表（admin 維護或從人資系統匯入）。
- **現況**：只有 `users.org_code`，沒有部門名稱、上層部門、成本中心代碼。service account 列出擁有者，但費用該算給誰沒有定義。
- **方向**：一張 `org_code` → 成本中心 / 部門名稱 / 上層部門 的對照（從 Keycloak 或人資系統同步，或 admin 維護）；service account 加一個「計費成本中心」欄位（預設為第一位擁有者的部門）。對照要有生效日期，部門改組時舊月份不受影響。

### BIL-2　月結 chargeback 報表與封帳 — 等待（開始收費） · 未開始

- **現況**：匯出是即時計算，`--recompute` 或補資料後同一個月份的數字可能改變。
- **方向**：每月初自動「封帳」上個月：把各成本中心的用量與費用寫進一張不可修改的月結表（比照 `audit_log` 的 append-only），報表從月結表讀；事後更正以調整列（adjustment）處理，不改原列。月結完成後寄給財務與各部門（`scheduler.Job`，照 *Weekly reports* 的寄信規則）。費用的讀取一律走 `usage_rollup.aggregate`。

### BIL-3　雲端帳單對帳 — 等待（by BU 看費用） · 未開始

- **現況**：Azure / AWS 費用是 token × `config.toml` 的價格，是**估算**（週報已標示 *estimated*）。
- **方向**：每月匯入實際帳單（Azure Cost Management 匯出、AWS Cost and Usage Report），依部署 / 模型比對估算與實際，差異超過門檻時提醒；決定 chargeback 用估算還是按實際帳單比例分攤。

### BIL-4　地端 GPU 成本分攤模型 — 等待（開始收費） · 未開始

- **現況**：地端模型的價格是名目價格（notional），沒有對應實際成本。
- **方向**：由財務決定分攤方式（例如 GPU 主機折舊 + 電費 + 維運，按 token 或按使用時段比例），換算成每個模型的每百萬 token 價格寫回設定；或地端只分攤不計價。這是治理決定，程式改動不大。

### BIL-5　價格變更歷史 — 等待（開始收費） · 未開始

- **現況**：已記錄的費用不受改價影響，但「某段期間用的是什麼價格」只能從 `config.toml` 的現況推，沒有歷史。
- **方向**：併入 CMP-4 的設定版本；月結報表附上當月生效的價格表。

### BIL-6　部門預算與告警 — 等待（開始收費） · 未開始

- **現況**：預算以每人每日（`daily_limit_usd`）與每人雲端上限為主。
- **方向**：成本中心的月預算，達 80% / 100% 時通知部門主管；是否硬性擋下要另外決定（硬擋會影響整個部門，建議先只通知）。

### BIL-7　幣別換算 — 等待（開始收費） · 未開始

- **現況**：全部是 USD。
- **方向**：月結時以當月匯率（由財務提供）換算成新台幣，原始 USD 與匯率一併保存。

---

## 主題：AI 安全防護（內容檢查、prompt injection、內容過濾、PII）

**目標**：在資料送出（特別是送往雲端）之前，攔下不該送出的內容；看得到並能處置不安全的使用。

**已經具備的部分**：Guardrails（`app/services/guardrails.py`，`docs/architecture.md` *Guardrails*，2026-12-14，預設關閉）：一般的 LLM / VLM 依 admin 寫的政策判斷輸入（雲端、地端各一套標準）與輸出（文字與 tool call），各範圍可設 `monitor` / `block` 與 fail-open / fail-closed。判定進 Langfuse（被拒絕的輸入與被截斷的串流也各留一筆紀錄），有每週 Guardrails 報告（各範圍的檢查數與違規數、類別、要注意的帳號）與每小時異常掃描的 `guardrails_violations`。原本的 Qwen3Guard guardrail（只篩檢地端流量中使用者最新一輪的文字、政策固定）已於 2026-12-14 移除；下面各項裡提到 Qwen3Guard、`guardrail.py`、`.claude/rules/guardrail.md` 的「現況」「決定」是當時的紀錄。

### GRD-1　PII 偵測與遮罩 — 階段 3 · 進行中（偵測與 block 已完成，遮罩未做）

- **更新（2026-12-14）**：偵測改由 Guardrails 的裁判模型做（`personal_data` 類別，`input_cloud` 範圍預設規則為 `block`），不是下面「方向」寫的規則 + NER；`flag` / `block` 已有，`mask` 與假名化沒有做。類別與數量進 Langfuse（`guardrails_category`），內容不記；每週有 Guardrails 報告。程式完成，待正式環境開啟。下面的「決定」與「方向」保留作為當時的紀錄。
- **決定（2026-11-14）**：第一版只做 `monitor`：類型與數量進 Langfuse 與週報，不記內容；先對送往雲端的請求。公司規定允許部分資料送雲端，所以偵測類別要對應規定中「不可送」的類別。觀察數週的命中與誤判後，再決定是否開 `mask` / `block`。
- **現況（2026-11-14）**：請求路徑沒有 PII 處理。Qwen3Guard（已移除）會回報 PII 類別，但只限地端流量、只看最新一輪，而且只判定、不遮罩。最需要保護的其實是**送往 Azure / AWS** 的資料（資料離開公司）。
- **方向**：
  - 偵測：規則（台灣身分證字號、統一編號、手機、email、信用卡號含 Luhn 檢查、銀行帳號）+ 可選的 NER 模型（例如 Presidio 類的方案）。先做 `monitor`：只記錄類型和數量進 Langfuse 與週報，不記內容。
  - 處置模式：`flag`（記錄）、`mask`（替換成 `[TW_ID]` 之類的標記後再送出）、`block`（400，告訴使用者哪一類資料不能送往雲端）；可以只對雲端後端生效。
  - 可還原的假名化（送出前換成代號、回應時換回）在 streaming 下很難做對，列為後續研究。
  - `LANGFUSE_CAPTURE_IO` 開啟時，寫進 Langfuse 的內容也要套同樣的遮罩。
- **要遵守的規則**：`detect` 類的程式在每個請求上跑，不能做 I/O、不能讓請求失敗；不得把被篩檢的文字寫進 log 或 Langfuse；遮罩不得改到 prefix caching 依賴的部分（system message、歷史訊息的位置）。

### GRD-2　提示中的機密偵測 — 階段 3 · 進行中（程式已完成，待開啟）

- **更新（2026-12-14）**：由 Guardrails 的裁判模型做（`credentials` 類別），**包括 tool result**（範圍的 `parts` 預設勾選）；不是 gitleaks 類的規則。模型判斷比規則慢、也可能漏判或誤判，所以先 `monitor` 看過再決定。下面保留當時的紀錄。
- **決定（2026-11-14）**：同 GRD-1，第一版只做 `monitor`。排在 GRD-1 之前做：規則式、誤判少、做得快。
- **現況**：無。使用者常把 API key、密碼、連線字串、私鑰貼進 prompt，或 Claude Code 讀到 `.env` 後送出。
- **方向**：用 gitleaks 類的規則（repo 已經在 CI 用 gitleaks，可共用規則來源）掃描請求內容，**包括 tool result**（機密最常從檔案內容進來）；模式同 GRD-1（monitor → mask / block），先只對雲端後端生效。命中只記規則名稱與數量。

### GRD-3　雲端流量的內容過濾 — 階段 2 · 未開始（供應商原生過濾）；gateway 自己的判斷已由 Guardrails 提供

- **更新（2026-12-14）**：gateway 用 Guardrails 的 `input_cloud` / `output_cloud` 範圍判斷雲端流量。Qwen3Guard guardrail 已整個移除，「不得把它加到雲端路徑」那條規則（`.claude/rules/guardrail.md`）與它的測試也跟著移除。供應商原生過濾（下面的方向）仍未做，可以並用。
- **分兩步**：Azure 的內容篩選政策在 Azure 端設定就生效，不必改 gateway，可以先做；Bedrock Guardrails 要在請求裡帶 `guardrailConfig`，以及把兩邊的篩選結果記進 Langfuse 與週報，才需要改程式。

- **決定（2026-11-14）**：用供應商原生過濾（Azure 內容篩選、Bedrock Guardrails），不把 Qwen3Guard 加到雲端路徑，規則維持不變。
- **現況（2026-11-14）**：`.claude/rules/guardrail.md`（已移除）明定 guardrail **只**篩檢地端流量，不得加到 Azure / Bedrock 路徑（`test_cloud_traffic_is_not_screened`）。
- **方向**：優先用供應商原生的過濾，而不是把 Qwen3Guard 搬過去：Azure OpenAI 的內容篩選（content filtering）政策、Bedrock Guardrails（Converse 的 `guardrailConfig`）。gateway 端要做的是：設定哪些部署套用哪個政策、把供應商回傳的篩選結果記進 Langfuse 與週報、被擋時回給 client 一致的錯誤格式。如果決定要自己篩檢雲端流量，就要修改那條規則與測試。

### GRD-4　間接 prompt injection — 等待（GPU 與人力） · 未開始

- **決定（2026-11-14）**：先靠 client 端：實際的防護在 Claude Code 的權限設定，用 client rules 確保使用者開啟；在 CMP-1 對照表與 AUD-3 寫明 gateway 目前不偵測這一項。gateway 端的偵測模型往後放（需要 GPU，agent loop 請求量大）。
- **更新（2026-12-14）**：Guardrails 的輸入範圍會讀 tool result 與圖片，但 DLP 組的內建類別看的是資料外洩，Conduct 組的 `jailbreak` 看的是使用者自己的要求（預設把 tool result 當成材料，不當成使用者的行為）；Qwen3Guard 的 Jailbreak 類別已隨 guardrail 移除。要偵測 tool result 裡的注入指令，可以在 Conduct 組加一個類別並在政策裡寫明 tool result 也要看（由一般的裁判模型判斷），或照下面的方向用專用模型。
- **現況（2026-11-14）**：最新一輪是 tool result 時判定為 `skipped`（Claude Code 的 agent loop 大多是這種）；tool result、文件、圖片、system prompt 都不送 guard。也就是說，從網頁、檔案、工具輸出進來的注入指令（間接 prompt injection，OWASP LLM01）完全沒有偵測。
- **方向**：
  - 用專門的 prompt injection 分類模型（小型 classifier，延遲比一般的 LLM 裁判低）篩檢 tool result 與文件內容，先 `monitor`。
  - Agent loop 的請求量大、tool result 長：只看新加入的那一輪、限制長度、取樣，並在週報看命中率與延遲再決定是否擴大。
  - 誠實寫明限制：gateway 能偵測，但實際的防護（不讓模型照著注入指令執行工具）在 client 端（Claude Code 的權限設定）。可以和 client rules 結合，提醒使用者開啟對應設定。

### GRD-5　輸出內容檢查 — 等待（GPU 與人力） · 進行中（程式已完成，待開啟）

- **更新（2026-12-14）**：Guardrails 的 `output_cloud` / `output_local` 範圍檢查模型的回覆文字與 tool call（`data_exfiltration`、`dangerous_command` 類別）。`monitor` 在背景判定，Langfuse generation 等判定完成；`block` 對非 streaming 請求以 400 取代回覆；streaming 有三種：`live`（預設：邊送邊判定，每 `stream_every` 個 chunk（預設 40）把**到目前為止的全部內容**送給裁判一次，一判定違規就在下一個事件截斷並送出錯誤事件；tool call 的最後一個事件與回覆的結尾會等到涵蓋它的判定）、`after`（照常送出、結束後判定，只能標記）或 `hold`（整段扣住、判定後才放行或送出錯誤事件，client 要等模型全部產生完才看到第一個字）。「中途截斷」已做（owner 的要求，2026-12-14）：截斷前已送出的內容收不回來；截斷時模型還在產生的請求，上游串流會立刻被關閉、不計費（和 client 中途離開的串流一樣），由 Guardrails 自己在 Langfuse 留一筆紀錄；在結尾（tool call 的最後一個事件、回覆的結尾）才截斷的，模型已經產生完，照常計費。
- **現況（2026-11-14）**：只檢查 prompt，不檢查模型輸出。
- **方向**：`monitor` 模式在回應結束後於背景判定完整輸出（和現有的 `PendingVerdict` 機制同一套，Langfuse generation 等判定完成再送出）；`block` 模式只在非 streaming 請求可行；streaming 已送到 client 的內容收不回來，只能中途截斷，要另外設計並先評估對 client（Claude Code 的重試行為）的影響。

### GRD-6　公司自訂內容政策 — 等待（GPU 與人力） · 進行中（政策文字已可編輯；關鍵字清單未做）

- **更新（2026-12-14）**：Guardrails 卡片上每個範圍有自己的政策文字，類別（名稱、說明、各範圍的規則）也可以新增修改；儲存進稽核紀錄，政策文字本身不寫進稽核紀錄與 log（只記「改了哪一段」）。下面方向裡的關鍵字 / regex 清單、依帳號群組限制主題沒有做（Guardrails 只有「全部 / 只有使用者 / 只有服務帳號」與豁免名單）。
- **現況（2026-11-14）**：Qwen3Guard（已移除）的安全政策是固定的，只能調整 gateway 如何對判定結果採取動作。
- **方向**：admin 可維護的關鍵字 / regex 清單（例如機密專案代號、客戶名稱），以及依帳號群組限制的主題；命中動作同 GRD-1。注意 `.claude/rules/client-rules.md` 對 client rules 的原則（判斷邏輯在程式、不在 admin 輸入）不適用於這裡，但清單本身可能就是機密（專案代號、客戶名稱），它的變更要進稽核紀錄，而且不能把清單內容寫進 log。

### GRD-7　從 monitor 切到 block 的條件 — 階段 1 · 未開始

- **方向**：訂出切換條件（例如連續 4 週誤判率低於某值，以 Guardrails 週報與人工抽樣判斷），先對部分範圍（如 `input_cloud`）、部分類別（如 `credentials`）或部分帳號群組啟用 block；建立申訴流程（使用者被擋時可以回報誤判）。屬於治理決定，程式只需要依類別、依帳號群組設定（大多已支援）。

### GRD-8　內容檢查失敗時的處置 — 階段 1 · 已決定（待寫入 AUD-3）

- **決定（2026-11-14）**：維持 fail-open（方向 a），寫成風險接受放進 AUD-3，理由是可用性優先；以週報的「guard 沒在判定 ≥ 5%」監控。不改程式、不改規則。
- **更新（2026-12-14）**：Qwen3Guard guardrail 已移除，上面的決定現在是 Guardrails 各範圍的預設值（`on_failure = open`）。方向 (b) 由 Guardrails 提供：每個範圍自己的 `on_failure`（`open` 預設 / `closed`），例如只有「輸入 → 雲端」fail-closed。裁判的回覆讀不懂（`parse_error`）和逾時一樣算沒有判定：不從文字猜結果、不重問，紀錄原因而不是回覆內容；回覆在 `max_tokens` 被截斷但判定已經寫完的仍然算數。設成 `closed` 而裁判模型沒有 HA 時，裁判一停、那段流量就停：開啟前先寫進 AUD-3。週報的提醒改成「沒有判定的檢查 ≥ 5%」。
- **現況（2026-11-14）**：guardrail 在 `block` 模式也 fail open（逾時、錯誤、無法解析都放行），這是 `.claude/rules/guardrail.md` 的規則（規則檔與 guardrail 已移除）。Guard 模型當時也沒有 HA；Guardrails 的裁判模型現在也沒有。
- **方向**：(a) 維持 fail-open，寫進風險登錄表（AUD-3）作為風險接受，並監控 fail-open 的比例（週報已有「guard 沒在判定 ≥ 5%」的提醒）；(b) 或為特定類別 / 特定後端（例如雲端 + PII）提供 fail-closed 選項，需修改規則與測試。Guard 模型本身多台部署併入 HA 主題。

---

## 主題：離線與批次工作

**目標**：大量、不趕時間的工作（文件批次處理、整批重算 embedding、模型評測、資料標註；未來的 data pipeline）用得到閒置的地端 GPU，而且不擠到白天的互動使用者。

**已經具備的部分**：service account 建立時就不受併發上限限制（`users.concurrency_waived`）；離峰時段（`concurrency_offpeak_*`）會放寬地端的併發上限；vLLM 本來就把同時進來的請求合併處理，所以一個 pipeline 用 service account、自己排在晚上、開 20 ~ 30 個並行連線打 `/v1/chat/completions` 或 `/v1/embeddings`，今天就能跑，吞吐量和任何 batch API 相同。`GET /v1/status` 有每個模型的 `running` / `waiting`，pipeline 可以據此自己退讓。

### BAT-1　背景優先權 — 不做（2026-12-01）

- **決定（2026-12-01）**：不做。pipeline 用 service account、自己排在離峰時段跑就夠了。下面的內容留作日後參考。
- **現況**：互動請求和 pipeline 的請求在 vLLM 裡先到先服務。pipeline 白天跑就會和人搶；只能靠它自己排在晚上。
- **方向**：vLLM 有優先權排程：server 以 `--scheduling-policy priority` 啟動後，請求可以帶 `priority`（預設 0，數字小的先處理，同數字先到先處理）。admin 把某個 service account 標為「背景」，gateway 就在轉送它的地端請求時帶上較低的優先權（較大的數字），互動請求會排到它前面。不存 prompt、不加資料表、對 client 是普通的 API 呼叫。
- **動工前要確認**：(1) 正式環境的 vLLM 版本支援，而且願意以該參數重啟；(2) server **沒有**以該參數啟動時，帶非 0 的 `priority` 會被拒絕而不是忽略（vLLM 文件的說法），所以這必須是每個模型在設定裡宣告的開關（放進 `_LOCAL_ROUTING_KEYS`），沒宣告的模型一律不帶；(3) 只對 chat / responses 有意義還是 embeddings 也適用，要對著實際版本試；(4) 優先權只影響排隊順序，已經在跑的請求不會被搶佔，長輸出的背景請求仍然佔著位置。
- **要遵守的規則**：開關是 admin 的明確設定（`enabled=on|off`），只給 service account，算進 *Special access*（`.claude/rules/ip-allowlist.md` *IP allowlist* 最後一條）；不得依 client 送來的任何字串決定優先權。

### BAT-2　Batch API（`/v1/files` + `/v1/batches`） — 等待 · 未開始

- **決定（2026-12-01）**：先不做。只有一、兩個 pipeline 時，它比「service account + 晚上自己跑」多出來的只有：gateway 決定何時跑、多個 pipeline 之間的公平排隊、佇列的可見度；代價是一個新的子系統，而且 gateway 會第一次把 prompt 存進資料庫。
- **觸發條件**（任一成立再做）：三個以上的團隊在跑離線工作並開始互相搶；單一工作大到要跑好幾天；client 無法長時間保持連線。
- **vLLM 沒有線上的 batch 端點**：只有離線工具 `python -m vllm.entrypoints.openai.run_batch`（自己載入模型，不能放在 gateway 後面）。排隊、等離峰、存結果都要 gateway 自己做。
- **已經想過的設計**（動工時從這裡開始，不是定案）：
  - 介面：OpenAI 相容。`POST /v1/files` 上傳 JSONL（一行一個請求），`POST /v1/batches` 立刻回傳 id，之後輪詢，結果是一個 output file。需要 files 是因為輸入可能有幾萬行，而結果要幾小時後才有，連線不可能開著等。OpenAI SDK 與 LangChain 可直接使用，同一份 JSONL 也能餵給 `run_batch`。簡化版（請求放在 body 的陣列裡）少一張表與五個端點，但格式是自訂的。
  - 範圍：只接受地端（vLLM）模型，`/v1/chat/completions` 與 `/v1/embeddings`；建立時就拒絕雲端模型、不存在的模型、`stream: true`。batch 以建立它的 key 的帳號執行，這些路由拒絕 `X-On-Behalf-Of`。
  - 何時跑：`.env` 的模式 `off`（預設）/ `offpeak`（沿用併發上限的離峰時段）/ `always`；任何模式下，server 的 vLLM 等待佇列到門檻就不再送新的行，互動使用者優先。一個 `scheduler.Job` 認領並執行，全站並行數有上限。
  - 計費：每一行照正常價格記在帳號上、計入每日上限，`usage_logs.endpoint` 記為 `/v1/batches` 以便報表區分（`billing` 以 contextvar 標記，比照 overflow 的標記）。每日上限用完時 batch 暫停，過了午夜（Asia/Taipei）繼續。chat 的行照地端流量經過 Guardrails（`input_local` / `output_local`）。
  - 消化不完時：依**帳號**輪流取件（不是依 batch），一個人丟五萬筆不會擋住別人的一百筆；收件管制四層，都在建立時檢查：單一行（1 MB、embedding 每行 256 筆 input）、單一 batch（50,000 行、100 MB）、帳號（進行中 20 個 batch、待處理 100,000 行、存放 2 GB）、全站（待處理 500,000 行），超過回 429 / 413，寧可拒收也不要收下來放到過期；`completion_window` 預設 24 小時、最長 168 小時，期限內沒跑到的行標為 expired，client 只重送那些。admin 要有一張佇列卡片：待處理行數與帳號分布、昨晚消化量、照最近的吞吐量要幾個晚上清完。
  - 回覆太大：chat 的輸出受模型上限限制；會變大的是 embedding（4096 維的向量寫成 JSON 約 80 KB），所以限制每行的 input 筆數並建議 `encoding_format: "base64"`，不做「回來太大就丟掉」（GPU 已經跑完、錢也算了）。結果檔以串流下載，每次從資料庫讀幾百行就放掉連線（AGENTS.md：不在 stream 期間持有 DB 連線）。
  - 保存：這是 gateway 第一次存 prompt，所以時間要最短：請求內容在該行跑完就清掉，輸入檔在 batch 結束時刪除，結果保存 7 天，batch 本身的紀錄（不含內容）90 天，用量照 `usage_logs`。使用者可以提早刪除；`delete_user` 要一併清掉；`backup-db.sh` 要排除 batch 內容的資料，否則 7 天的期限會被保存數月的備份架空（代價：還原後進行中的 batch 要重送）；搬遷演練的 bundle 同理。要寫進 CMP-6 的資料保存期限表。
- **⚠ 牽動規則**：`/v1` 目前是兩個 router（模型 API、帳號端點），batch 的路由屬於模型 API；新表要進 `delete_user`、ontology 與 `docs/endpoints.md`；nginx 範例要為上傳加大 body 上限。

---

## 主題：MCP gateway

**目標**：同仁的 MCP client（Claude Code、Claude Desktop、自己寫的聊天網頁）只連 gateway 的一個端點；gateway 依這個人在 Keycloak 的角色決定他用得到哪些下游 MCP（資料來源），並讓下游知道他是誰、套用自己的資料權限。gateway 只做導流和管控。

設定步驟、流程圖、決策紀錄、分階段步驟與通過條件在 **[mcp-gateway/](mcp-gateway/README.md)**（一個資料夾，依讀者分成幾份）。

### MCP-1　MCP gateway — 階段 3 · 進行中

- **現況**：端點與下游的轉發都有程式了，預設關閉（`MCP_GATEWAY_ENABLED`，而且登入要已經是 Keycloak）。`POST /mcp` 只收 Keycloak 發給 gateway 自己那個 client（`llm_gateway`，網頁登入用的同一個；MCP 沒有自己的 client）的 access token，而且這個人要有 gateway 的 `read` 角色（和 dashboard 同一個條件；沒有就 403、不建帳號），回應 MCP 的 `initialize` / `tools/list` / `tools/call`；client 看到的是三個 meta-tool（`gateway__search_tools` 找工具、`gateway__list_sources` 列資料來源、`gateway__call_tool` 呼叫），後面有 gateway 自己這個資料來源，裡面是兩個診斷工具（`gateway__whoami`、`gateway__exchange_check`），用來從真的 client 驗證 Keycloak 的設定，以及模型會不會自己「先找、再呼叫」；以及管理者登記的下游（`CONFIG_DIR` 的 `mcp_servers.toml`，手動編輯、改了不用重啟；沒有這個檔案就是沒有下游）。下游一個一個接：先以 `enabled = false` 登記，用 `scripts/mcp_preflight.py --token 檔案 --source <代號>` 檢查到它的工具清單為止（不呼叫工具），再打開；Admin → *Status* → *MCP data sources* 每個下游一顆燈。呼叫下游時帶的是 Keycloak 換發的 token、參數原樣、結果原樣；逾時不重送，失敗回工具錯誤，連續失敗的下游暫停 30 秒。程式：`app/routers/mcp_api.py`、`app/services/mcp_gateway.py`、`mcp_servers.py`、`mcp_downstream.py`；行為說明在 [architecture.md](architecture.md#mcp-gateway-appservicesmcp_gatewaypy)。
- **缺口**：整條路**還沒有對正式的 realm、真的 MCP client 與真的下游驗證過**（正式 realm 的 client 與 scope 還沒建；問角色與換 token 在拋棄式的 Keycloak 26.8.2 上試過）；逾時、並行、暫停的數字是程式裡的常數，沒有用真的下游量過。登記表可以在管理頁的 *MCP servers* 卡片編輯與測試連線（admin 的 *MCP gateway* 面板，`/admin/mcp`，和 LLM gateway 的 `/admin` 分開；測試用按下去那位管理者自己的登入，不呼叫任何工具）。呼叫紀錄（現在只有 log）、指標、每人的限流都還沒有。下游回 event stream 時當成失敗（契約要求一個請求回一個 JSON）。
- **方向**：[mcp-gateway/design.md](mcp-gateway/design.md#分階段執行) 的五個階段。0：Keycloak 設定與驗證（不寫程式，只用管理介面和 `curl`）→ 1：gateway 最小端點（程式已完成，待部署驗證）→ 2：第一個下游（程式已完成，待接上真的下游驗證）→ 3：管理與稽核 → 4：擴大。每個階段有通過條件，沒過不進下一個。
- **決定（2026-12-06）**：使用者用 Keycloak token（不用 API key）；Keycloak 是授權伺服器，gateway 只驗證；所有 MCP client 共用一個預先建立的公開 client；權限沿用各應用程式既有的 Keycloak client role（由 gateway 用一次不帶 audience 的 token exchange 向 Keycloak 問，不從使用者的 token 讀）；gateway 向 Keycloak 換一張給該應用程式的 token（RFC 8693）再轉給下游，使用者的 token 不轉；下游是各自獨立的 process；`X-On-Behalf-Of` 只用在模型 API；下游的工具不直接列給 client，而是由 gateway 的「找工具」和「呼叫工具」兩個 meta-tool 提供（資料來源會很多，client 看到的工具數不能跟著變多）；能用 MCP 的人和能用 gateway 的人一致（要有網頁登入 client 的 `read`）。各項的理由與被否決的做法見[決策紀錄](mcp-gateway/design.md#決策紀錄)。
- **下一步**：階段 0（[mcp-gateway/keycloak.md](mcp-gateway/keycloak.md#逐步設定與驗證) 有逐步指令與九項檢查），再照 [mcp-gateway/setup.md](mcp-gateway/setup.md#開啟與驗證) 開啟 gateway 這一端，然後照[把下游接上來](mcp-gateway/setup.md#把下游接上來) 接第一個下游、走階段 2 的通過條件。另有十三個待回答的問題（[未決問題](mcp-gateway/design.md#未決問題)），第一個是各應用程式驗證 token 時看的是 `aud` 還是 `azp`。
- **⚠ 牽動規則**：多了一個收 Keycloak token 的入口（收的是網頁登入的同一種 token）、一個不經過 `get_current_user` / `get_account_user` 的 API 路由（不查 IP 白名單、不計入錯誤 key 的鎖定）。已寫進 `.claude/rules/mcp-gateway.md` 的 *MCP gateway* 一節；對照表在[牽動規則](mcp-gateway/design.md#牽動規則)。

---

## 主題：共用 Linux server 上的 Claude Code（以 project 為單位）

**目標**：多人用 ssh 登入同一台 Linux server 跑 Claude Code 時，每個人的狀態（對話、記憶、暫存）放在所屬 project 的目錄 `/proj/<project code>` 底下而不是 `$HOME`，彼此看不到對方的對話，gateway 看得出每個請求屬於哪個 project。

完整的設計、流程圖、決策紀錄、實測結果與測試清單在 **[design/shared-server-projects.md](design/shared-server-projects.md)**。

### PRJ-1　server 端：wrapper、managed settings、project 目錄 — 階段 1 · 未開始

- **現況**：只有設計。gateway 這邊不需要任何改動就能上線；歸戶仍然只到人。
- **缺口**：wrapper（從路徑認出 project、設 `CLAUDE_CONFIG_DIR`、帶 `X-Project`）、`cc` 指令、建立 project 的腳本、managed settings 都還沒寫；每個人的資源上限、閒置 session 的掃描與回收也還沒有（設計檔第 12 節）；gateway 給個人的 client rule 修補腳本在這種 server 上沒有作用（那裡不讀 `~/.claude/settings.json`），要改由 managed settings 一次修掉。
- **方向**：設計檔第 4 ~ 7 節；先在測試機照第 13 節的清單驗證（殘留寫入、header 優先序、ACL、資源上限與閒置回收），再讓一個真的 project 試用。
- **決定（2026-12-07）**：project 由路徑決定（`/proj/<code>`）；每人一個狀態目錄，在 `/proj/<code>/.claude/users/<user>/`，歸本人所有，可以自己加 skill、plugin；project 這一層的 `.claude/` 只有 root 與 lead 能寫；入口是 wrapper；要帶 `X-Project`；對話預設只有本人看得到，分享要明確做；Claude 在 project 以外可讀、不可寫；先寫設計，約兩個月後測試時再實作。
- **防護**：設計檔開頭列了十一層（檔案權限、wrapper、個人狀態目錄、Claude Code 的鎖定、gateway 認人、gateway 認 project 與成員、只走地端模型、內容檢查（原為 guardrail，現在是 Guardrails）、Git review、紀錄、資源上限），各自擋什麼、今天有沒有。
- **下一步**：設計檔第 14 節的未決問題，前幾個是 project 的成員誰是來源（gateway 的名單、Unix group 還是 Keycloak）、名單讀不到時放行還是拒絕。

### PRJ-2　gateway 讀 `X-Project`：Langfuse 標籤 — 階段 2 · 未開始

- **現況**：gateway 不讀 `X-Project`；Langfuse 的紀錄只有帳號，看不出 project。session 已經對得起來（2026-12-30，從這一項拆出來先做）：沒有 `x-session-id` 時改讀 Claude Code 的 `x-claude-code-session-id`，值就是對話檔的檔名。
- **方向**：把 `X-Project`（限制成短代號）送到 Langfuse 當 tag。只動觀測，不碰計費。可以依 project 篩選請求與 Guardrails 判定。
- **⚠ 牽動規則**：目前 client 自己的標籤（`X-Gateway-Tags`）只從代表使用者的 service account 讀；這裡要從個人的 key 讀一個。project 永遠不能是 Prometheus 的 label。

### PRJ-3　用量依 project 歸戶 — 階段 3 · 未開始

- **現況**：`usage_logs` 與 `usage_daily` 沒有 project；報表只到人與部門。
- **方向**：加一個 project 維度（做法同 `via_user_id`），admin 報表與匯出依 project。另外登記這台 server 的位址、核准的 project 與各自的成員：從那裡來的請求必須帶核准名單上的 `X-Project`、帳號是那個 project 的成員才放行，而且只由地端模型處理，不送 Azure / AWS、不溢流（**2026-12-07 決定要做**；設計檔 8.2、8.4、10.5 的階段 3，不依賴報表；「只走地端」只需要登記位址，要在 server 正式開放前做好）。內容檢查之後改成擋（`block`；guardrail 已移除，現在指 Guardrails 的 `input_local` 範圍），時間未定。project 預算、綁定 project 的憑證是再之後的事（設計檔 10.5 的階段 4）。
- **和 BIL-1 的關係**：project 的費用和成本中心是同一個維度還是兩個，還沒決定（設計檔第 14 節第 16 題）。
- **⚠ 牽動規則**：`usage_daily` 的鍵與 `aggregate` 的維度；依 client 送來的值拒絕請求會是第一個例外，範圍只限登記的位址；依來源位址隱藏雲端模型是新的一種過濾（設計檔第 14 節）。

---

## 已完成

（尚無）
