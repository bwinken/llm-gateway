# 下游 MCP 的契約

[← MCP Gateway 文件](README.md)

這份文件是給**應用程式團隊**看的：要把自己的 MCP server 接到 gateway 後面，要做什麼、要遵守什麼、為什麼。

> 這裡講的轉發還沒有程式（階段 2）。已經有、現在就能試的只有「向 Keycloak 換一張給某個應用程式的 token」（`gateway__exchange_check`、`scripts/mcp_preflight.py --exchange`）。下面標「方向」的是實作時才會定案的細節。

先講分工，因為整個契約就是從這張表來的：

| 事情 | 誰負責 | 怎麼做 |
|---|---|---|
| 這個人是誰 | **Keycloak** | 簽在 token 裡。gateway 和下游都只驗簽章，誰也不用相信誰說的話 |
| 這個人能不能用 gateway | gateway | `llm_gateway` 的 `read` 角色 |
| 這個人**找不找得到、叫不叫得動**這個下游的工具 | gateway | 他在該應用程式的 Keycloak client 有沒有角色（[D7](design.md#決策紀錄)） |
| 這個人**能看哪幾筆資料** | **下游** | 從 token 2 讀使用者與角色，照自己既有的權限規則 |
| 工具做什麼、參數對不對 | **下游** | gateway 不看參數也不看結果，原樣轉 |
| 導流、逾時、紀錄（誰叫了哪個工具、成功與否） | gateway | 不記參數與結果 |

## 要求

| # | 要求 | 為什麼 |
|---|---|---|
| 1 | **Remote MCP，Streamable HTTP**，自己獨立的 process | gateway 只導流，不載入別人的程式 |
| 2 | **用 Keycloak 的 access token 驗證**：簽章、issuer、期限，以及 `aud` 包含自己的 client id | 和它的網頁 API 同一套。**不能**要求 `azp` 等於自己：token 2 的 `azp` 是 `llm_gateway` |
| 3 | **從 token 讀使用者與角色，自己決定資料權限** | gateway 只知道「他在這個應用程式有角色」，不知道他能看哪幾筆 |
| 4 | **無狀態**：不依賴 `Mcp-Session-Id`，每個請求自己完整；不能要求同一條連線先 `initialize` 過才接受 `tools/list` 或 `tools/call` | gateway 多個 worker，同一個人的兩個請求可能從不同 worker 出去，抓目錄和呼叫工具也不是同一個請求 |
| 5 | **只提供 tools**，而且 `tools/list` **對所有人回同一份**；`initialize` 回的名稱與 `instructions` 也是 | gateway 每個下游快取一份工具目錄來搜尋，下游的名稱與使用說明跟著那一份。因人而異的是資料，不是工具清單 |
| 6 | **只接受 gateway 的連線**：網路層限制來源 | 否則使用者可以繞過 gateway 的管控直接連。`azp=llm_gateway` 只能當輔助：瀏覽器登入 gateway 拿到的 token 也是這個 `azp`，`llm_gateway` 保留 `roles` scope 時它的 `aud` 還會帶著這個人有角色的應用程式，所以光看 `azp` 分不出「gateway 換來的 token 2」和「網頁登入的 token」（[安全考量](design.md#安全考量)） |
| 7 | 工具的說明文字，以及 `initialize` 回的 `serverInfo.title` 與 `instructions`（一兩句話說這裡有什麼資料、什麼問題該來這裡找；gateway 只取開頭一行的量），由該團隊負責，上線前給 gateway 的管理者看過。**說明要寫給搜尋看**：第一句說這個工具查什麼資料、什麼時候該用它，帶上使用者會用的詞（中英都寫） | 模型是靠搜尋找到工具的，說明寫得含糊就找不到。說明會出現在搜尋結果裡、進到模型的 context，也是 prompt injection 的入口 |
| 8 | 回應時間有上限（建議 60 秒內） | beta 沒有串流進度；長時間的工具之後再看 |
| 9 | **自己檢查參數**，錯誤訊息要說清楚哪個欄位不對 | 經過 `gateway__call_tool` 之後，client 不會替模型檢查參數格式；模型靠錯誤訊息修正 |
| 10 | 工具名稱穩定，改名或下架前先通知 | 模型可能用對話裡較早找到的名稱再呼叫一次 |
| 11 | **每個請求回一個 JSON**（`Content-Type: application/json`），不開事件串流，不主動向 gateway 發請求（sampling、elicitation、通知） | gateway 對 client 也是一問一答（[D12](design.md#決策紀錄)），沒有地方可以轉送下游主動送來的東西。（方向） |
| 12 | **查不到或沒權限要說出來**：回工具錯誤（`isError`）並寫明原因，不要回一個空的成功 | 模型分不出「沒有資料」和「你看不到」，會把空結果當成事實回答使用者 |
| 13 | 結果要精簡：只回這次問題需要的欄位，筆數多就分頁或要求縮小條件 | 結果原樣進到模型的 context；一次回幾千筆只會把對話塞滿 |

第 4、5 點是 beta 的簡化。應用程式做不到時（例如工具清單必須因人而異）要回來改 gateway 的快取設計，不是硬接（[Q4](design.md#未決問題)）。

第 4、11 點在常見的 SDK 裡通常是啟動時的選項（例如官方 Python SDK 的 `stateless_http`、`json_response`；依 SDK 的文件，這裡沒有實測），不必自己實作協定。

## gateway 會對下游送什麼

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
- **抓目錄用的是某一個使用者的 token 2**（先搜尋的那個人，[Q13](design.md#未決問題)），結果卻給所有人用。這就是第 5 點要求「對所有人回同一份」的原因。
- **token 1 絕不會出現在這裡**。
- 方向（階段 2 定案）：`tools/list` 有分頁時 gateway 會讀完（有上限）；`tools/call` 送出之後 gateway **不重送**（工具可能有寫入），逾時就回工具錯誤；下游回 401 時 gateway 丟掉快取的 token 2、重新換一張再試一次，還是 401 就回工具錯誤。每一種失敗怎麼處理、等多久，整理在 [逾時與失敗處理](how-it-works.md#逾時與失敗處理)。

## 下游收到請求時要做什麼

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

下游驗的這張 token 2，內容大致是這樣（實際欄位要在[Keycloak 的逐步設定](keycloak.md#逐步設定與驗證) 用真的 Keycloak 看過，這裡還沒驗證）：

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

## 接一個下游的步驟

```mermaid
sequenceDiagram
    autonumber
    actor T as 應用程式團隊
    actor KA as Keycloak 管理者
    actor GA as gateway 管理者
    participant G as Gateway
    participant A as 下游 MCP（App A）

    T->>T: 照上面的要求寫好 MCP server，部署成獨立的服務
    T->>GA: 提出：網址、Keycloak client id（app-a）、<br/>哪些角色可以用、工具說明請管理者看過
    GA->>KA: 請把 app-a 的角色加進 llm-gateway-access scope
    KA->>KA: llm-gateway-access scope 的 Scope 分頁：加入 app-a 的角色<br/>（token 1 才會帶著這個人在 app-a 的角色）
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
| 1 | 應用程式團隊 | 照 [要求](#要求) 寫 MCP server；用一張 `aud` 是自己的 token 直接測通 | 能 |
| 2 | 應用程式團隊 → gateway 管理者 | 提供網址、Keycloak client id、可以使用的角色、工具說明 | 能 |
| 3 | Keycloak 管理者 | `llm-gateway-access` scope 的 Scope 分頁加入這個應用程式的角色（[Keycloak 設定的步驟 2](keycloak.md#步驟)）。應用程式自己的 client 不用改 | 能 |
| 4 | 應用程式團隊 | 網路層只讓 gateway 的主機連進來 | 能 |
| 5 | gateway 管理者 | 驗證換得到 token：preflight 的 `--exchange app-a`，或 `gateway__exchange_check` | 能 |
| 6 | gateway 管理者 | 在 `mcp_servers.toml` 加一筆（[下游登記表](#下游登記表)） | 階段 2 |
| 7 | gateway 管理者 | 用有角色和沒角色的兩個帳號各試一次 | 階段 2 |
| 8 | 應用程式團隊 | 確認自己的 log 記到的是使用者本人 | 階段 2 |

之後應用程式新增或修改工具，**不用通知 gateway 也不用改登記表**：目錄過期（約 10 分鐘）後 gateway 自己重抓。要通知的只有改名和下架（第 10 點）。

## 為什麼是這樣設計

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

## 下游登記表

> 登記表還沒有程式（階段 2）。這裡寫的是它會長的樣子。

**下游登記**放它自己的檔案 `mcp_servers.toml`（[D15](design.md#決策紀錄)），在 `CONFIG_DIR`，和 `config.toml` 同一個目錄：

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
# timeout_s = 60                # 選填：一次工具呼叫最多等幾秒（預設 60）
```

- 代號（`app-a`）就是工具名稱的前綴，要短、只能是英數與 `-`。
- 必填的只有 `url` 和 `audience`。
- 資料來源的名稱和一行說明會出現在 `gateway__search_tools` 的說明、`initialize` 的指示與 `gateway__list_sources` 裡，是模型判斷「該去哪裡找」的依據（[D16](design.md#決策紀錄)）：
  - 預設用下游的：gateway 抓工具目錄時先對下游 `initialize`，名稱取 `serverInfo.title`（沒有就 `name`），說明取 `instructions`，和工具目錄一起快取。`initialize` 不會帶工具的說明：那是另一個呼叫 `tools/list` 回的。
  - 登記表有填 `title` / `description` 就用登記表的，下游回報的不看。
  - 下游的 `instructions` 可能很長，只取開頭固定長度（一行的量）；整體仍受來源清單的上限管（超過約 20 個或太長時只列數量）。
  - **還沒連過這個下游時**（worker 剛啟動、快取過期而下游又連不上）拿不到它回報的文字：這時那一行只有代號（或管理者填的），第一次有人搜尋、抓到目錄之後才補上。想要一開始就有說明的下游，管理者自己填。
  - 下游沒回 `instructions`、管理者也沒填：只有名稱。preflight 和之後的管理頁要指出來，並顯示每個來源實際送給模型的那一行，讓管理者看得到下游寫了什麼。
- URL 只能由管理者設定，gateway 不會連使用者給的位址。
- 密鑰不在這裡：gateway 對下游的憑證就是 token 2。
- 讀寫照 `client_settings.json` 的做法，不經過 `config.toml` 的 `save_config`：每個讀取的地方都走同一個 `load`，檔案的修改時間變了就重讀（各 worker 自己跟上，不必互相通知）；檔案壞掉或某一筆不合格時沿用上一份正確的內容並寫 log，不會讓 `/mcp` 掛掉或清空。寫入是同目錄的暫存檔再 `os.replace`（所以容器掛的是目錄，不是單一檔案）。檔案不存在 = 沒有下游，只有 gateway 自己的診斷工具。
- 每一筆都在 `[servers.<代號>]` 底下，最上層留給之後可能有的整體設定。
