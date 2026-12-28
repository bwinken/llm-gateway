# MCP Gateway（beta）

| | |
|---|---|
| **狀態** | 登入、協定、三個 meta-tool、兩個診斷工具，以及下游的登記、換 token、找工具與轉發都已在 repo 裡（預設關閉；沒有登記下游時和以前一樣只有 gateway 自己的工具）。下游在管理頁上登記、測試、開關：admin 分成 LLM gateway（`/admin`）和 MCP gateway（`/admin/mcp`）兩個面板，MCP 的狀態燈和下游清單都在後者。換 token 與問角色在拋棄式的 Keycloak 26.8.2 上試過；還沒有對正式的 realm、真的 MCP client 與真的下游驗證過；工具呼叫的稽核與指標是階段 3 |
| **今天程式實際做的事** | [architecture.md 的 MCP gateway 章節](../architecture.md#mcp-gateway-appservicesmcp_gatewaypy)（英文，跟著程式改） |
| **Roadmap** | [MCP-1](../roadmap.md#主題mcp-gateway) |

## 這裡有哪些文件

| 文件 | 給誰看 | 內容 |
|---|---|---|
| README.md（這一份） | 所有人 | 一頁看懂、現在做到哪裡、各種 client 怎麼連、名詞 |
| [keycloak.md](keycloak.md) | Keycloak 管理者 | Keycloak 裡要有什麼、逐步設定、每一步怎麼驗證 |
| [setup.md](setup.md) | gateway 管理者 | 總開關、`.env`、nginx、部署後的檢查、診斷工具、把下游一個一個接上來並檢查、排除問題 |
| [connect-claude-code.md](connect-claude-code.md) | 使用者 | Claude Code 怎麼設定與登入、連上之後有什麼、連不上時怎麼辦 |
| [connect-web.md](connect-web.md) | 寫網頁或後端的開發者 | 自己的程式怎麼呼叫 `/mcp`（curl 與 Python 範例）、別人做的網頁型 client |
| [how-it-works.md](how-it-works.md) | 想知道細節的人 | 兩張 token、每個流程的時序圖、token 的一生、逾時與失敗處理 |
| [downstream.md](downstream.md) | 應用程式團隊 | 要接到 gateway 後面的 MCP server 必須遵守什麼、gateway 會送什麼、登記表 |
| [design.md](design.md) | 維護 gateway 的人 | 目標與非目標、決策紀錄、內部結構、安全考量、分階段執行、未決問題 |

第一次設定的順序：[keycloak.md](keycloak.md) → [setup.md](setup.md) → [connect-claude-code.md](connect-claude-code.md)。

## 一頁看懂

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
    K-->>C: token 1（給 gateway 的，寫著他是誰、能不能用 gateway）
    end

    rect rgba(128, 128, 128, 0.12)
    Note over C,G: 二、找工具（client 只看得到 gateway 的幾個固定工具）
    C->>G: gateway__search_tools「訂單」（token 1）
    G->>K: 他在哪些應用程式有角色？（記 60 秒）
    K-->>G: 角色
    G->>G: 只在那些資料來源的工具裡找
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
4. **資料來源再多，client 看到的工具數不變。** 模型先用 `gateway__search_tools` 找出需要的工具，再用 `gateway__call_tool` 呼叫。下游的工具不會全部塞進模型的 context（[決策 D14](design.md#決策紀錄)、[找工具](how-it-works.md#找工具)）。

## 現在做到哪裡

```mermaid
flowchart LR
    p0["階段 0<br/>Keycloak 設定與驗證<br/>（不寫程式）"]
    p1["階段 1<br/>gateway 最小端點<br/>登入 + 找工具 / 呼叫工具的外殼"]
    p2["階段 2<br/>第一個下游<br/>找工具、轉發"]
    p3["階段 3<br/>稽核、指標、限流"]
    p4["階段 4<br/>擴大：更多 client 與下游"]

    p0 --> p1 --> p2 --> p3 --> p4

    classDef done stroke-width:3px
    classDef next stroke-dasharray:6 4
    class p1,p2 done
    class p0,p3,p4 next
```

粗框是**程式已經寫好**的部分（階段 1 和階段 2，預設關閉）；虛線是還沒做的。「寫好」不等於「驗證過」：階段 0 的 Keycloak 設定、階段 1 的真實 client、階段 2 的第一個真的下游，都還要在環境裡照各階段的通過條件走一次（[分階段執行](design.md#分階段執行)）。

下游是一個一個接上來的：在登記表加一筆（先關著），用 preflight 檢查到它的工具清單為止，再打開；Admin → *Status* 每個下游有一顆燈（[接一個下游的步驟](downstream.md#接一個下游的步驟)、[安裝與設定](setup.md#把下游接上來)）。

## 各種 client 怎麼連

| Client | 登入方式 | 使用者要做的事 | 確認程度 |
|---|---|---|---|
| **Claude Code**（有瀏覽器的機器） | 內建的 MCP OAuth，預先建立的 client id | 設定一次；第一次用時瀏覽器閃一下 | 依官方文件；階段 1 實測 |
| **Claude Code**（SSH 進去的 Linux 主機） | 同上，但它印出網址，在自己電腦的瀏覽器開、把轉回來的網址貼回去 | 多一個複製貼上。主機本身不需要 Kerberos ticket：登入發生在自己電腦的瀏覽器 | 依官方文件，**未實測** |
| **Claude Desktop** | 只有「第三方部署模式」會從使用者的電腦直接連（管理者派送 `managedMcpServers`）；一般的自訂 connector 是從 Anthropic 的雲端連，連不到內網的 gateway | 管理者派送設定，使用者不用做事 | 依官方文件，**未實測**；先確認公司的 Desktop 是不是這個模式（[Q2](design.md#未決問題)） |
| **自己寫的網頁**（類 ChatGPT；給開發者的範例在 [connect-web.md](connect-web.md)） | 網頁本來就讓使用者用 Keycloak 登入。把 `llm-gateway-access` scope 指給網頁的 client，它後端拿到的 token 就帶 `aud=llm_gateway`，直接帶去打 `/mcp`。那個 client 和 `llm_gateway_tools` 一樣拿掉 `roles` scope、Full scope allowed Off，`aud` 才不會多出各應用程式 | 無（和登入網頁是同一次） | 設計；階段 4 |
| **外面的軟體** | 要支援 MCP 的 OAuth，並且能填預先建立的 client id | 依軟體而定。每種軟體在 Keycloak 建一個 client（N + M 的 N） | 逐一確認（[Q6](design.md#未決問題)） |
| **沒有人在場的程式**（排程、`claude -p`、CI） | beta 不支援：它們跑不了瀏覽器登入 | – | 之後另外設計 |

Claude Code 的設定步驟在 [connect-claude-code.md](connect-claude-code.md)；自己寫的程式在 [connect-web.md](connect-web.md)。

## 角色與名詞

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
