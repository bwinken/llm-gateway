# gateway 的設定與部署

[← MCP Gateway 文件](README.md)

給 gateway 管理者：怎麼把 MCP 入口打開、要設哪些東西、開了之後怎麼確認是好的。先把 Keycloak 照 [keycloak.md](keycloak.md) 設好並驗過，再做這一份。

## 總開關：`MCP_GATEWAY_ENABLED`

這個變數只回答一件事：**這個 gateway 要不要提供 MCP 入口**。預設是關的，關著的時候 gateway 和沒有這個功能時一模一樣。

它管的是兩條路徑，其他什麼都不動：

| 路徑 | 關著 | 開著 |
|---|---|---|
| `POST /mcp` | 404 | 進入 [每個請求，gateway 檢查什麼](how-it-works.md#每個請求gateway-檢查什麼) 的檢查 |
| `GET /.well-known/oauth-protected-resource`、`.../mcp` | 404 | 200：告訴 client 去哪個 realm 登入 |
| 模型 API、帳號端點、dashboard、管理頁、排程工作、帳單 | 不變 | 不變（MCP 不計費、沒有自己的資料表、沒有排程工作） |

**光把它設成 `true` 不夠**。真的會開，要兩件事同時成立，少一件就還是 404：

1. `MCP_GATEWAY_ENABLED` 是 `true`（`1`、`on`、`yes` 也算；其他任何值，包含打錯字，都是關）。
2. `KEYCLOAK_ISSUER_URL` 有設：沒有 realm 就沒有地方登入。這也是網頁登入的必填設定（MCP 的帳號就是網頁登入建立的那些帳號，token 也是同一種），沒設的話 gateway 本來就不會啟動。

```mermaid
sequenceDiagram
    participant O as 管理者
    participant G as Gateway（每個 worker）
    participant C as MCP client

    O->>G: 在 .env 設 MCP_GATEWAY_ENABLED=true，重啟
    G->>G: 啟動時看一次三個條件，寫一行 log

    alt 三個條件都成立
        Note over G: log（info）<br/>MCP gateway (beta): on | client=llm_gateway allowed_clients=... exchange=...
        C->>G: GET /.well-known/oauth-protected-resource/mcp
        G-->>C: 200：realm 的位址
        C->>G: POST /mcp
        G-->>C: 照每個請求的檢查：401 / 403 / 200
    else 開關開了，但登入不是 Keycloak 或沒設 realm
        Note over G: log（error）<br/>MCP_GATEWAY_ENABLED is on but it is not served: 原因<br/>gateway 照常啟動，其他入口不受影響
        C->>G: POST /mcp
        G-->>C: 404
    else 開關沒開（預設）
        Note over G: 不寫 log
        C->>G: POST /mcp
        G-->>C: 404
    end
```

要知道的幾件事：

- **改了要重啟**。gateway 每個請求都重新判斷，但讀的是 process 啟動時的環境變數，所以改 `.env` 之後要重啟才生效。
- **設錯不會讓 gateway 起不來**。beta 功能不該有能力擋住啟動：條件不成立時只是不提供，並在 log 寫原因。
- **開了還要 nginx 的設定**。`/mcp` 和 `/.well-known/oauth-protected-resource` 要有自己的 location、前面不能有 oauth2-proxy，否則 client 收到的是 302 而不是 401（[第一次連線與登入](how-it-works.md#第一次連線與登入) 的說明）。
- **開了不等於能換 token**。沒設 `KEYCLOAK_CLIENT_SECRET` 時，登入和找工具都正常，只有換 token 會回「沒設定」。
- **它不決定誰能用**。誰進得來是 token 和 `read` 角色決定的；哪些 client 可以帶人進來是 `MCP_ALLOWED_CLIENTS`。
- **要緊急關掉**：把它拿掉或設成 `false`，重啟。已登入的 client 下一個請求就收到 404；模型 API 和 dashboard 完全不受影響。
- **在頁面上檢查**：Admin → *MCP gateway* 面板 → *Sign-in check*。*Check the set-up* 查設定、realm、密鑰和對外位址；下面那一格貼 Keycloak *Evaluate* 的 Generated access token，會指出 `aud`、`azp` 或角色哪裡不對。貼上的內容不儲存、不寫 log。
- **檢查設定對不對**：`uv run python scripts/mcp_preflight.py`，只讀不寫，會說三個條件哪一個不成立。
- **在 admin 頁面看狀態**：Admin → *MCP gateway* 面板（`/admin/mcp`）的 *MCP gateway* 卡片，會說它有沒有開、開了但不能用的原因、`KEYCLOAK_CLIENT_SECRET` 有沒有設，以及畫這一頁的那個 worker 上一次換 token 的結果。開頁面時不會去問 Keycloak，所以還沒有人換過 token 時它寫的是「還沒試過」，不是「正常」；要從頭到尾驗證仍然是 preflight 加 `--token`、`--exchange`。

## 設定一覽

全部在 `.env`，說明見 `.env.example`。改了要重啟。

| 變數 | 預設 | 用途 |
|---|---|---|
| `MCP_GATEWAY_ENABLED` | 關 | 總開關：要不要提供 `/mcp` 和它的登入資訊。還要 `KEYCLOAK_ISSUER_URL` 才會真的開（[總開關](#總開關mcp_gateway_enabled)） |
| `KEYCLOAK_CLIENT_SECRET` | 無 | gateway 的 client（`KEYCLOAK_CLIENT_ID`，例如 `llm_gateway`）的密鑰，和 oauth2-proxy 的 `OAUTH2_CLIENT_SECRET` 同一把。沒設：連得上，但換不了 token。名稱和 `KEYCLOAK_CLIENT_ID` 成對，因為就是那個 client 的密鑰 |
| `MCP_ALLOWED_CLIENTS` | 不限 | 只接受這些 `azp`（例如 `llm_gateway_tools,chat-web`） |
| `MCP_CLIENT_NAME` | `company` | dashboard *MCP* 分頁那行指令裡，這個 gateway 在使用者 client 中的名字。英數字、`-`、`_`（不能連續兩個 `_`），最長 32 字元；不合格就用預設值，preflight 會標 `WARN`。已經加過的人不受影響，要換名字得移除再加、重新登入 |
| `MCP_PUBLIC_URL` | 依請求 | 對外的 `/mcp` 位址，gateway 看不到正確的 scheme / host 時設定 |
| `MCP_SCOPES` | 無 | 登入資訊裡告訴 client 要求哪些 scope。以空格分隔。`llm-gateway-access` 和 `offline_access` 是 `llm_gateway_tools` 的 Default scope 時留空 |
| `MCP_KEYCLOAK_TOKEN_URL` | 跟著金鑰位址 | Keycloak 的 token 端點 |
| `MCP_DIAGNOSTIC_TOOLS` | 開 | `false` 拿掉兩個診斷工具（三個 meta-tool 還在；沒有登記下游時就沒有東西可找） |
| `MCP_CA_FILE` | 用 `KEYCLOAK_CA_FILE` | 下游 MCP 的憑證由公司內部 CA 簽發時，那個 CA 的檔案。兩個都沒設就只信任系統的 CA |

後面接哪些下游不在 `.env`，在 `CONFIG_DIR` 的 `mcp_servers.toml`（[把下游接上來](#把下游接上來)）；那個檔案改了**不用重啟**。

## 開啟與驗證

**目的**：確認真的 MCP client 走得完整條登入，gateway 讀到的身分和角色正確，gateway 自己換得到 token 2。

**前提**：gateway 的網頁登入已經在 Keycloak 上線（`KEYCLOAK_ISSUER_URL`、oauth2-proxy 指到同一個 realm）：MCP 的帳號就是那個登入建立的帳號。

### 這一步在驗證什麼

數字對應下面的通過條件。

```mermaid
sequenceDiagram
    actor Y as 你
    participant CC as Claude Code
    participant N as nginx
    participant G as Gateway
    participant K as Keycloak

    Note over Y,G: 先用 curl
    Y->>N: POST /mcp（沒有 token）
    N->>G: 原樣轉進來（不經 oauth2-proxy）
    G-->>Y: 檢查 1：401 + 去哪裡登入（不是 302）
    Y->>G: POST /mcp（API key）
    G-->>Y: 檢查 2：401
    Y->>G: gateway__call_tool → gateway__whoami（先前拿到的 token 1）
    G-->>Y: 檢查 3：帳號、llm_gateway_tools、各應用程式的角色
    Y->>G: gateway__call_tool → gateway__exchange_check app-a
    G->>K: token exchange（gateway 自己的密鑰）
    K-->>G: token 2
    G-->>Y: 檢查 4：換到了，aud = app-a（不顯示 token）
    Y->>G: gateway__call_tool → gateway__exchange_check app-b
    G->>K: token exchange
    K--xG: 拒絕
    G-->>Y: 檢查 5：沒換到，附 Keycloak 的原因

    Note over Y,K: 再用真的 client
    Y->>CC: /mcp → 登入
    CC->>G: POST /mcp
    G-->>CC: 401 + 去哪裡登入
    CC->>K: 開瀏覽器（Kerberos）
    K-->>CC: 檢查 6：不用輸入帳密就拿到 token 1
    Note over Y,CC: 問「gateway 認得我是誰嗎」，不提工具名稱
    CC->>G: gateway__search_tools
    G-->>CC: 找到 gateway__whoami
    CC->>G: gateway__call_tool → gateway__whoami
    G-->>CC: 檢查 10：和 curl 看到的一樣
    Note over CC,G: 檢查 7：放 10 分鐘再呼叫一次，仍然成功（自己續期了）
```

### 步驟

1. `.env` 加上：

   ```
   MCP_GATEWAY_ENABLED=true
   KEYCLOAK_CLIENT_SECRET=<llm_gateway 的密鑰，和 oauth2-proxy 的 OAUTH2_CLIENT_SECRET 同一把>
   MCP_ALLOWED_CLIENTS=llm_gateway_tools
   MCP_PUBLIC_URL=https://llm.company.com/mcp
   ```

2. nginx 加上範例設定裡的 `location = /mcp` 和 `location ^~ /.well-known/oauth-protected-resource`（只在 443），reload。
3. 重啟 gateway，log 應該有一行 `MCP gateway (beta): on | client=llm_gateway ...`。
4. 先跑 preflight（只讀不寫；細節見 [docs/architecture.md](../architecture.md#mcp-gateway-appservicesmcp_gatewaypy)）：

   ```bash
   uv run python scripts/mcp_preflight.py --url https://llm.company.com/mcp
   ```

   它檢查設定、realm 公布的資訊、`llm_gateway` 的密鑰 Keycloak 收不收、Keycloak 上 `llm_gateway` 和大家登入用的 client 的設定（要有離職檢查用的 client 加 `view-clients`，沒有就標 `skip`），以及 nginx：沒帶憑證打 `/mcp` 要是 401 而不是被導去網頁登入，登入資訊裡的位址要和大家設定的位址一樣。有 `FAIL` 先修，再往下。加上 `--token <檔案>` 和 `--exchange app-a` 就連 token 1 和換 token 2 一起檢查（[keycloak.md](keycloak.md#用-preflight-一次看完)）。

5. 用 `curl` 再驗（`$T1` 是 [keycloak.md](keycloak.md#步驟) 步驟 6 拿到的 token 1）：

   ```bash
   GW=https://llm.company.com
   rpc() { curl -s -X POST "$GW/mcp" -H "Authorization: Bearer $T1" -H 'Content-Type: application/json' -d "$1"; }

   # 沒帶 token：要是 401，而且有 WWW-Authenticate
   curl -si -X POST "$GW/mcp" -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' | head -12
   # 登入資訊
   curl -s "$GW/.well-known/oauth-protected-resource/mcp" | jq
   # client 看得到的工具：只有三個
   rpc '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | jq '.result.tools[].name'
   # 找工具
   rpc '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"gateway__search_tools","arguments":{"query":"who am i"}}}' | jq '.result.structuredContent.tools[].name'
   # gateway 認得我是誰（找到的工具一律經 gateway__call_tool 呼叫）
   rpc '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"gateway__call_tool","arguments":{"name":"gateway__whoami"}}}' | jq .result.structuredContent
   # gateway 換得到給 app-a 的 token
   rpc '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"gateway__call_tool","arguments":{"name":"gateway__exchange_check","arguments":{"audience":"app-a"}}}}' | jq .result.structuredContent
   ```

6. 在一台網域內的機器用 Claude Code 連（[connect-claude-code.md](connect-claude-code.md)的設定），`/mcp` 登入。**不要告訴它工具名稱**，用平常的話問（例如「幫我看 gateway 認得我是誰」、「gateway 能不能用我的身分連到 app-a」），看它會不會自己先搜尋、再呼叫。地端模型和雲端模型各試一次。

### 通過條件

| # | 檢查 | 預期 |
|---|---|---|
| 1 | 沒帶 token 打 `/mcp` | 401（不是 302），header 有 `resource_metadata` |
| 2 | 帶 API key 打 `/mcp` | 401 |
| 3 | `whoami` | 帳號、`signed_in_through=llm_gateway_tools`、`token_audiences` 只有 `llm_gateway`、`gateway_roles` 有 `read`、`application_roles` 和 Keycloak 上的一致 |
| 4 | `exchange_check app-a` | `exchanged: true`、`issued_to: llm_gateway`、`token_audiences: ["app-a"]`、角色正確 |
| 5 | `exchange_check app-b`（沒有角色） | `exchanged: false`，附 Keycloak 的原因 |
| 6 | Claude Code 登入 | 瀏覽器開啟後自動完成（Kerberos），不用輸入帳密 |
| 7 | 放 10 分鐘後再呼叫一次 | 仍然成功（client 自己續期了） |
| 8 | 第一次用的人 | admin 的 Users 表出現他的帳號 |
| 8a | **應該失敗**：沒有 `llm_gateway` `read` 角色的人 | 403 `Insufficient scope: 'read' required.`，Users 表**沒有**出現他 |
| 9 | 現有功能 | dashboard、模型 API、`/auth/api-key` 都和之前一樣 |
| 10 | **模型會走 meta-tool**：不提工具名稱地問，地端模型與雲端模型各一次 | 自己呼叫 `gateway__search_tools`，再用 `gateway__call_tool` 呼叫找到的工具，拿到和 curl 一樣的結果。做不到的模型先記下來：這決定階段 2 的說明文字要怎麼寫 |
| 11 | `tools/list` | 只有三個：`gateway__search_tools`、`gateway__list_sources`、`gateway__call_tool` |

## 診斷工具

兩個診斷工具是為了在接任何應用程式之前，就能從真的 client 看到整條路通不通：

| 工具 | 看什麼 | 對應到哪個驗證 |
|---|---|---|
| `gateway__whoami` | gateway 從 token 1 讀到的：帳號、`azp`、`aud`、在 gateway 的角色（`gateway_roles`）、剩餘秒數；以及當場向 Keycloak 問的各應用程式的角色（`application_roles`，問不到是 `null` 加上錯誤代碼） | 登入、`llm-gateway-access` scope 的兩個 mapper、`llm_gateway` 看不看得到應用程式的角色 |
| `gateway__exchange_check`（`audience`） | Keycloak 肯不肯為這個人換一張給該應用程式的 token；成功時顯示 token 2 的 `azp`、`aud`、角色 | `llm_gateway` 的 token exchange 設定 |

兩個都不會顯示 token 本身，`exchange_check` 也不會去連應用程式。

## 把下游接上來

下游是一個一個接的，而且**可以先試再開**。應用程式團隊要做的事在 [downstream.md](downstream.md)；這裡是 gateway 管理者這一邊。沒有登記任何下游時，gateway 的行為和以前完全一樣。

```mermaid
flowchart LR
    a["1 登記，先關著<br/>管理頁的卡片，或改檔案"] --> b["2 測試<br/>卡片的 Test，或 preflight --source<br/>換 token 2、讀工具清單<br/>（不呼叫工具）"]
    b -->|"都 ok"| c["3 打開<br/>Switch on / enabled = true"]
    b -->|"有 ✕ 或 FAIL"| fix["照那一行的說明修"] --> b
    c --> d["4 Status 頁那顆燈<br/>背景檢查，5 分鐘內"]
    d --> e["5 從真的 client<br/>搜尋、呼叫一個工具"]
```

1. **登記**。兩種做法，寫的是同一個檔案（`CONFIG_DIR/mcp_servers.toml`，和 `config.toml` 同一個目錄）：

   - **在管理頁上**：Admin → *MCP gateway* 面板（`/admin/mcp`）→ *MCP servers* → *+ Add server*，會彈出一個視窗。必填三項：代號（ID）、位址、該應用程式的 Keycloak client ID；其餘收在 *More options* 裡，都是選填（每一欄是做什麼的見[下游登記表](downstream.md#下游登記表)，視窗上每一欄底下也有說明）；預設是 *switched off*。存檔之後卡片上多一列，有 *Test*、*Switch on*、*Edit*、*Remove*。每一次修改都進稽核紀錄。
   - **改檔案**：把 repo 根目錄的 `mcp_servers.toml.example` 複製過去，加一筆，先寫 `enabled = false`。

   頁面存檔時會把整個檔案重寫一次，**檔案裡的註解不會保留**。頁面是從磁碟上的檔案出發的：檔案被手改壞了（某一筆不合格）時，頁面不會覆蓋它，卡片上會說哪裡要先改好。

   ```toml
   [servers.orders]
   url      = "https://orders.company.com/mcp"
   audience = "orders-app"      # 那個應用程式的 Keycloak client id
   enabled  = false
   ```

   每個欄位的意思與限制在[下游登記表](downstream.md#下游登記表)。存檔之後各 worker 自己重讀，不用重啟。關著的下游沒有人看得到、也叫不動。

2. **測試**。兩種做法，問的是同一件事，都不呼叫任何工具，關著的下游也照樣測：

   **在管理頁上**：按那一列的 *Test*。它用**按的人自己的登入**（管理頁收到的那張 token），依序做四件事，每一步一行：

   | 步驟 | 做什麼 | ✕ 或沒做時通常是 |
   |---|---|---|
   | 位址 | 對登記的位址送一個**不帶 token** 的請求，只看狀態碼 | 連不上（位址、防火牆、憑證：`MCP_CA_FILE`）、5xx。這一步沒過就不往下做 |
   | 你的角色 | 你在 `audience` 那個 Keycloak client 有沒有角色（登記了 `roles` 就要是其中之一），gateway 自己的規則 | 你沒有角色：這時 gateway 本來就不會把這個下游給你，所以**不會用你的名義再問任何東西**，只測到位址。要測完整條路，用有角色的人的 token 跑下面的 script。你明明有角色卻說沒有：`llm_gateway` 看不到應用程式的角色，要 Full scope allowed On 並保留 `roles` scope（[keycloak.md](keycloak.md#每接一個下游keycloak-要有的東西)） |
   | 換 token | 以 gateway 的身分向 Keycloak 換一張 `aud` 是它的 token 2 | Keycloak 的錯誤代碼原樣顯示：`llm_gateway` 沒開 Standard Token Exchange、密鑰不對、`audience` 不是 realm 裡的 client |
   | 工具清單 | 帶著 token 2 對下游送 `initialize` 和 `tools/list`，列出工具名稱 | 401（下游沒認 `aud`，或要求 `azp` 是自己）、回的是 event stream 或登入頁、不是 MCP 的回應 |

   測試不改變 worker 記得的任何東西（不留工具目錄、不留 token，失敗也不會讓這個下游被暫停）。用換 token 的測試會在 Keycloak 的事件裡留下一筆以你為名的 token exchange，和從 MCP client 呼叫一次一樣。MCP gateway 沒開（或登入不是 Keycloak）的環境只會測位址。測的是**已存檔**的那一筆：頁面不會連到請求裡寫的位址，改了位址要先存再測。

   **用 script**：用一張真的 token 1（存成檔案，不要貼在命令列上），而且那個人要在該應用程式有角色。適合用別人的 token 測、或管理者自己沒有那個應用程式的角色時：

   ```bash
   uv run python scripts/mcp_preflight.py --token token.txt --source orders
   ```

   它照 gateway 處理一次工具呼叫的順序走，只是不呼叫工具：

   | 那一行 | 在檢查什麼 | FAIL 時通常是 |
   |---|---|---|
   | `orders: this person` | 這個人在 `audience` 那個 Keycloak client 有沒有角色（登記了 `roles` 就要是其中之一）。用的是 gateway 自己的規則 | 沒給角色；或 `llm_gateway` 看不到應用程式的角色（[keycloak.md](keycloak.md#步驟) 步驟 4） |
   | `orders: the exchange` | Keycloak 肯不肯換一張 `aud` 是它的 token 2 | `llm_gateway` 沒開 Standard Token Exchange、密鑰不對、`audience` 打錯。`--exchange orders-app` 會把 token 2 的內容逐項列出來 |
   | `orders: the server` | 帶著 token 2 對下游送 `initialize` 和 `tools/list`，它回了幾個工具 | 連不上（位址、防火牆、憑證：`MCP_CA_FILE`）；401（下游沒認 `aud`，或要求 `azp` 是自己）；回的是 event stream 或登入頁（位址不是 MCP 端點，或下游沒開 JSON 回應） |
   | `orders: tools left out` | 有幾個工具因為名稱或參數格式不合格而不列入 | 見[契約](downstream.md#要求)第 14 點 |
   | `orders: descriptions` | 哪些工具沒有說明 | 沒有說明的工具只能靠名稱被搜尋到 |
   | `orders: what a model is told` | 模型會看到的那一行（名稱與說明）：登記表填的，否則下游自己回報的 | 兩邊都沒寫：在登記表補 `description` 和 `keywords` |

   輸出裡不會有任何 token、密鑰或下游回應的內容。它不寫任何東西，也不會留下快取。

3. **打開**：卡片上按 *Switch on*，或把檔案裡改成 `enabled = true`。

4. **看燈**。Admin → *MCP gateway* 面板 → *MCP data sources*：第一列是登記表本身（檔案有沒有讀到、哪一筆寫錯），之後每個下游一列，最上面那排燈也各有一顆。

   | 燈 | 意思 |
   |---|---|
   | 綠 *Working* | 畫這一頁的 worker 上一次抓工具目錄或呼叫成功 |
   | 綠 *Answering* | 背景檢查敲得到它（或它回了一個拒絕），但這個 worker 還沒有人用過它 |
   | 環 *On, not used yet* | 開著，還沒有任何證據：背景檢查還沒跑到，也沒有人用過 |
   | 紅 *Not answering* | 背景檢查連不上它或它回 5xx。所有 worker 看到的都一樣，也會列在頁面最上方的 *Needs attention* |
   | 紅 *Failing* / *Paused* | 這個 worker 上一次抓目錄或呼叫失敗（原因寫在那一列），或連續失敗後暫停中 |
   | 灰 *Switched off* | `enabled = false` |

   背景檢查（`status_probe`，每 5 分鐘、只有一個 worker 跑）對每個開著的下游位址做一次**不帶 token** 的 `GET`，只看狀態碼：有回應（包含 401、405）就是活著，連不上或 5xx 才是紅燈。它不換 token、不呼叫工具，所以綠燈只代表「位址有東西在回應」；整條路通不通仍然是第 2 步的測試。開 Status 頁本身不會去問任何下游。

5. **從真的 client 試**：用有角色的帳號 `gateway__list_sources` 看得到它、搜尋得到工具、呼叫成功；換一個沒有角色的帳號，看不到，硬呼叫回 Unknown tool。

**要讓一個下游先停下來**：卡片上按 *Switch off*（或把檔案裡的 `enabled` 改成 `false`、整筆拿掉），不用重啟，其他下游不受影響。

## 啟動 log 與排除問題

重啟之後先看 log：

```bash
grep 'MCP gateway (beta)' <LOG_DIR>/*.log | tail
```

| log 裡看到的 | 意思 | 要做什麼 |
|---|---|---|
| `MCP gateway (beta): on \| client=llm_gateway allowed_clients=llm_gateway_tools exchange=configured` | 正常 | 無 |
| `... allowed_clients=any` | 沒有限制登入用的 client | 設 `MCP_ALLOWED_CLIENTS` |
| `... exchange=no client secret` | 連得上，但換不了 token | 設 `KEYCLOAK_CLIENT_SECRET` |
| `MCP_GATEWAY_ENABLED is on but it is not served: ...` | 開了但條件不足，`/mcp` 是 404 | 照訊息補：`KEYCLOAK_ISSUER_URL` |
| `... is no longer read` | `.env` 裡有 gateway 不讀的 MCP 設定 | 刪掉訊息指出的那一行 |
| 沒有任何 `MCP gateway` 的行 | 沒開 | 設 `MCP_GATEWAY_ENABLED=true` |

使用中遇到的問題：

| 現象 | 原因 | 怎麼確認與處理 |
|---|---|---|
| client 顯示連不上，沒有跳出登入 | nginx 把 `/mcp` 交給了 oauth2-proxy，回的是 302 | `curl -si -X POST https://<gateway>/mcp` 應該是 401。補上範例設定的兩個 location |
| client 讀不到登入資訊 | 少了 `/.well-known/oauth-protected-resource` 的 location | `curl https://<gateway>/.well-known/oauth-protected-resource/mcp` 應該回 JSON |
| 登入資訊裡的位址不對（`http://`、內部主機名稱） | gateway 看不到對外的位址 | 設 `MCP_PUBLIC_URL` |
| 每個人登入後都是 401 | token 不是發給 `llm_gateway` 的 | `llm-gateway-access` scope 的 Audience mapper，或 `llm_gateway_tools` 沒帶這個 scope（[keycloak.md](keycloak.md#步驟) 步驟 2、3） |
| 每個人登入後都是 403 `The program that signed you in is not one this gateway accepts.` | `MCP_ALLOWED_CLIENTS` 和 Keycloak 上的 client id 不一致 | 兩邊要一字不差 |
| 某個人 403 `Insufficient scope: 'read' required.` | 他沒有 `llm_gateway` 的 `read` 角色，或 `llm-gateway-access` scope 沒把這個角色帶進 token | 給角色；或檢查 `llm-gateway-access` scope 的 Scope 分頁 |
| 隔一段時間就要手動重新登入（Claude Code 的 Re-authenticate） | refresh token 綁在 SSO session 上，閒置 30 分鐘（Keycloak 預設）就失效 | 在 Keycloak 把 `llm_gateway_tools` 的 `offline_access` 改成 Default（[keycloak.md](keycloak.md#多久要重新登入一次)）。已經這樣設的話：更新 Claude Code，並看 realm 有沒有開 Revoke Refresh Token |
| 登入時 Keycloak 回 `Offline tokens not allowed for the user or client` | 這個人沒有 realm role `offline_access` | 給他這個角色（通常在 `default-roles-<realm>` 裡） |
| `gateway__exchange_check` 回 `not_configured` | 沒設 `KEYCLOAK_CLIENT_SECRET` | 設定後重啟 |
| `gateway__exchange_check` 回 Keycloak 的拒絕 | `llm_gateway` 沒開 Standard Token Exchange、這個人在該應用程式沒有角色，或密鑰不對 | 訊息裡有 Keycloak 的原因；跑 `scripts/mcp_preflight.py --token <檔案> --exchange <應用程式>` |
| `gateway__whoami` 的 `token_audiences` 多出各應用程式 | `llm_gateway_tools` 的 `roles` scope 沒拿掉 | 照 [keycloak.md](keycloak.md#步驟) 步驟 3 移除 |

接了下游之後：

| 現象 | 原因 | 怎麼確認與處理 |
|---|---|---|
| Status 頁 *Registry* 那一列是紅的 | `mcp_servers.toml` 有一筆寫錯；整個檔案沒被採用，沿用上一份 | 那一列（和 `scripts/mcp_preflight.py`）會說是哪一筆、哪個欄位 |
| 某個人在 `gateway__list_sources` 看不到某個下游 | 他沒有那個應用程式的角色、`llm_gateway` 看不到應用程式的角色，或下游是關著的 | `gateway__whoami` 的 `application_roles` 是 Keycloak 現在說的；preflight 的 `--source` |
| 每個人都看不到任何下游，或結果裡有 `not_checked` / `access_unknown` | 前者：`llm_gateway` 的 Full scope allowed 關著，或拿掉了 `roles` scope。後者：Keycloak 沒回答，或那個人的 session 已結束 | [keycloak.md](keycloak.md#步驟) 步驟 4；log 的 `MCP token exchange` 那一行有錯誤代碼 |
| 搜尋結果有 `not_loaded` | 那幾個下游的工具目錄這次沒抓到（太慢、連不上、換不到 token） | 稍後再搜尋；一直如此就看 Status 頁那一列的原因 |
| 呼叫回 `source_refused_credential` | 下游回 401：它不接受 token 2 | `audience` 是否就是下游檢查的那個 client id；下游是否要求 `azp` 是自己（[契約](downstream.md#要求)第 2 點） |
| 呼叫回 `no_credential` | Keycloak 拒絕交換 | preflight 的 `--exchange <audience>` |
| 呼叫回 `source_timeout` | 下游超過 `timeout_s` 沒回 | 那次呼叫**可能已經執行**，gateway 不會重送。工具真的需要更久就調高 `timeout_s`（最多 240） |
| 呼叫回 `source_unavailable` | 連不上、5xx、回的不是 JSON，或連續失敗後暫停中 | Status 頁那一列寫著種類；log 裡 `MCP tool call` 那一行有 `kind=` |
| 呼叫回 `result_too_large` | 下游一次回超過 1 MB | 請應用程式團隊讓工具分頁或少回欄位 |

每一種回應使用者會看到什麼，在 [how-it-works.md](how-it-works.md#出錯時使用者看到什麼)。

## 關掉

把 `MCP_GATEWAY_ENABLED` 拿掉或設成 `false`，重啟。`/mcp` 和登入資訊回到 404；模型 API、dashboard、帳號端點完全不受影響。Keycloak 上的設定可以留著。
