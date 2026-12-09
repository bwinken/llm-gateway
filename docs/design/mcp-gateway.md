# MCP Gateway 設計（beta）

| | |
|---|---|
| **狀態** | 階段 1 的程式已在 repo 裡（預設關閉）；階段 0（Keycloak 驗證）待執行 |
| **日期** | 2026-12-06；2026-12-09 改：MCP 不再有自己的 Keycloak client，token 1 就是發給 `llm_gateway` 的 token（[D6](#3-決策紀錄)） |
| **Roadmap** | [MCP-1](../roadmap.md#主題mcp-gateway) |
| **今天程式實際做的事** | [architecture.md 的 MCP gateway 章節](../architecture.md#mcp-gateway-appservicesmcp_gatewaypy)（英文，跟著程式改） |
| **這份文件** | 為什麼這樣設計、整體怎麼運作、分幾個階段做完。設計會變；變的時候改這裡 |

## 1. 一頁看懂

**一句話**：同仁的 MCP client 只連 gateway 的一個端點 `POST /mcp`；gateway 依這個人在 Keycloak 的角色決定他用得到哪些下游 MCP（資料來源）。client 看到的不是每個下游的每個工具，而是 gateway 自己的少數幾個工具：**找工具**和**呼叫工具**（meta-tool）。呼叫時 gateway 向 Keycloak 換一張「給那個應用程式、代表這個人」的 token 再轉過去，下游用它既有的方式驗證身分、套用自己的權限。

```mermaid
sequenceDiagram
    autonumber
    actor U as 同仁
    participant C as MCP client<br/>（Claude Code ...）
    participant G as Gateway<br/>POST /mcp
    participant K as Keycloak
    participant A as App A 的 MCP

    rect rgba(128, 128, 128, 0.12)
    Note over U,K: 一、登入（只有第一次；之後 client 自己續期）
    U->>C: 設定一次：gateway 的 URL
    C->>K: 開瀏覽器登入（Kerberos：不用輸入帳密）
    K-->>C: token 1（給 gateway 的，寫著他是誰、有哪些角色）
    end

    rect rgba(128, 128, 128, 0.12)
    Note over C,G: 二、找工具（client 只看得到 gateway 的幾個固定工具）
    C->>G: gateway__search_tools「訂單」（token 1）
    G->>G: 驗 token 1，看他在哪些應用程式有角色<br/>只在那些資料來源的工具裡找
    G-->>C: app-a__search_orders：說明與參數格式
    end

    rect rgba(128, 128, 128, 0.12)
    Note over C,A: 三、呼叫工具
    C->>G: gateway__call_tool<br/>name=app-a__search_orders（token 1）
    G->>K: 拿 token 1 換一張給 App A 的
    K-->>G: token 2（給 App A 的，同一個人）
    G->>A: search（token 2）
    A->>A: 照平常驗 Keycloak token<br/>只查這個人能看的資料
    A-->>G: 結果
    G-->>C: 結果
    end
```

誰連到誰（同一件事的靜態圖）：

```mermaid
flowchart LR
    subgraph clients["同仁的 MCP client（先在 Keycloak 登入，拿到 token 1）"]
        cc["Claude Code"]
        cd["Claude Desktop"]
        web["自己寫的網頁<br/>（類 ChatGPT）"]
    end

    subgraph gw["LLM Gateway"]
        mcp["POST /mcp<br/>單一入口：驗證、找工具、轉發、記錄"]
    end

    kc[("Keycloak<br/>登入、角色、換 token")]

    subgraph down["下游 MCP（各自獨立的 process）"]
        a["App A 的 MCP"]
        b["App B 的 MCP"]
        c["App C 的 MCP"]
    end

    cc -->|"token 1"| mcp
    cd -->|"token 1"| mcp
    web -->|"token 1"| mcp
    mcp <-->|"token 1 換 token 2"| kc
    mcp -->|"token 2（給 App A）"| a
    mcp -->|"token 2（給 App B）"| b
    mcp -.->|"這個人沒有角色：不顯示、不轉發"| c
```

四個重點：

1. **使用者只設定一次、只登入一次。** 一個 URL、一個 client id；登入走瀏覽器，Keycloak 已接 Kerberos，網域內的機器不用輸入帳密。
2. **gateway 不發 token、不存密碼、不自己定義權限。** 登入是 Keycloak 的，權限是各應用程式在 Keycloak 上既有的 client role，資料層級的權限留在下游。gateway 只做「導流和管控」。
3. **使用者的 token 不會被轉給下游。** gateway 用它向 Keycloak 換一張只給該應用程式的 token（token exchange，RFC 8693）。下游看到的是一張普通的 Keycloak token，寫著這個人是誰。
4. **資料來源再多，client 看到的工具數不變。** 模型先用 `gateway__search_tools` 找出需要的工具，再用 `gateway__call_tool` 呼叫。下游的工具不會全部塞進模型的 context（[決策 D14](#3-決策紀錄)、[7.3](#73-找工具階段-2)）。

### 現在做到哪裡

```mermaid
flowchart LR
    p0["階段 0<br/>Keycloak 設定與驗證<br/>（不寫程式）"]
    p1["階段 1<br/>gateway 最小端點<br/>登入 + 找工具 / 呼叫工具的外殼"]
    p2["階段 2<br/>第一個下游<br/>找工具、轉發"]
    p3["階段 3<br/>管理、稽核、指標"]
    p4["階段 4<br/>擴大：更多 client 與下游"]

    p0 --> p1 --> p2 --> p3 --> p4

    classDef done stroke-width:3px
    classDef next stroke-dasharray:6 4
    class p1 done
    class p0,p2,p3,p4 next
```

粗框是**程式已經寫好**的部分（階段 1，預設關閉）；虛線是還沒做的。階段 0 不需要 gateway，階段 1 的端點就是為了讓階段 0 之後能用真的 client 驗證整條路。各階段的內容與通過條件在[第 12 節](#12-分階段執行)。

## 2. 目標與非目標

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
| 用 API key 連 MCP | key 沒有期限，而 MCP 開的是「這個人在別的系統能看的資料」。見[決策 D2](#3-決策紀錄) |
| gateway 自己當 OAuth 授權伺服器 | 能做，但等於自己維護一套登入。有外部軟體連不上 Keycloak 時再評估（決策 D3） |
| 動態註冊 client（DCR） | Keycloak 預設等於關閉，打開要處理信任來源與清理。先用預先建立的 client（決策 D5） |
| 把每個下游的工具直接列給 client（攤平） | 資料來源會很多，全部列出會佔滿模型的 context、也讓模型選錯。改用 meta-tool（決策 D14） |
| 語意搜尋（embedding） | 先用關鍵字比對。找不準時再接 gateway 自己的 embedding 模型（[Q11](#14-未決問題)） |
| 本機（stdio）的 MCP | 下游全部是 remote MCP |
| resources、prompts、sampling、伺服器主動推送（SSE） | 先只做 tools，而且無狀態 |
| 計費、額度 | MCP 呼叫不經過模型，不計費。之後要限流再加（階段 3） |
| 沒有人在場的程式（排程、`claude -p`） | 它們跑不了瀏覽器登入。之後用 service account 的 client credentials 另外設計 |

## 3. 決策紀錄

討論過程中每個岔路選了哪一邊、為什麼。**之後要改其中一項，先回來看當初否決另一邊的理由還成不成立。**

| # | 問題 | 決定 | 否決的做法 | 理由 |
|---|---|---|---|---|
| D1 | 使用者面對幾個 MCP？ | **一個**：gateway 的 `/mcp`。下游的工具怎麼給 client 見 D14 | 每個人自己挑下游、各自設定 | 設定一次；權限與紀錄集中 |
| D2 | 使用者用什麼驗證？ | **Keycloak access token** | gateway 的 API key | 已全面轉 Keycloak；token 短效、帶角色、離職即失效；key 沒期限，外洩就等於那個人在所有下游的資料 |
| D3 | 誰是授權伺服器？ | **A：Keycloak**。gateway 只驗證 token（resource server） | B：gateway 包一層，自己當授權伺服器再轉給 Keycloak | A 是標準做法、gateway 不保管任何登入狀態；B 多一套要維護的登入與 token。B 只在「client 連不到 Keycloak」時才有價值 |
| D4 | 一個 client 一個 client id？（2026-12-09 改名） | **所有裝在使用者電腦上的工具共用一個**公開 client `llm_gateway_tools`（原本叫 `mcp-cli`） | Claude Code、Claude Desktop 各一個 | 使用者兩邊的設定一樣；client id 只代表「哪一類程式」，不代表人。loopback 轉址 Keycloak 不比對 port，所以共用可行。名字照用途取：它是「工具登入 gateway 用的」那一筆登記，不是 MCP 專用（它發的 token 是給 `llm_gateway` 的，gateway 每個收 token 的入口都收），也和命令列無關 |
| D5 | client 怎麼註冊？ | **預先建立**，把 client id 寫在設定裡發給使用者 | 動態註冊（DCR）；CIMD | Keycloak 的匿名 DCR 預設不可用（要設信任來源、有 200 個上限、強制同意畫面、不會自動清理）；CIMD 是實驗功能 |
| D6 | MCP 要不要自己的 Keycloak client？（2026-12-09 改） | **不要。gateway 只有一個 client：`llm_gateway`**。token 1 的 `aud` 是 `llm_gateway`，換 token 的也是 `llm_gateway`（用它的密鑰）。公開 client `llm_gateway_tools`（D4）仍然要有：它是裝在使用者電腦上的程式用來登入的那一筆，那些程式拿不了 `llm_gateway` 的密鑰 | 另開一個機密 client `gateway-mcp` 代表 MCP 這個資源，token 1 的 `aud` 只寫它（原本的決定） | owner 的決定：拿到 gateway 的 access token 就代表這個人登入了 gateway，不必再分「MCP 的 token」和「網頁登入的 token」；少一個 client、少一把密鑰、少一個設定（`MCP_KEYCLOAK_CLIENT_ID` 不再讀取）。代價要知道：留在使用者電腦上的 token 1 現在也能讀他自己的帳號端點、在 `POST /auth/api-key` 換出他的 API key、在站台開了 API token 時呼叫模型（[第 11 節](#11-安全考量)）；靠的是 token 短效 |
| D7 | 權限定義在哪裡？ | **沿用各應用程式在 Keycloak 既有的 client role**：token 裡有 `resource_access.app-a.roles` 就找得到、叫得動 App A 的工具 | gateway 自己一張「誰能用哪個 MCP」的表 | 不必維護第二份權限；應用程式的管理者照原本的方式給角色。是 N + M 個設定，不是 N × M |
| D8 | gateway 怎麼向下游證明「這是誰」？ | **Keycloak token exchange（RFC 8693）**：換一張 `aud` = 該應用程式的 token | (a) 把使用者的 token 原樣轉過去；(b) gateway 自己簽一張 JWT；(c) `X-On-Behalf-Of` 之類的 header | (a) 是 MCP 規格明文禁止的 token passthrough；(b) 下游得多信任一把 gateway 的金鑰，而它們本來就在驗 Keycloak 的 token；(c) 只是 gateway 的一句話，無法驗證 |
| D9 | 下游的 MCP 放哪裡？ | **各自獨立的 process**，gateway 只導流和管控 | 掛在 gateway 的 process 裡 | 各團隊自己部署、自己掛掉不影響別人；gateway 不載入別人的程式 |
| D10 | 程式放哪裡？ | **同一個 gateway process**，自己的 router、自己的 nginx location，預設關閉 | 另開一個服務 | beta 階段共用帳號、登入檢查、部署；之後流量大再拆 |
| D11 | `X-On-Behalf-Of` 用在 MCP 嗎？ | **不用**。它只給模型 API | 讓網頁後端用 service account key + header 連 MCP | 那個 header 是「應用程式說這是誰」，適合記帳，不適合開資料。網頁後端改帶使用者自己的 Keycloak token |
| D12 | 有狀態還是無狀態？ | **無狀態**：每個 POST 一個 JSON 回應，不發 session id | 有 session、SSE 串流 | gateway 多個 worker，session 需要黏著路由。代價見[第 9 節](#9-下游-mcp-的契約) |
| D13 | 誰能用 MCP？ | **和 gateway 一致**：要有網頁登入 client（`llm_gateway`）的 `read` 角色（`admin` 也算），從 token 1 讀；沒有就 403，不建帳號 | 只要 token 有效就進得來，能看到什麼由各應用程式的角色決定 | MCP 是 gateway 的一個入口，不該是繞過 gateway 使用權限的路；沒有權限的人也不會因為連過一次就在 Users 表多一個帳號。代價：`mcp` scope 要多帶 `llm_gateway` 的角色（[第 5 節](#5-keycloak-裡有什麼)） |
| D14 | 下游的工具怎麼給 client？（2026-12-06 改） | **meta-tool**：client 只看得到 gateway 自己的固定幾個工具，`gateway__search_tools`（找）和 `gateway__call_tool`（呼叫）。下游的工具仍然叫 `<server>__<tool>`，但只出現在搜尋結果和 `call_tool` 的參數裡 | 攤平：把有權限的下游工具全部列在 `tools/list`（原本的決定）；依賴 client 自己的延後載入（有些 client 有，例如 Claude Code，但自己寫的網頁和外面的軟體不一定有） | 資料來源會變得非常多，攤平會讓每個對話一開始就帶著幾百個工具的說明。代價要知道：每次使用多一輪（先找再叫）；client 不再替模型檢查參數格式，填錯要靠下游回錯誤；client 的權限提示只看得到「呼叫 gateway」，分不出是哪個工具（[Q12](#14-未決問題)）；找不找得到取決於搜尋的品質與下游的說明文字 |
| D15 | 下游登記表放哪裡？（2026-12-09） | **自己的檔案 `mcp_servers.toml`**，放在 `CONFIG_DIR`（和 `config.toml` 同一個目錄），讀寫方式照 `client_settings.json` | `config.toml` 的 `[mcp_servers.*]` 區段 | `config.toml` 一存檔就重建模型區段、重載全部的路由和定價；beta 的 MCP 改一個下游的說明，不該碰得到模型請求。獨立檔案可以照現成的做法：檔案變了各 worker 自己重讀、檔案壞了沿用上一份正確的內容。Models 頁是整份載入再整份存回的編輯器，不必為不相干的區段改它。容器掛的是整個目錄，compose 不用動。登記表裡沒有密鑰，用不到 `config.toml` 的密鑰遮蔽 |
| D16 | 資料來源那一行說明誰寫？（2026-12-09） | **預設用下游自己回報的，管理者可覆寫**：名稱取下游 `initialize` 回的 `serverInfo.title`（沒有就用 `name`），說明取它的 `instructions`（截到固定長度）；登記表有填 `title` / `description` 時用登記表的 | 只由管理者寫、必填 | 登記一個下游只要位址和 Keycloak client id；說明不會和下游實際的內容脫節。工具自己的說明本來就來自下游的 `tools/list`，信任程度相同。代價：這一行是每個有角色的人一連線就送給模型的（不像工具說明要搜尋到才出現），而且 gateway 還沒連過那個下游時拿不到它，所以要截長度、管理者要看得到實際送出的文字，沒抓到之前只有代號（見[第 10 節](#還沒有的階段-2-之後的方向不是定案)） |

## 4. 角色與名詞

| 名詞 | 是什麼 | 例子 |
|---|---|---|
| **MCP client** | 使用者手上那個會呼叫工具的程式 | Claude Code、Claude Desktop、自己寫的聊天網頁的後端 |
| **gateway** | 這個 repo。對 client 來說是一個 MCP server；對下游來說是一個 MCP client | `https://llm.company.com/mcp` |
| **下游 MCP** | 某個應用程式自己開的 remote MCP server | App A 的 `https://app-a.company.com/mcp` |
| **Keycloak client** | Keycloak 裡的一筆「程式」登記。**不是人**，是「哪個程式來要 token」或「token 是給哪個程式的」 | `llm_gateway_tools`、`llm_gateway`、`app-a` |
| **client id** | 那筆登記的名字 | `llm_gateway_tools` |
| **`azp`** | token 裡的欄位：**誰去要這張 token**（authorized party） | token 1 是 `llm_gateway_tools`；token 2 是 `llm_gateway` |
| **`aud`** | token 裡的欄位：**這張 token 是給誰用的**（audience）。收到的人要確認自己在裡面 | token 1 是 `llm_gateway`；token 2 是 `app-a` |
| **client role** | 某個人在某個應用程式裡的角色，定義在該應用程式的 Keycloak client 上 | 王小明在 `app-a` 是 `viewer` |
| **token 1** | 使用者登入後 client 拿到、送給 gateway 的 access token | `azp=llm_gateway_tools`、`aud=llm_gateway` |
| **token 2** | gateway 拿 token 1 向 Keycloak 換來、送給下游的 access token | `azp=llm_gateway`、`aud=app-a` |

## 5. Keycloak 裡有什麼

全部在**同一個 realm**。各應用程式的 client 與角色不動；gateway 既有的 client `llm_gateway`（網頁登入用的那個）多開一個能力（Standard token exchange）；新增兩樣：一個給人登入的公開 client（`llm_gateway_tools`）、一個 client scope（`mcp`）。**MCP 沒有自己的 client**（[D6](#3-決策紀錄)）。

**誰能用 MCP，和誰能用 gateway 一致**：這個人要有 `llm_gateway` 的 `read` 角色（`admin` 也算），和 dashboard、帳號端點、`POST /auth/api-key` 同一個條件。沒有的人即使在某個應用程式有角色，也會被 403，gateway 不會替他建帳號。所以 token 1 除了應用程式的角色，還要帶著 `llm_gateway` 的角色（放在 `resource_access.llm_gateway.roles`），`aud` 寫 `llm_gateway`。這張 token 和網頁登入的 token 是同一種：gateway 的每個收 SSO token 的入口都收它。

```mermaid
flowchart TB
    subgraph realm["Keycloak realm（同一個）"]
        direction TB

        subgraph existing["既有"]
            lg["llm_gateway<br/>gateway 唯一的 client（機密，有密鑰）<br/>網頁登入（oauth2-proxy）<br/>新開：Standard token exchange"]
            appa["app-a<br/>roles: viewer, editor"]
            appb["app-b<br/>roles: reader"]
            appc["app-c<br/>roles: editor"]
        end

        subgraph added["新增"]
            cli["llm_gateway_tools<br/>公開 client（沒有密鑰），PKCE<br/>給使用者電腦上的工具登入用"]
            scope["client scope: mcp<br/>1. 把 llm_gateway 放進 aud<br/>2. 帶出 llm_gateway 的 read<br/>和 app-a/b/c 的角色"]
        end

        cli -->|"預設帶這個 scope"| scope
        scope -->|"aud ＋ 角色對應（read / admin）"| lg
        scope -.->|"角色對應"| appa
        scope -.->|"角色對應"| appb
        scope -.->|"角色對應"| appc
        lg -.->|"可以為這些 client 換 token"| appa
        lg -.-> appb
        lg -.-> appc
    end

    user(["王小明<br/>llm_gateway: read<br/>app-a: viewer<br/>app-c: editor"])
    user -->|"用它登入"| cli
```

### 為什麼不會變成 N × M

擔心的是「每個 client × 每個下游都要設定一次」。實際上每樣東西只登記一次：

```mermaid
flowchart LR
    subgraph n["N 種 client：各登記一次"]
        c1["llm_gateway_tools<br/>（Claude Code + Desktop）"]
        c2["chat-web<br/>（自己寫的網頁）"]
    end
    s["client scope: mcp"]
    subgraph m["M 個下游：各登記一次"]
        d1["app-a"]
        d2["app-b"]
        d3["app-c"]
    end
    c1 --> s
    c2 --> s
    s --> d1
    s --> d2
    s --> d3
```

- 新增一種 client：建一個 client，把 `mcp` scope 指給它。**不必碰任何下游。**
- 新增一個下游：把它的角色加進 `mcp` scope 的對應、在 gateway 的設定加一筆。**不必碰任何 client。**
- 給某人某個下游的權限：在該應用程式的 client 上給他角色，和今天給網頁權限的動作一樣。
- 讓某人能用 MCP：他本來就要有 `llm_gateway` 的 `read`（能開 dashboard 的人都有），不必另外給。

### 每個 client 的設定

| Client | 類型 | 重點設定 | 為什麼 |
|---|---|---|---|
| `llm_gateway_tools` | 公開（Client authentication **Off**） | Standard flow **On**，其餘流程 Off；PKCE 方法 `S256`；Valid redirect URIs `http://localhost/callback`、`http://127.0.0.1/callback`；Consent **Off**；預設 scope 加 `mcp`、**拿掉 `roles`**；Full scope allowed **Off** | 裝在使用者電腦上，不能有密鑰，所以靠 PKCE，也因此不能直接用 `llm_gateway` 登入。拿掉預設的 `roles` scope，token 1 的 `aud` 才只有 `llm_gateway`（那個 scope 的 audience resolve 會把有角色的 client 都加進 `aud`，token 1 就能直接拿去打 App A，繞過 gateway） |
| `llm_gateway`（既有） | 機密（Client authentication **On**） | 登入的設定不動（它本來就是 oauth2-proxy 用的）；**Standard token exchange On**；要拿得到 app-a/b/c 的角色（Full scope allowed 是預設的 On 就有；關掉的話把 `mcp` scope 也指給它） | 它是 token 1 的 audience，也是換 token 的請求者。token 2 的內容是照**這個** client 的 scope 算出來的，所以它要拿得到下游的角色。密鑰就是 oauth2-proxy 用的那一把，gateway 另外放在 `KEYCLOAK_CLIENT_SECRET` |
| `mcp`（client scope） | Default | Mapper 1：Audience → `llm_gateway`（加到 access token）；Mapper 2：User Client Role → `resource_access.${client_id}.roles`；Scope 分頁：對應 `llm_gateway` 的 `read`、`admin`，以及 app-a/b/c 的角色 | 一個 scope 同時決定「token 是給 gateway 的」、「這個人能不能用 gateway」和「帶哪些應用程式的角色」 |
| `app-a` … | 既有 | 不動。**要確認的只有一件事**：它驗證 token 時看的是 `aud` 包含自己（token 2 會符合），而不是 `azp` 等於自己（token 2 的 `azp` 是 `llm_gateway`，不會符合） | 見[未決問題 Q1](#14-未決問題) |

逐步操作與每一步怎麼驗證在[階段 0](#階段-0keycloak-設定與驗證不寫程式)。

## 6. 兩張 token

整個設計就是這兩張 token 的差別。

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    C->>G: token 1
    Note over C,G: token 1<br/>azp（誰去要的）= llm_gateway_tools<br/>aud（給誰用的）= llm_gateway<br/>preferred_username = wang<br/>角色：app-a viewer、app-c editor

    G->>K: 換 token：我是 llm_gateway（附密鑰）<br/>subject_token = token 1、audience = app-a
    K->>K: llm_gateway 在 token 1 的 aud 裡？<br/>wang 還啟用？在 app-a 有角色？
    K-->>G: token 2
    Note over G,K: token 2<br/>azp = llm_gateway<br/>aud = app-a<br/>preferred_username = wang<br/>角色：app-a viewer

    G->>A: token 2
    A-->>G: 通過：aud 是我，Keycloak 簽的，這是 wang

    C-xA: 如果有人拿 token 1 直接來
    A--xC: 拒絕：aud 不是我
```

| | token 1 | token 2 |
|---|---|---|
| 誰拿到 | 使用者的 MCP client | gateway（只在記憶體裡） |
| 誰去要的（`azp`） | `llm_gateway_tools` | `llm_gateway` |
| 給誰用（`aud`） | `llm_gateway` | `app-a` |
| 帶哪些角色 | 這個人在所有下游的角色（gateway 用來決定顯示哪些工具） | 只有 `app-a` 的 |
| 送去 App A 會怎樣 | **被拒絕**：`aud` 不是 `app-a` | 通過：就是一張給 `app-a` 的 Keycloak token |
| 送去 gateway 的帳號端點 / `POST /auth/api-key` | **通過**：它就是發給 `llm_gateway` 的 token，和網頁登入的同一種（[D6](#3-決策紀錄)）。讀到的是這個人自己的資料、換到的是他自己的 key | 被拒絕：`aud` 是 `app-a` |
| 有效多久 | realm 的 access token 期限（預設 5 分鐘），client 用 refresh token 續 | 不超過 token 1 的到期時間 |

**為什麼不直接把 token 1 轉給 App A**（token passthrough）：那樣 App A 收到的是一張「給 gateway 的」token。它如果照規矩檢查 `aud` 就會拒絕；如果不檢查，就代表任何拿到 token 1 的東西（包括其他下游）都能冒用它去打 App A。換一張只給 App A 的，每個下游拿到的 token 都只在它自己那裡有用。

**gateway 需要什麼**：`llm_gateway` 的密鑰（`KEYCLOAK_CLIENT_SECRET`，只在 `.env`；和 oauth2-proxy 的 `OAUTH2_CLIENT_SECRET` 是同一把）。不需要任何簽章金鑰：兩張 token 都是 Keycloak 簽的。

## 7. 流程

### 7.0 總開關：`MCP_GATEWAY_ENABLED`

這個變數只回答一件事：**這個 gateway 要不要提供 MCP 入口**。預設是關的，關著的時候 gateway 和沒有這個功能時一模一樣。

它管的是兩條路徑，其他什麼都不動：

| 路徑 | 關著 | 開著 |
|---|---|---|
| `POST /mcp` | 404 | 進入 [7.2](#72-每個請求gateway-檢查什麼) 的檢查 |
| `GET /.well-known/oauth-protected-resource`、`.../mcp` | 404 | 200：告訴 client 去哪個 realm 登入 |
| 模型 API、帳號端點、dashboard、管理頁、排程工作、帳單 | 不變 | 不變（MCP 不計費、沒有自己的資料表、沒有排程工作） |

**光把它設成 `true` 不夠**。真的會開，要三件事同時成立，少一件就還是 404：

1. `MCP_GATEWAY_ENABLED` 是 `true`（`1`、`on`、`yes` 也算；其他任何值，包含打錯字，都是關）。
2. `SSO_PROVIDER=keycloak`：MCP 的帳號就是網頁登入建立的那些帳號，token 也是同一種，所以不能和 AuthCenter 並存。
3. `KEYCLOAK_ISSUER_URL` 有設：沒有 realm 就沒有地方登入。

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
        G-->>C: 照 7.2 檢查：401 / 403 / 200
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
- **開了還要 nginx 的設定**。`/mcp` 和 `/.well-known/oauth-protected-resource` 要有自己的 location、前面不能有 oauth2-proxy，否則 client 收到的是 302 而不是 401（[7.1](#71-第一次連線與登入) 的說明）。
- **開了不等於能換 token**。沒設 `KEYCLOAK_CLIENT_SECRET` 時，登入和找工具都正常，只有換 token 會回「沒設定」。
- **它不決定誰能用**。誰進得來是 token 和 `read` 角色決定的（7.2）；哪些 client 可以帶人進來是 `MCP_ALLOWED_CLIENTS`。
- **要緊急關掉**：把它拿掉或設成 `false`，重啟。已登入的 client 下一個請求就收到 404；模型 API 和 dashboard 完全不受影響。
- **檢查設定對不對**：`uv run python scripts/mcp_preflight.py`，只讀不寫，會說三個條件哪一個不成立。

### 7.1 第一次連線與登入

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant C as MCP client<br/>（Claude Code）
    participant B as 瀏覽器
    participant G as Gateway<br/>POST /mcp
    participant K as Keycloak

    U->>C: 設定一次：URL + client id
    C->>G: POST /mcp（沒有 token）
    G-->>C: 401 + WWW-Authenticate<br/>resource_metadata=".../.well-known/oauth-protected-resource/mcp"
    C->>G: GET /.well-known/oauth-protected-resource/mcp
    G-->>C: resource=.../mcp<br/>authorization_servers=[Keycloak realm]
    C->>K: 讀 realm 的 metadata（授權端點、token 端點）
    C->>B: 開啟授權網址（client_id=llm_gateway_tools、PKCE challenge）
    B->>K: 登入頁
    Note over B,K: 網域內的機器：Kerberos 自動完成，<br/>使用者不必輸入帳密
    K-->>B: 轉回 http://localhost:PORT/callback?code=...
    B->>C: code（client 在本機開的臨時 port）
    C->>K: code + PKCE verifier 換 token
    K-->>C: token 1（access）+ refresh token
    C->>G: POST /mcp initialize（Bearer token 1）
    G->>G: 驗簽章、issuer、期限、是發給 llm_gateway 的<br/>找到或建立帳號，檢查是否停用
    G-->>C: 200 initialize 結果
```

使用者實際看到的：設定一次、瀏覽器閃一下（或完全沒感覺）、完成。之後 client 自己用 refresh token 續期。

**gateway 在這段只做兩件事**：回 401 並指路（步驟 3、5），以及驗證 token（步驟 14）。步驟 6 到 12 是 client 和 Keycloak 之間的標準 OAuth，gateway 不經手、不保存任何東西。

> nginx 一定要讓 `/mcp` 的 401 原樣回到 client。落到走 oauth2-proxy 的 `location /` 會變成 302 轉到登入頁，MCP client 不會跟著轉，只會顯示連不上。範例設定見 `deploy/llm-gateway-example.nginx.conf` 的 `location = /mcp`。

### 7.2 每個請求，gateway 檢查什麼

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway（get_mcp_caller）
    participant K as Keycloak
    participant D as gateway 的資料庫

    C->>G: POST /mcp

    G->>G: 1 MCP gateway 開著嗎？<br/>（MCP_GATEWAY_ENABLED，且登入是 Keycloak）
    break 沒開
        G-->>C: 404
    end

    G->>G: 2 有 Bearer token？
    break 沒有
        G-->>C: 401 + 去哪裡登入（WWW-Authenticate）
    end

    G-->>K: （金鑰不在快取時才讀一次）
    G->>G: 3 Keycloak 簽的、沒過期、是 access token？
    break 不是（API key 落在這裡）
        G-->>C: 401 invalid_token
    end

    G->>G: 4 是發給 llm_gateway 的？<br/>（aud 包含它，或 azp 就是它）
    break 不是（別的 client 的 token 落在這裡）
        G-->>C: 401 invalid_token
    end

    G->>G: 5 azp 在 MCP_ALLOWED_CLIENTS？（沒設定 = 不限）
    break 不在
        G-->>C: 403
    end

    G->>G: 6 有 llm_gateway 的 read 角色？<br/>（admin 也算，和 dashboard 同一個條件）
    break 沒有（不建帳號）
        G-->>C: 403
    end

    G->>D: 7 找帳號（第一次來就建立）
    D-->>G: 帳號
    break 是 service account 的名字，或已停用
        G-->>C: 403
    end

    G->>G: 處理 MCP 訊息
    G-->>C: 200
```

第 4 步和網頁登入的檢查是同一條規則（`keycloak._issued_for`）：能進 MCP 的 token 就是網頁登入收的 token，反過來也一樣（[D6](#3-決策紀錄)）。第 6 步讓 MCP 和 gateway 的其他入口一致：**能用 gateway 的人才能用 MCP**（`llm_gateway` 的 `read`），而且先檢查、後建帳號，沒有權限的人不會在 Users 表留下帳號。

和其他入口的差別（[牽動的規則](#13--牽動規則)）：這裡**不查 IP 白名單、不計入錯誤 key 的鎖定**。兩者都是針對 API key 的防護；簽過的 token 猜不出來，而一間辦公室同時有幾個人的 token 過期會讓整個出口 IP 被鎖。

### 7.3 找工具（階段 2）

client 的 `tools/list` 永遠只有 gateway 自己的工具，和後面接了幾個資料來源無關：

| 工具 | 做什麼 | 回什麼 |
|---|---|---|
| `gateway__search_tools`（`query`、選填 `source`、`limit`） | 在**這個人用得到的**資料來源裡找工具 | 最多 `limit` 個（預設 5、上限 10）：工具全名 `<server>__<tool>`、來自哪個資料來源、說明、參數格式（inputSchema） |
| `gateway__list_sources` | 這個人用得到哪些資料來源 | 代號、名稱、一行說明（下游自己回報的，或管理者覆寫的，[D16](#3-決策紀錄)）、工具數 |
| `gateway__call_tool`（`name`、`arguments`） | 呼叫一個找到的工具（[7.4](#74-呼叫工具階段-2)） | 下游的結果，原樣 |
| （不在清單裡）`gateway__whoami`、`gateway__exchange_check` | 診斷用（可關）。它們是 gateway 自己這個資料來源（代號 `gateway`）的工具，和下游的工具一樣**要先搜尋、再經 `gateway__call_tool` 呼叫** | 見[第 10 節](#已經有的階段-1) |

**模型怎麼知道後面有什麼資料來源**：寫在 `gateway__search_tools` 的說明裡，而且是**這個人自己的**清單（每個資料來源一行：名稱與說明）。資料來源多到放不下時（超過約 20 個）只列數量，請模型先呼叫 `gateway__list_sources`。這一行預設是下游自己在 `initialize` 回報的名稱與使用說明（`serverInfo.title`、`instructions`，截到固定長度），管理者在登記表有填就用管理者的（[D16](#3-決策紀錄)）。它講的是整個資料來源，不是各個工具：工具各自的說明來自下游的 `tools/list`，搜尋到才交給模型。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP
    participant X as App B 的 MCP

    C->>G: tools/list（token 1）
    G->>G: 讀 token 1 的 resource_access<br/>→ 有角色：app-a、app-c
    G-->>C: gateway__search_tools（說明裡列著 App A、App C）<br/>gateway__list_sources、gateway__call_tool

    Note over C: 模型需要查訂單
    C->>G: gateway__search_tools<br/>query=「訂單 查詢」（token 1）
    G->>G: 可以找的範圍 =「已登記的下游」∩「這個人有角色的」

    alt App A 的工具目錄在快取裡
        G->>G: 直接用快取
    else 不在
        G->>K: token exchange（audience=app-a）
        K-->>G: token 2
        G->>A: initialize（token 2）
        A-->>G: 名稱、使用說明（資料來源那一行，D16）
        G->>A: tools/list（token 2）
        A-->>G: search_orders、get_customer ...
        G->>G: 存進快取（每個下游一份）
    end

    Note over G,X: App B：這個人沒有角色<br/>不換 token、不連線、不在搜尋範圍裡

    G->>G: 在範圍內比對名稱、說明、關鍵字
    G-->>C: app-a__search_orders<br/>說明 + 參數格式
```

- 工具全名是 `<server>__<tool>`，避免兩個下游都有 `search` 而撞名；呼叫時 gateway 依前綴知道要轉給誰。
- **搜尋範圍只有這個人有角色的資料來源**：沒有權限的下游不會出現在結果裡，也不會出現在說明或 `list_sources` 裡。能找到工具不代表能查到資料：資料權限由下游用 token 2 判斷。
- 工具目錄**每個下游快取一份**，所以下游必須對所有人回同一份清單（[契約](#9-下游-mcp-的契約)）。第一次搜尋時還沒抓過的下游會平行去抓（有並行上限與短逾時），來不及的這次不列入，結果裡會註明還有幾個資料來源沒載入。
- 比對先用關鍵字（工具名稱、說明、資料來源的名稱與管理者填的關鍵字）。中文問題對英文說明會找不準，所以登記時可以填中英關鍵字；還是不夠時改用語意搜尋（[Q11](#14-未決問題)）。
- 下游掛掉或逾時：它的工具暫時找不到，其他資料來源照常。

### 7.4 呼叫工具（階段 2）

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    C->>G: tools/call gateway__call_tool<br/>name=app-a__search_orders<br/>arguments={...}（token 1）
    G->>G: 前綴 app-a → 下游 App A<br/>再查一次：token 1 有 app-a 的角色？<br/>這個工具在 App A 的目錄裡？

    alt 沒有角色，或沒有這個工具
        G-->>C: 工具錯誤：Unknown tool（請先搜尋）
    else 有
        opt 這個人 × App A 的 token 2 不在快取或快過期
            G->>K: POST token 端點<br/>grant_type=token-exchange<br/>client=llm_gateway + 密鑰<br/>subject_token=token 1<br/>audience=app-a
            K->>K: llm_gateway 在 token 1 的 aud 裡？<br/>這個人還啟用、session 還在？<br/>他在 app-a 有角色？
            K-->>G: token 2（aud=app-a）
        end
        G->>A: tools/call search_orders（Bearer token 2）
        A->>A: 照平常驗 Keycloak token<br/>→ 這是 wang、角色 viewer<br/>→ 檢查參數，只查他能看的資料
        A-->>G: 結果
        G->>G: 記錄：誰、哪個下游的哪個工具、成功與否、耗時<br/>（不記參數與結果）
        G-->>C: 結果（原樣）
    end
```

- 沒有權限的工具回「不存在」而不是「沒有權限」：和 `/v1/models` 隱藏雲端模型同一個原則，不洩漏有哪些下游。它是**工具的錯誤結果**（`isError`），不是協定錯誤，模型看得到並且可以重新搜尋。
- 參數由下游檢查：gateway 只確認 `arguments` 是一個物件，原樣轉過去；填錯時下游的錯誤訊息原樣回給模型。client 不知道裡面那個工具的參數格式，所以不會替模型把關。
- 紀錄裡寫的是裡面那個工具（`app-a__search_orders`），不是 `gateway__call_tool`；gateway 不認得的名稱記成 `unknown`，不照 client 送來的字寫。
- token 2 快取在 worker 的記憶體裡（每人 × 每個下游），不寫資料庫、不寫 log。
- Keycloak 拒絕交換（例如角色剛被拿掉）：回工具錯誤，之後的搜尋也不再包含該下游。

### 7.5 token 的一生：續期、權限變更、離職

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    Note over C,A: 平常：token 1 約 5 分鐘到期
    C->>K: refresh token 換新的 token 1
    K-->>C: 新的 token 1（角色是當下的）
    C->>G: 之後的請求帶新的 token 1

    Note over C,A: 管理者拿掉 wang 在 app-a 的角色
    C->>K: 下一次續期
    K-->>C: token 1 不再有 app-a
    C->>G: gateway__search_tools / gateway__call_tool
    G-->>C: 搜尋不到 app-a 的工具，呼叫回 Unknown tool
    Note over G: 最長延遲 = 一張 access token 的期限<br/>（token 2 不會比 token 1 活得久）

    Note over C,A: wang 離職：Keycloak 帳號停用
    C->>K: 續期
    K-->>C: 拒絕
    C->>G: 舊的 token 1（還沒過期的幾分鐘內）
    G->>K: token exchange
    K-->>G: 拒絕（使用者已停用）
    Note over G: gateway 的離職檢查（OFFBOARDING_MODE=enforce）<br/>停用帳號後，連 token 1 都直接 403
```

| 事件 | 多久生效 | 靠什麼 |
|---|---|---|
| 拿掉某個下游的角色 | 最長一張 access token 的期限（預設 5 分鐘） | 續期後的 token 1 不帶該角色；token 2 的期限不超過 token 1 |
| Keycloak 停用帳號 | 新的工具呼叫：立刻（交換被拒）。已換到的 token 2：到它過期 | Keycloak 在續期和交換時都檢查使用者狀態 |
| gateway 停用帳號 | 立刻 | `get_mcp_caller` 每個請求都查 |
| 使用者登出 / session 結束 | 續期失敗後 | refresh token 綁在 session 上 |

用 AD 同步進來的使用者要另外確認：AD 的停用狀態有對應到 Keycloak 的 enabled（[Q5](#14-未決問題)）。

### 7.6 出錯時，使用者看到什麼

| 情況 | gateway 回什麼 | 使用者看到 / 該做什麼 |
|---|---|---|
| 還沒登入、token 過期且續不了 | 401 + 登入資訊 | client 自動開瀏覽器重新登入 |
| 設定裡放了 API key | 401 | 連不上。把 key 拿掉，改用登入 |
| nginx 沒有 `/mcp` 的 location | 302 到登入頁（不是 gateway 回的） | client 顯示連不上。補 nginx 設定 |
| 這個人沒有 gateway 的 `read` 角色 | 403 `Insufficient scope: 'read' required.` | 登入成功但連不上。先申請 gateway 的使用權限（和開 dashboard 同一個） |
| token 不是發給 `llm_gateway` 的（`aud` 沒有它，`azp` 也不是它） | 401 | 每個人都連不上：`mcp` scope 的 Audience mapper 沒設成 `llm_gateway`，或 `llm_gateway_tools` 沒帶這個 scope |
| 登入用的 client 不在 `MCP_ALLOWED_CLIENTS` | 403 `The program that signed you in is not one this gateway accepts.` | 每個人都連不上：`.env` 的名單和 Keycloak 上的 client id 不一致（例如名單還寫著舊名字） |
| 這個人沒有任何下游的角色 | 200，搜尋沒有結果，`list_sources` 是空的 | 連得上，但找不到工具。去申請該應用程式的角色 |
| 呼叫了沒有權限或不存在的工具 | 工具錯誤 `Unknown tool` | 模型會重新搜尋或改用別的做法 |
| 參數填錯 | 下游的錯誤，原樣當成工具錯誤回去 | 模型看到錯誤後重填 |
| 搜尋找不到該有的工具 | 200，結果是空的或不相關 | 換關鍵字；常發生的話是該資料來源的說明或關鍵字要補（管理者） |
| 下游掛了 | 該下游的工具暫時找不到；呼叫中則回工具錯誤 | 其他資料來源照常 |
| Keycloak 掛了 | 已登入的人：token 1 驗證照常（金鑰有快取），新的交換失敗 → 工具錯誤 | 已快取 token 2 的工具可用到它過期；無法新登入 |
| MCP gateway 沒開 | 404 | 連不上 |

### 7.7 逾時與失敗處理

[7.6](#76-出錯時使用者看到什麼) 是從使用者看出去的樣子；這一節是 gateway 自己怎麼處理：每一段等多久、出錯時用哪一種方式回、哪些會重試。標「已做」的是現在的程式，標「階段 2」的是接下游時要照做的方向，動工時定案。

**錯誤用三種方式回，看是誰該知道**

| 方式 | 什麼時候 | 例子 | 誰看得到 |
|---|---|---|---|
| HTTP 狀態 | 還沒讀到 MCP 訊息就擋下來 | 401（沒登入、token 無效）、403（沒有 `read` 角色、帳號停用）、404（沒開）、413（訊息超過 1 MB） | client 程式 |
| JSON-RPC 錯誤 | 訊息本身不對，或 gateway 自己出錯 | 內容不是 JSON（-32700，HTTP 400）、方法不存在（-32601）、`params` 不對（-32602）、gateway 內部錯誤（-32603） | client 程式。模型通常看不到 |
| 工具錯誤（結果帶 `isError`） | 和「被呼叫的那個工具」有關的一切 | 工具不存在或沒權限、參數不對、下游逾時或壞掉、換不到 token | **模型**：它可以改參數、重新搜尋，或告訴使用者 |

原則：模型有辦法處理的，一律回工具錯誤。下游壞掉如果回成 JSON-RPC 錯誤，很多 client 只會顯示「工具呼叫失敗」，模型不知道原因，也不會改用別的資料來源。

**每一段等多久**

| 哪一段 | 上限 | 狀態 | 超過時 |
|---|---|---|---|
| 驗 token 1 | 不連線（用快取的簽章金鑰） | 已做 | 不適用 |
| 讀 Keycloak 的簽章金鑰 | 5 秒；最多每 30 秒重試一次 | 已做 | 沿用已知的金鑰；用新金鑰簽的 token 這段時間是 401 |
| 跟 Keycloak 換 token 2 | 連線、讀取各 10 秒 | 已做 | 工具錯誤 `unreachable`，只寫例外的類型 |
| 排隊等換 token 的執行緒（共 4 條） | **現在沒有上限** | 缺口，階段 2 補 | 見下方「已知的缺口」 |
| 抓一個下游的工具目錄（`initialize` + `tools/list`） | 短逾時（方向：5 秒），有並行上限 | 階段 2 | 這次搜尋不列入該下游，結果註明還有幾個資料來源沒載入；下次搜尋再試 |
| 轉發 `tools/call` 給下游 | 每個下游的 `timeout_s`，預設 60 秒 | 階段 2 | 工具錯誤，說明是逾時；**不重送** |
| 整個請求（nginx `proxy_read_timeout`） | 300 秒 | 已做（nginx 範例） | nginx 回 504，client 當成連線失敗 |

`timeout_s` 要比 nginx 的 300 秒短，也要比 client 自己的工具逾時短，否則使用者看到的是連線斷掉而不是一句說得清楚的錯誤。讀登記表時超過上限的值不接受（方向：最多 240 秒）。

**一次工具呼叫，哪裡會失敗**

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as gateway
    participant K as Keycloak
    participant A as 下游 App A

    C->>G: tools/call gateway__call_tool（app-a__search_orders）
    G->>G: 驗 token 1、查這個人在 app-a 的角色
    alt 沒有這個工具，或沒有角色
        G-->>C: 工具錯誤：Unknown tool
    else 有
        opt 沒有快取的 token 2
            G->>K: 交換（最多 10 秒）
            alt Keycloak 拒絕
                K-->>G: 400
                G-->>C: 工具錯誤：換不到這個資料來源的憑證
            else 連不上或逾時
                G-->>C: 工具錯誤：暫時無法取得憑證
            end
        end
        Note over G,A: 手上有 token 2 才往下
        G->>A: tools/call（token 2，最多 timeout_s）
        alt 200，工具結果
            A-->>G: 結果（isError 與否都算）
            G-->>C: 原樣回傳
        else 401
            A-->>G: 401
            G->>G: 丟掉快取的 token 2
            G->>K: 重新交換一次
            G->>A: 再送一次（只有 401 才會）
            A-->>G: 結果，或又是 401
            G-->>C: 結果；又是 401 就回工具錯誤
        else 逾時、連不上、5xx、回的不是 JSON
            G-->>C: 工具錯誤：這個資料來源暫時無法使用
        end
    end
    G->>G: 記錄：誰、哪個工具、成功與否、耗時、失敗的種類
```

**各種失敗怎麼處理**

| 失敗 | 回給 client | 重試？ | 之後 |
|---|---|---|---|
| Keycloak 拒絕交換（角色被拿掉、使用者停用） | 工具錯誤 | 不重試 | 丟掉這個人對該下游的 token 2；之後的搜尋不含該下游 |
| Keycloak 連不上或逾時 | 工具錯誤 | 不重試 | 已快取的 token 2 照用到過期。失敗的結果**不快取**，下一次呼叫會再試 |
| 下游連不上（連線被拒、DNS、TLS） | 工具錯誤 | 不重試 | 計入該下游的連續失敗 |
| 下游逾時 | 工具錯誤，說明是逾時 | **絕不重送**：請求可能已經執行了，工具可能有寫入 | 同上 |
| 下游回 401 | 重換 token 2 再送一次；還是 401 才回工具錯誤 | 只這一次。401 代表下游沒有執行 | 連續發生代表 `audience` 設錯或下游沒檢查對 `aud`，管理頁要看得出來 |
| 下游回 403 | 工具錯誤 | 不重試 | 下游認得這個人但不讓他用；不是 gateway 的問題 |
| 下游回 5xx | 工具錯誤 | 不重試 | 計入連續失敗 |
| 下游回的不是 JSON、是 event stream、或格式不對 | 工具錯誤 | 不重試 | 違反[契約](#9-下游-mcp-的契約)，log 寫明是哪一種 |
| 下游回 JSON-RPC 錯誤（例如沒有這個工具） | 工具錯誤 | 不重試 | 目錄可能過期了，標記該下游下次搜尋時重抓 |
| 下游回工具錯誤（`isError`） | 原樣回傳 | 不重試 | 這是正常結果，不算下游失敗 |
| 下游的回應太大 | 工具錯誤，請模型縮小查詢範圍 | 不重試 | 上限階段 2 定（方向：1 MB，和進來的訊息一樣） |
| client 中途斷線 | 沒有人收 | 不適用 | 對下游的請求跟著取消；下游可能已經執行 |
| gateway 自己的程式出錯 | JSON-RPC -32603，固定一句話 | 不重試 | log 寫帳號、方法、例外的類型 |

**回給模型的錯誤裡有什麼**

- gateway 自己產生的錯誤是固定的句子加上資料來源的代號，**不含**下游的網址、主機名稱、例外的文字或任何 token：和模型 API 的 502 一樣只給種類（`redact.downstream_error_detail` 的做法）。完整的原因寫在 log。
- 下游自己回的工具錯誤是它寫給模型看的，原樣轉回。下游不該在裡面放內部資訊（[契約](#9-下游-mcp-的契約)）。
- log 寫帳號、登入的 client、工具名稱、失敗的種類與例外的**類型**。不寫參數、結果與 token。httpx 的逾時轉成字串是空的，所以一定要寫類型。

**一個下游壞了，不能拖累別的**

- 下游有自己的 httpx client：獨立的連線池與逾時，不和模型請求共用（[階段 2](#12-分階段執行)）。
- 每個下游有並行上限（方向：每個 worker 幾條）。滿了就直接回工具錯誤，不排隊：一個回應很慢的下游不能佔住所有連線。
- 連續失敗達到次數後暫停該下游一小段時間（方向：連續 5 次、暫停 30 秒）：這段時間的呼叫直接回工具錯誤，搜尋不列它，不必每個人都等滿 60 秒才知道它壞了。時間到放一個請求過去試，成功就恢復。
- 換 token 用自己的 4 條執行緒，不佔用寫 `usage_logs`、跑排程與驗 API key 的執行緒（已做）。
- 紀錄與指標失敗不影響請求（階段 3，照既有的原則包起來）。

**已知的缺口（階段 2 動工時處理）**

| 缺口 | 現在的行為 | 要補的 |
|---|---|---|
| 換 token 的排隊沒有上限 | Keycloak 沒回應時，4 條執行緒各等 10 秒，後面的請求在佇列裡排，等的時間會累加。現在只有診斷工具 `gateway__exchange_check` 會換，影響很小 | 接下游之前加上「排隊加等待的總時限」（方向：15 秒），超過就回工具錯誤，不再排 |
| token 2 快取沒有筆數上限 | 還沒有快取 | 訂上限，滿了丟最舊的；過期的在讀取時清掉 |
| 換 token 的 10 秒是每個階段各 10 秒 | 連線 10 秒加讀取 10 秒，最壞情況比 10 秒長 | 有了上面的總時限就一併蓋住 |
| 下游回應大小、每個下游的並行上限、暫停的次數與時間 | 還沒有 | 上面標「方向」的數字，用第一個下游實際量過再定 |

## 8. 各種 client 怎麼連

| Client | 登入方式 | 使用者要做的事 | 確認程度 |
|---|---|---|---|
| **Claude Code**（有瀏覽器的機器） | 內建的 MCP OAuth，預先建立的 client id | 設定一次；第一次用時瀏覽器閃一下 | 依官方文件；階段 1 實測 |
| **Claude Code**（SSH 進去的 Linux 主機） | 同上，但它印出網址，在自己電腦的瀏覽器開、把轉回來的網址貼回去 | 多一個複製貼上。主機本身不需要 Kerberos ticket：登入發生在自己電腦的瀏覽器 | 依官方文件；階段 2 實測 |
| **Claude Desktop** | 只有「第三方部署模式」會從使用者的電腦直接連（管理者派送 `managedMcpServers`）；一般的自訂 connector 是從 Anthropic 的雲端連，連不到內網的 gateway | 管理者派送設定，使用者不用做事 | 依官方文件，**未實測**；先確認公司的 Desktop 是不是這個模式（[Q2](#14-未決問題)） |
| **自己寫的網頁**（類 ChatGPT） | 網頁本來就讓使用者用 Keycloak 登入。把 `mcp` scope 指給網頁的 client，它後端拿到的 token 就帶 `aud=llm_gateway`，直接帶去打 `/mcp`。那個 client 和 `llm_gateway_tools` 一樣拿掉 `roles` scope、Full scope allowed Off，`aud` 才不會多出各應用程式 | 無（和登入網頁是同一次） | 設計；階段 4 |
| **外面的軟體** | 要支援 MCP 的 OAuth，並且能填預先建立的 client id | 依軟體而定。每種軟體在 Keycloak 建一個 client（N + M 的 N） | 逐一確認（[Q6](#14-未決問題)） |
| **沒有人在場的程式**（排程、`claude -p`、CI） | beta 不支援：它們跑不了瀏覽器登入 | – | 之後另外設計 |

### Claude Code 的設定

所有人相同，可以放在專案的 `.mcp.json` 或由公司派送：

```json
{
  "mcpServers": {
    "company": {
      "type": "http",
      "url": "https://llm.company.com/mcp",
      "oauth": {
        "clientId": "llm_gateway_tools"
      }
    }
  }
}
```

或用指令：

```bash
claude mcp add --transport http --client-id llm_gateway_tools company https://llm.company.com/mcp
```

之後在 Claude Code 裡用 `/mcp` 選這個 server 登入一次。幾個已知的行為（階段 1 要對著實際版本確認）：

- **不要**在設定裡放 `Authorization` header：放了它就不會走 OAuth。
- Keycloak 26.4 以上有 RFC 8414 的 metadata，不需要 `oauth.authServerMetadataUrl`；較舊的版本要用它指到 realm 的 `.well-known/openid-configuration`。
- callback 的 port 不必固定：`llm_gateway_tools` 登記的是不含 port 的 `http://localhost/callback`，Keycloak 對 loopback 位址不比對 port。要固定也可以（`oauth.callbackPort`）。
- access token 只有 5 分鐘時，需要 Claude Code 2.1.336 以上（修正了每次請求前都重新續期的問題）。這個版本門檻可以放進 client rules 的 `CC003`。
- 工具在 Claude Code 裡顯示為 `mcp__company__app-a__search`；模型可用的工具名稱最長 64 個字元，所以下游的代號要短。

### 為什麼網頁後端不用 `X-On-Behalf-Of`

`X-On-Behalf-Of` 是模型 API 的機制：應用程式用自己的 service account key，加一個 header 說「這是替 wang 送的」，gateway 就記在 wang 的帳上。那是**應用程式的一句話**，適合記帳，不適合拿來開資料。

MCP 開的是 wang 在別的系統能看的資料，所以要的是 wang 本人登入的證明：他的 Keycloak token。網頁後端本來就有（使用者登入網頁時拿到的），帶過來即可，不需要 service account。兩條路各走各的：

```mermaid
sequenceDiagram
    actor U as wang
    participant W as 聊天網頁的後端
    participant K as Keycloak
    participant V as Gateway<br/>/v1（模型 API）
    participant M as Gateway<br/>/mcp

    U->>W: 登入網頁
    W->>K: 網頁自己的 client（chat-web）
    K-->>W: wang 的 token（帶 mcp scope → aud 含 llm_gateway）

    U->>W: 「幫我查上週的報告」
    W->>M: tools/list（wang 的 Keycloak token）
    M-->>W: gateway 的固定幾個工具（找、呼叫）

    W->>V: chat/completions + 工具清單<br/>service account key + X-On-Behalf-Of: wang
    Note over V: 記在 wang 的帳上、扣 wang 的額度
    V-->>W: 模型：先找工具，再呼叫 app-a__search

    W->>M: tools/call gateway__call_tool<br/>name=app-a__search（wang 的 Keycloak token）
    Note over M: 以 wang 的身分換 token 2、轉給 App A
    M-->>W: wang 能看的資料

    W->>V: chat/completions + 工具結果<br/>service account key + X-On-Behalf-Of: wang
    V-->>W: 回答
    W-->>U: 回答
```

同一輪對話裡兩種憑證各走各的：**模型請求**用 service account key 加 `X-On-Behalf-Of`（記帳），**工具請求**用 wang 自己的 token（開資料）。

## 9. 下游 MCP 的契約

這一節是給**應用程式團隊**看的：要把自己的 MCP server 接到 gateway 後面，要做什麼、要遵守什麼、為什麼。

> 這一節講的轉發還沒有程式（階段 2）。已經有、現在就能試的只有「向 Keycloak 換一張給某個應用程式的 token」（`gateway__exchange_check`、`scripts/mcp_preflight.py --exchange`）。下面標「方向」的是實作時才會定案的細節。

先講分工，因為整個契約就是從這張表來的：

| 事情 | 誰負責 | 怎麼做 |
|---|---|---|
| 這個人是誰 | **Keycloak** | 簽在 token 裡。gateway 和下游都只驗簽章，誰也不用相信誰說的話 |
| 這個人能不能用 gateway | gateway | `llm_gateway` 的 `read` 角色 |
| 這個人**找不找得到、叫不叫得動**這個下游的工具 | gateway | 他在該應用程式的 Keycloak client 有沒有角色（[D7](#3-決策紀錄)） |
| 這個人**能看哪幾筆資料** | **下游** | 從 token 2 讀使用者與角色，照自己既有的權限規則 |
| 工具做什麼、參數對不對 | **下游** | gateway 不看參數也不看結果，原樣轉 |
| 導流、逾時、紀錄（誰叫了哪個工具、成功與否） | gateway | 不記參數與結果 |

### 9.1 要求

| # | 要求 | 為什麼 |
|---|---|---|
| 1 | **Remote MCP，Streamable HTTP**，自己獨立的 process | gateway 只導流，不載入別人的程式 |
| 2 | **用 Keycloak 的 access token 驗證**：簽章、issuer、期限，以及 `aud` 包含自己的 client id | 和它的網頁 API 同一套。**不能**要求 `azp` 等於自己：token 2 的 `azp` 是 `llm_gateway` |
| 3 | **從 token 讀使用者與角色，自己決定資料權限** | gateway 只知道「他在這個應用程式有角色」，不知道他能看哪幾筆 |
| 4 | **無狀態**：不依賴 `Mcp-Session-Id`，每個請求自己完整；不能要求同一條連線先 `initialize` 過才接受 `tools/list` 或 `tools/call` | gateway 多個 worker，同一個人的兩個請求可能從不同 worker 出去，抓目錄和呼叫工具也不是同一個請求 |
| 5 | **只提供 tools**，而且 `tools/list` **對所有人回同一份**；`initialize` 回的名稱與 `instructions` 也是 | gateway 每個下游快取一份工具目錄來搜尋，下游的名稱與使用說明跟著那一份。因人而異的是資料，不是工具清單 |
| 6 | **只接受 gateway 的連線**：網路層限制來源 | 否則使用者可以繞過 gateway 的管控直接連。`azp=llm_gateway` 只能當輔助：瀏覽器登入 gateway 拿到的 token 也是這個 `azp`，`llm_gateway` 保留 `roles` scope 時它的 `aud` 還會帶著這個人有角色的應用程式，所以光看 `azp` 分不出「gateway 換來的 token 2」和「網頁登入的 token」（[第 11 節](#11-安全考量)） |
| 7 | 工具的說明文字，以及 `initialize` 回的 `serverInfo.title` 與 `instructions`（一兩句話說這裡有什麼資料、什麼問題該來這裡找；gateway 只取開頭一行的量），由該團隊負責，上線前給 gateway 的管理者看過。**說明要寫給搜尋看**：第一句說這個工具查什麼資料、什麼時候該用它，帶上使用者會用的詞（中英都寫） | 模型是靠搜尋找到工具的，說明寫得含糊就找不到。說明會出現在搜尋結果裡、進到模型的 context，也是 prompt injection 的入口 |
| 8 | 回應時間有上限（建議 60 秒內） | beta 沒有串流進度；長時間的工具之後再看 |
| 9 | **自己檢查參數**，錯誤訊息要說清楚哪個欄位不對 | 經過 `gateway__call_tool` 之後，client 不會替模型檢查參數格式；模型靠錯誤訊息修正 |
| 10 | 工具名稱穩定，改名或下架前先通知 | 模型可能用對話裡較早找到的名稱再呼叫一次 |
| 11 | **每個請求回一個 JSON**（`Content-Type: application/json`），不開事件串流，不主動向 gateway 發請求（sampling、elicitation、通知） | gateway 對 client 也是一問一答（[D12](#3-決策紀錄)），沒有地方可以轉送下游主動送來的東西。（方向） |
| 12 | **查不到或沒權限要說出來**：回工具錯誤（`isError`）並寫明原因，不要回一個空的成功 | 模型分不出「沒有資料」和「你看不到」，會把空結果當成事實回答使用者 |
| 13 | 結果要精簡：只回這次問題需要的欄位，筆數多就分頁或要求縮小條件 | 結果原樣進到模型的 context；一次回幾千筆只會把對話塞滿 |

第 4、5 點是 beta 的簡化。應用程式做不到時（例如工具清單必須因人而異）要回來改 gateway 的快取設計，不是硬接（[Q4](#14-未決問題)）。

第 4、11 點在常見的 SDK 裡通常是啟動時的選項（例如官方 Python SDK 的 `stateless_http`、`json_response`；依 SDK 的文件，這裡沒有實測），不必自己實作協定。

### 9.2 gateway 會對下游送什麼

下游只會從 gateway 收到三種請求，都是對同一個網址的 `POST`：

| 請求 | 什麼時候 | 帶誰的 token 2 | 下游回什麼 |
|---|---|---|---|
| `initialize` | 抓目錄時（每個 worker 約 10 分鐘一次，不是每個使用者一次） | 當下搜尋的那個人的 | `serverInfo`（`name`、`title`）、`instructions`、`capabilities` |
| `tools/list` | 緊接在上面那個之後 | 同上 | 每個工具的 `name`、`description`、`inputSchema` |
| `tools/call` | 每次有人呼叫這個下游的工具 | **呼叫的那個人的** | 工具的結果 |

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as 下游 MCP（App A）

    rect rgba(128, 128, 128, 0.12)
    Note over G,A: 一、抓目錄：這個 worker 還沒有 App A 的目錄，或已過期
    C->>G: gateway__search_tools「訂單」（wang 的 token 1）
    G->>K: 換 token：audience=app-a、subject_token=wang 的 token 1
    K-->>G: wang 的 token 2
    G->>A: POST initialize（Bearer wang 的 token 2）
    A-->>G: serverInfo.title、instructions
    G->>A: POST tools/list（Bearer wang 的 token 2）
    A-->>G: search_orders、get_customer ... 各自的說明與參數格式
    G->>G: 存成 App A 的目錄，所有人共用<br/>名稱前面加上代號：app-a__search_orders
    G-->>C: 搜尋結果
    end

    rect rgba(128, 128, 128, 0.12)
    Note over G,A: 二、呼叫工具：每一次
    C->>G: gateway__call_tool name=app-a__search_orders（lin 的 token 1）
    G->>G: lin 的 token 1 有 app-a 的角色？目錄裡有這個工具？
    G->>K: 換 token（lin 的 token 2 不在快取或快過期時）
    K-->>G: lin 的 token 2
    G->>A: POST tools/call<br/>name=search_orders（前綴拿掉）、arguments 原樣<br/>Bearer lin 的 token 2
    A->>A: 驗 token 2：這是 lin，角色 viewer<br/>檢查參數，只查 lin 能看的
    A-->>G: 結果
    G-->>C: 結果（原樣）
    end
```

每個請求的樣子：

```http
POST /mcp HTTP/1.1
Host: app-a.company.com
Authorization: Bearer <token 2>
Content-Type: application/json
Accept: application/json, text/event-stream
MCP-Protocol-Version: 2025-11-25

{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
 "params": {"name": "search_orders", "arguments": {"customer": "ACME"}}}
```

- **沒有別的身分資訊**：沒有 `X-User` 之類的 header，沒有 gateway 和下游共用的密鑰，也沒有 API key。這個人是誰只寫在 token 2 裡。
- **工具名稱不含前綴**：`app-a__` 是 gateway 對外加的，轉給下游時拿掉，下游看到的是自己的名稱。
- **`arguments` 原樣**：gateway 只確認它是一個物件，不檢查內容。
- **抓目錄用的是某一個使用者的 token 2**（先搜尋的那個人，[Q13](#14-未決問題)），結果卻給所有人用。這就是第 5 點要求「對所有人回同一份」的原因。
- **token 1 絕不會出現在這裡**。
- 方向（階段 2 定案）：`tools/list` 有分頁時 gateway 會讀完（有上限）；`tools/call` 送出之後 gateway **不重送**（工具可能有寫入），逾時就回工具錯誤；下游回 401 時 gateway 丟掉快取的 token 2、重新換一張再試一次，還是 401 就回工具錯誤。每一種失敗怎麼處理、等多久，整理在 [7.7](#77-逾時與失敗處理)。

### 9.3 下游收到請求時要做什麼

```mermaid
sequenceDiagram
    participant G as Gateway
    participant A as 下游 MCP
    participant K as Keycloak
    participant S as 應用程式自己的資料與權限

    G->>A: POST（Bearer token 2）

    A->>A: 1 來源是 gateway 的主機？（網路層）
    break 不是
        A-->>G: 不接受連線
    end

    A-->>K: （簽章金鑰不在快取時才讀一次 JWKS）
    A->>A: 2 Keycloak 這個 realm 簽的、沒過期、是 access token？
    break 不是
        A-->>G: 401
    end

    A->>A: 3 aud 包含我自己的 client id？<br/>（不要檢查 azp：它是 llm_gateway）
    break 不包含
        A-->>G: 401
    end

    A->>A: 4 讀出使用者（preferred_username）<br/>和他在我這裡的角色（resource_access.app-a.roles）

    alt initialize 或 tools/list
        A-->>G: 200：對所有人都一樣的內容
    else tools/call
        A->>A: 5 有這個工具？參數對嗎？
        break 沒有這個工具
            A-->>G: 200，JSON-RPC 錯誤（Unknown tool）
        end
        A->>S: 6 用這個人的身分和角色查
        S-->>A: 只有他能看的資料
        A-->>G: 200，工具結果（查不到或沒權限：isError 並寫明原因）
    end
```

下游驗的這張 token 2，內容大致是這樣（實際欄位要在[階段 0](#階段-0keycloak-設定與驗證不寫程式) 用真的 Keycloak 看過，這裡還沒驗證）：

```json
{
  "iss": "https://keycloak.company.com/realms/company",
  "typ": "Bearer",
  "azp": "llm_gateway",
  "aud": "app-a",
  "preferred_username": "wang",
  "resource_access": { "app-a": { "roles": ["viewer"] } },
  "exp": 1765250000
}
```

| 情況 | 下游回什麼 | gateway 怎麼處理 |
|---|---|---|
| token 無效、過期、`aud` 不是自己 | HTTP 401 | 重換一次 token 2 再試；還是不行就回工具錯誤（方向） |
| 沒有這個工具 | JSON-RPC 錯誤 | 當成工具錯誤回給模型；目錄可能過期了，下次搜尋重抓 |
| 參數不對 | 工具錯誤（`isError`），說哪個欄位、該填什麼 | 原樣回給模型，模型修正後再叫 |
| 這個人沒權限看這筆資料 | 工具錯誤（`isError`），說明是權限 | 原樣回 |
| 查無資料 | 成功的結果，明確寫「沒有符合的資料」 | 原樣回 |
| 下游自己壞了 | HTTP 5xx，或不回 | 回工具錯誤；其他資料來源不受影響 |

下游**不需要**知道 gateway 的任何事：不用呼叫 gateway、不用認得 `gateway__` 開頭的名稱、不用處理前綴。它就是一個照規矩驗 Keycloak token 的 MCP server；直接拿一張 `aud` 是它自己的 token 也能測，不必先接上 gateway。

### 9.4 接一個下游的步驟

```mermaid
sequenceDiagram
    autonumber
    actor T as 應用程式團隊
    actor KA as Keycloak 管理者
    actor GA as gateway 管理者
    participant G as Gateway
    participant A as 下游 MCP（App A）

    T->>T: 照 9.1 寫好 MCP server，部署成獨立的服務
    T->>GA: 提出：網址、Keycloak client id（app-a）、<br/>哪些角色可以用、工具說明請管理者看過
    GA->>KA: 請把 app-a 的角色加進 mcp scope
    KA->>KA: mcp scope 的 Scope 分頁：加入 app-a 的角色<br/>（token 1 才會帶著這個人在 app-a 的角色）
    T->>A: 網路只放行 gateway 的主機

    Note over GA,G: 先驗 Keycloak 這一段，不必等 gateway 接上
    GA->>G: scripts/mcp_preflight.py --token 檔案 --exchange app-a<br/>或從 client 呼叫 gateway__exchange_check
    G-->>GA: 換得到：aud=app-a、帶著這個人在 app-a 的角色

    Note over GA,A: 以下是階段 2 才有的
    GA->>G: 在 mcp_servers.toml 加 [servers.app-a]（url、audience）
    G->>G: 各 worker 發現檔案變了，自己重讀（不用重啟）
    GA->>G: 用自己的帳號：gateway__list_sources、搜尋、呼叫一個工具
    G->>A: initialize、tools/list、tools/call（token 2）
    A-->>G: 結果
    G-->>GA: 看得到 App A、找得到工具、拿得到資料
    GA->>G: 換一個沒有 app-a 角色的帳號再試
    G-->>GA: 看不到 App A，硬呼叫回 Unknown tool
    T->>A: 看自己的 log：記到的是使用者本人，不是 gateway
```

| 步驟 | 誰 | 做什麼 | 現在能做嗎 |
|---|---|---|---|
| 1 | 應用程式團隊 | 照 [9.1](#91-要求) 寫 MCP server；用一張 `aud` 是自己的 token 直接測通 | 能 |
| 2 | 應用程式團隊 → gateway 管理者 | 提供網址、Keycloak client id、可以使用的角色、工具說明 | 能 |
| 3 | Keycloak 管理者 | `mcp` scope 的 Scope 分頁加入這個應用程式的角色（[階段 0 的步驟 2](#階段-0keycloak-設定與驗證不寫程式)）。應用程式自己的 client 不用改 | 能 |
| 4 | 應用程式團隊 | 網路層只讓 gateway 的主機連進來 | 能 |
| 5 | gateway 管理者 | 驗證換得到 token：preflight 的 `--exchange app-a`，或 `gateway__exchange_check` | 能 |
| 6 | gateway 管理者 | 在 `mcp_servers.toml` 加一筆（[第 10 節](#還沒有的階段-2-之後的方向不是定案)） | 階段 2 |
| 7 | gateway 管理者 | 用有角色和沒角色的兩個帳號各試一次 | 階段 2 |
| 8 | 應用程式團隊 | 確認自己的 log 記到的是使用者本人 | 階段 2 |

之後應用程式新增或修改工具，**不用通知 gateway 也不用改登記表**：目錄過期（約 10 分鐘）後 gateway 自己重抓。要通知的只有改名和下架（第 10 點）。

### 9.5 為什麼是這樣設計

| 原則 | 意思 | 換來什麼 |
|---|---|---|
| **身分由 Keycloak 證明** | 下游不相信 gateway「說」這是誰，只相信 Keycloak 簽的 token | gateway 被攻破也不能憑空冒充任何人；下游不必為 gateway 另寫一套驗證 |
| **每個下游一張自己的 token** | token 2 的 `aud` 只有那個應用程式 | 一個下游拿到的 token 不能拿去打另一個下游或 gateway |
| **權限分兩層** | gateway 管「找不找得到、叫不叫得動」，下游管「看得到哪幾筆」 | gateway 不必懂每個應用程式的資料規則；應用程式的權限邏輯只有一份 |
| **gateway 不看內容** | 參數和結果原樣轉，不檢查、不改寫、不記錄 | 使用者問了什麼、應用程式回了什麼資料，不會留在 gateway |
| **無狀態** | 每個請求自己完整，兩邊都不記 session | gateway 可以多個 worker、隨時重啟；下游也可以水平擴充 |
| **目錄對所有人一樣** | 因人而異的是資料，不是工具清單 | 每個下游只要快取一份；搜尋不必為每個人各連一次下游 |
| **一個下游壞了只影響它自己** | 各自的逾時與連線池；失敗回工具錯誤 | 模型和使用者還能用其他資料來源；模型 API 完全不受影響 |
| **位址只由管理者登記** | gateway 不會連使用者或模型給的網址 | 不能被當成跳板去打內部的其他服務 |
| **只做 tools** | 不轉 resources、prompts、sampling、主動推送 | beta 的範圍小到可以驗清楚；之後有需要再加 |

## 10. Gateway 內部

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

        reg["下游登記<br/>mcp_servers.toml [servers.*]"]
        cache["快取（每個 worker）<br/>工具目錄：每個下游<br/>token 2：每人 × 每個下游"]
        fwd["轉發<br/>httpx client → 下游"]
        aud["稽核 / 指標 / 管理頁"]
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
    class reg,cache,fwd,aud,ds planned
```

實線是**現在已經在 repo 裡**的；虛線是階段 2 之後。

### 已經有的（階段 1）

| 檔案 | 內容 |
|---|---|
| `app/routers/mcp_api.py` | `POST /mcp`、`get_mcp_caller`（驗證：token、gateway 的 `read` 角色、帳號） |
| `app/services/mcp_gateway.py` | 設定、MCP 訊息處理、三個 meta-tool（`gateway__search_tools`、`gateway__list_sources`、`gateway__call_tool`）、關鍵字搜尋、token exchange、兩個診斷工具。不認得 request 也不認得 router |
| `app/core/keycloak.py` | `decode_for(token, audience)`：和網頁登入的 `decode` 共用驗簽，也是同一條「發給誰」的規則（`_issued_for`）；差別只在回傳的內容較完整（`azp`、所有 audience、每個 client 的角色、到期時間） |
| `app/routers/health_api.py` | 兩條登入資訊路由（和其他不需憑證的路由放一起） |
| `tests/test_mcp_gateway.py` | 用真的 RS256 簽章測：誰進得來、誰進不來、協定、交換、不外洩 token |
| `app/services/mcp_preflight.py`、`scripts/mcp_preflight.py` | 設定檢查（只讀不寫，不在 gateway 裡執行）：設定、realm、密鑰、Keycloak 上的 client、nginx、一張真的 token、換 token。判斷 token 放不放行用的是端點自己的函式（`mcp_gateway.sign_in_refusal`），兩邊不會說不一樣的話 |
| `tests/test_mcp_preflight.py` | 每一項檢查的每一種結果；preflight 對一張 token 的判斷和 `POST /mcp` 的一致 |

設定（全部在 `.env`，說明見 `.env.example`）：

| 變數 | 預設 | 用途 |
|---|---|---|
| `MCP_GATEWAY_ENABLED` | 關 | 總開關：要不要提供 `/mcp` 和它的登入資訊。還要 `SSO_PROVIDER=keycloak` 和 `KEYCLOAK_ISSUER_URL` 才會真的開（[7.0](#70-總開關mcp_gateway_enabled)） |
| `KEYCLOAK_CLIENT_SECRET` | 無 | gateway 的 client（`KEYCLOAK_CLIENT_ID`，例如 `llm_gateway`）的密鑰，和 oauth2-proxy 的 `OAUTH2_CLIENT_SECRET` 同一把。沒設：連得上，但換不了 token。名稱和 `KEYCLOAK_CLIENT_ID` 成對，因為就是那個 client 的密鑰（2026-12-09 改名）。（`MCP_KEYCLOAK_CLIENT_ID` 和 `MCP_KEYCLOAK_CLIENT_SECRET` 已不再讀取：舊變數裡放的是 `gateway-mcp` 的密鑰，不會被拿來代用；還留著時啟動的 log 和 preflight 會提醒） |
| `MCP_ALLOWED_CLIENTS` | 不限 | 只接受這些 `azp`（例如 `llm_gateway_tools,chat-web`） |
| `MCP_PUBLIC_URL` | 依請求 | 對外的 `/mcp` 位址，gateway 看不到正確的 scheme / host 時設定 |
| `MCP_SCOPES` | 無 | 登入資訊裡告訴 client 要求哪些 scope。`mcp` 是預設 scope 時留空 |
| `MCP_KEYCLOAK_TOKEN_URL` | 跟著金鑰位址 | Keycloak 的 token 端點 |
| `MCP_DIAGNOSTIC_TOOLS` | 開 | `false` 拿掉兩個診斷工具（三個 meta-tool 還在，只是沒有東西可找） |

**meta-tool 的外殼已經在了**（[7.3](#73-找工具階段-2)、[7.4](#74-呼叫工具階段-2) 的三個工具）。現在唯一的資料來源是 gateway 自己（代號 `gateway`，裡面就是兩個診斷工具），所以還沒接任何應用程式就能從真的 client 驗證「模型會不會先搜尋、再呼叫」。階段 2 要補的是真的下游：登記、工具目錄的快取、換 token、轉發；`sources_for` / `catalog_for` 兩個函式是接點，搜尋、列來源、呼叫都從它們取資料，所以權限篩選只有一處。

目前的搜尋：把問題拆成詞（英數照字，中文每兩個字一組），在工具的名稱、標題、說明和所屬資料來源的名稱、說明、關鍵字裡比對；工具自己的字比資料來源的字分數高。全在記憶體裡。

兩個診斷工具是為了在接任何應用程式之前，就能從真的 client 看到整條路通不通：

| 工具 | 看什麼 | 對應到哪個驗證 |
|---|---|---|
| `gateway__whoami` | gateway 從 token 1 讀到的：帳號、`azp`、`aud`、各應用程式的角色、在 gateway 的角色（`gateway_roles`）、剩餘秒數 | 登入、`mcp` scope 的兩個 mapper |
| `gateway__exchange_check`（`audience`） | Keycloak 肯不肯為這個人換一張給該應用程式的 token；成功時顯示 token 2 的 `azp`、`aud`、角色 | `llm_gateway` 的 token exchange 設定 |

兩個都不會顯示 token 本身，`exchange_check` 也不會去連應用程式。

### 還沒有的（階段 2 之後的方向，不是定案）

**下游登記**放它自己的檔案 `mcp_servers.toml`（[D15](#3-決策紀錄)），在 `CONFIG_DIR`，和 `config.toml` 同一個目錄：

```toml
[servers.app-a]
url      = "https://app-a.company.com/mcp"
audience = "app-a"        # 它的 Keycloak client id：token 2 的 aud，也是看角色的地方
enabled  = true
# 以下都是選填。title / description 不填 = 用下游自己回報的（D16）
# title    = "App A 知識庫"
# description = "客戶、訂單與出貨紀錄。查某個客戶的訂單或出貨狀態時用。"   # 一行：模型靠它知道這裡有什麼
# keywords = ["訂單", "出貨", "order", "shipment"]                        # 補搜尋用的詞
# roles = ["viewer", "editor"]   # 選填：只有這些角色找得到、叫得動。不填 = 在該 client 有任何角色
# timeout_s = 60                # 選填：一次工具呼叫最多等幾秒（預設 60，見 7.7）
```

- 代號（`app-a`）就是工具名稱的前綴，要短、只能是英數與 `-`。
- 必填的只有 `url` 和 `audience`。
- 資料來源的名稱和一行說明會出現在 `gateway__search_tools` 的說明、`initialize` 的指示與 `gateway__list_sources` 裡，是模型判斷「該去哪裡找」的依據（[D16](#3-決策紀錄)）：
  - 預設用下游的：gateway 抓工具目錄時先對下游 `initialize`，名稱取 `serverInfo.title`（沒有就 `name`），說明取 `instructions`，和工具目錄一起快取。`initialize` 不會帶工具的說明：那是另一個呼叫 `tools/list` 回的。
  - 登記表有填 `title` / `description` 就用登記表的，下游回報的不看。
  - 下游的 `instructions` 可能很長，只取開頭固定長度（一行的量）；整體仍受來源清單的上限管（超過約 20 個或太長時只列數量）。
  - **還沒連過這個下游時**（worker 剛啟動、快取過期而下游又連不上）拿不到它回報的文字：這時那一行只有代號（或管理者填的），第一次有人搜尋、抓到目錄之後才補上。想要一開始就有說明的下游，管理者自己填。
  - 下游沒回 `instructions`、管理者也沒填：只有名稱。preflight 和之後的管理頁要指出來，並顯示每個來源實際送給模型的那一行，讓管理者看得到下游寫了什麼。
- URL 只能由管理者設定，gateway 不會連使用者給的位址。
- 密鑰不在這裡：gateway 對下游的憑證就是 token 2。
- 讀寫照 `client_settings.json` 的做法，不經過 `config.toml` 的 `save_config`：每個讀取的地方都走同一個 `load`，檔案的修改時間變了就重讀（各 worker 自己跟上，不必互相通知）；檔案壞掉或某一筆不合格時沿用上一份正確的內容並寫 log，不會讓 `/mcp` 掛掉或清空。寫入是同目錄的暫存檔再 `os.replace`（所以容器掛的是目錄，不是單一檔案）。檔案不存在 = 沒有下游，只有 gateway 自己的診斷工具。
- 每一筆都在 `[servers.<代號>]` 底下，最上層留給之後可能有的整體設定。

**快取**：兩個都在 worker 的記憶體裡，和 IP 白名單、overflow 的 snapshot 同一個模式。

| 快取 | key | 多久 | 失效 |
|---|---|---|---|
| 工具目錄（搜尋用） | 下游 | 約 10 分鐘；過期後先回舊的、背景重抓 | 管理者改設定時清掉 |
| token 2 | 帳號 × 下游 | 到它過期前 30 秒 | 交換被拒時刪掉 |

**搜尋**：在 worker 的記憶體裡對快取的工具目錄做關鍵字比對，不連資料庫、不連下游（目錄已在快取時）。範圍永遠先用這個人的角色篩過。

**記錄**：每次工具呼叫一筆（誰、經過哪個 client、哪個下游的哪個工具、成功與否、耗時、時間）。搜尋不逐筆記錄（只有計數），查詢的文字不寫進 log。**不記參數與結果**：那是使用者的查詢內容與應用程式的資料。放哪裡（自己的表，或 `audit_log`）在階段 3 決定：`audit_log` 是「誰改了什麼」的紀錄，工具呼叫的量大得多，傾向自己一張表加保存期限。

## 11. 安全考量

| 風險 | 怎麼處理 |
|---|---|
| **token passthrough**：把使用者的 token 轉給下游 | 不轉。每個下游拿到的是 `aud` 只有它自己的 token 2 |
| **token 外洩**（token 1 留在使用者電腦上） | 短效（5 分鐘）；`llm_gateway_tools` 沒有密鑰可偷。**它不只能用在 `/mcp`**（[D6](#3-決策紀錄) 的代價）：它是發給 `llm_gateway` 的 token，所以在有效期內也能讀這個人自己的帳號端點、在 `POST /auth/api-key` 換出他的 API key（key 沒有期限，但那條路有 IP 白名單、鎖定和稽核紀錄），站台開了 API token 時還能呼叫模型。它打不開別人的資料，也打不開各應用程式（`aud` 沒有它們） |
| **`llm_gateway` 密鑰外洩** | 這把密鑰本來就在 oauth2-proxy 的設定裡；gateway 的 `.env` 多一份（`KEYCLOAK_CLIENT_SECRET`），演練用的環境複本會把它和 `MCP_*` 一起濾掉。拿到密鑰還需要一張有效的 token 1 才能換 token（它不能憑空指定使用者） |
| **下游分不出 token 2 和網頁登入的 token** | 兩者的 `azp` 都是 `llm_gateway`。`llm_gateway` 保留預設的 `roles` scope 時，瀏覽器登入拿到的 token 的 `aud` 也帶著這個人有角色的應用程式，拿去打 App A 會通過「`aud` 有我」的檢查。那張 token 在 oauth2-proxy 手上（加密的 cookie 或它的 session store），使用者自己拿不到；下游仍應從網路層只接受 gateway 的連線（[第 9 節](#9-下游-mcp-的契約)第 6 點） |
| **沒有 gateway 使用權限的人經由 MCP 進來** | 和 dashboard 同一個條件：要有 `llm_gateway` 的 `read`。先檢查、後建帳號 |
| **API key 外洩** | 打不開 MCP：這個入口不收 key |
| **繞過 gateway 直接連下游** | 下游只接受 gateway 的連線（契約第 6 點）；token 1 的 `aud` 不含下游，直接拿去也會被拒 |
| **工具說明裡的 prompt injection**（tool poisoning） | 下游只能由管理者登記；工具說明上線前要看過；前綴讓模型分得出工具來自哪個下游。工具的說明只在搜尋結果裡出現。client 的 `tools/list` 與 `initialize` 裡除了 gateway 自己的文字，還有每個資料來源的一行（[D16](#3-決策紀錄)）：預設是下游回報的，所以它截到一行的量、只給有角色的人、管理者看得到實際送出的文字，覺得不妥就在登記表覆寫 |
| **一次同意就全部放行**：client 的權限提示只看得到 `gateway__call_tool` | 使用者按一次「永遠允許」，之後任何下游的任何工具都不再詢問。唯讀的資料查詢可以接受；有寫入型的工具時要分開（[Q12](#14-未決問題)） |
| **用搜尋打聽有哪些系統** | 搜尋、`list_sources`、說明文字的範圍都先用這個人的角色篩過；沒有權限的下游不會以任何形式出現 |
| **工具結果裡的 prompt injection** | gateway 不檢查內容（guardrail 只看地端的模型流量）。靠 client 的權限設定與下游的資料品質；之後視需要再評估 |
| **撞名 / 冒名**：兩個下游有同名工具 | 一律加前綴；`gateway__` 保留給 gateway 自己 |
| **SSRF**：讓 gateway 去連任意位址 | 下游位址只來自管理者的設定，不來自請求 |
| **confused deputy**（OAuth proxy 的經典問題） | gateway 不是 OAuth proxy：它不代 client 向 Keycloak 註冊、不轉送授權碼。同意與轉址檢查都是 Keycloak 自己做 |
| **瀏覽器裡的惡意網頁打 `/mcp`** | 這個入口不認 cookie，只認 header 裡的 token；CORS 不允許帶憑證 |
| **log 外洩資料** | 不記 token、不記工具的參數與結果；不認得的工具名稱不照 client 送來的字寫進 log |
| **離職者** | Keycloak 停用 → 續期與交換都失敗；gateway 的離職檢查停用帳號後直接 403 |
| **濫用 / 打爆下游** | beta 沒有限流。階段 3 加（每人的並行數，沿用 concurrency 的做法） |
| **MCP 出問題拖累 gateway 的其他端點** | 向 Keycloak 換 token 的呼叫用自己的小執行緒池（4 條），Keycloak 變慢或掛掉時只有 MCP 的請求排隊，不佔用寫用量紀錄、跑排程、驗證 API key 的執行緒。沒有背景工作、沒有自己的表、不持有資料庫連線。請求內容邊讀邊檢查 1 MB 上限。階段 2 轉發到下游時要維持同樣的隔離（獨立的 httpx client 與連線池） |

Keycloak 方面要注意的設定（讀 26.8.2 的文件與原始碼整理；階段 0 逐項確認）：

- 實驗功能 `resource-indicators`、`cimd` **保持關閉**；不要套用 `oauth-2-1-for-public-client` 這個 client policy profile（它會強制 DPoP、拒絕 `localhost` 轉址）。
- Standard token exchange 自 26.2 起正式支援；請求者必須是機密 client，而且必須在 subject token 的 `aud` 裡。
- 使用者在目標應用程式沒有角色時，交換回 400（`Requested audience not available`）。
- 撤銷 token 1 不會連帶撤銷已換出的 token 2，所以 token 2 的期限要短（它不超過 token 1 的到期時間）。

## 12. 分階段執行

每個階段有**通過條件**，沒通過不進下一個。

```mermaid
flowchart TB
    subgraph s0["階段 0：Keycloak 設定與驗證（不寫程式）"]
        a1["建 llm_gateway_tools、mcp scope<br/>llm_gateway 開 token exchange"]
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
    subgraph s2["階段 2：第一個下游"]
        c1["下游登記、找工具（meta-tool）、轉發、快取"]
        c2["接第一個應用程式"]
        c3["兩個權限不同的人，查到不同資料"]
        c1 --> c2 --> c3
    end
    subgraph s3["階段 3：管理與稽核"]
        d1["管理頁、呼叫紀錄、指標、限流"]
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

### 階段 0　Keycloak 設定與驗證（不寫程式）

**目的**：在動任何 gateway 的設定之前，確認 Keycloak 真的發得出這兩張 token，而且應用程式收。這一步錯了後面全錯，而它只需要 Keycloak 的管理介面和 `curl`。

**在哪裡做**：先用一個拋棄式的 Keycloak 26.8.2 container 走一遍（不碰正式環境），再到正式的 realm 做同樣的設定。正式的 Keycloak 版本低於 26.2 時要先升級（standard token exchange 是 26.2 才正式支援）。

**這一步在驗證什麼**（數字對應下面的通過條件）

```mermaid
sequenceDiagram
    actor Y as 你（終端機 + 瀏覽器）
    participant K as Keycloak
    participant A as App A 既有的 API

    Note over Y,K: 先在管理介面設好 llm_gateway、mcp scope、llm_gateway_tools（步驟 1 到 5）

    Y->>K: 用 llm_gateway_tools 登入（瀏覽器，PKCE）
    K-->>Y: code → 換到 token 1
    Note over Y: 檢查 1、2：azp = llm_gateway_tools、aud 只有 llm_gateway、角色正確

    Y->>K: curl：以 llm_gateway 的身分，拿 token 1 換 app-a
    K-->>Y: token 2
    Note over Y: 檢查 3、4：azp = llm_gateway、aud = app-a、只有 app-a 的角色

    Y->>A: 帶 token 2 打一個要登入的端點
    A-->>Y: 檢查 5：200，認得是這個人

    Y-xA: 帶 token 1
    A--xY: 檢查 6：應該被拒（aud 不對）

    Y-xK: 換 app-b（這個人沒有角色）
    K--xY: 檢查 7：應該被拒

    Y-xK: 拿別的 client 的 token 來換
    K--xY: 檢查 8：應該被拒（llm_gateway 不在它的 aud）

    Y-xK: 停用這個使用者後再換
    K--xY: 檢查 9：應該被拒
```

**步驟**

1. 在既有的 `llm_gateway`（網頁登入用的 client）上，把 Capability config 裡的 **Standard Token Exchange** 打開。其餘不動；它的密鑰就是 oauth2-proxy 在用的那一把（Credentials 分頁）。不必另外建 client。
2. 建 client scope `mcp`（類型 Default）：
   - Mapper：Audience，Included Client Audience = `llm_gateway`，Add to access token On。
   - Mapper：User Client Role，Token Claim Name = `resource_access.${client_id}.roles`，Multivalued On，Add to access token On。
   - Scope 分頁：加入 `llm_gateway` 的 `read` 和 `admin`（gateway 用它判斷這個人能不能用 MCP），以及 `app-a`、`app-b`、`app-c` 的角色。
3. 建 `llm_gateway_tools`：Client authentication Off，只開 Standard flow，Valid redirect URIs `http://localhost/callback` 和 `http://127.0.0.1/callback`，PKCE Method `S256`，Consent Off。Client scopes：加入 `mcp`（Default），**移除 `roles`**。Dedicated scope 的 Full scope allowed Off。
4. 確認 `llm_gateway` 拿得到下游的角色：它的 Full scope allowed 是 On（預設）就可以；關掉的話，把 `mcp` scope 也加給它（Default）。保留它預設的 `roles` scope。
5. 用 `llm_gateway_tools` 的 **Client scopes → Evaluate**，選一個測試使用者，看 Generated access token：`aud` 應該只有 `llm_gateway`（出現 `app-a` 之類的應用程式，就是 `roles` scope 沒拿掉），`resource_access` 有 `llm_gateway: ["read"]` 和他有角色的應用程式。
6. 手動走一次登入拿真的 token 1：

   ```bash
   KC=https://keycloak.company.com/realms/company
   REDIRECT=http://localhost:53280/callback
   VERIFIER=$(openssl rand -hex 48)
   CHALLENGE=$(printf '%s' "$VERIFIER" | openssl dgst -sha256 -binary | openssl base64 -A | tr '+/' '-_' | tr -d '=')
   echo "$KC/protocol/openid-connect/auth?client_id=llm_gateway_tools&response_type=code&scope=openid&redirect_uri=$REDIRECT&code_challenge=$CHALLENGE&code_challenge_method=S256"
   ```

   在瀏覽器開印出來的網址並登入。瀏覽器最後會停在 `http://localhost:53280/callback?...&code=XXXX`（頁面打不開是正常的，沒有東西在聽那個 port）。把網址裡的 `code` 複製出來：

   ```bash
   CODE='貼上 code'
   T1=$(curl -s "$KC/protocol/openid-connect/token" \
         -d grant_type=authorization_code -d client_id=llm_gateway_tools \
         --data-urlencode "code=$CODE" --data-urlencode "redirect_uri=$REDIRECT" \
         --data-urlencode "code_verifier=$VERIFIER" | jq -r .access_token)

   # 看 token 的內容（不驗簽，只是看）
   peek() { python3 -c 'import sys,json,base64; p=sys.argv[1].split(".")[1]; print(json.dumps(json.loads(base64.urlsafe_b64decode(p+"="*(-len(p)%4))), indent=2, ensure_ascii=False))' "$1"; }
   peek "$T1" | jq '{azp, aud, preferred_username, resource_access}'
   ```

7. 換 token 2：

   ```bash
   read -rs GATEWAY_SECRET    # 貼上 llm_gateway 的密鑰，不會顯示也不會進 shell 歷史
   exchange() {
     curl -s "$KC/protocol/openid-connect/token" \
       -d grant_type=urn:ietf:params:oauth:grant-type:token-exchange \
       -d client_id=llm_gateway --data-urlencode "client_secret=$GATEWAY_SECRET" \
       --data-urlencode "subject_token=$1" \
       -d subject_token_type=urn:ietf:params:oauth:token-type:access_token \
       -d requested_token_type=urn:ietf:params:oauth:token-type:access_token \
       -d audience="$2"
   }
   T2=$(exchange "$T1" app-a | jq -r .access_token)
   peek "$T2" | jq '{azp, aud, preferred_username, resource_access}'
   ```

8. 拿 token 2 去打 App A 既有的 API（任何一個需要登入的端點），確認它收：

   ```bash
   curl -si https://app-a.company.com/api/whoami -H "Authorization: Bearer $T2" | head -20
   ```

**通過條件**

| # | 檢查 | 預期 |
|---|---|---|
| 1 | token 1 的 `azp` / `aud` | `llm_gateway_tools` / 只有 `llm_gateway`。多出各應用程式就是 `llm_gateway_tools` 的 `roles` scope 沒拿掉：gateway 仍然收，但那張 token 可以直接拿去打應用程式，要改 |
| 2 | token 1 的 `resource_access` | `llm_gateway` 有 `read`（或 `admin`），加上這個人有角色的應用程式，角色正確 |
| 3 | token 2 的 `azp` / `aud` | `llm_gateway` / `app-a` |
| 4 | token 2 的 `resource_access` | 只有 `app-a`（沒有 `llm_gateway`：token 2 是給應用程式的，不該帶 gateway 的角色） |
| 5 | App A 收 token 2 | 200，而且認得是這個人 |
| 6 | **應該失敗**：App A 收 token 1 | 401 / 403（`aud` 不對）。如果通過，代表 App A 沒檢查 `aud`，要先修 |
| 7 | **應該失敗**：`exchange "$T1" app-b`（這個人在 app-b 沒有角色） | 400，`Requested audience not available` |
| 8 | **應該失敗**：用別的 client 拿到、`aud` 沒有 `llm_gateway` 的 token 當 subject_token（例如拿掉 `mcp` scope 的測試 client） | 被拒：`llm_gateway` 不在它的 `aud` 裡 |
| 9 | **應該失敗**：在 Keycloak 停用這個使用者後再換一次 | 被拒 |

**用 preflight 一次看完**：上面第 1 到 4、7、8 點，gateway 主機上的 `scripts/mcp_preflight.py` 可以代勞（它只讀不寫，`MCP_GATEWAY_ENABLED` 還沒開也能跑）。把 token 1 存成檔案（不要貼在命令列上）：

```bash
umask 077; printf '%s' "$T1" > /tmp/t1.txt
uv run python scripts/mcp_preflight.py --token /tmp/t1.txt --exchange app-a --exchange app-b
rm /tmp/t1.txt
```

它逐項列出 token 1 的 `aud`、`azp`、gateway 的 `read` 角色、各應用程式的角色，用 gateway 自己的檢查判斷放不放行，再以 `llm_gateway` 的身分向 Keycloak 換 app-a、app-b 的 token 並說明換到的內容（不顯示任何 token）。app-b 那一行應該是 `FAIL`（第 7 點：這個人在 app-b 沒有角色），其餘不該有 `FAIL`。第 5、6 點（應用程式收不收）仍要自己用 `curl` 打應用程式。

第 5 點沒過最常見的原因是應用程式檢查 `azp` 等於自己。那是[Q1](#14-未決問題)，要和應用程式團隊談（改成檢查 `aud`），不是改 gateway。

### 階段 1　gateway 最小端點（程式已完成，待部署驗證）

**目的**：確認真的 MCP client 走得完整條登入，gateway 讀到的身分和角色正確，gateway 自己換得到 token 2。

**程式**：已在 repo（見[第 10 節](#已經有的階段-1)），預設關閉，對現有功能沒有影響。

**前提**：gateway 的登入已經切到 Keycloak（`SSO_PROVIDER=keycloak`）。還在 AuthCenter 的環境不會開（帳號名稱是由登入的那一方決定的，兩邊各說各話會對不起來）。

**這一步在驗證什麼**（數字對應下面的通過條件）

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
    Y->>G: gateway__call_tool → gateway__whoami（階段 0 的 token 1）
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

**步驟**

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

   它檢查設定、realm 公布的資訊、`llm_gateway` 的密鑰 Keycloak 收不收、Keycloak 上 `llm_gateway` 和大家登入用的 client 的設定（要有離職檢查用的 client 加 `view-clients`，沒有就標 `skip`），以及 nginx：沒帶憑證打 `/mcp` 要是 401 而不是被導去網頁登入，登入資訊裡的位址要和大家設定的位址一樣。有 `FAIL` 先修，再往下。加上 `--token <檔案>` 和 `--exchange app-a` 就連 token 1 和換 token 2 一起檢查（階段 0 的說明）。

5. 用 `curl` 再驗（沿用階段 0 的 `$T1`）：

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

6. 在一台網域內的機器用 Claude Code 連（[第 8 節](#claude-code-的設定)的設定），`/mcp` 登入。**不要告訴它工具名稱**，用平常的話問（例如「幫我看 gateway 認得我是誰」、「gateway 能不能用我的身分連到 app-a」），看它會不會自己先搜尋、再呼叫。地端模型和雲端模型各試一次。

**通過條件**

| # | 檢查 | 預期 |
|---|---|---|
| 1 | 沒帶 token 打 `/mcp` | 401（不是 302），header 有 `resource_metadata` |
| 2 | 帶 API key 打 `/mcp` | 401 |
| 3 | `whoami` | 帳號、`signed_in_through=llm_gateway_tools`、`token_audiences` 只有 `llm_gateway`、`gateway_roles` 有 `read`、其餘角色和 Keycloak 上的一致 |
| 4 | `exchange_check app-a` | `exchanged: true`、`issued_to: llm_gateway`、`token_audiences: ["app-a"]`、角色正確 |
| 5 | `exchange_check app-b`（沒有角色） | `exchanged: false`，附 Keycloak 的原因 |
| 6 | Claude Code 登入 | 瀏覽器開啟後自動完成（Kerberos），不用輸入帳密 |
| 7 | 放 10 分鐘後再呼叫一次 | 仍然成功（client 自己續期了） |
| 8 | 第一次用的人 | admin 的 Users 表出現他的帳號 |
| 8a | **應該失敗**：沒有 `llm_gateway` `read` 角色的人 | 403 `Insufficient scope: 'read' required.`，Users 表**沒有**出現他 |
| 9 | 現有功能 | dashboard、模型 API、`/auth/api-key` 都和之前一樣 |
| 10 | **模型會走 meta-tool**：不提工具名稱地問，地端模型與雲端模型各一次 | 自己呼叫 `gateway__search_tools`，再用 `gateway__call_tool` 呼叫找到的工具，拿到和 curl 一樣的結果。做不到的模型先記下來：這決定階段 2 的說明文字要怎麼寫 |
| 11 | `tools/list` | 只有三個：`gateway__search_tools`、`gateway__list_sources`、`gateway__call_tool` |

### 階段 2　第一個下游（meta-tool）

**做什麼**

- 下游登記（`CONFIG_DIR` 裡的 `mcp_servers.toml`，`[servers.*]`；讀取時檢查代號不叫 `gateway`、格式正確，`url` 與 `audience` 必填，不合格的沿用上一份；名稱與說明預設取下游 `initialize` 回報的，登記表有填就覆寫，[D16](#3-決策紀錄)）。
- 三個 meta-tool 的外殼、關鍵字搜尋、`initialize` 的 `instructions` 已經在階段 1 做了（只有 gateway 自己這個資料來源）。這裡接上真的下游：
- `sources_for`：登記的下游 ∩ 這個人有角色的。`catalog_for`：各自的工具目錄（快取）。搜尋與列來源不用改。
- `gateway__call_tool`：依前綴找下游 → 再查一次角色 → 取得 token 2（快取）→ 轉發 → 原樣回傳。
- 下游用的 httpx client（獨立的連線池與逾時，不和模型的共用）。
- 下游失敗的處理：逾時、非 200、交換被拒，各自回什麼，照 [7.7](#77-逾時與失敗處理)；那一節「已知的缺口」的四項在這裡補上。
- 測試：假的下游（和現有測試用假的 vLLM 一樣），涵蓋搜尋範圍只含有角色的下游、前綴、快取、token 不外洩、token 1 絕不出現在對下游的請求裡、紀錄寫的是裡面的工具名稱。

**通過條件**

| # | 檢查 | 預期 |
|---|---|---|
| 1 | 有角色的人 | 搜尋得到該下游的工具，呼叫成功 |
| 2 | 沒有角色的人 | 搜尋結果、`list_sources`、說明文字裡都沒有它；硬呼叫回 `Unknown tool`；下游的 log 沒有任何來自他的請求 |
| 3 | 兩個資料權限不同的人查同一個工具 | 各自只查到自己能看的（這是下游的責任，但要驗） |
| 4 | 下游收到的 token | `aud` 是它自己，`azp=llm_gateway`；從來不是 token 1 |
| 5 | 把下游關掉 | 其他資料來源照常，該下游的工具找不到或回錯誤，gateway 不受影響 |
| 6 | 拿掉某人的角色 | 一張 token 的期限內，他就搜尋不到、也呼叫不了 |
| 7 | 從 SSH 的 Linux 主機用 Claude Code 連 | 複製貼上網址後登入成功 |
| 8 | **模型真的會用**：在 Claude Code 用平常的問法問 10 個需要查資料的問題（不提工具名稱） | 至少 9 個自己走完「搜尋 → 呼叫」並拿到對的工具。沒過就先改說明文字、關鍵字或搜尋方式，不往下走 |
| 9 | 中文問題找英文說明的工具 | 找得到（靠關鍵字，或已改用語意搜尋） |
| 10 | 模型把參數填錯 | 下游的錯誤訊息回到模型，下一輪修正後成功 |
| 11 | `tools/list` 的大小 | 和登記了幾個下游無關（資料來源很多時說明只列數量） |

第 8 點是這個做法最大的風險：meta-tool 的成敗在模型找不找得到，所以要在只有一個下游時就用真的 client 驗，不要等接了十個才發現。

### 階段 3　管理與稽核

- 管理頁：下游清單（狀態、最近的錯誤、工具數）、開關、測試連線；*Guide* 頁的說明。
- 工具呼叫紀錄（表、保存期限、管理頁查詢與匯出）。
- Prometheus 指標：每個下游的呼叫數、錯誤數、耗時（label 是下游代號和結果，**不是**使用者、也不是工具名稱以外 client 送來的字串）。
- 每人的並行上限。
- `scripts/mcp_preflight.py`（已在 repo）加上下游的檢查：每個登記的下游連不連得上、換不換得到它的 token。
- 開放給幾位同仁試用，收集問題。

**通過條件**：管理者能回答「上週誰透過哪個 client 用了哪個下游、幾次、失敗幾次」；某個下游異常時在管理頁看得出來。

### 階段 4　擴大

- 自己寫的網頁當 client（`mcp` scope 指給它的 Keycloak client，`MCP_ALLOWED_CLIENTS` 加上它）。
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

## 13. ⚠ 牽動規則

這個功能動到 [CLAUDE.md](../../CLAUDE.md) *Rules* 裡的幾條。階段 1 已經照下面的方式處理並寫進 CLAUDE.md 的 *MCP gateway* 一節；之後的階段動工前先看一次。

| 既有的規則 | 這裡怎麼處理 |
|---|---|
| 「除了 `POST /auth/api-key`，只有帳號端點收 SSO token」 | 多了一個收同一種 token 的入口：`/mcp` 收的就是發給 `llm_gateway` 的 access token（2026-12-09 改，[D6](#3-決策紀錄)）。能進 `/mcp` 的 token 也是網頁登入的 token，反過來也一樣；有測試釘住。它仍然不收 API key，也不給 key |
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

## 14. 未決問題

需要你或應用程式團隊回答；都不擋階段 0，但各自擋著後面某一步。

| # | 問題 | 擋住哪裡 | 怎麼確認 |
|---|---|---|---|
| Q1 | App A / B / C 驗證 token 時檢查的是 `aud` 包含自己，還是 `azp` 等於自己？ | 階段 0 的第 5 點 | 階段 0 步驟 8 直接試；或看它們驗 JWT 的程式 |
| Q2 | 公司的 Claude Desktop 是第三方部署模式（指向 gateway）嗎？ | 階段 4 的 Desktop | 看派送的設定有沒有 `inferenceProvider` |
| Q3 | 「在應用程式有角色」就等於「可以讓 AI agent 代他查那個應用程式」嗎？還是要另一個專門的角色（例如 `mcp-user`）？ | 階段 2 的過濾規則 | 治理決定。要另一個角色的話，用登記裡的 `roles = [...]` |
| Q4 | 下游做得到無狀態、只有 tools、對所有人同一份工具清單嗎？ | 階段 2 的快取設計 | 問第一個要接的應用程式團隊 |
| Q5 | Keycloak 的使用者是從 AD 同步的嗎？AD 停用有對應到 Keycloak 的 enabled 嗎？ | 離職生效時間 | 在 Keycloak 停用一個測試用的 AD 帳號後跑階段 0 的第 9 點 |
| Q6 | 要支援哪些外面的軟體？它們能填預先建立的 client id 嗎？ | 階段 4 | 逐一查它們的 MCP 設定 |
| Q7 | Linux 主機上的使用者平常有 Kerberos ticket 嗎（`klist`）？ | 只影響體驗 | 沒有也能用：登入發生在自己電腦的瀏覽器 |
| Q8 | refresh token / SSO session 要多久？要不要 `offline_access`？ | 使用者多久要重新登入一次 | realm 的 SSO Session Idle / Max。有 Kerberos 時重新登入也是無感的，不必為此拉長 |
| Q9 | 工具呼叫紀錄保存多久、誰能看？ | 階段 3 | 治理決定；和 `usage_logs` 的保存期限一起看 |
| Q10 | 第一個要接的下游是哪一個？ | 階段 2 | 建議選資料權限有差異、團隊願意配合的 |
| Q11 | 搜尋用關鍵字就夠，還是要語意搜尋？ | 階段 2 的第 8、9 點 | 先做關鍵字，用真的問題量；不夠再接 gateway 的 embedding 模型（多一個相依：搜尋會打地端模型） |
| Q12 | 下游會有**寫入型**的工具嗎（建立、修改、刪除）？ | 階段 2 的工具設計 | 有的話建議分成兩個呼叫工具（唯讀一個、寫入一個），讓 client 的權限提示分得出來；全部是查詢就一個 |
| Q13 | 工具目錄用誰的身分去抓？ | 資料來源很多時第一次搜尋的速度 | 先用搜尋者自己的 token 2（不必給 gateway 額外權限）。太慢再考慮讓 `llm_gateway` 用自己的身分定期抓，那需要每個應用程式多給它一個只能列工具的權限 |

## 15. 來源與確認程度

| 內容 | 來源 | 確認程度 |
|---|---|---|
| MCP 的傳輸與授權（401 + `resource_metadata`、token 必須驗 audience、禁止 token passthrough） | [MCP 規格：Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)、[Transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) | 規格 |
| 登入資訊的格式 | [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728) | 規格；gateway 的實作有測試 |
| token exchange 的請求格式 | [RFC 8693](https://www.rfc-editor.org/rfc/rfc8693) | 規格；gateway 送出的參數有測試 |
| Claude Code 的 MCP OAuth（`oauth.clientId`、`--client-id`、callback、無瀏覽器時的流程、5 分鐘 token 的修正版本） | [Claude Code 文件：MCP](https://code.claude.com/docs/en/mcp) | 讀文件，**未實測** → 階段 1 |
| Claude Desktop 的連線位置與第三方部署模式 | Anthropic 的支援文件 | 讀文件，**未實測** → Q2 |
| Keycloak：standard token exchange、audience 過濾、loopback 轉址不比對 port、DCR 的限制、實驗功能 | Keycloak 26.8.2 的文件與原始碼 | 讀文件與程式，**未實測** → 階段 0 |
| gateway 端的行為（誰進得來、協定、交換、不外洩） | `tests/test_mcp_gateway.py` | 測試通過（對假的 Keycloak 回應） |
| gateway ↔ 真的 Keycloak ↔ 真的 client | – | **未驗證** → 階段 0、1 |

標示「未實測」的每一項，在對應階段的通過條件裡都有一列。那一列沒過，就回來改這份文件。
