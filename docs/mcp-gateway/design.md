# 設計與決策

[← MCP Gateway 文件](README.md)

給維護 gateway 的人：為什麼這樣設計、內部怎麼分工、還有哪些沒做。設計會變；變的時候改這裡。

## 目標與非目標

**目標（beta）**

- 所有 MCP client 連同一個端點，不必每個人自己找、自己裝各個 MCP。
- 只有具備權限的人找得到某個下游的工具，也只有他們的呼叫會被轉過去。
- 下游（資料來源）會變得很多：client 看到的工具數量不能跟著變多。
- 下游知道呼叫者是誰（可驗證，不是 gateway 口頭說的），自己決定他能查哪些資料。
- gateway 與下游之間是一個標準的認證協定，不是自己發明的 header。
- 使用者端越簡單越好；複雜度留在 gateway 和 Keycloak。

**非目標（beta 不做）**

| 不做 | 為什麼 / 什麼時候再看 |
|---|---|
| 用 API key 連 MCP | key 沒有期限，而 MCP 開的是「這個人在別的系統能看的資料」。見[決策 D2](#決策紀錄) |
| gateway 自己當 OAuth 授權伺服器 | 能做，但等於自己維護一套登入。有外部軟體連不上 Keycloak 時再評估（決策 D3） |
| 動態註冊 client（DCR） | Keycloak 預設等於關閉，打開要處理信任來源與清理。先用預先建立的 client（決策 D5） |
| 把每個下游的工具直接列給 client（攤平） | 資料來源會很多，全部列出會佔滿模型的 context、也讓模型選錯。改用 meta-tool（決策 D14） |
| 語意搜尋（embedding） | 先用關鍵字比對。找不準時再接 gateway 自己的 embedding 模型（[Q11](#未決問題)） |
| 本機（stdio）的 MCP | 下游全部是 remote MCP |
| resources、prompts、sampling、伺服器主動推送（SSE） | 先只做 tools，而且無狀態 |
| 計費、額度 | MCP 呼叫不經過模型，不計費。之後要限流再加（階段 3） |
| 沒有人在場的程式（排程、`claude -p`） | 它們跑不了瀏覽器登入。之後用 service account 的 client credentials 另外設計 |

## 決策紀錄

討論過程中每個岔路選了哪一邊、為什麼。**之後要改其中一項，先回來看當初否決另一邊的理由還成不成立。**

| # | 問題 | 決定 | 否決的做法 | 理由 |
|---|---|---|---|---|
| D1 | 使用者面對幾個 MCP？ | **一個**：gateway 的 `/mcp`。下游的工具怎麼給 client 見 D14 | 每個人自己挑下游、各自設定 | 設定一次；權限與紀錄集中 |
| D2 | 使用者用什麼驗證？ | **Keycloak access token** | gateway 的 API key | 已全面轉 Keycloak；token 短效、帶角色、離職即失效；key 沒期限，外洩就等於那個人在所有下游的資料 |
| D3 | 誰是授權伺服器？ | **A：Keycloak**。gateway 只驗證 token（resource server） | B：gateway 包一層，自己當授權伺服器再轉給 Keycloak | A 是標準做法、gateway 不保管任何登入狀態；B 多一套要維護的登入與 token。B 只在「client 連不到 Keycloak」時才有價值 |
| D4 | 一個 client 一個 client id？ | **所有裝在使用者電腦上的工具共用一個**公開 client `llm_gateway_tools` | Claude Code、Claude Desktop 各一個 | 使用者兩邊的設定一樣；client id 只代表「哪一類程式」，不代表人。loopback 轉址 Keycloak 不比對 port，所以共用可行。名字照用途取：它是「工具登入 gateway 用的」那一筆登記，不是 MCP 專用：它發的 token 是給 `llm_gateway` 的，gateway 每個收 token 的入口都收 |
| D5 | client 怎麼註冊？ | **預先建立**，把 client id 寫在設定裡發給使用者 | 動態註冊（DCR）；CIMD | Keycloak 的匿名 DCR 預設不可用（要設信任來源、有 200 個上限、強制同意畫面、不會自動清理）；CIMD 是實驗功能 |
| D6 | MCP 要不要自己的 Keycloak client？ | **不要。gateway 只有一個 client：`llm_gateway`**。token 1 的 `aud` 是 `llm_gateway`，換 token 的也是 `llm_gateway`（用它的密鑰）。公開 client `llm_gateway_tools`（D4）仍然要有：它是裝在使用者電腦上的程式用來登入的那一筆，那些程式拿不了 `llm_gateway` 的密鑰 | 另開一個機密 client 代表 MCP 這個資源，token 1 的 `aud` 只寫它 | owner 的決定：拿到 gateway 的 access token 就代表這個人登入了 gateway，不必再分「MCP 的 token」和「網頁登入的 token」；少一個 client、少一把密鑰、少一個設定。代價要知道：留在使用者電腦上的 token 1 也能讀他自己的帳號端點、在 `POST /auth/api-key` 換出他的 API key、在站台開了 API token 時呼叫模型（[安全考量](#安全考量)）；靠的是 token 短效 |
| D7 | 權限定義在哪裡？ | **沿用各應用程式在 Keycloak 既有的 client role，由 gateway 向 Keycloak 問**：用一次不帶 `audience` 的 token exchange，讀換到的 token 的 `resource_access`，有 `app-a` 的角色就找得到、叫得動 App A 的工具。角色每人每個 worker 記 60 秒；那張 token 讀完就丟 | (a) gateway 自己一張「誰能用哪個 MCP」的表；(b) 從 token 1 讀應用程式的角色；(c) 每個下游各換一次、看換不換得到 | 不必維護第二份權限；應用程式的管理者照原本的方式給角色，新增下游不必動 `llm-gateway-access` scope，角色一改 60 秒內生效。(b) 每接一個下游就要改 client scope，角色到下一次續期才更新；(c) N 個下游要換 N 次，沒有角色的每一個都在 Keycloak 留下一筆錯誤事件。代價：`llm_gateway` 要 Full scope allowed On；下游的搜尋和呼叫依賴 Keycloak 回答，問不到時說「無法確認」，不當成沒有角色 |
| D8 | gateway 怎麼向下游證明「這是誰」？ | **Keycloak token exchange（RFC 8693）**：換一張 `aud` = 該應用程式的 token | (a) 把使用者的 token 原樣轉過去；(b) gateway 自己簽一張 JWT；(c) `X-On-Behalf-Of` 之類的 header | (a) 是 MCP 規格明文禁止的 token passthrough；(b) 下游得多信任一把 gateway 的金鑰，而它們本來就在驗 Keycloak 的 token；(c) 只是 gateway 的一句話，無法驗證 |
| D9 | 下游的 MCP 放哪裡？ | **各自獨立的 process**，gateway 只導流和管控 | 掛在 gateway 的 process 裡 | 各團隊自己部署、自己掛掉不影響別人；gateway 不載入別人的程式 |
| D10 | 程式放哪裡？ | **同一個 gateway process**，自己的 router、自己的 nginx location，預設關閉 | 另開一個服務 | beta 階段共用帳號、登入檢查、部署；之後流量大再拆 |
| D11 | `X-On-Behalf-Of` 用在 MCP 嗎？ | **不用**。它只給模型 API | 讓網頁後端用 service account key + header 連 MCP | 那個 header 是「應用程式說這是誰」，適合記帳，不適合開資料。網頁後端改帶使用者自己的 Keycloak token |
| D12 | 有狀態還是無狀態？ | **無狀態**：每個 POST 一個 JSON 回應，不發 session id | 有 session、SSE 串流 | gateway 多個 worker，session 需要黏著路由。代價見[下游 MCP 的契約](downstream.md) |
| D13 | 誰能用 MCP？ | **和 gateway 一致**：要有網頁登入 client（`llm_gateway`）的 `read` 角色（`admin` 也算），從 token 1 讀；沒有就 403，不建帳號 | 只要 token 有效就進得來，能看到什麼由各應用程式的角色決定 | MCP 是 gateway 的一個入口，不該是繞過 gateway 使用權限的路；沒有權限的人也不會因為連過一次就在 Users 表多一個帳號。代價：`llm-gateway-access` scope 要多帶 `llm_gateway` 的角色（[Keycloak 的設定](keycloak.md)） |
| D14 | 下游的工具怎麼給 client？ | **meta-tool**：client 只看得到 gateway 自己的固定幾個工具，`gateway__search_tools`（找）和 `gateway__call_tool`（呼叫）。下游的工具仍然叫 `<server>__<tool>`，但只出現在搜尋結果和 `call_tool` 的參數裡 | 攤平：把有權限的下游工具全部列在 `tools/list`；依賴 client 自己的延後載入（有些 client 有，例如 Claude Code，但自己寫的網頁和外面的軟體不一定有） | 資料來源會變得非常多，攤平會讓每個對話一開始就帶著幾百個工具的說明。代價要知道：每次使用多一輪（先找再叫）；client 不再替模型檢查參數格式，填錯要靠下游回錯誤；client 的權限提示只看得到「呼叫 gateway」，分不出是哪個工具（[Q12](#未決問題)）；找不找得到取決於搜尋的品質與下游的說明文字 |
| D15 | 下游登記表放哪裡？ | **自己的檔案 `mcp_servers.toml`**，放在 `CONFIG_DIR`（和 `config.toml` 同一個目錄），讀寫方式照 `client_settings.json` | `config.toml` 的 `[mcp_servers.*]` 區段 | `config.toml` 一存檔就重建模型區段、重載全部的路由和定價；beta 的 MCP 改一個下游的說明，不該碰得到模型請求。獨立檔案可以照現成的做法：檔案變了各 worker 自己重讀、檔案壞了沿用上一份正確的內容。Models 頁是整份載入再整份存回的編輯器，不必為不相干的區段改它。容器掛的是整個目錄，compose 不用動。登記表裡沒有密鑰，用不到 `config.toml` 的密鑰遮蔽 |
| D16 | 資料來源那一行說明誰寫？ | **預設用下游自己回報的，管理者可覆寫**：名稱取下游 `initialize` 回的 `serverInfo.title`（沒有就用 `name`），說明取它的 `instructions`（截到固定長度）；登記表有填 `title` / `description` 時用登記表的 | 只由管理者寫、必填 | 登記一個下游只要位址和 Keycloak client id；說明不會和下游實際的內容脫節。工具自己的說明本來就來自下游的 `tools/list`，信任程度相同。代價：這一行是每個有角色的人一列來源就送給模型的（不像工具說明要搜尋到才出現），而且 gateway 還沒連過那個下游時拿不到它，所以要截長度、管理者要看得到實際送出的文字，沒抓到之前只有代號（見[下游登記表](downstream.md#下游登記表)） |

## Gateway 內部

```mermaid
flowchart TB
    nginx["nginx<br/>location = /mcp<br/>location ^~ /.well-known/oauth-protected-resource"]

    subgraph gwp["gateway process"]
        direction TB
        health["health_api<br/>GET /.well-known/oauth-protected-resource[/mcp]<br/>（不需憑證）"]
        router["mcp_api<br/>get_mcp_caller：驗 token、找帳號<br/>POST /mcp"]
        kcmod["keycloak.decode_for<br/>（和網頁登入共用驗簽）"]
        sync["auth._sync_user<br/>（唯一建立帳號的地方）"]
        svc["mcp_gateway<br/>handle：initialize / ping / tools/list / tools/call<br/>meta-tool：找工具、列來源、呼叫工具<br/>exchange：token 1 換 token 2<br/>診斷工具（第一個資料來源）"]

        reg["mcp_servers<br/>下游登記：mcp_servers.toml [servers.*]"]
        cache["mcp_downstream 的記憶（每個 worker）<br/>工具目錄：每個下游<br/>token 2：每人 × 每個下游<br/>（每人的角色在 mcp_gateway，60 秒）<br/>每個下游的並行數與暫停"]
        fwd["mcp_downstream<br/>自己的 httpx client → 下游"]
        aud["稽核 / 指標"]
    end

    kc[("Keycloak")]
    ds["下游 MCP"]

    nginx --> health
    nginx --> router
    router --> kcmod
    router --> sync
    router --> svc
    kcmod -.->|"讀簽章金鑰（有快取）"| kc
    svc -->|"token exchange"| kc
    svc --> reg
    svc --> cache
    svc --> fwd --> ds
    svc --> aud

    classDef planned stroke-dasharray:6 4
    class aud planned
```

實線是**現在已經在 repo 裡**的；虛線是階段 3。

### 已經有的（階段 1 與 2）

| 檔案 | 內容 |
|---|---|
| `app/routers/mcp_api.py` | `POST /mcp`、`get_mcp_caller`（驗證：token、gateway 的 `read` 角色、帳號） |
| `app/services/mcp_gateway.py` | 設定、MCP 訊息處理、三個 meta-tool（`gateway__search_tools`、`gateway__list_sources`、`gateway__call_tool`）、關鍵字搜尋、token exchange、兩個診斷工具；誰用得到哪個下游（`may_use`、`servers_for`），以及把下游的失敗轉成給模型看的工具錯誤。不認得 request 也不認得 router |
| `app/services/mcp_servers.py` | 下游登記表：讀 `CONFIG_DIR` 的 `mcp_servers.toml`、檢查每一筆、檔案變了就重讀、壞掉時沿用上一份；管理頁的寫入也在這裡（`put`、`set_enabled`、`remove`：從磁碟上的檔案出發，不合格的檔案不覆蓋）。只認得設定檔，不認得 Keycloak 也不認得下游 |
| `app/routers/admin/mcp_panel.py`、`app/templates/admin_mcp.html`、`_admin_mcp_servers.html` | Admin 的 *MCP gateway* 面板（`/admin/mcp`，和 LLM gateway 的 `/admin` 分開的一頁）：狀態燈與卡片、*MCP servers* 卡片：編輯登記表，以及一個下游的 *Test*（`mcp_gateway.try_source`：位址、按的人的角色、換 token、工具清單；不呼叫工具，位址只來自登記表） |
| `app/services/mcp_view.py`、`app/routers/dashboard/mcp.py` | 使用者 dashboard 的 *MCP* 分頁（beta）：怎麼連、能用哪些應用程式；負責人（`owners`）可以測試自己的下游 |
| `app/services/mcp_contract.py` | 卡片上的 *Check contract*：照 [downstream.md 的要求](downstream.md#要求) 逐條檢查一個下游，只讀不呼叫工具；看不到的列成要問應用程式團隊的事 |
| `app/services/mcp_downstream.py` | 對下游的一切：自己的 httpx client、`initialize` / `tools/list` / `tools/call` 三種請求、工具目錄與 token 2 的快取、每個下游的並行上限與暫停、每種失敗的種類。不認得 gateway 的帳號、request 或登入：換 token 的函式是呼叫的人交給它的 |
| `app/core/keycloak.py` | `decode_for(token, audience)`：和網頁登入的 `decode` 共用驗簽，也是同一條「發給誰」的規則（`_issued_for`）；差別只在回傳的內容較完整（`azp`、所有 audience、每個 client 的角色、到期時間） |
| `app/routers/health_api.py` | 兩條登入資訊路由（和其他不需憑證的路由放一起） |
| `tests/test_mcp_gateway.py` | 用真的 RS256 簽章測：誰進得來、誰進不來、協定、交換、不外洩 token |
| `tests/test_mcp_servers.py`、`tests/test_mcp_downstream.py` | 登記表的每一種寫錯；假的下游（httpx 的 mock transport，所以跑的是 gateway 真的 client 程式）：誰找得到誰的工具、送給下游的是什麼、token 1 絕不出現、每一種失敗回什麼、快取、並行上限與暫停 |
| `app/services/status_probe.py`、`system_status.py` | 背景的狀態檢查每 5 分鐘對每個登記的位址做一次不帶 token 的讀取；*MCP gateway* 面板的 *MCP data sources* 一個下游一列、一顆燈 |
| `app/services/mcp_preflight.py`、`scripts/mcp_preflight.py` | 設定檢查（只讀不寫；管理面板的 *Sign-in check* 只用其中的 `setup_for_panel` 與 `check_token`）：設定、realm、密鑰、Keycloak 上的 client、nginx、一張真的 token、換 token、登記表，以及用 `--source` 把一個登記的下游走到「拿到工具清單」為止（不呼叫工具）。判斷 token 放不放行、這個人用不用得到某個下游，用的是 gateway 自己的函式（`mcp_gateway.sign_in_refusal`、`may_use`），兩邊不會說不一樣的話 |
| `tests/test_mcp_preflight.py` | 每一項檢查的每一種結果；preflight 對一張 token 的判斷和 `POST /mcp` 的一致 |

設定在 [setup.md](setup.md#設定一覽)。

**資料來源有兩種**：gateway 自己（代號 `gateway`，裡面是兩個診斷工具，可用 `MCP_DIAGNOSTIC_TOOLS=false` 關掉），和登記表裡的下游。所以還沒接任何應用程式就能從真的 client 驗證「模型會不會先搜尋、再呼叫」。`sources_for` / `catalog_for` 兩個函式是唯一的接點：搜尋、列來源、呼叫都從它們取資料，權限篩選只有一處（`may_use`：登記的、開著的、這個人在該應用程式的 Keycloak client 有角色）。

搜尋：把問題拆成詞（英數照字，中文每兩個字一組），在工具的名稱、標題、說明和所屬資料來源的名稱、說明、關鍵字裡比對；工具自己的字比資料來源的字分數高。全在記憶體裡，不連資料庫；目錄已在快取時也不連下游。範圍永遠先用這個人的角色篩過。

下游登記表（`mcp_servers.toml`）的格式與讀取方式在 [downstream.md](downstream.md#下游登記表)。

**每個 worker 的記憶**（`mcp_downstream`；角色在 `mcp_gateway`），和 IP 白名單、overflow 的 snapshot 同一個模式，沒有表：

| 記憶 | key | 多久 | 失效 |
|---|---|---|---|
| 工具目錄（搜尋用） | 下游 | 10 分鐘；過期後下一次搜尋重抓，重抓失敗沿用舊的（30 秒後再試） | 登記的位址或 `audience` 改了就不再用；下游說沒有某個工具時標成過期 |
| 這個人在各應用程式的角色 | 帳號 | 60 秒；最多 2000 筆，同樣先清過期的、再丟最舊的 | 到時間重新問 Keycloak；問不到不記 |
| token 2 | 帳號 × 下游 | 到它過期前 30 秒；最多 2000 筆，滿了先清過期的、再丟最舊的 | 下游回 401 時丟掉、重換一次 |
| 每個下游的狀態 | 下游 | 同時進行的請求數（上限 8）、連續失敗次數（5 次暫停 30 秒）、上一次抓目錄與呼叫的結果種類 | worker 重啟 |

各 worker 各自抓目錄、各自計數：下游壞掉時每個 worker 各自發現、各自暫停。Status 頁上「這個 worker 看到的」是畫那一頁的 worker 的；所有 worker 一致的只有背景狀態檢查的結果（[安裝與設定](setup.md#把下游接上來)）。

**記錄**：每次工具呼叫一行 log（誰、經過哪個 client、哪個下游的哪個工具、成功與否、耗時、失敗的種類）。**不記參數與結果**：那是使用者的查詢內容與應用程式的資料。查詢的文字也不寫進 log。

### 還沒有的（階段 3 的方向，不是定案）

**工具呼叫的紀錄**：現在只有 log。要放哪裡（自己的表，或 `audit_log`）在階段 3 決定：`audit_log` 是「誰改了什麼」的紀錄，工具呼叫的量大得多，傾向自己一張表加保存期限。搜尋不逐筆記錄（只有計數）。

**使用者的 dashboard**：開啟 MCP gateway 之後多一個標著 beta 的 *MCP* 分頁，有連線指令和這個人能用的應用程式。登記表的 `owners` 是下游的負責人：他在這裡看得到自己的下游（關著的也看得到），用自己的登入按 *Test* 和 *Check contract*；不能改位址、不能開關，也不會因此得到工具的使用權。

**管理頁**：admin 分成兩個面板，LLM gateway 的（`/admin`）和 MCP gateway 的（`/admin/mcp`）；MCP gateway 管理者要看、要設定的都在後者。登記表在它的 *MCP servers* 卡片編輯（新增、修改、開關、移除，寫的是 `mcp_servers.toml`），每一筆有 *Test*：位址、按的人自己的角色、換 token、工具清單，不呼叫工具。Status 頁只顯示、不能改，也不主動去問任何下游。還沒有的是工具呼叫紀錄的查詢頁。

## 安全考量

| 風險 | 怎麼處理 |
|---|---|
| **token passthrough**：把使用者的 token 轉給下游 | 不轉。每個下游拿到的是 `aud` 只有它自己的 token 2 |
| **token 外洩**（token 1 留在使用者電腦上） | 短效（5 分鐘）；`llm_gateway_tools` 沒有密鑰可偷。**它不只能用在 `/mcp`**（[D6](#決策紀錄) 的代價）：它是發給 `llm_gateway` 的 token，所以在有效期內也能讀這個人自己的帳號端點、在 `POST /auth/api-key` 換出他的 API key（key 沒有期限，但那條路有 IP 白名單、鎖定和稽核紀錄），站台開了 API token 時還能呼叫模型。它打不開別人的資料，也打不開各應用程式（`aud` 沒有它們） |
| **`llm_gateway` 密鑰外洩** | 這把密鑰本來就在 oauth2-proxy 的設定裡；gateway 的 `.env` 多一份（`KEYCLOAK_CLIENT_SECRET`），演練用的環境複本會把它和 `MCP_*` 一起濾掉。拿到密鑰還需要一張有效的 token 1 才能換 token（它不能憑空指定使用者） |
| **下游分不出 token 2 和網頁登入的 token** | 兩者的 `azp` 都是 `llm_gateway`。`llm_gateway` 保留預設的 `roles` scope 時，瀏覽器登入拿到的 token 的 `aud` 也帶著這個人有角色的應用程式，拿去打 App A 會通過「`aud` 有我」的檢查。那張 token 在 oauth2-proxy 手上（加密的 cookie 或它的 session store），使用者自己拿不到；下游仍應從網路層只接受 gateway 的連線（[下游的契約](downstream.md#要求)第 6 點） |
| **沒有 gateway 使用權限的人經由 MCP 進來** | 和 dashboard 同一個條件：要有 `llm_gateway` 的 `read`。先檢查、後建帳號 |
| **API key 外洩** | 打不開 MCP：這個入口不收 key |
| **繞過 gateway 直接連下游** | 下游只接受 gateway 的連線（契約第 6 點）；token 1 的 `aud` 不含下游，直接拿去也會被拒 |
| **工具說明裡的 prompt injection**（tool poisoning） | 下游只能由管理者登記；工具說明上線前要看過；前綴讓模型分得出工具來自哪個下游。工具的說明只在搜尋結果裡出現。client 的 `tools/list` 與 `initialize` 裡只有 gateway 自己的文字；`gateway__list_sources` 有每個資料來源的一行（[D16](#決策紀錄)）：預設是下游回報的，所以它截到一行的量、只給有角色的人、管理者看得到實際送出的文字，覺得不妥就在登記表覆寫 |
| **一次同意就全部放行**：client 的權限提示只看得到 `gateway__call_tool` | 使用者按一次「永遠允許」，之後任何下游的任何工具都不再詢問。唯讀的資料查詢可以接受；有寫入型的工具時要分開（[Q12](#未決問題)） |
| **用搜尋打聽有哪些系統** | 搜尋、`list_sources`、說明文字的範圍都先用這個人的角色篩過；沒有權限的下游不會以任何形式出現；問不到角色時，存在與不存在的名稱得到同一句話 |
| **問角色用的那張 token** 每個應用程式都會收 | 只在 `mcp_gateway._held` 裡讀 `resource_access`，讀完就丟：不快取、不送出、不寫 log、不出現在回應裡（`test_the_token_that_every_application_takes_goes_nowhere`）。送給下游的永遠是只給那個下游的 token 2 |
| **工具結果裡的 prompt injection** | gateway 不檢查內容（Guardrails 只判斷模型 API 的請求與回覆，不看 MCP 的工具結果）。靠 client 的權限設定與下游的資料品質；之後視需要再評估 |
| **撞名 / 冒名**：兩個下游有同名工具 | 一律加前綴；`gateway__` 保留給 gateway 自己 |
| **SSRF**：讓 gateway 去連任意位址 | 下游位址只來自管理者的登記表（主機上的檔案），不來自請求；gateway 不跟下游回的轉址，所以下游也不能把它導到別處 |
| **confused deputy**（OAuth proxy 的經典問題） | gateway 不是 OAuth proxy：它不代 client 向 Keycloak 註冊、不轉送授權碼。同意與轉址檢查都是 Keycloak 自己做 |
| **瀏覽器裡的惡意網頁打 `/mcp`** | 這個入口不認 cookie，只認 header 裡的 token；CORS 不允許帶憑證 |
| **log 外洩資料** | 不記 token、不記工具的參數與結果；不認得的工具名稱不照 client 送來的字寫進 log |
| **離職者** | Keycloak 停用 → 續期與交換都失敗；gateway 的離職檢查停用帳號後直接 403 |
| **濫用 / 打爆下游** | beta 沒有限流。階段 3 加（每人的並行數，沿用 concurrency 的做法） |
| **MCP 出問題拖累 gateway 的其他端點** | 向 Keycloak 換 token 的呼叫用自己的小執行緒池（4 條），等待有總時限（15 秒）與人數上限（32），Keycloak 變慢或掛掉時只有 MCP 的請求受影響，不佔用寫用量紀錄、跑排程、驗證 API key 的執行緒。對下游用自己的 httpx client 與連線池，每個下游有並行上限（8）與暫停（連續 5 次失敗停 30 秒），回應邊讀邊檢查 1 MB 上限。沒有自己的表、不持有資料庫連線；背景只有狀態檢查對每個登記的位址做一次不帶 token 的讀取。進來的請求內容也是邊讀邊檢查 1 MB 上限 |

Keycloak 方面要注意的設定在 [keycloak.md](keycloak.md#keycloak-方面要注意的設定)。

## 分階段執行

每個階段有**通過條件**，沒通過不進下一個。

```mermaid
flowchart TB
    subgraph s0["階段 0：Keycloak 設定與驗證（不寫程式）"]
        a1["建 llm_gateway_tools、llm-gateway-access scope<br/>llm_gateway 開 token exchange"]
        a2["手動走一次登入，檢查 token 1"]
        a3["curl 換 token 2，檢查內容"]
        a4["三個應該失敗的情況都失敗"]
        a1 --> a2 --> a3 --> a4
    end
    subgraph s1["階段 1：gateway 最小端點（程式已完成）"]
        b1["部署、開啟 MCP_GATEWAY_ENABLED、補 nginx"]
        b2["curl 驗 401 與登入資訊"]
        b3["Claude Code 連上、登入"]
        b4["whoami 與 exchange_check 正確"]
        b1 --> b2 --> b3 --> b4
    end
    subgraph s2["階段 2：第一個下游（程式已完成）"]
        c1["下游登記、找工具（meta-tool）、轉發、快取"]
        c2["接第一個應用程式"]
        c3["兩個權限不同的人，查到不同資料"]
        c1 --> c2 --> c3
    end
    subgraph s3["階段 3：管理與稽核"]
        d1["呼叫紀錄、指標、限流"]
        d2["幾位同仁試用"]
        d1 --> d2
    end
    subgraph s4["階段 4：擴大"]
        e1["網頁 client、Claude Desktop、更多下游"]
    end
    s0 -->|"gate：token 2 被 App A 接受"| s1
    s1 -->|"gate：從真的 client 看到正確的身分與角色"| s2
    s2 -->|"gate：權限隔離成立"| s3
    s3 -->|"gate：管理者能回答誰用了什麼"| s4
```

### 階段 0：Keycloak 設定與驗證（不寫程式）

在動任何 gateway 的設定之前，確認 Keycloak 真的發得出兩張 token，而且應用程式收。這一步錯了後面全錯，而它只需要 Keycloak 的管理介面和 `curl`。步驟與通過條件在 [keycloak.md](keycloak.md#逐步設定與驗證)。

### 階段 1：gateway 最小端點（程式已完成，待部署驗證）

確認真的 MCP client 走得完整條登入，gateway 讀到的身分和角色正確，gateway 自己換得到 token 2。步驟與通過條件在 [setup.md](setup.md#開啟與驗證)。

### 階段 2：第一個下游（meta-tool；程式已完成，待接上真的下游驗證）

**做了什麼**

- 下游登記（`CONFIG_DIR` 裡的 `mcp_servers.toml`，`[servers.*]`；讀取時檢查代號不叫 `gateway`、格式正確，`url` 與 `audience` 必填，不合格的沿用上一份；名稱與說明預設取下游 `initialize` 回報的，登記表有填就覆寫，[D16](#決策紀錄)）。
- 三個 meta-tool 的外殼、關鍵字搜尋、`initialize` 的 `instructions` 是階段 1 做的（只有 gateway 自己這個資料來源）。這裡接上真的下游：
- `sources_for`：登記的下游 ∩ 這個人有角色的。`catalog_for`：各自的工具目錄（快取）。搜尋與列來源不用改。
- `gateway__call_tool`：依前綴找下游 → 再查一次角色 → 取得 token 2（快取）→ 轉發 → 原樣回傳。
- 下游用的 httpx client（獨立的連線池與逾時，不和模型的共用）。
- 下游失敗的處理：逾時、非 200、交換被拒，各自回什麼，照 [逾時與失敗處理](how-it-works.md#逾時與失敗處理)；換 token 的排隊上限、token 2 快取的筆數上限、回應大小、每個下游的並行上限與暫停都在這裡訂了。
- 一個一個接、接之前先試：登記表的 `enabled = false`、preflight 的 `--source`（走到工具清單為止）、Status 頁每個下游一顆燈（[接一個下游的步驟](downstream.md#接一個下游的步驟)）。
- 測試：假的下游（和現有測試用假的 vLLM 一樣），涵蓋搜尋範圍只含有角色的下游、前綴、快取、token 不外洩、token 1 絕不出現在對下游的請求裡、紀錄寫的是裡面的工具名稱。

**通過條件**（都還沒有在真的環境走過；1、2、4、5、11 有自動測試用假的下游涵蓋）

| # | 檢查 | 預期 |
|---|---|---|
| 1 | 有角色的人 | 搜尋得到該下游的工具，呼叫成功 |
| 2 | 沒有角色的人 | 搜尋結果、`list_sources`、說明文字裡都沒有它；硬呼叫回 `Unknown tool`；下游的 log 沒有任何來自他的請求 |
| 3 | 兩個資料權限不同的人查同一個工具 | 各自只查到自己能看的（這是下游的責任，但要驗） |
| 4 | 下游收到的 token | `aud` 是它自己，`azp=llm_gateway`；從來不是 token 1 |
| 5 | 把下游關掉 | 其他資料來源照常，該下游的工具找不到或回錯誤，gateway 不受影響 |
| 6 | 拿掉某人的角色 | 60 秒內，他就搜尋不到、也呼叫不了 |
| 7 | 從 SSH 的 Linux 主機用 Claude Code 連 | 複製貼上網址後登入成功 |
| 8 | **模型真的會用**：在 Claude Code 用平常的問法問 10 個需要查資料的問題（不提工具名稱） | 至少 9 個自己走完「搜尋 → 呼叫」並拿到對的工具。沒過就先改說明文字、關鍵字或搜尋方式，不往下走 |
| 9 | 中文問題找英文說明的工具 | 找得到（靠關鍵字，或已改用語意搜尋） |
| 10 | 模型把參數填錯 | 下游的錯誤訊息回到模型，下一輪修正後成功 |
| 11 | `tools/list` 的大小 | 和登記了幾個下游無關（資料來源很多時說明只列數量） |

第 8 點是這個做法最大的風險：meta-tool 的成敗在模型找不找得到，所以要在只有一個下游時就用真的 client 驗，不要等接了十個才發現。

### 階段 3：管理與稽核

- 管理頁：編輯登記表、開關、測試連線已經有了（*MCP gateway* 面板的 *MCP servers*）；狀態、最近的錯誤、工具數在同一頁的 *MCP data sources*，*Guide* 頁有說明。剩下的是下面的呼叫紀錄查詢。
- 工具呼叫紀錄（表、保存期限、管理頁查詢與匯出）。
- Prometheus 指標：每個下游的呼叫數、錯誤數、耗時（label 是下游代號和結果，**不是**使用者、也不是工具名稱以外 client 送來的字串）。
- 每人的並行上限。
- 開放給幾位同仁試用，收集問題。

**通過條件**：管理者能回答「上週誰透過哪個 client 用了哪個下游、幾次、失敗幾次」；某個下游異常時在管理頁看得出來。

### 階段 4：擴大

- 自己寫的網頁當 client（`llm-gateway-access` scope 指給它的 Keycloak client，`MCP_ALLOWED_CLIENTS` 加上它）。
- Claude Desktop（確認部署模式後）。
- 更多下游；工具層級的角色限制（`roles = [...]`）；資料來源多了之後看搜尋的命中情形。
- 把 `/mcp` 的版本承諾定下來（從 beta 進到 `api_versions` 的清單）。

### 之後（有需要才做）

| 項目 | 觸發條件 |
|---|---|
| 語意搜尋（用 gateway 自己的 embedding 模型） | 關鍵字比對找不準（階段 2 的第 8、9 點沒過，或上線後常找不到） |
| 把常用的工具直接列在 `tools/list`（釘選） | 某幾個工具人人每天用，多一輪搜尋成了負擔 |
| 動態註冊（DCR）或 CIMD | 要支援的外部軟體只會動態註冊 |
| gateway 當授權伺服器（方案 B） | 有 client 連不到 Keycloak，或 Keycloak 無法配合某個 client 的要求 |
| service account 用 MCP | 有排程或無人的程式要用工具 |
| 串流進度、長時間工具 | 有下游的工具超過 60 秒 |
| 工具結果的內容檢查 | 發生過經由工具結果的 prompt injection，或資安要求 |

## 牽動規則

這個功能動到規則檔裡的幾條。階段 1 與 2 已經照下面的方式處理並寫進 [`.claude/rules/mcp-gateway.md`](../../.claude/rules/mcp-gateway.md) 的 *MCP gateway* 一節；之後的階段動工前先看一次。

| 既有的規則 | 這裡怎麼處理 |
|---|---|
| 「除了 `POST /auth/api-key`，只有帳號端點收 SSO token」 | 多了一個收同一種 token 的入口：`/mcp` 收的就是發給 `llm_gateway` 的 access token（[D6](#決策紀錄)）。能進 `/mcp` 的 token 也是網頁登入的 token，反過來也一樣；有測試釘住。它仍然不收 API key，也不給 key |
| 「token 的檢查只有 `auth._decode_jwt` 一個」 | 那一條不變：網頁、帳號端點、`/auth/api-key` 仍然只走它。`/mcp` 用的 `keycloak.decode_for` 和 `decode` 是同一個驗簽函式、同一條「發給誰」的規則，沒有第二套金鑰處理，收的 token 也相同；它只是多回傳 `azp`、所有 audience、各 client 的角色和到期時間 |
| 「每條 API 路由都經過 `get_current_user` / `get_account_user`（才會查 IP 白名單）」 | `/mcp` 不走這兩個，也**不查 IP 白名單**：白名單管的是 API key，而這裡不收 key（和帳號端點的 SSO 登入同一個理由） |
| 「錯誤 key 的鎖定」 | 不計入：簽過的 token 猜不出來，過期的 token 不該鎖住整個辦公室 |
| 「帳號只在 `auth._sync_user` 建立」 | 照舊。`/mcp` 的第一次登入經過它建立帳號，service account 的名字一樣被拒 |
| 「網頁要有 `read` scope 才進得來（`get_web_user`、`_authenticate_sso`、`POST /auth/api-key`）」 | `/mcp` 一樣：要有網頁登入 client 的 `read`（或 `admin`）角色，從 token 1 的 `resource_access` 讀，在建帳號之前檢查 |
| 「不需要 key 的路由在 `health_api`」 | 兩條登入資訊路由放在那裡；`/v1` 底下仍然只有 `/v1/version` 一條 |
| 「client 送來的字串不進 Prometheus label、不決定任何事」 | 工具名稱只有在 gateway 認得時才寫進 log；之後的指標 label 只用下游代號 |
| 「有對外作用的新設定要加進 `ENV_STRIP_RE`」 | `MCP_*` 和 `KEYCLOAK_CLIENT_SECRET` 已加入，演練環境的 gateway 設定不會帶著換 token 用的那把密鑰 |
| 「會破壞相容的改動是新版本」 | `/mcp` 是 beta，**不在 `v1` 的承諾內**，穩定之後才進 `api_versions` |
| 「記錄與副作用不能讓請求失敗」 | 階段 3 的呼叫紀錄與指標照同樣的原則包起來 |
| 「Status 頁不探測任何下游；問外部服務的只有背景的狀態檢查，而且只讀」 | 每個登記的下游是狀態檢查的一個對象：對它的位址做一次**不帶 token** 的 `GET`，只看狀態碼。不換 token（那會在 Keycloak 留下紀錄）、不呼叫工具。帶 token 的驗證是 preflight 的 `--source` |
| 「preflight 只讀不寫，用 gateway 自己的程式判斷」 | `--source` 用的是 `mcp_gateway.may_use`、`mcp_gateway.exchange`、`mcp_downstream.fetch_catalog`，只送 `initialize` 與 `tools/list`，絕不送 `tools/call`（工具可能有寫入） |

## 未決問題

需要你或應用程式團隊回答；都不擋階段 0，但各自擋著後面某一步。

| # | 問題 | 擋住哪裡 | 怎麼確認 |
|---|---|---|---|
| Q1 | App A / B / C 驗證 token 時檢查的是 `aud` 包含自己，還是 `azp` 等於自己？ | Keycloak 驗證的第 5 點 | [keycloak.md](keycloak.md#步驟) 的步驟 8 直接試；或看它們驗 JWT 的程式 |
| Q2 | 公司的 Claude Desktop 是第三方部署模式（指向 gateway）嗎？ | 階段 4 的 Desktop | 看派送的設定有沒有 `inferenceProvider` |
| Q3 | 「在應用程式有角色」就等於「可以讓 AI agent 代他查那個應用程式」嗎？還是要另一個專門的角色（例如 `mcp-user`）？ | 接每一個下游時 | 治理決定。程式兩種都支援：不填就是任何角色，要另一個角色就在登記裡寫 `roles = [...]` |
| Q4 | 下游做得到無狀態、只有 tools、對所有人同一份工具清單、每個請求回一個 JSON 嗎？ | 接第一個下游 | 問第一個要接的應用程式團隊。現在的程式假設做得到；做不到要回來改快取設計（清單因人而異）或讀 event stream |
| Q5 | Keycloak 的使用者是從 AD 同步的嗎？AD 停用有對應到 Keycloak 的 enabled 嗎？ | 離職生效時間 | 在 Keycloak 停用一個測試用的 AD 帳號後跑 [keycloak.md](keycloak.md#通過條件) 的第 9 點 |
| Q6 | 要支援哪些外面的軟體？它們能填預先建立的 client id 嗎？ | 階段 4 | 逐一查它們的 MCP 設定 |
| Q7 | Linux 主機上的使用者平常有 Kerberos ticket 嗎（`klist`）？ | 只影響體驗 | 沒有也能用：登入發生在自己電腦的瀏覽器 |
| Q8 | refresh token / SSO session 要多久？要不要 `offline_access`？ | 使用者多久要重新登入一次 | 建議要：把 `offline_access` 設成 `llm_gateway_tools` 的 Default scope，不動 realm 的 SSO Session（[做法與代價](keycloak.md#多久要重新登入一次)）。閒置期限（預設 30 天）由各站台決定 |
| Q9 | 工具呼叫紀錄保存多久、誰能看？ | 階段 3 | 治理決定；和 `usage_logs` 的保存期限一起看 |
| Q10 | 第一個要接的下游是哪一個？ | 階段 2 的驗證 | 建議選資料權限有差異、團隊願意配合的 |
| Q11 | 搜尋用關鍵字就夠，還是要語意搜尋？ | 階段 2 的第 8、9 點 | 先做關鍵字，用真的問題量；不夠再接 gateway 的 embedding 模型（多一個相依：搜尋會打地端模型） |
| Q12 | 下游會有**寫入型**的工具嗎（建立、修改、刪除）？ | 階段 2 的工具設計 | 有的話建議分成兩個呼叫工具（唯讀一個、寫入一個），讓 client 的權限提示分得出來；全部是查詢就一個 |
| Q13 | 工具目錄用誰的身分去抓？ | 資料來源很多時第一次搜尋的速度 | 現在用搜尋者自己的 token 2（不必給 gateway 額外權限）。太慢再考慮讓 `llm_gateway` 用自己的身分定期抓，那需要每個應用程式多給它一個只能列工具的權限 |

## 來源與確認程度

| 內容 | 來源 | 確認程度 |
|---|---|---|
| MCP 的傳輸與授權（401 + `resource_metadata`、token 必須驗 audience、禁止 token passthrough） | [MCP 規格：Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)、[Transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) | 規格 |
| 登入資訊的格式 | [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728) | 規格；gateway 的實作有測試 |
| token exchange 的請求格式 | [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693) | 規格；gateway 送出的參數有測試 |
| Claude Code 的 MCP OAuth（`oauth.clientId`、`--client-id`、callback、無瀏覽器時的流程、5 分鐘 token 的修正版本） | [Claude Code 文件：MCP](https://code.claude.com/docs/en/mcp) | 讀文件，**未實測** → 階段 1 |
| Claude Desktop 的連線位置與第三方部署模式 | Anthropic 的支援文件 | 讀文件，**未實測** → Q2 |
| Keycloak：standard token exchange、audience 過濾、不帶 audience 時的角色 | 拋棄式的 Keycloak 26.8.2 | 實測（密碼登入取得 token 1）；正式的 realm 仍要走階段 0 |
| Keycloak：loopback 轉址不比對 port、DCR 的限制、實驗功能 | Keycloak 26.8.2 的文件與原始碼 | 讀文件與程式，**未實測** → 階段 0 |
| gateway 端的行為（誰進得來、協定、交換、不外洩） | `tests/test_mcp_gateway.py` | 測試通過（對假的 Keycloak 回應） |
| gateway ↔ 真的 Keycloak ↔ 真的 client | – | **未驗證** → 階段 0、1 |

標示「未實測」的每一項，在對應階段的通過條件裡都有一列。那一列沒過，就回來改這份文件。
