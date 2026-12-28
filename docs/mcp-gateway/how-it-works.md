# 運作方式

[← MCP Gateway 文件](README.md)

每一段流程的時序圖：誰連到誰、帶什麼、gateway 檢查什麼、出錯時怎麼回。這裡寫的都是現在的程式；問角色與換 token 在拋棄式的 Keycloak 上試過，下游的轉發還沒有對真的下游驗證過（[分階段執行](design.md#分階段執行)）。

## 兩張 token

整個設計就是這兩張 token 的差別。

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    C->>G: token 1
    Note over C,G: token 1<br/>azp（誰去要的）= llm_gateway_tools<br/>aud（給誰用的）= llm_gateway<br/>preferred_username = wang<br/>角色：llm_gateway read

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
| 帶哪些角色 | 只有 `llm_gateway` 的（決定他能不能用 gateway）。他在各應用程式的角色由 gateway 向 Keycloak 問（[找工具](#找工具)） | 只有 `app-a` 的 |
| 送去 App A 會怎樣 | **被拒絕**：`aud` 不是 `app-a` | 通過：就是一張給 `app-a` 的 Keycloak token |
| 送去 gateway 的帳號端點 / `POST /auth/api-key` | **通過**：它就是發給 `llm_gateway` 的 token，和網頁登入的同一種（[D6](design.md#決策紀錄)）。讀到的是這個人自己的資料、換到的是他自己的 key | 被拒絕：`aud` 是 `app-a` |
| 有效多久 | realm 的 access token 期限（預設 5 分鐘），client 用 refresh token 續 | 不超過 token 1 的到期時間 |

**為什麼不直接把 token 1 轉給 App A**（token passthrough）：那樣 App A 收到的是一張「給 gateway 的」token。它如果照規矩檢查 `aud` 就會拒絕；如果不檢查，就代表任何拿到 token 1 的東西（包括其他下游）都能冒用它去打 App A。換一張只給 App A 的，每個下游拿到的 token 都只在它自己那裡有用。

**gateway 需要什麼**：`llm_gateway` 的密鑰（`KEYCLOAK_CLIENT_SECRET`，只在 `.env`；和 oauth2-proxy 的 `OAUTH2_CLIENT_SECRET` 是同一把）。不需要任何簽章金鑰：兩張 token 都是 Keycloak 簽的。

## 第一次連線與登入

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

## 每個請求，gateway 檢查什麼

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

第 4 步和網頁登入的檢查是同一條規則（`keycloak._issued_for`）：能進 MCP 的 token 就是網頁登入收的 token，反過來也一樣（[D6](design.md#決策紀錄)）。第 6 步讓 MCP 和 gateway 的其他入口一致：**能用 gateway 的人才能用 MCP**（`llm_gateway` 的 `read`），而且先檢查、後建帳號，沒有權限的人不會在 Users 表留下帳號。

和其他入口的差別（[牽動的規則](design.md#牽動規則)）：這裡**不查 IP 白名單、不計入錯誤 key 的鎖定**。兩者都是針對 API key 的防護；簽過的 token 猜不出來，而一間辦公室同時有幾個人的 token 過期會讓整個出口 IP 被鎖。

## 找工具

client 的 `tools/list` 永遠只有 gateway 自己的工具，和後面接了幾個資料來源無關：

| 工具 | 做什麼 | 回什麼 |
|---|---|---|
| `gateway__search_tools`（`query`、選填 `source`、`limit`） | 在**這個人用得到的**資料來源裡找工具 | 最多 `limit` 個（預設 5、上限 10）：工具全名 `<server>__<tool>`、來自哪個資料來源、說明、參數格式（inputSchema） |
| `gateway__list_sources` | 這個人用得到哪些資料來源 | 代號、名稱、一行說明（下游自己回報的，或管理者覆寫的，[D16](design.md#決策紀錄)）、工具數 |
| `gateway__call_tool`（`name`、`arguments`） | 呼叫一個找到的工具（[呼叫工具](#呼叫工具)） | 下游的結果，原樣 |
| （不在清單裡）`gateway__whoami`、`gateway__exchange_check` | 診斷用（可關）。它們是 gateway 自己這個資料來源（代號 `gateway`）的工具，和下游的工具一樣**要先搜尋、再經 `gateway__call_tool` 呼叫** | 見[Gateway 內部](design.md#gateway-內部) |

**模型怎麼知道後面有什麼資料來源**：`gateway__search_tools` 的說明和 `initialize` 的 `instructions` 請它先呼叫 `gateway__list_sources`，那裡是**這個人自己的**清單（每個資料來源的名稱與說明）。前兩者對每個人都一樣、不列任何來源：連線和 `tools/list` 不等 Keycloak，而這個人有哪些來源只有 Keycloak 知道。說明預設是下游自己在 `initialize` 回報的名稱與使用說明（`serverInfo.title`、`instructions`，截到固定長度），管理者在登記表有填就用管理者的（[D16](design.md#決策紀錄)）。說明講的是整個資料來源，不是各個工具：工具各自的說明來自下游的 `tools/list`，搜尋到才交給模型。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP
    participant X as App B 的 MCP

    C->>G: tools/list（token 1）
    G-->>C: gateway__search_tools、gateway__list_sources、<br/>gateway__call_tool（每個人都一樣，不問 Keycloak）

    Note over C: 模型需要查訂單
    C->>G: gateway__search_tools<br/>query=「訂單 查詢」（token 1）
    opt 60 秒內沒問過這個人的角色
        G->>K: token exchange（不帶 audience）
        K-->>G: 一張 token，帶著他在每個應用程式的角色
        G->>G: 讀出 resource_access：app-a、app-c<br/>token 丟掉，只記角色
    end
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

    Note over G,X: App B：這個人沒有角色<br/>不為它換 token、不連線、不在搜尋範圍裡

    G->>G: 在範圍內比對名稱、說明、關鍵字
    G-->>C: app-a__search_orders<br/>說明 + 參數格式
```

- 工具全名是 `<server>__<tool>`，避免兩個下游都有 `search` 而撞名；呼叫時 gateway 依前綴知道要轉給誰。
- **搜尋範圍只有這個人有角色的資料來源**：沒有權限的下游不會出現在結果裡，也不會出現在說明或 `list_sources` 裡。能找到工具不代表能查到資料：資料權限由下游用 token 2 判斷。
- **角色是向 Keycloak 問的，不是讀 token 1**：不管接了幾個下游都只問一次，每人每個 worker 記 60 秒，只記角色。沒有登記任何開著的下游、或只找 gateway 自己的工具時不問。Keycloak 沒回答時不當成「沒有角色」：這次只有 gateway 自己的工具可找，結果的 `not_checked` 說明沒查到；失敗不記，下一次再問。
- 工具目錄**每個下游、每個 worker 快取一份**（10 分鐘），所以下游必須對所有人回同一份清單（[契約](downstream.md)）。搜尋時還沒抓過或已過期的下游會平行去抓（同時最多 4 個，每個請求 5 秒，整次搜尋最多等 10 秒），來不及的這次不列入，結果的 `not_loaded` 會列出哪幾個資料來源沒載入，請模型稍後再搜尋；背景的抓取會跑完，下一次搜尋就有。重抓失敗時沿用舊的那一份，30 秒後才再試。
- 比對先用關鍵字（工具名稱、說明、資料來源的名稱與管理者填的關鍵字）。中文問題對英文說明會找不準，所以登記時可以填中英關鍵字；還是不夠時改用語意搜尋（[Q11](design.md#未決問題)）。
- 下游掛掉或逾時：還沒抓到目錄的話它的工具找不到；已經暫停的下游（連續失敗，見[逾時與失敗處理](#逾時與失敗處理)）搜尋不列。其他資料來源照常。

## 呼叫工具

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    C->>G: tools/call gateway__call_tool<br/>name=app-a__search_orders<br/>arguments={...}（token 1）
    G->>G: 前綴 app-a → 下游 App A<br/>再查一次：他有 app-a 的角色？<br/>（60 秒內問過就用記得的，否則問 Keycloak）<br/>這個工具在 App A 的目錄裡？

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
- 紀錄裡寫的是裡面那個工具（`app-a__search_orders`），不是 `gateway__call_tool`；gateway 不認得的名稱記成 `unknown`，不照 client 送來的字寫。失敗時多記失敗的種類（`kind=timeout` 之類）。
- token 2 快取在 worker 的記憶體裡（每人 × 每個下游，到期前 30 秒就不再用，最多 2000 筆），不寫資料庫、不寫 log。
- 這個 worker 還沒有該下游的目錄時（剛啟動、別的 worker 做的搜尋），呼叫會先抓一次目錄再判斷工具在不在。抓不到就回「這個資料來源暫時無法使用」，不是 Unknown tool：模型不該因此認定工具不存在。
- Keycloak 拒絕交換（例如角色剛被拿掉）：回工具錯誤。60 秒內再問一次角色之後，搜尋就不含該下游。
- 問不到角色時回 `access_unknown`（現在無法確認你能用哪些應用程式）：不管那個名稱存不存在都是同一句，不洩漏有哪些下游。

## token 的一生：續期、權限變更、離職

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway
    participant K as Keycloak
    participant A as App A 的 MCP

    Note over C,A: 平常：token 1 約 5 分鐘到期
    C->>K: refresh token 換新的 token 1
    K-->>C: 新的 token 1
    C->>G: 之後的請求帶新的 token 1

    Note over C,A: 管理者拿掉 wang 在 app-a 的角色
    C->>G: gateway__search_tools / gateway__call_tool
    G->>K: 他現在有哪些角色？（記得的超過 60 秒）
    K-->>G: 沒有 app-a
    G-->>C: 搜尋不到 app-a 的工具，呼叫回 Unknown tool
    Note over G: 最長延遲 = 60 秒<br/>（快取著的 token 2 也不再用來呼叫）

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
| 給或拿掉某個下游的角色 | 最長 60 秒，不必重新登入 | gateway 每 60 秒重新問 Keycloak；每次呼叫都先看角色，才用快取的 token 2 |
| 在同一個下游換成另一個角色 | 下游看到新角色：最長到快取的 token 2 過期 | token 2 帶的是換它那時的角色 |
| Keycloak 停用帳號 | 最長 60 秒：問角色和換 token 都被拒 | Keycloak 在續期和交換時都檢查使用者狀態 |
| gateway 停用帳號 | 立刻 | `get_mcp_caller` 每個請求都查 |
| 使用者登出 / session 結束 | 最長 60 秒 | session 結束後，舊的 token 1 問角色和換 token 都被拒；refresh token 也綁在 session 上。`llm_gateway_tools` 的 `offline_access` 是 Default 時，綁的是另一筆 offline session：在瀏覽器登出不影響它，要由管理者撤銷（[說明](keycloak.md#多久要重新登入一次)） |

用 AD 同步進來的使用者要另外確認：AD 的停用狀態有對應到 Keycloak 的 enabled（[Q5](design.md#未決問題)）。

## 出錯時，使用者看到什麼

| 情況 | gateway 回什麼 | 使用者看到 / 該做什麼 |
|---|---|---|
| 還沒登入、token 過期且續不了 | 401 + 登入資訊 | client 自動開瀏覽器重新登入 |
| 設定裡放了 API key | 401 | 連不上。把 key 拿掉，改用登入 |
| nginx 沒有 `/mcp` 的 location | 302 到登入頁（不是 gateway 回的） | client 顯示連不上。補 nginx 設定 |
| 這個人沒有 gateway 的 `read` 角色 | 403 `Insufficient scope: 'read' required.` | 登入成功但連不上。先申請 gateway 的使用權限（和開 dashboard 同一個） |
| token 不是發給 `llm_gateway` 的（`aud` 沒有它，`azp` 也不是它） | 401 | 每個人都連不上：`llm-gateway-access` scope 的 Audience mapper 沒設成 `llm_gateway`，或 `llm_gateway_tools` 沒帶這個 scope |
| 登入用的 client 不在 `MCP_ALLOWED_CLIENTS` | 403 `The program that signed you in is not one this gateway accepts.` | 每個人都連不上：`.env` 的名單和 Keycloak 上的 client id 不一致 |
| 這個人沒有任何下游的角色 | 200，搜尋沒有結果，`list_sources` 是空的 | 連得上，但找不到工具。去申請該應用程式的角色 |
| 問不到這個人的角色（Keycloak 沒回答、session 已結束） | 呼叫：工具錯誤 `access_unknown`；搜尋與 `list_sources`：200，附 `not_checked` | 稍後再試；一直這樣就重新登入 |
| 呼叫了沒有權限或不存在的工具 | 工具錯誤 `Unknown tool` | 模型會重新搜尋或改用別的做法 |
| 參數填錯 | 下游的錯誤，原樣當成工具錯誤回去 | 模型看到錯誤後重填 |
| 搜尋找不到該有的工具 | 200，結果是空的或不相關 | 換關鍵字；常發生的話是該資料來源的說明或關鍵字要補（管理者） |
| 下游掛了 | 該下游的工具暫時找不到；呼叫中則回工具錯誤 | 其他資料來源照常 |
| Keycloak 掛了 | 已登入的人：token 1 驗證照常（金鑰有快取），問角色與新的交換失敗 → 工具錯誤 | 下游的工具最多再用 60 秒（記得的角色到期為止）；無法新登入 |
| MCP gateway 沒開 | 404 | 連不上 |

## 逾時與失敗處理

[出錯時，使用者看到什麼](#出錯時使用者看到什麼) 是從使用者看出去的樣子；這一節是 gateway 自己怎麼處理：每一段等多久、出錯時用哪一種方式回、哪些會重試。數字是程式裡的常數（`app/services/mcp_downstream.py`、`mcp_gateway.py`），還沒有用真的下游量過；量過之後要改就改常數和這裡。

**錯誤用三種方式回，看是誰該知道**

| 方式 | 什麼時候 | 例子 | 誰看得到 |
|---|---|---|---|
| HTTP 狀態 | 還沒讀到 MCP 訊息就擋下來 | 401（沒登入、token 無效）、403（沒有 `read` 角色、帳號停用）、404（沒開）、413（訊息超過 1 MB） | client 程式 |
| JSON-RPC 錯誤 | 訊息本身不對，或 gateway 自己出錯 | 內容不是 JSON（-32700，HTTP 400）、方法不存在（-32601）、`params` 不對（-32602）、gateway 內部錯誤（-32603） | client 程式。模型通常看不到 |
| 工具錯誤（結果帶 `isError`） | 和「被呼叫的那個工具」有關的一切 | 工具不存在或沒權限、參數不對、下游逾時或壞掉、換不到 token | **模型**：它可以改參數、重新搜尋，或告訴使用者 |

原則：模型有辦法處理的，一律回工具錯誤。下游壞掉如果回成 JSON-RPC 錯誤，很多 client 只會顯示「工具呼叫失敗」，模型不知道原因，也不會改用別的資料來源。

**每一段等多久**

| 哪一段 | 上限 | 超過時 |
|---|---|---|
| 驗 token 1 | 不連線（用快取的簽章金鑰） | 不適用 |
| 讀 Keycloak 的簽章金鑰 | 5 秒；最多每 30 秒重試一次 | 沿用已知的金鑰；用新金鑰簽的 token 這段時間是 401 |
| 跟 Keycloak 問角色、換 token 2 | 連線、讀取各 10 秒；**排隊加等待合計 15 秒** | 工具錯誤「暫時無法取得憑證」，只寫例外的類型。等不到的那一次交換會在背景跑完，不佔住請求 |
| 等著換 token 的請求（執行緒共 4 條） | 同時最多 32 個在等 | 第 33 個直接回工具錯誤，不排隊 |
| 抓一個下游的工具目錄（`initialize` + `tools/list`） | 每個請求 5 秒，整份 20 秒；同時最多抓 4 個下游；一次搜尋最多等 10 秒 | 這次搜尋不列入該下游，結果的 `not_loaded` 註明；抓取在背景跑完。失敗的話 30 秒後才再試 |
| 轉發 `tools/call` 給下游 | 每個下游的 `timeout_s`，預設 60 秒（整個來回的總時限，不是每次讀取） | 工具錯誤，說明是逾時；**不重送** |
| 整個請求（nginx `proxy_read_timeout`） | 300 秒（nginx 範例） | nginx 回 504，client 當成連線失敗 |

`timeout_s` 要比 nginx 的 300 秒短，也要比 client 自己的工具逾時短，否則使用者看到的是連線斷掉而不是一句說得清楚的錯誤。登記表不接受 1 到 240 秒以外的值（整個檔案不採用，沿用上一份）。

**一次工具呼叫，哪裡會失敗**

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as gateway
    participant K as Keycloak
    participant A as 下游 App A

    C->>G: tools/call gateway__call_tool（app-a__search_orders）
    G->>G: 驗 token 1
    opt 60 秒內沒問過他的角色
        G->>K: 他在各應用程式有什麼角色？（最多 10 秒）
        break 沒有答案
            G-->>C: 工具錯誤：現在無法確認你能用哪些應用程式
        end
    end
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
| Keycloak 拒絕交換（角色被拿掉、使用者停用） | 工具錯誤 | 不重試 | 這個人對該下游沒有 token 2 可用；60 秒內重新問過角色之後，搜尋也不含該下游 |
| Keycloak 沒說這個人有哪些角色 | 工具錯誤 `access_unknown`，不提任何資料來源 | 不重試 | 不當成「沒有角色」，也不記住失敗：下一次再問 |
| Keycloak 連不上或逾時 | 工具錯誤 | 不重試 | 記得的角色還沒過 60 秒時，已快取的 token 2 照用。失敗的結果**不快取**，下一次呼叫會再試 |
| 下游連不上（連線被拒、DNS、TLS） | 工具錯誤 | 不重試 | 計入該下游的連續失敗 |
| 下游逾時 | 工具錯誤，說明是逾時 | **絕不重送**：請求可能已經執行了，工具可能有寫入 | 同上 |
| 下游回 401 | 重換 token 2 再送一次；還是 401 才回工具錯誤 | 只這一次。401 代表下游沒有執行 | 連續發生代表 `audience` 設錯或下游沒檢查對 `aud`：Status 頁那一列會寫 *Failing* 與原因，preflight 的 `--source` 可以重現 |
| 下游回 403 | 工具錯誤 | 不重試 | 下游認得這個人但不讓他用；不是 gateway 的問題 |
| 下游回 5xx | 工具錯誤 | 不重試 | 計入連續失敗 |
| 下游回 200、401、403、5xx 以外的狀態（轉址、404） | 工具錯誤 | 不重試。gateway 不跟轉址 | 登記的位址多半不是 MCP 端點本身；計入連續失敗 |
| 下游回的不是 JSON、是 event stream、或格式不對 | 工具錯誤 | 不重試 | 違反[契約](downstream.md)，log 與 Status 頁寫明是哪一種；計入連續失敗 |
| 下游回 JSON-RPC 錯誤（例如沒有這個工具） | 工具錯誤，附上下游的錯誤訊息（一行，截到 300 字） | 不重試 | 目錄可能過期了，標記該下游下次搜尋時重抓 |
| 下游回工具錯誤（`isError`） | 原樣回傳 | 不重試 | 這是正常結果，不算下游失敗 |
| 下游的回應太大（超過 1 MB，和進來的訊息一樣） | 工具錯誤，請模型縮小查詢範圍 | 不重試 | 邊讀邊算，超過就停，不會把整個回應讀進記憶體 |
| 該下游同時已有 8 個請求 | 工具錯誤：忙碌，請稍後再試 | 不重試、不排隊 | 不算下游失敗 |
| 該下游暫停中（連續失敗） | 工具錯誤：暫時無法使用 | 不重試 | 30 秒後放一個請求試 |
| client 中途斷線 | 沒有人收 | 不適用 | 不保證取消：下游可能已經執行，gateway 也可能把那個請求跑完（最多 `timeout_s`）才丟掉結果 |
| gateway 自己的程式出錯 | JSON-RPC -32603，固定一句話 | 不重試 | log 寫帳號、方法、例外的類型 |

**回給模型的錯誤裡有什麼**

- gateway 自己產生的錯誤是固定的句子加上資料來源的代號，**不含**下游的網址、主機名稱、例外的文字或任何 token：和模型 API 的 502 一樣只給種類（`redact.downstream_error_detail` 的做法）。完整的原因寫在 log。
- 下游自己回的工具錯誤是它寫給模型看的，原樣轉回。下游不該在裡面放內部資訊（[契約](downstream.md)）。
- log 寫帳號、登入的 client、工具名稱、失敗的種類與例外的**類型**。不寫參數、結果與 token。httpx 的逾時轉成字串是空的，所以一定要寫類型。

**一個下游壞了，不能拖累別的**

- 下游有自己的 httpx client：獨立的連線池（64 條）與逾時，不和模型請求共用，也不跟轉址。
- 每個下游在每個 worker 同時最多 8 個請求。滿了就直接回工具錯誤，不排隊：一個回應很慢的下游不能佔住所有連線。
- 連續 5 次失敗（連不上、逾時、5xx、回的不是合格的 JSON）之後暫停該下游 30 秒：這段時間的呼叫直接回工具錯誤，搜尋不列它，不必每個人都等滿 60 秒才知道它壞了。時間到放一個請求過去試，成功就恢復。下游的拒絕（401、403、它自己的錯誤）不算：它有在回應。
- 換 token 用自己的 4 條執行緒，不佔用寫 `usage_logs`、跑排程與驗 API key 的執行緒；等待有總時限（15 秒）和人數上限（32）。
- 以上都是每個 worker 各自的記憶：沒有表、不持有資料庫連線。唯一的背景動作是狀態檢查每 5 分鐘對每個登記的位址做一次**不帶 token** 的讀取，只看它回不回應（[安裝與設定](setup.md)）。
- 紀錄與指標失敗不影響請求（階段 3，照既有的原則包起來）。

**還沒做的**

| 項目 | 現在的行為 | 什麼時候做 |
|---|---|---|
| 這些數字沒有用真的下游量過 | 都是程式裡的常數 | 第一個下游接上來之後，照實際的回應時間與大小調整 |
| 工具呼叫的稽核紀錄 | 每次呼叫一行 log（帳號、client、工具、成功與否、耗時、失敗種類）；Admin 的 *MCP gateway* 面板（`/admin/mcp`）有每個下游的狀態，登記表也在那裡編輯與測試（那些修改有進稽核紀錄） | [階段 3](design.md#分階段執行) |
| 下游回 event stream | 當成失敗，不讀 | 有下游做不到「一個請求回一個 JSON」時再決定 |
