# 共用 Linux server 上的 Claude Code：以 project 為單位（設計）

| | |
|---|---|
| **狀態** | 設計。**還沒有任何程式**：server 端的腳本沒寫，gateway 也還不讀 `X-Project`。預計 2027-02 前後開始測試 |
| **日期** | 2026-12-07 |
| **Roadmap** | [PRJ-1 ~ PRJ-3](../roadmap.md#主題共用-linux-server-上的-claude-code以-project-為單位) |
| **這份文件** | 多人用 ssh 登入同一台 Linux server 跑 Claude Code 時，有哪幾層防護、狀態放哪裡、怎麼限制在 project 內、流量怎麼歸到 project、gateway 能配合到什麼程度；團隊怎麼用 Git 協作；server 的資源怎麼分配、閒置的 session 怎麼回收。設計會變；變的時候改這裡 |
| **確認程度** | 每一項事實是「實測」、「官方文件」還是「未確認」，列在[第 15 節](#15-來源與確認程度)。實測是在 Claude Code 2.1.337 上做的，部署前要在當時的版本重做 |

## 1. 一頁看懂

**一句話**：project 就是一個目錄 `/proj/<project code>`。同仁在這個目錄底下啟動 Claude Code 時，一個 wrapper 從路徑認出是哪個 project，把這個人的 Claude Code 狀態放進這個 project 的目錄（不放在 `$HOME`），並在每個送往 gateway 的請求加上 `X-Project: <project code>`。人是誰由 gateway 用 API key 認，project 是 wrapper 說的。

### 防護有好幾層

沒有哪一層單獨擋得住所有事。每一層擋的東西不同，管的對象也不同：有的管人，有的管 Claude。一個請求從同仁的終端機到模型，依序經過：

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
    u(["同仁（ssh）"])
    subgraph srv["共用 Linux server"]
        direction LR
        l1("① 檔案權限<br/>Unix group、ACL") --> l2("② wrapper<br/>只在 /proj/acme01/ 底下啟動") --> l3("③ 個人的狀態目錄<br/>.claude/users/alice/") --> l4("④ Claude Code 的鎖定<br/>權限確認、sandbox")
    end
    subgraph gws["gateway"]
        direction LR
        l5("⑤ 認人<br/>個人 key、IP 白名單、上限") --> l6("⑥ 認 project<br/>在核准名單上，而且是成員") --> l7("⑦ 只走地端模型<br/>不送雲端、不溢流") --> l8("⑧ 內容檢查（Guardrails）<br/>審查送給模型的內容與回覆")
    end
    m("地端模型")
    gl("GitLab<br/>⑨ 經過 review 才進 main")
    rec[("⑩ 紀錄<br/>usage_logs、Langfuse")]

    u --> srv
    srv == "模型請求" ==> gws
    gws --> m
    srv -. "git push" .-> gl
    gws -.-> rec

    classDef have fill:#10b98126,stroke:#10b981,stroke-width:1.5px
    classDef design fill:#f59e0b26,stroke:#f59e0b,stroke-width:1.5px
    classDef todo fill:#ef444414,stroke:#ef4444,stroke-width:1.5px,stroke-dasharray:5 4
    classDef plain fill:#64748b26,stroke:#64748b,stroke-width:1.5px
    class l5,l8,rec have
    class l1,l2,l3,l4,gl design
    class l6,l7 todo
    class u,m plain
    style srv fill:#94a3b80d,stroke:#94a3b8,stroke-dasharray:6 4
    style gws fill:#10b98112,stroke:#10b981
```

顏色：綠＝gateway 今天就有，橘＝設計好了、還沒部署，紅虛線＝已定要做、還沒做。⑪ 資源上限與閒置回收不在請求的路上，沒有畫。

| # | 層 | 擋什麼 | 管的是 | 今天的狀態 |
|---|---|---|---|---|
| 1 | **檔案權限**：Unix group 與 ACL（[4.2](#42-權限與-acl)） | 不是成員的人讀不到這個 project 的任何東西；成員之間讀不到彼此的對話 | 人和 Claude 都管。**唯一的硬邊界** | 設計完成，權限行為實測過 |
| 2 | **入口**：wrapper（[第 6 節](#6-wrapper)） | 不在 `/proj/<code>/` 底下就不啟動；狀態一定落在 project 內；每個請求都帶 `X-Project` | 照正常方式用的人。不是安全邊界，繞得過 | 核心片段實測過，腳本沒寫 |
| 3 | **每人一個狀態目錄**：`.claude/users/<user>/`（[第 4 節](#4-目錄階層什麼東西放在哪裡)） | 每個人的對話、記憶、暫存檔各自分開，歸本人所有。project 這一層的 `.claude/` 只有 root 與 lead 能寫，別人沒辦法藉它對全 project 的 Claude 下指示 | 人 | 實測過 |
| 4 | **Claude Code 的鎖定**：managed settings、權限確認、sandbox（[第 7 節](#7-限制在-project-內)） | Claude 的**操作**：不能略過權限確認；project 以外可讀不可寫；讀不到 home 裡的金鑰 | Claude。人自己在 shell 裡做什麼，這一層不管 | 有草稿，沒在實機跑過 |
| 5 | **gateway 認人**：個人 API key、IP 白名單、每日上限、併發上限（[10.1](#101-今天就有的不用改-gateway)） | 沒有帳號、已停用、不在允許位址的請求；一個人的用量失控 | 人 | 今天就有 |
| 6 | **gateway 認 project**：`X-Project` 必須在核准名單上，而且這個人是那個 project 的成員（[8.2](#82-這個值可以信到什麼程度)） | 從這台 server 來、卻沒帶 project、帶了未核准的 project，或帶了自己不屬於的 project 的請求 | 繞過 wrapper 的人 | **沒做**，已定要做（gateway 階段 3） |
| 7 | **只走地端模型**：從這台 server 來的請求不送 Azure / AWS，也不溢流到雲端（[8.4](#84-從這台-server-來的請求只走地端模型)） | project 的內容送到公司外面的模型 | 內容的去向 | **沒做**，已定要做。在那之前只能逐一關掉帳號的雲端權限 |
| 8 | **內容檢查（Guardrails）**：gateway 請一個公司內的裁判模型，依 admin 寫的政策審查送給模型的內容與模型的回覆（2026-12-14 起取代原本的 Qwen3Guard guardrail，後者已移除） | 政策列出的內容：每個請求最新一輪的文字、tool result、圖片，以及回覆的文字與 tool call（例如危險指令、把資料往外傳） | 人打的字、工具讀進來的內容、模型要 client 執行的 tool call | 程式今天就有，但**預設關閉**：要 admin 設定裁判模型並開啟地端的範圍（`input_local` / `output_local`），先 `monitor`（只記錄）；已定之後改成擋 |
| 9 | **Git 的 review**（[第 11 節](#11-協作用-git-管理專案)） | Claude 改的程式要經過人看過的 MR 才進 main；會影響所有人的檔案要 lead approve | 產出 | 在 GitLab 設定；沒做 |
| 10 | **紀錄**：gateway 的 `usage_logs`、Langfuse、異常掃描（[第 9 節](#9-多人同時使用對話的可見性與分享)） | 不擋，但事後查得到：誰、何時、哪個模型、多少 token、Guardrails 的判定 | 人 | 今天就有，只到人；到 project 要階段 1 |
| 11 | **資源上限與閒置回收**（[第 12 節](#12-資源配置與-session-管理)） | 一個人把整台機器拖垮 | 人 | 設計完成，沒在實機套用過 |

**擔心的事，對到哪幾層：**

| 擔心的事 | 靠哪一層 |
|---|---|
| 別的 project 的人看到這個 project 的東西 | 1 |
| 隊友看到我的對話 | 1、3 |
| project 的內容送到公司外面 | 7；另外這台 server 本身連不到外面 |
| 有人在共用的地方放指示或程式，影響所有人的 Claude | 3（project 的 `.claude/`）、9（repo 裡的 `.claude/`、`.mcp.json`、`CLAUDE.md`） |
| Claude 去讀寫 project 以外的東西 | 1（別的 project）、4（其餘） |
| Claude 做了不該做的操作（刪檔、亂改、亂 push） | 4、9 |
| 有人對模型下不當的指令 | 8、10 |
| 繞過 wrapper、把用量記到別的 project | 6 |
| 帳號外流、離職的人還在用 | 5 |

**還沒蓋到的、要知道的**（第 14 節有對應的未決問題）：

- **內容檢查（Guardrails）看的是文字，不是操作的結果。** 它看的是送給模型的內容，以及模型的回覆與它要 client 執行的 tool call（開啟輸出範圍時）；它看不到 Claude 用工具實際做了什麼，所以「擋不當操作」主要還是靠第 4 層。它預設關閉；開啟後建議先 `monitor`（記錄判定，不拒絕），已定之後改成 `block`：那是整個 gateway 的設定，改了會影響所有落在那個範圍的流量。改成 `block` 之後，裁判逾時、出錯或回覆讀不懂時怎麼辦由各範圍的 `on_failure` 決定，預設仍然放行（刻意的：裁判模型壞掉不能讓所有人停工）。地端與雲端是分開的範圍，所以第 7 層做好之後，這台 server 的請求才全部落在地端範圍（`input_local` / `output_local`）的政策下。原本這一層是 Qwen3Guard guardrail（固定的安全政策、只看使用者最新一則訊息、只看地端），已於 2026-12-14 移除。
- **第 6、7 層都還沒做。** 在那之前：`X-Project` 送了沒有作用；有雲端權限的人從這台 server 選雲端模型、或帳號在尖峰時被溢流，內容還是會送出去。上線前若 gateway 還沒跟上，要先逐一關掉這些帳號的 Azure、AWS 與 Overflow（那會連他們在別處的使用一起關）。
- **成員名單會有兩份**：server 上的 Unix group（決定讀不讀得到檔案）與 gateway 上 project 的成員（決定請求放不放行）。要定哪一邊是來源、另一邊怎麼跟上（8.2）。
- **個人加的 plugin、MCP、hook 是在自己帳號底下執行的程式。** 開放個人自己加（5.5）的同時，來源要不要限制還沒定。
- **lead 直接改 project 的 `.claude/` 不經過 review**（4.4）。
- **第 4 層只管 Claude。** 使用者本人在 shell 裡讀得到的東西，Claude Code 的設定擋不了他；擋人的是第 1 層。
- **模型自己的拒絕不算一層。** 模型多半會拒絕明顯不當的要求，但那不是可以設定、也不是可以稽核的控制。

### 流程與位置

```mermaid
%%{init: {"sequence": {"mirrorActors": false}}}%%
sequenceDiagram
    autonumber
    box rgba(59, 130, 246, 0.10) 共用 Linux server
        actor U as alice（ssh）
        participant W as wrapper<br/>/usr/local/bin/claude
        participant C as Claude Code<br/>（真正的 binary）
        participant H as apiKeyHelper
    end
    box rgba(16, 185, 129, 0.10) gateway 這一邊
        participant G as LLM Gateway
        participant B as 地端模型<br/>（vLLM）
        participant R as usage_logs<br/>Langfuse
    end

    rect rgba(128, 128, 128, 0.12)
    Note over U,C: 一、啟動（每次開 Claude Code）
    U->>W: cc acme01<br/>（或在 /proj/acme01/... 底下打 claude）
    W->>W: 從路徑取出 project code = acme01<br/>第一次：建 .claude/users/alice
    W->>C: exec，帶上<br/>CLAUDE_CONFIG_DIR、CLAUDE_CODE_TMPDIR<br/>--settings：X-Project: acme01
    C->>C: 讀 managed settings（gateway 位址、apiKeyHelper、鎖定）<br/>讀 repo 裡的 CLAUDE.md、.claude/
    end

    rect rgba(128, 128, 128, 0.12)
    Note over C,R: 二、每個請求
    C->>H: 要 key
    H-->>C: alice 的 API key（放在她的 home，不在 project 裡）
    C->>G: POST /v1/messages<br/>x-api-key、X-Project: acme01<br/>x-claude-code-session-id
    G->>G: 今天就做：key → 帳號、IP 白名單<br/>每日上限、併發、client rules
    G->>B: 轉發（之後：從這台 server 來的只走地端）
    B-->>G: 回應
    G-->>C: 回應
    G->>R: 今天：記在 alice 名下，不知道 project<br/>之後：帶上 project（階段 1 標籤、階段 2 報表）
    C->>C: 對話寫進<br/>.claude/users/alice/projects/…/session.jsonl
    end
```

誰連到誰、東西放在哪（同一件事的靜態圖）：

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart LR
    subgraph srv["共用 Linux server"]
        direction LR
        subgraph sys["root 管的（使用者改不了）"]
            w("/usr/local/bin/claude<br/>wrapper，另有 cc")
            real("/opt/claude-code/bin/claude<br/>真正的 binary")
            ms[/"/etc/claude-code/<br/>managed-settings.json"/]
        end
        home[("~alice<br/>API key、.gitconfig、.ssh")]
        subgraph proj["/proj/acme01（group proj-acme01）"]
            state[(".claude/users/alice/<br/>對話、記憶、設定、tmp<br/>她自己加的 skill、plugin")]
            work[("work/alice/<br/>她自己的 git clone")]
            shared[(".claude/shared/<br/>明確分享出來的對話")]
        end
    end
    gw("LLM Gateway")
    lf[("usage_logs<br/>Langfuse")]
    gl("GitLab<br/>程式碼的唯一來源")

    w -- "exec" --> real
    ms -. "鎖定的設定" .-> real
    home -. "key" .-> real
    real -- "對話寫進" --> state
    real -- "改程式" --> work
    state -. "cc share" .-> shared
    real == "個人 key + X-Project" ==> gw
    gw --> lf
    work <-- "push / fetch" --> gl

    classDef root fill:#64748b26,stroke:#64748b,stroke-width:1.5px
    classDef proj fill:#3b82f626,stroke:#3b82f6,stroke-width:1.5px
    classDef home fill:#f59e0b26,stroke:#f59e0b,stroke-width:1.5px
    classDef gw fill:#10b98126,stroke:#10b981,stroke-width:1.5px
    classDef git fill:#8b5cf626,stroke:#8b5cf6,stroke-width:1.5px
    class w,real,ms root
    class state,work,shared proj
    class home home
    class gw,lf gw
    class gl git
    style srv fill:#94a3b80d,stroke:#94a3b8,stroke-dasharray:6 4
    style sys fill:#64748b12,stroke:#64748b
    style proj fill:#3b82f612,stroke:#3b82f6
```

顏色：灰＝root 管的，藍＝project 目錄，橘＝個人的 home，綠＝gateway 這一邊，紫＝GitLab。粗線是送往 gateway 的模型請求。

### 現在做到哪裡

| | 狀態 |
|---|---|
| 目錄階層、wrapper、managed settings 的設計 | 這份文件；wrapper 的核心片段實測過（[第 6 節](#6-wrapper)） |
| server 端的腳本（wrapper、`cc`、建立 project 的腳本） | 沒寫 |
| gateway 讀 `X-Project` | 沒做；今天送了也沒有作用 |
| gateway 依核准名單與成員放行（防護的第 6 層） | 沒做；已定要做 |
| gateway 讓這台 server 的請求只走地端模型（第 7 層） | 沒做；已定要做 |
| Claude Code 的鎖定：sandbox、project 以外可讀不可寫（第 4 層） | 已定；有草稿，沒在實機跑過 |
| 用量歸到 project（報表） | 沒做 |

## 2. 目標與非目標

**目標**

1. Claude Code 的狀態（對話紀錄、`.claude.json`、記憶、plans、shell snapshot、暫存檔）存在 project 目錄底下，不在 `$HOME`。
2. 多人同時在同一個 project 工作不互相干擾，也看不到彼此的對話，除非明確分享。
3. 一個人參與多個 project 時，任何時候都清楚自己在哪一個。
4. gateway 看得出每個請求屬於哪個 project，用來看費用與 Guardrails 判定落在哪裡。
5. Claude Code 不去碰所屬 project 以外的內容。

**非目標**

- **wrapper 不是安全邊界。** 使用者一定執行得到真正的 binary（wrapper 最後就是執行它），所以可以繞過 wrapper。真正擋得住的只有兩樣：檔案系統的權限，和 gateway 自己的檢查。wrapper 是讓「照正常方式用」的人自動得到正確的設定。
- **不做 project 預算、project 權限**（至少在階段 2 之前）。上限仍然是每個人的每日上限，跨 project 合計。
- **client 端的對話紀錄不是稽核依據。** 檔案是使用者自己的，他可以刪改。稽核以 gateway 的紀錄為準。
- **不處理 Windows 個人電腦**：那邊是 `setup/install-claude-code-example.bat` 和 client rules 的範圍。

## 3. 決策紀錄

「已定」是擁有者說過的；「建議」是這份文件提的，還沒確認。

| # | 決策 | 狀態 | 理由 |
|---|---|---|---|
| D1 | project 由路徑決定：`/proj/<code>`，取 `/proj/` 後的第一段。不用標記檔 | 已定（2026-12-07） | 路徑固定時標記檔是多餘的；`/proj` 底下只有 root 能建目錄，所以這一段不會是使用者自己造的 |
| D2 | 狀態在 `/proj/<code>/.claude/users/<user>/`，每人一個 | 已定（目錄名稱 2026-12-07 改定） | 共用一個目錄會讓多人同時寫同一個 `.claude.json`，也會共用憑證。名稱跟著 Claude Code 自己的習慣：它就是這個人在這個 project 的 `~/.claude` |
| D3 | 入口是 `/usr/local/bin/claude` wrapper，真正的 binary 在 `/opt/claude-code/bin/`；不在 project 內就拒絕啟動 | 已定 | `CLAUDE_CONFIG_DIR` 必須在啟動前設好，settings 裡設不了 |
| D4 | wrapper 加 `X-Project`，用 `--settings` 帶 | 已定要 `X-Project`；帶法是建議 | 只 `export` 會被使用者自己的 settings 蓋掉（實測） |
| D5 | 不送 `X-User` | 建議 | gateway 用 API key 認人；`X-User` 是第二個、自稱的身分，還可能和 key 對不上 |
| D6 | 每個人用自己的 API key（不是 project 共用一把 key 加 `X-On-Behalf-Of`） | 建議 | 見[第 8.3 節](#83-為什麼不是project-共用一把-key) |
| D7 | key 不放在 `.claude/users/` 裡 | 建議 | 那個目錄會開給 lead 與稽核 group 讀 |
| D8 | project 的邊界分三層：Unix group（硬）、Claude Code 的鎖定（managed settings、sandbox）、bubblewrap（可選） | 建議；要不要 bubblewrap 未定 | 見[第 7 節](#7-限制在-project-內) |
| D9 | 對話預設只有本人看得到；lead / 稽核 group 唯讀；分享要明確做（`cc share`） | 已定 | |
| D10 | GitLab 是唯一來源；每人自己 clone，不共用 `.git` | 已定 | 共用 repo 的 worktree 會有權限、gc、rebase 互相影響的問題 |
| D12 | 一個任務 = 一個 issue = 一個 branch = 一個 worktree；交接以 branch 與 MR 為主，分享的對話只當參考；會影響所有人的檔案（`.claude/`、`.mcp.json`、`CLAUDE.md`）要 lead approve | 建議 | 見[第 11 節](#11-協作用-git-管理專案) |
| D13 | 資源上限設在人（systemd user slice），不設在 project；只終止閒置的 session，不因為開很久就終止；互動的 session 不進排程系統 | 建議 | 見[第 12 節](#12-資源配置與-session-管理) |
| D11 | 先寫設計，測試時再實作 | 已定（2026-12-07） | 兩個月沒人測的程式會過期；gateway 那一半沒有 client 送 header 也只是空轉 |
| D14 | gateway 認 `X-Project`：project code 在核准名單上，**而且這個人是那個 project 的成員**，才放行 | 已定（2026-12-07）；名單由誰維護、和 Unix group 怎麼同步未定 | 讓「不經 wrapper」沒有意義，標籤不會是亂填的，也填不了別人的 project。範圍只限從這台 server 的位址來的請求，否則其他不送這個 header 的使用者全部會被拒絕（[8.2](#82-這個值可以信到什麼程度)） |
| D15 | project 這一層的 `.claude/` 只有 root 與 lead 能寫；底下每個人的子目錄歸本人，可以自己加 skill、plugin | 已定（2026-12-07） | `.claude/` 裡的指示會進到全 project 每個人的 session（[4.4](#44-project-這一層的-claude誰能寫)）；個人的目錄只影響自己 |
| D16 | Claude 在 project 以外：可讀、不可寫；放金鑰的路徑連讀都不行 | 已定（2026-12-07） | 讀不到系統的標頭檔、工具、`reference/` 就沒辦法工作；寫到 project 以外沒有正當需要（[7.2](#72-project-以外可讀不可寫)） |
| D17 | 內容全走地端：從這台 server 來的請求只由地端模型處理，不送 Azure / AWS，不溢流到雲端 | 已定（2026-12-07） | 這台 server 連不到外面，但 gateway 連得到；要由 gateway 依來源位址擋（[8.4](#84-從這台-server-來的請求只走地端模型)） |
| D18 | 內容檢查之後改成擋（`block`） | 已定方向（2026-12-07）；時間未定 | 當時指 Qwen3Guard guardrail（`monitor`，只記錄）；它已於 2026-12-14 移除，現在指 Guardrails 的地端範圍，預設關閉，要先開啟並以 `monitor` 累積判定。它是整個 gateway 的設定，不是這台 server 專屬的 |

## 4. 目錄階層：什麼東西放在哪裡

```
/proj/                              root:root         0755   只有 root 能建 project
└── acme01/                         root:proj-acme01  2750   成員可進入，不能在這一層建東西
    ├── reference/                  sync:proj-acme01  2750   GitLab main 的唯讀副本（可選；CI 或 cron 同步）
    ├── work/                       root:proj-acme01  3770   setgid + sticky：每人只能動自己的
    │   └── alice/                  alice:proj-acme01 2750   她的 clone；多個任務在自己的 clone 裡開 worktree
    │       └── <repo>/                                      在這裡啟動 Claude Code
    └── .claude/                    root:proj-acme01  3750   + ACL：lead group 可寫。成員只能進入，不能在這一層建東西（見 4.2、4.4）
        ├── CLAUDE.md               lead                     （可選）這個 project 底下每一個 session 都會讀
        ├── rules/*.md              lead                     （可選）同上
        ├── shared/                 root:proj-acme01  3770   明確分享出來的對話
        └── users/                  root:proj-acme01  3770   + default ACL（見 4.2）
            └── alice/              alice             0750   她在這個 project 的「~/.claude」；group 無權限，lead / 稽核 group 唯讀
                ├── .claude.json                             Claude Code 自己的狀態檔
                ├── settings.json                            她在這個 project 的「user settings」
                ├── skills/  agents/  commands/  plugins/    她自己加的（見 5.5）
                ├── projects/<cwd>/<session-id>.jsonl        對話紀錄
                ├── projects/<cwd>/<session-id>/subagents/   子代理的對話
                ├── projects/<cwd>/memory/                   自動記憶
                ├── backups/  sessions/  shell-snapshots/  file-history/  plans/
                └── tmp/                                     CLAUDE_CODE_TMPDIR
```

`<cwd>` 是啟動目錄把非英數字元換成 `-`，例如 `-proj-acme01-work-alice-repo`。

下面把 `.claude/users/<user>/` 叫做這個人的**狀態目錄**。名字跟著 Claude Code 自己的習慣走：它就是這個人在這個 project 的 `~/.claude`，裡面的子目錄（`skills/`、`projects/`、`settings.json` …）和平常在 home 底下的一模一樣。

### 4.1 什麼放在哪

| 東西 | 放哪裡 | 誰看得到 |
|---|---|---|
| 程式碼 | `work/<user>/<repo>/`，來源是 GitLab | 同 project 的成員唯讀（2750）；要更嚴就改 2700 |
| 團隊共用的 Claude Code 設定：`CLAUDE.md`、`.claude/settings.json`、skills、agents、commands、`.mcp.json` | commit 進 repo | 所有 clone 的人；改動走 MR |
| 個人在這個 clone 的設定：`.claude/settings.local.json` | repo 目錄內，列入 `.gitignore` | 本人 |
| Claude Code 的狀態（對話、記憶、plans、暫存） | `.claude/users/<user>/` | 本人；lead / 稽核 group 唯讀 |
| 這個人在這個 project 的偏好（`settings.json`） | `.claude/users/<user>/settings.json` | 本人 |
| API key | 本人的 home，`0600`（例如 `~/.config/llm-gateway/api-key`） | 本人 |
| `.gitconfig`、`.ssh` | 本人的 home | 本人 |
| 個人的 skills / agents / commands / plugins | `.claude/users/<user>/` 底下，和平常放在 `~/.claude/` 的位置相同（[5.5](#55-個人的-skillpluginmcp)） | 本人；lead / 稽核 group 唯讀 |
| 整個 project 都要遵守的指示（可選） | `.claude/CLAUDE.md`、`.claude/rules/*.md`（[4.4](#44-project-這一層的-claude誰能寫)） | 成員唯讀；root 與 lead 寫 |
| 全機設定 | `/etc/claude-code/managed-settings.json`（另可有 `managed-settings.d/*.json`、`managed-mcp.json`） | 所有人唯讀，root 改 |
| 分享出來的對話 | `.claude/shared/` | 同 project 的成員 |

### 4.2 權限與 ACL

- **`.claude/` 是 `3750`，加一條 `g:<lead group>:rwx` 的 ACL**：成員走得進去、不能在這一層建或刪東西；lead 可以放 `CLAUDE.md` 與 `rules/`。sticky 讓 lead 也刪不掉、改不了名 root 建的 `users/` 與 `shared/`（實測）。為什麼這一層不能讓成員寫，見 [4.4](#44-project-這一層的-claude誰能寫)。
- **`work/`、`.claude/shared/`、`.claude/users/` 是 `3770`**：setgid 讓新建的東西屬於 project 的 group，sticky 讓人只能刪改自己建的項目（實測：別的成員 `mv` 不動 alice 的狀態目錄）。
- **`.claude/users/` 上有 default ACL**：`d:u::rwx, d:g::---, d:o::---, d:g:<lead group>:r-x, d:m::r-x`。底下新建的東西因此自動帶有「project 一般成員沒有權限、lead group 可讀」的 ACL。稽核 group 同樣加一條。`.claude/users/` 本身也要一條 `g:<lead group>:r-x`（實測用的就是這樣）；lead / 稽核 group 若不在 project group 裡，`/proj/<code>` 與 `.claude/` 也要各加一條才走得進去。
- **wrapper 用 `mkdir -m 0750` 建個人狀態目錄。** 用 `0700` 的話 ACL 的 mask 會變成 `---`，lead group 的條目就失效了。目錄的擁有者是本人，所以裡面要加什麼（skill、plugin、設定）都是他自己的事；lead 讀得到、寫不進去（實測）。

**一個會踩到的地方（實測）**：Claude Code 建對話檔用 `0600`、建 `projects/` 用 `0700`。在有 default ACL 的目錄下，這會把 mask 設成 `---`，於是 lead group 雖然有 ACL 條目，實際上讀不到（`getfacl` 顯示 `#effective:---`）。檔案擁有者補一次 `chmod g+rX` 就恢復，而且因為擁有 group 的條目是 `---`，一般成員仍然讀不到。所以「700 + ACL 唯讀」不是被動成立的，要有人主動補：

- wrapper 每次啟動時對 `projects/` 做一次（補的是上一次留下的檔案）；
- 需要更即時的話，root 的 cron 定時做同一件事。

`tmp/`、`.claude.json` 不補，lead 讀不到，這是刻意的。

**檔案系統**：這些都是 POSIX ACL。`/proj` 如果在 NFSv4 上，ACL 的模型不同（`nfs4_setfacl`），這一節要重新驗證。

### 4.3 一個 project 的建議架構

一個 project 可以有好幾個 repo；每個人在自己的 `work/<user>/` 底下各 clone 一份，一個任務開一個 worktree。

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
    gl("GitLab group：acme01<br/>repo：api、web、infra<br/>issue、milestone、MR")

    subgraph p["/proj/acme01"]
        direction TB
        ref[("reference/<br/>main 的唯讀副本（CI 同步）")]
        subgraph wa["work/alice/"]
            a1("api/　（main）")
            a2("api/.claude/worktrees/123-rate-limit/<br/>任務 123 的 worktree")
            a3("web/")
        end
        subgraph wb["work/bob/"]
            b1("api/")
            b2("api/.claude/worktrees/130-login-fix/")
        end
        sa[(".claude/users/alice/<br/>每個啟動目錄一組對話")]
        sb[(".claude/users/bob/")]
        sh[(".claude/shared/")]
    end

    gl -- "CI 同步" --> ref
    gl <-- "clone / push" --> a1
    gl <-- "clone / push" --> b1
    a1 --- a2
    b1 --- b2
    a2 -. "對話寫進" .-> sa
    b2 -. "對話寫進" .-> sb
    sa -. "cc share" .-> sh

    classDef git fill:#8b5cf626,stroke:#8b5cf6,stroke-width:1.5px
    classDef code fill:#3b82f626,stroke:#3b82f6,stroke-width:1.5px
    classDef state fill:#f59e0b26,stroke:#f59e0b,stroke-width:1.5px
    classDef shared fill:#10b98126,stroke:#10b981,stroke-width:1.5px
    classDef ro fill:#64748b26,stroke:#64748b,stroke-width:1.5px
    class gl git
    class a1,a2,a3,b1,b2 code
    class sa,sb state
    class sh shared
    class ref ro
    style p fill:#94a3b80d,stroke:#94a3b8,stroke-dasharray:6 4
    style wa fill:#3b82f612,stroke:#3b82f6
    style wb fill:#3b82f612,stroke:#3b82f6
```

顏色：紫＝GitLab，藍＝每個人自己的 clone 與 worktree，橘＝每個人的 Claude Code 狀態，綠＝明確分享出來的對話，灰＝唯讀副本。

**repo 裡面**建議長這樣。團隊共用的 Claude Code 設定都在 repo 裡，跟著程式碼一起走 MR：

```
<repo>/
├── CLAUDE.md                     這個 repo 的地圖與規則：怎麼 build、怎麼測、哪些事不能做
├── .claude/
│   ├── settings.json             團隊共用：權限規則、hooks（commit）
│   ├── settings.local.json       個人在這個 clone 的設定（不 commit）
│   ├── skills/<name>/SKILL.md    團隊的 skill：重複的工作流程（部署步驟、review 清單）
│   ├── agents/<name>.md          團隊的子代理
│   ├── commands/<name>.md        團隊的 slash command
│   └── worktrees/                claude --worktree 建的 worktree（不 commit）
├── .mcp.json                     團隊共用的 MCP server（commit）
├── .gitignore                    至少：.claude/settings.local.json、.claude/worktrees/
├── docs/
│   └── design/                   動工前先寫的設計；計畫不要只留在某個人的對話裡
└── （程式碼、測試）
```

| 內容 | 放在 | 為什麼 |
|---|---|---|
| 所有人都該知道的規則與做法 | `CLAUDE.md`（大的 repo 可以在子目錄再放一份） | Claude Code 每次啟動都會讀；改它要走 MR |
| Claude 在某個人的對話裡學到的事 | 那個人的自動記憶（`.claude/users/<user>/projects/<cwd>/memory/`） | 只有他自己的 Claude 看得到。**要讓全隊受益，就把它寫進 `CLAUDE.md` 發 MR** |
| 任務的計畫、設計 | `docs/design/` 或 issue | Claude Code 的 plan 檔在個人的狀態目錄，別人看不到，也會被清掉 |
| 跨 repo 的工作 | 在主要的 repo 啟動，用 `claude --add-dir ../web` 加上另一個 | 從 `work/<user>/` 這一層啟動讀不到任何 repo 的 `CLAUDE.md` |

### 4.4 project 這一層的 `.claude/`：誰能寫

`.claude` 是 Claude Code 自己會去讀的名字。它從啟動目錄一路往上找，每一層的 `CLAUDE.md`、`.claude/CLAUDE.md`、`.claude/rules/*.md` 都會載入。所以 `/proj/acme01/.claude/` 不只是放狀態的地方，放在裡面的指示會進到**這個 project 底下每個人的每一個 session**。

實測（2.1.337，`-p` 模式，三種啟動位置各送一個請求，看送出去的 prompt 裡有沒有）：

| project 根目錄的 | 在底下的 git repo（含子目錄）啟動 | 在底下不是 git 的目錄啟動 |
|---|---|---|
| `CLAUDE.md`、`.claude/CLAUDE.md`、`.claude/rules/*.md` | 會載入 | 會載入 |
| `.claude/skills/` | 不會 | 會 |
| `.claude/settings.json`（`env`、hooks） | 不會 | 不會 |
| `.claude/users/<別人>/` 底下的任何東西 | 不會 | 不會 |

由此訂出這一層的規則：

- **只有 root 與 lead 能寫 `.claude/`。** 能寫這一層的人，等於能對全 project 的 Claude 下指示。所以它是 `3750` 加 lead 的寫入 ACL，不是 `3770`；`users/` 與 `shared/` 由 root 建好，成員只能在 `users/` 底下建自己的目錄。
- **lead 可以用它放整個 project 都要遵守的事**（`CLAUDE.md`、`rules/`）：例如「這個 project 的資料不得貼到 issue」、「重的工作用排程送出」。跨 repo 都適用的規則放這裡，比每個 repo 的 `CLAUDE.md` 各寫一次好維護。
- **代價是它不走 MR。** lead 直接改檔，沒有 review、沒有版本紀錄。要保留紀錄的話，內容放在 GitLab 的一個 repo（例如 `acme01/project-rules`），由 CI 以一個專用帳號同步進 `.claude/`，lead 也不直接寫；做法和 `reference/` 相同。兩種都可以，**未定**（第 14 節）。
- **不要拿它發設定。** 這一層的 `settings.json` 不會被套用。全機的設定在 managed settings，repo 的設定在 repo 裡。
- **skills 只在非 git 的目錄才會被找到**，所以 project 共用的 skill 仍然放進 repo（[4.3](#43-一個-project-的建議架構)），不放這裡。

## 5. Claude Code 的設定

### 5.1 讓狀態留在 project 目錄下

兩個環境變數，都必須在啟動前由 wrapper 設好（寫在 settings 的 `env` 裡會被忽略）：

| 變數 | 值 | 作用 |
|---|---|---|
| `CLAUDE_CONFIG_DIR` | `/proj/<code>/.claude/users/<user>` | 原本在 `~/.claude/` 與 `~/.claude.json` 的東西全部改到這裡 |
| `CLAUDE_CODE_TMPDIR` | `/proj/<code>/.claude/users/<user>/tmp` | 原本在 `/tmp/claude-<uid>/` 的暫存、scratchpad、貼上的圖片 |

實測（2.1.337，`-p` 模式送一個請求）：狀態目錄裡出現 `.claude.json`、`backups/`、`projects/<cwd>/<session>.jsonl`、`projects/<cwd>/memory/`、`sessions/`、`plugins/`、`tmp/`，`$HOME` 底下沒有任何新檔案。互動模式還沒測。

**設了之後仍可能寫到別處的地方**，測試時要盯：

| 路徑 | 來源 |
|---|---|
| `~/.config/git/ignore` | 官方文件：第一次寫 `settings.local.json` 時 Claude Code 會加一行 |
| `~/.config/anthropic` | 官方文件：Anthropic profiles |
| `~/.npm`、`~/.cache`、`~/.local` … | 不是 Claude Code，是它用 Bash 跑的工具（npm、pip、uv …）自己的快取 |
| `~/.ssh/known_hosts`、`~/.gitconfig` | git / ssh 本來就讀寫這裡；這兩個**應該**留在 home |

要連工具的快取都收進 project，可以讓 wrapper 把 `HOME` 也指到狀態目錄底下（可選）。代價是 git 找不到 `~/.gitconfig`（要另外設 `GIT_CONFIG_GLOBAL` 指回去），apiKeyHelper 也不能再靠 `$HOME` 找 key。先不做，測試時看殘留有多少再決定。

### 5.2 四層設定，各管什麼

Claude Code 的設定有優先順序（官方文件）：**managed > 命令列的 `--settings` > repo 的 `settings.local.json` > repo 的 `settings.json` > user settings**。對應到這裡：

| 層 | 檔案 | 誰管 | 放什麼 |
|---|---|---|---|
| managed | `/etc/claude-code/managed-settings.json` | root | 全機都一樣、不讓人改的：gateway 位址、apiKeyHelper、關掉對外連線、鎖定 |
| 命令列 | wrapper 傳的 `--settings` | wrapper | 每次啟動才算得出來的：`X-Project` |
| repo | `<repo>/.claude/settings.json`（commit）、`settings.local.json`（不 commit） | 團隊 / 本人 | 這個 repo 的權限規則、hooks、MCP |
| user | `.claude/users/<user>/settings.json` | 本人 | 個人偏好 |

兩個實測到的行為，決定了東西要放哪一層：

- **settings 的 `env` 會蓋掉 shell 裡已有的同名變數。** 所以 wrapper 只 `export ANTHROPIC_CUSTOM_HEADERS` 不夠：使用者在自己的 `settings.json` 寫同名的 `env`，送到 gateway 的就是他寫的值。
- **`--settings` 壓過 user settings。** 所以 `X-Project` 用 `--settings` 帶。

反過來，**managed settings 裡不能出現 `ANTHROPIC_CUSTOM_HEADERS`**：它比 `--settings` 還高，會把 wrapper 的值蓋掉。`OTEL_RESOURCE_ATTRIBUTES` 同理。

### 5.3 managed settings 草稿

鍵名來自官方文件，整份還沒在實機上跑過。

```json
{
  "apiKeyHelper": "/opt/claude-code/libexec/gateway-key",
  "env": {
    "ANTHROPIC_BASE_URL": "https://llm-gateway.example.internal",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_UPDATES": "1",
    "CLAUDE_CODE_AUTO_MODE_SERVER": "0",
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"
  },
  "cleanupPeriodDays": 90,
  "permissions": {
    "disableBypassPermissionsMode": "disable"
  }
}
```

| 項目 | 為什麼 |
|---|---|
| `ANTHROPIC_BASE_URL` 用 `https://` | client rule `CC002` 會標記明文 http |
| `CLAUDE_CODE_AUTO_MODE_SERVER=0` | client rule `CC001`：沒有後端替 auto mode 做審查，要由 Claude Code 自己做 |
| `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1` | `/model` 的清單來自 gateway 的 `GET /v1/models`；gateway 的 `BASELINE_ENV` 也是這個值 |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | 離線環境：關掉自動更新、遙測、錯誤回報等。任何非空值都算開啟 |
| `DISABLE_UPDATES=1` | 連 `claude update` / `claude install` 都擋掉；版本由 root 裝在 `/opt/claude-code` |
| `cleanupPeriodDays` | 對話保存天數。預設 30，最小 1，設 0 會是驗證錯誤。90 是暫定，要對照資料保存政策（roadmap CMP-6） |
| `disableBypassPermissionsMode` | 不讓人用略過權限確認的模式 |
| 安裝的版本 | 至少要到 gateway 的 `MIN_CLAUDE_CODE_VERSION`（目前 2.1.302），否則每個人都會收到 `CC003` |

還沒放進去、要決定的：

- **預設模型**（`ANTHROPIC_MODEL` 等）：放在 managed 就是全機固定。要填地端模型的 alias（D17：這台 server 只走地端）。值可以從 gateway 的 `GET /v1/settings` 取（admin 在 *Client setup* 維護的那一份），但那個端點的值會依帳號的雲端權限不同，而 managed settings 全機只有一份。
- **sandbox 與「project 以外可讀不可寫」**：草稿在 [7.2](#72-project-以外可讀不可寫)，採用後併進上面這一份。
- **`allowManagedHooksOnly`、`allowManagedMcpServersOnly`**：要不要禁止使用者與 repo 自己加 hooks、MCP。越鎖越安全，也越不方便。`allowManagedPermissionRulesOnly` 不能開（7.2）。
- **`strictKnownMarketplaces`**：個人可以自己裝 plugin（5.5），來源限定在內部的 GitLab，例如 `[{"source": "hostPattern", "hostPattern": "^gitlab\\.example\\.internal$"}]`。
- **`permissions.disableAutoMode`**：要不要連自動模式都關掉。不關的話，自動模式的審查由 Claude Code 自己做（上面的 `CLAUDE_CODE_AUTO_MODE_SERVER=0`）。
- **`apiKeyHelper` 不能和 `forceLoginMethod` 併用**（官方文件：啟動時會拒絕）。

### 5.4 使用者自己的 settings.json

設了 `CLAUDE_CONFIG_DIR` 之後，**`~/.claude/settings.json` 完全不會被讀**。使用者的 user settings 變成 `/proj/<code>/.claude/users/<user>/settings.json`，也就是「這個人在這個 project」一份。`/config` 改的也是這一份。

| | |
|---|---|
| 適合放 | 主題、偏好的模型、statusLine、個人的權限 allow 規則、個人 hooks（後兩者在 managed 沒鎖的前提下） |
| 放了沒用 | gateway 位址、key、`X-Project`：managed 與 `--settings` 的優先序都比它高 |
| 要知道 | 每個 project 各一份，換 project 要重設；第一次進一個新的 project 會重跑一次首次啟動的引導（沒有官方支援的略過方法）。lead / 稽核 group 讀得到這個檔案 |

**只影響自己這個 clone 的設定**（例如某個 repo 特別的 allow 規則）照舊放 `<repo>/.claude/settings.local.json`，不受這個設計影響。

### 5.5 個人的 skill、plugin、MCP

狀態目錄就是這個人在這個 project 的 `~/.claude`，擁有者是他自己。平常放在 `~/.claude/skills`、`~/.claude/agents`、`~/.claude/commands`、`~/.claude/CLAUDE.md` 的東西，在這裡放進 `.claude/users/<user>/` 底下同名的位置就會生效；`/plugin` 裝的東西也落在這裡的 `plugins/`。

實測（2.1.337，`-p` 模式）：alice 在 `users/alice/skills/my-own-skill/SKILL.md` 放一個 skill，她的 session 看得到，bob 的 session 看不到；bob 讀不到也改不了那個目錄，lead 讀得到、寫不進去。

反過來，**home 底下的 `~/.claude/` 在 project 裡完全不會被讀**。每個「project × 人」的狀態目錄一開始是空的。

| 種類 | 放哪裡 | 要知道的 |
|---|---|---|
| 團隊共用的 skill、agent、command、MCP | commit 進 repo（`.claude/`、`.mcp.json`） | 所有人都有，改動經過 MR |
| 個人的 skill、agent、command、`CLAUDE.md` | 自己的狀態目錄 | **每個 project 各一份**：在 acme01 加的，到 beta02 沒有。要帶著走，`cc` 可以提供一個指令從 home 複製過來（未做）；用 symlink 連回 home 也許可行，沒測過 |
| 個人的 plugin | 自己的狀態目錄的 `plugins/`，用 `/plugin` 安裝 | 這台 server 連不到外面，來源只能是內部 GitLab 上的 marketplace 或本機目錄。**plugin 可以帶 hooks 與 MCP server，裝了就是在自己的帳號底下執行別人寫的程式。** 建議用 managed settings 的 `strictKnownMarketplaces` 限定來源。安裝流程還沒測 |
| 個人的 MCP | 記在狀態目錄的 `.claude.json`（user 範圍），或 repo 的 `.mcp.json` | MCP 是會碰資料的程式，輸出會進到 project 的對話紀錄。要不要用 `allowManagedMcpServersOnly` 限制成核准的清單，**未定** |
| 個人的 `settings.json` | 自己的狀態目錄 | 每個 project 一份（5.4） |

兩件隨之而來的事：

- **lead 與稽核 group 讀得到每個人加了什麼。** 這是刻意的：個人加的 skill、hook、plugin 都會影響這個人的 Claude 在 project 裡做什麼。
- **個人加的東西只影響自己。** 別人的 session 不會載入它（4.4 的實測），所以不需要 review；要給全隊用就進 repo。

## 6. wrapper

### 6.1 `/usr/local/bin/claude`

核心片段。這一段（把 `BASE`、`REAL` 換成測試路徑）以一般使用者身分對著假的 gateway 跑過：project 外拒絕啟動、狀態落在 project 內、`X-Project` 送到、`$HOME` 沒有新檔案。

```bash
#!/bin/bash
set -u
REAL=/opt/claude-code/bin/claude
BASE=/proj

die() { echo "claude: $*" >&2; exit 1; }

user=$(id -un)                     # 不用 $USER：那是使用者可以改的環境變數
cwd=$(pwd -P)                      # 實體路徑，不受 symlink 影響
case "$cwd/" in
  "$BASE"/*/*) code=${cwd#"$BASE"/}; code=${code%%/*} ;;
  *) die "start under $BASE/<project code>/ (try: cc <project code>)" ;;
esac
# 這個值會進 HTTP header 和 JSON，只收簡單的代號
[[ $code =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "bad project code: $code"

state=$BASE/$code/.claude/users/$user          # users/ 由建立 project 的腳本建好
if [ ! -d "$state" ]; then
  mkdir -m 0750 "$state" 2>/dev/null || die "not a member of $code"
fi
mkdir -p -m 0700 "$state/tmp"
# lead / 稽核 group 的 ACL 要生效，得把 mask 補回來（見 4.2）
[ -d "$state/projects" ] && find "$state/projects" ! -perm -g+r -exec chmod g+rX {} + 2>/dev/null

export CLAUDE_CONFIG_DIR=$state
export CLAUDE_CODE_TMPDIR=$state/tmp
exec "$REAL" --settings "{\"env\":{\"ANTHROPIC_CUSTOM_HEADERS\":\"X-Project: $code\"}}" "$@"
```

還沒處理、實作時要補的：

- 使用者自己也傳 `--settings` 時會怎樣（沒測）。
- 之後要再加自訂 header 時，要和 `X-Project` 寫在同一個值裡，用 `\n` 分隔；整個 `ANTHROPIC_CUSTOM_HEADERS` 只有一個。
- 依目前的 project 產生的 sandbox 與權限規則（7.2），和 `X-Project` 放在同一個 `--settings` 裡。
- 可選的 `HOME` 轉向（5.1）、可選的 bubblewrap（7.3）、可選的每個 session 一個 cgroup（12.4）。
- 啟動時告知上次的 session 被閒置回收或因記憶體上限被終止（12.3、12.6）。
- OpenTelemetry：如果之後有內部的 collector，`OTEL_RESOURCE_ATTRIBUTES=project=<code>` 也由 wrapper 設（逗號分隔的 `key=value`，不能有空白）。沒有 collector 就不用設。

### 6.2 `cc`

給人用的入口，讓「我現在在哪個 project」不用靠記。

| 指令 | 做什麼 |
|---|---|
| `cc` | 列出這個人進得去的 project（對 `/proj/*/work` 有寫入權的；Keycloak 的 group 經 SSSD 對應成 Unix group 時也適用） |
| `cc <code>[/<子目錄>]` | `cd` 到 `/proj/<code>/work/<user>/`（第一次會建），底下只有一個 clone 就直接進去，然後啟動 `claude`；其餘參數原樣傳給它 |
| `cc where` | 印出目前的 project、狀態目錄、帳號 |
| `cc sessions` | 列出自己在這個 project 的對話（時間、session id、啟動目錄），以及哪些還開著 |
| `cc share <session-id>` | 把那一場對話複製到 `.claude/shared/`（見第 9 節） |

怎麼知道自己在哪個 project：看路徑（`/proj/<code>/...`）、`cc where`，另外可以讓 wrapper 匯出 `CC_PROJECT` 給 statusLine 顯示。

### 6.3 建立 project 的腳本

root 執行，可以重跑（重跑等於修正權限）：建 group（或用既有的，例如 SSSD 來的）、建第 4 節的目錄與權限（含 `.claude/`、`.claude/users/`、`.claude/shared/`）、設 ACL、印出「把人加進 group」的指令。階段 3 之後，project code 還要登記到 gateway 的核准名單（[8.2](#82-這個值可以信到什麼程度)）。不負責 clone、也不負責 `reference/` 的同步排程。

## 7. 限制在 project 內

先講結論：**Claude Code 是用使用者的身分在跑，使用者讀得到的，它最後都讀得到。** 所以 project 與 project 之間的邊界是檔案權限，不是 Claude Code 的設定。Claude Code 的設定管的是另一件事：Claude 自己動手時能碰到哪裡。

| 層 | 擋什麼 | 強度 |
|---|---|---|
| 1. Unix group | 不是 project Y 成員的人，在任何地方都讀不到 Y | 硬邊界，不需要任何 Claude Code 的設定 |
| 2. Claude Code 的鎖定（managed settings、sandbox） | Claude 的操作：不能略過權限確認；project 以外可讀不可寫；讀不到 home 裡的金鑰 | 對這台機器上每一個 Claude Code 都有效，不經 wrapper 也一樣（managed settings 是 binary 自己去讀的）。管的是 Claude，不是人 |
| 3. bubblewrap（選用） | 同時是 X 和 Y 成員的人，在 X 裡開的 Claude Code 完全看不到 Y | 對整個行程樹有效，包含 Read、Bash、MCP |

### 7.1 managed settings 鎖得到什麼、鎖不到什麼

Claude Code 有兩套各管一半的機制（官方文件）：

| 機制 | 管哪些工具 | 怎麼擋 |
|---|---|---|
| 權限規則（`permissions`） | Read、Edit、Write、Grep、Glob 這些內建的檔案工具；Bash 裡它認得出來的指令（`cat`、`head`、`sed`、重導向）也算 | 執行前判斷。自己開檔的程式（一支 Python 腳本、`grep -r`）不在範圍內 |
| sandbox | Bash 跑出來的指令與它們的子行程 | 作業系統層級，不管模型選了什麼指令都擋得住。Linux 上需要 `bubblewrap` 與 `socat`。**不管 Read / Edit 這些工具** |

所以要兩套一起設，才沒有洞。

**做得到的**：以「工作目錄」為界。官方文件有兩個開關，`permissions.blockWritesOutsideWorkingDirectories`（2.1.314 起）與 `permissions.blockReadsOutsideWorkingDirectories`（2.1.257 起），讓檔案工具在工作目錄以外直接拒絕，任何權限模式都一樣。因為是相對於工作目錄，全機一份的 managed settings 就寫得出來，不需要知道現在是哪個 project。

**做不到的**：以「目前的 project」為界。deny 規則永遠贏過 allow，寫不出「禁止 `/proj/**`，但目前的 project 除外」；managed settings 又不知道「目前」是哪一個。別的 project 要靠第 1 層（不是成員就讀不到）與第 3 層（同時是兩邊成員的人）。

要注意「工作目錄」是啟動 Claude Code 的那個目錄（某個 repo、某個 worktree），**比 project 小**。同一個 project 的另一個 repo、`reference/` 都在工作目錄以外。

### 7.2 project 以外：可讀、不可寫

三種做法：

| | Claude 在工作目錄以外 | 代價 |
|---|---|---|
| A. 不限制（Claude Code 的預設） | 讀：照權限模式，問過就可以；寫：問過就可以 | 使用者按同意就過了 |
| **B. 可讀、不可寫（已定，D16）** | 讀得到，放金鑰的路徑除外；寫不進去 | 很小：正常工作不需要寫到 project 以外 |
| C. 連讀都不行 | 檔案工具讀不到工作目錄以外的任何東西 | 大，而且擋不乾淨（見下） |

採用 B，理由：

- **讀是工作需要的。** 系統的標頭檔與函式庫、裝在 `/opt` 的工具與它們的文件、`reference/`、同一個 project 的另一個 repo、編譯錯誤指到的檔案，都在工作目錄以外。全部擋掉之後，每一樣都要另外用 `--add-dir` 或 `additionalDirectories` 加回來。
- **C 擋不乾淨。** `blockReadsOutsideWorkingDirectories` 管的是檔案工具；Bash 裡的 `cat`、一支腳本照樣讀得到，除非 sandbox 再逐一 `denyRead`。結果是變難用，但沒有變成邊界。
- **真正要擋的讀取只有兩種，各有更準的做法**：別的 project（第 1 層，不是成員本來就讀不到），以及金鑰（列出路徑，權限規則與 sandbox 各 deny 一次）。
- **使用者本人本來就讀得到。** 不讓 Claude 讀他讀得到的原始碼，擋的是便利，不是外洩。
- **寫到 project 以外沒有正當需要。** 例外是工具自己的快取（`~/.cache`、`~/.npm` …），用 `allowWrite` 列出來。

如果某些 project 的要求是「Claude 連看都不能看別處的原始碼」，那是 C 加上 sandbox 的 `denyRead`，或直接用 7.3 的 bubblewrap；建議只對那些 project 做，不要當成全機的預設。

**設定草稿**（鍵名與語法來自官方文件，2.1.337 的 binary 裡都有這些鍵；**行為還沒測**，測試機沒有接真的模型）。全機一份，加進 5.3 的 managed settings：

```json
{
  "permissions": {
    "disableBypassPermissionsMode": "disable",
    "blockWritesOutsideWorkingDirectories": true,
    "deny": [
      "Read(~/.config/llm-gateway/**)",
      "Read(~/.ssh/**)",
      "Read(~/.gnupg/**)",
      "Read(~/.netrc)"
    ]
  },
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false,
    "filesystem": {
      "denyRead": ["~/.config/llm-gateway"],
      "allowWrite": ["~/.cache", "~/.npm"]
    },
    "network": {
      "allowedDomains": ["llm-gateway.example.internal", "gitlab.example.internal"]
    }
  }
}
```

| 項目 | 作用 |
|---|---|
| `blockWritesOutsideWorkingDirectories` | Write、Edit 在工作目錄以外直接拒絕，不是詢問 |
| `permissions.deny` 的 `Read(...)` | 檔案工具與認得出來的指令讀不到金鑰。對同一個路徑也擋 Edit 與 Write |
| `sandbox.enabled` | Bash 的指令只能寫工作目錄、暫存目錄與 `allowWrite` 列的路徑；讀取預設是整台機器，`denyRead` 列的除外 |
| `failIfUnavailable` | sandbox 起不來（沒裝 bubblewrap）就不啟動，而不是默默地不設防 |
| `allowUnsandboxedCommands: false` | 被 sandbox 擋下的指令，Claude 不能改用「不進 sandbox」重跑 |
| `denyRead` 只列 gateway 的 key | key 是 apiKeyHelper 讀的，它不在 sandbox 裡。`~/.ssh` 不能列在這裡：Claude 跑的 `git push` 要靠 ssh 讀它 |
| `network.allowedDomains` | sandbox 裡的指令預設連不到任何主機，要列出 gateway 與 GitLab |

路徑的寫法兩邊不同（官方文件）：sandbox 的路徑 `/x` 是絕對路徑；權限規則裡 `//x` 才是絕對路徑，`/x` 是相對於設定檔的來源。`~/x` 兩邊都是 home。

依目前 project 才決定得了的部分，由 wrapper 放進 `--settings`（和 `X-Project` 同一個 JSON）：例如把 `/proj/<code>/reference` 列進 `permissions.additionalDirectories`，或把狀態目錄的 `tmp/` 列進 `sandbox.filesystem.allowWrite`。所以 **managed settings 不能開 `allowManagedPermissionRulesOnly`**：它會連 `--settings` 帶的規則一起丟掉。

測試時要確認的（第 13 節）：

- 自動記憶與 plan 檔寫在狀態目錄，那裡在工作目錄以外：開了 `blockWritesOutsideWorkingDirectories` 之後還寫不寫得進去。
- `CLAUDE_CODE_TMPDIR` 指到狀態目錄之後，sandbox 認不認它是暫存目錄。
- sandbox 裡的 `git push` / `git fetch`（ssh）過不過得去；不行的話用 `sandbox.excludedCommands` 讓 git 的網路指令在 sandbox 外面跑。
- 使用者在自己的 `settings.json` 寫 `sandbox.enabled: false` 或 `sandbox.filesystem.disabled: true` 有沒有作用（應該沒有：managed 的優先序最高）。
- `Read(~/.ssh/**)` 的缺口：自己開檔的腳本不在權限規則的範圍內。要補上就改用 ssh-agent，讓私鑰不以檔案的形式留在 server 上。

### 7.3 bubblewrap：只掛目前的 project

如果 project 之間有保密需求（例如不同客戶），wrapper 在最外層套一層，讓其他 project 在這個行程樹裡根本不存在：

```bash
exec bwrap --bind / / --dev /dev --proc /proc \
     --tmpfs "$BASE" --bind "$BASE/$code" "$BASE/$code" \
     --die-with-parent --chdir "$cwd" \
     "$REAL" --settings "..." "$@"
```

實測（一般使用者、未授權的 user namespace 可用的環境）：裡面 `ls /proj` 只看得到自己的 project，home 與狀態目錄照常可寫。還沒在裡面實際跑 Claude Code。

要注意：

- 需要 server 允許未授權的 user namespace，或裝 setuid 的 `bwrap`。
- 外層套了之後，Claude Code 內建的 sandbox 是「sandbox 裡再開 sandbox」，官方文件說要開 `enableWeakerNestedSandbox` 才能用，而且只在外層已經提供隔離時才該開。兩者擇一或一起用，測試時決定。
- 要不要做，取決於「同時屬於多個 project 的人」是不是需要被隔開。**未定**（第 14 節）。

## 8. 流量歸到 project

### 8.1 header 怎麼帶

- `X-Project: <code>`，由 wrapper 用 `--settings` 帶（第 5.2、6.1 節）。在 project 的任何子目錄啟動都是同一個值。
- `X-Project` 會出現在 Claude Code 送往 gateway 的請求上（實測：`POST /v1/messages`）。
- Claude Code 自己還會送 `x-claude-code-session-id`（實測），值就是對話檔的檔名。這是把 gateway 的紀錄和 server 上的對話對起來的鑰匙。

### 8.2 這個值可以信到什麼程度

`X-Project` 是 client 說的。繞過 wrapper 直接跑真正的 binary，就可以不帶或亂帶。在 gateway 開始檢查之前，後果是：人是 API key 認的，錢還是算在他自己頭上；他能做到的只是把自己的用量標錯 project。

所以 gateway 要認這個 header（D14，已定）：**從這台 server 來的請求必須帶 `X-Project`，project code 在核准名單上，而且這個人是那個 project 的成員，才放行。** 這是第 10.5 節的階段 3。分級來看：

| 級 | gateway 做什麼 | 擋得住 | 狀態 |
|---|---|---|---|
| 1 | 當標籤收，限制成短代號 | 什麼都不擋，只是看得到 | 階段 1，沒做 |
| 2 | 來自這台 server 位址的請求必須帶 `X-Project`，否則拒絕 | 不經 wrapper、不帶 project 的請求 | 階段 3，沒做 |
| 3 | 值必須在核准名單上 | 亂填的 project code | 階段 3，沒做 |
| 4 | 這個人必須是那個 project 的成員 | 填一個核准過、但自己不屬於的 project | 階段 3，沒做 |

**核准名單長什麼樣**：一個 project 一筆，裡面有 project code、是否啟用，以及**成員**。成員的寫法和 IP 白名單的規則相同：帳號名稱，或部門代碼（整個部門都算）。存的是帳號名稱而不是 id，所以刪帳號不會動到名單；新增時檢查名稱存在。把人加進 project、移出 project，就是改這一筆的成員。

gateway 對每個從登記位址來的請求做的判斷：

| `X-Project` | 這個帳號 | 結果 |
|---|---|---|
| 沒帶 | – | 403：這個位址來的請求要帶 project |
| 帶了，名單上沒有或已停用 | – | 403：project 未核准 |
| 帶了，名單上有 | 不是成員 | 403：你不是這個 project 的成員 |
| 帶了，名單上有 | 是成員 | 放行 |

做的時候要訂清楚的幾件事：

- **範圍只限登記過的位址**（這台 server，以及之後跑批次 agent 的節點）。其他地方的 Claude Code（個人電腦）與所有不是 Claude Code 的 client 都不送這個 header；不限範圍的話它們全部會被拒絕。
- **從這台 server 出去的每一種請求都要帶**，包含有人在上面直接用 curl 或 SDK 呼叫 gateway。那正是用意：這台機器上的用量都要說得出是哪個 project。
- **拒絕時要說得出原因**：訊息分得出上表的三種情況，並指向 `cc`。
- **請求路徑上不查資料庫**：名單和 IP 白名單一樣放在每個 worker 的快照裡，改了之後各 worker 在幾秒內跟上。名單讀不到時放行還是拒絕，要明訂。
- **帳號端點不檢查**（`/v1/me` 等）：它們不呼叫模型，`cc status` 這類工具要在還沒進 project 時也能問額度。
- **它是「client 送來的文字不能用來拒絕請求」這條規則的第一個例外**，動工時要在規則檔（[AGENTS.md](../../AGENTS.md)）寫明範圍（第 14 節）。

**成員名單會有兩份，要定誰是來源。** server 上的 Unix group 決定一個人讀不讀得到 project 的檔案；gateway 上的成員決定他的請求放不放行。兩邊不一致時的後果：只在 Unix group 的人進得了目錄、啟動得了 Claude Code，但每個請求都是 403；只在 gateway 名單的人什麼都做不了（wrapper 建不了狀態目錄）。兩種都不會漏東西，只是擋人。做法有三種，**未定**（第 14 節）：

| 來源 | 另一邊怎麼跟上 | 適合 |
|---|---|---|
| gateway 的名單 | server 上 root 的排程定時向 gateway 取成員，調整 Unix group | 成員由 gateway 管理者或 lead 在管理頁上維護；有現成的稽核紀錄 |
| Unix group | 建立 project 的腳本與一支排程把 group 的成員推到 gateway 的 admin API | 成員由 server 管理者維護 |
| Keycloak 的 group | server 經 SSSD 對應成 Unix group；gateway 的名單寫部門或 group 代碼 | 公司已經用 Keycloak 管 group |

有了成員之後順帶得到的：`cc` 可以向 gateway 問「我屬於哪些 project」，階段 2 的報表也知道一個 project 有哪些人。

### 8.3 為什麼不是「project 共用一把 key」

gateway 已經有現成的機制可以零改動地做到 project 歸戶：每個 project 一個 service account，wrapper 送 `X-On-Behalf-Of: <user>`。用量記在人名下，同時記下是經由哪個 service account，現有的報表都看得到。

不建議的原因：那把 key 必須讓 project 成員的行程讀得到，於是任何成員都可以在 `X-On-Behalf-Of` 填別人的名字，把用量記到**任何一個** gateway 使用者的額度上。在多人共用的機器上，這等於把「誰是誰」降成自稱。另外，帶 `X-On-Behalf-Of` 的請求讀不了帳號端點（`/v1/me` 等會是 403），client rules 也不看這種請求。

| | 個人 key + `X-Project`（建議） | project key + `X-On-Behalf-Of` |
|---|---|---|
| gateway 改動 | 要（階段 1 起） | 不用 |
| 人 | 驗證過的 | 自稱 |
| project | 自稱；階段 3 之後 gateway 會對照核准名單與成員（8.2），填不了自己不屬於的 | 驗證過的 |
| 填錯的後果 | 自己的用量標到自己所屬的另一個 project | 別人的額度被花掉 |

階段 3 之後剩下的自稱空間：同時屬於兩個 project 的人，可以把在 A 做的事標成 B。要連這一點都收掉，就是階段 4 的綁定 project 的憑證。

### 8.4 從這台 server 來的請求只走地端模型

已定（D17）：這台 server 上的內容不送到公司外面的模型。這台機器本身連不到外面，但 gateway 連得到 Azure 與 AWS，所以要由 gateway 來擋。

| 請求 | 今天 | 做好之後（從登記的位址來的請求） |
|---|---|---|
| `/v1/*`，指定雲端模型，帳號有雲端權限 | 送到 Azure / AWS | 和沒有雲端權限的帳號一樣：由地端的替代模型處理，回應帶 `X-Model-Fallback` |
| `/v1/*`，指定地端模型，帳號正被尖峰溢流到雲端 | 送到雲端 | 留在地端 |
| `/azure/v1/*`、`/aws/v1/*` | 有權限就送 | 403 |
| `GET /v1/models` | 列出帳號看得到的模型，含雲端 | 只列地端模型，Claude Code 的 `/model` 選單不會出現雲端模型 |

- **認的是來源位址**（gateway 自己看到的連線位址），不是 `X-Project`。位址不是 client 說的，不帶 header 也一樣生效。登記的位址和 8.2 用的是同一份。
- **帳號的雲端權限不變。** 同一個人在自己的電腦上照舊可以用雲端模型；被擋的是「從這台 server 送出去」。
- **範圍是整台 server、所有 project。** 之後若有 project 要例外，在核准名單的那一筆加一個屬性；現在不做。

隨之而來的：

- 這台 server 的每個請求都落在 Guardrails 地端範圍（`input_local` / `output_local`）的政策下，不會有一部分走雲端範圍。
- 能用的就是地端有的模型，Claude Code 在這台 server 上的表現取決於它們。managed settings 的預設模型要填地端的 alias（5.3）。
- 尖峰時沒有雲端可以分流：這台 server 的人和其他人一起排地端的隊。
- 併發上限算在 local 那一池。

gateway 要動的地方：`/v1` 的分派（`v1_api` 的 `_route_to_azure`、`_route_to_bedrock`、`_overflow_plan`；併發池的判斷用的是同一組函式，會跟著變）、`/azure` 與 `/aws` 的權限檢查、模型清單。牽動的規則在第 14 節。

**在 gateway 做好之前**沒有對應的開關：只能逐一關掉會用這台 server 的帳號的 Azure、AWS 與 Overflow，那會連他們在別處的使用一起關。所以這一項要排在 server 正式開放之前。

## 9. 多人同時使用、對話的可見性與分享

**多人同時在同一個 project**：每個人有自己的狀態目錄和自己的 clone，沒有共用的檔案，所以不會衝突。衝突只會發生在 GitLab 的 MR 上，那是正常的地方。

**同一個人開好幾個**：同一個 project 開多個 Claude Code，共用同一個狀態目錄，這是 Claude Code 平常就支援的用法。在不同 project 各開一個，狀態完全分開。gateway 的併發上限與每日上限是按人算的，跨 project 合計。

**誰看得到誰的對話**：

| 誰 | 看得到 |
|---|---|
| 本人 | 自己的全部 |
| 同 project 的成員 | 看不到別人的狀態目錄；只看得到 `.claude/shared/` |
| lead / 稽核 group | 每個人的 `projects/`（對話、記憶）唯讀；`tmp/`、`.claude.json` 讀不到 |
| 其他 project 的人 | 什麼都看不到 |

```mermaid
%%{init: {"sequence": {"mirrorActors": false}}}%%
sequenceDiagram
    autonumber
    box rgba(59, 130, 246, 0.10) project 成員與 project 目錄
        actor A as alice
        participant S as /proj/acme01
        actor Bo as bob（同 project）
    end
    box rgba(16, 185, 129, 0.10) 查看與稽核
        actor Le as lead / 稽核
        participant G as Gateway<br/>usage_logs、Langfuse
    end

    rect rgba(128, 128, 128, 0.12)
    Note over A,Bo: 分享（明確的動作）
    A->>S: cc sessions → 找到 session id
    A->>S: cc share 5692c74c<br/>複製到 .claude/shared/alice-20270210-5692c74c.jsonl
    Bo->>S: claude --resume /proj/acme01/.claude/shared/alice-….jsonl
    Note over S,Bo: bob 從那份紀錄接著做；<br/>之後的對話寫進 bob 自己的狀態目錄
    end

    rect rgba(128, 128, 128, 0.12)
    Note over S,G: 查看與稽核
    Le->>S: 唯讀 .claude/users/alice/projects/…<br/>（看得到，但這份檔案 alice 可以刪改）
    Le->>G: 以 gateway 的紀錄為準：<br/>誰、何時、哪個模型、多少 token、Guardrails 判定<br/>（之後：哪個 project）
    Note over S,G: 兩邊用 session id 對起來
    end
```

- `cc share` 複製對話檔（連同子代理的目錄），檔名帶上人、日期、session id，權限 `0640`。**對話裡可能有機密**（貼上的設定、指令的輸出），所以分享是一個明確的動作，不是預設。
- `claude --resume <對話檔的絕對路徑>` 是官方文件支援的用法；從別人分享的檔案接續還沒實測，而且對話裡的路徑會是原作者的。交接一個任務的建議做法在 [11.4](#114-交接把做到一半的任務給別人)。
- **稽核以 gateway 為準**：server 上的對話檔是使用者自己的檔案，可以刪改，也會在 `cleanupPeriodDays` 後被清掉。

## 10. gateway 能做到什麼程度

### 10.1 今天就有的（不用改 gateway）

| 能力 | 對共用 server 的意義 |
|---|---|
| API key → 帳號；每日上限、雲端上限、併發上限 | 認人與限額照常，按人算、跨 project 合計 |
| IP 白名單（位址 × 帳號或部門 × 期間） | 可以規定這台 server 的位址放行哪些人 |
| client rules（`CC001` ~ `CC005`）與每個帳號的 Claude Code 版本 | 照常偵測；但修正方式不同，見 10.3 |
| 每個請求一筆 Langfuse 紀錄：帳號、client、Guardrails 判定（Guardrails 開啟時） | Guardrails 判定看得到是誰，看不到是哪個 project |
| `GET /v1/models` | Claude Code 的 `/model` 清單 |
| `GET /v1/settings` | managed settings 裡模型相關的值可以從這裡取 |
| `GET /v1/me` | 可以做成 `cc status` 顯示今天花了多少 |
| `POST /v1/events` | 安裝腳本可以回報這台 server 裝了哪個版本 |
| `POST /auth/api-key` | 用 SSO token 換回自己的 key（見 10.4） |
| 長期未用的 key 自動換掉、離職者帳號停用 | 照常運作；apiKeyHelper 要能應付 key 被換掉（見 10.4） |

### 10.2 今天做不到的

| 缺口 | 現況 |
|---|---|
| 不讀 `X-Project` | 送了沒有作用。Langfuse 與 `usage_logs` 都沒有 project |
| 沒有 project 的報表、預算、權限 | gateway 裡沒有「project」這個東西 |
| Langfuse 的 session 和 Claude Code 的對話對不起來 | gateway 原本只讀 `x-session-id`；Claude Code 送的是 `x-claude-code-session-id`（實測）。已解決（2026-12-30）：沒有前者時讀後者 |
| 同一個位址後面是很多人 | 錯誤 key 的鎖定是按來源位址算「不同的無效 key」；整台 server 是同一個位址，幾個人的 key 同時失效時可能鎖住所有人 |

### 10.3 client rules 在這裡怎麼修

gateway 給個人的修補腳本改的是 `~/.claude/settings.json`。在這台 server 上那個檔案不會被讀（第 5.4 節），所以腳本沒有作用。違規要由管理者在 managed settings 與安裝的版本上一次修掉：

| 檢查 | 在這台 server 上的修法 |
|---|---|
| `CC001` auto mode 等伺服器審查 | managed：`CLAUDE_CODE_AUTO_MODE_SERVER=0` |
| `CC002` 明文 http | managed：`ANTHROPIC_BASE_URL` 用 `https://` |
| `CC003` 版本過舊 | root 更新 `/opt/claude-code` |
| `CC004` / `CC005` 模型名稱 | 使用者自己的 `settings.json` 或 repo 的設定裡寫了不存在或沒權限的模型 |

model change（模型更名）的腳本同理：改 managed settings 一次就好；使用者自己在狀態目錄的 `settings.json` 裡寫死的模型名稱要自己改。

### 10.4 key 怎麼來

apiKeyHelper 要回答三件事，目前都還沒定：

1. **第一次**：key 從哪來。最簡單是使用者從 dashboard 複製一次，存成 home 底下 `0600` 的檔案。要自動化的話，`POST /auth/api-key` 收 SSO 的 access token，在純 ssh 的環境要先解決 token 怎麼拿（device flow）。
2. **key 被換掉之後**：`UNUSED_KEY_MODE=enforce` 會換掉 90 天沒用的 key，使用者自己也可能在 dashboard 重新產生。舊 key 會是 401，helper 要有重新取得的路徑，而不是一直送舊的。
3. **不能放在哪**：不在 `.claude/users/`（第 3 節 D7）；如果 wrapper 轉向了 `HOME`，helper 要用帳號資料庫查真正的 home，不能靠 `$HOME`。

### 10.5 gateway 的階段

| 階段 | gateway 做什麼 | 得到什麼 | 規模 |
|---|---|---|---|
| 0 | 不改 | server 端可以先上線；歸戶仍然只到人 | – |
| 1 | 讀 `X-Project`（限制成短代號），送到 Langfuse 當 tag（`project:<code>`）（`x-claude-code-session-id` 當成 session id 已完成，2026-12-30） | 在 Langfuse 依 project 篩選請求與 Guardrails 判定；session 對得起來 | 小，只動觀測，不碰計費 |
| 2 | `usage_logs` 與 `usage_daily` 加 project 維度；admin 報表與匯出依 project | 每個 project 的 token 與費用，數字和帳一致 | 中：migration、rollup 的鍵、報表 |
| 3 | 登記這台 server 的位址、核准的 project 與各自的成員。從那裡來的請求：必須帶 `X-Project`、值在核准名單上、帳號是成員，否則 403（D14）；只走地端模型（D17） | 繞過 wrapper 沒有意義；標籤不會是亂填的，也填不了別人的；內容不送到雲端 | 中：project 與成員的登記、管理頁、分派與模型清單 |
| 4 | project 的預算、綁定 project 的憑證 | project 預算；project 不再是 client 說的 | 大；牽涉「模型 API 只收 key」 |

階段 3 不依賴階段 2：它只需要讀 header（階段 1）和一份登記，可以排在用量報表之前。其中「只走地端」連 header 都不需要，只要登記位址，可以最先做，而且應該在 server 正式開放之前做好（8.4）。核准名單上線的那一刻，這台 server 上所有不經 wrapper 的用法都會被拒絕，所以要在 server 端的 wrapper 穩定之後才開。

階段 1 之所以要先做：Guardrails 的判定只存在 Langfuse，而 Langfuse 是抽樣的、不是帳。「違規落在哪個 project」屬於階段 1；「費用歸到 project」一定要到階段 2，不能用 Langfuse 的數字代替。

client rule 的違規（`CC001` 等）是按帳號記錄、每小時至多一次，沒有 project；要依 project 看它需要另外設計，不在上面的階段裡。

## 11. 協作：用 Git 管理專案

### 11.1 原則

- **GitLab 是唯一來源，也是專案管理的地方。** 任務是 issue，進度是 MR，時程是 milestone。server 上的目錄只是每個人的工作區，丟了可以重新 clone。
- **人與人之間只透過 GitLab 交換程式碼。** 每個人有自己的 clone，不共用 `.git`，不去改別人的工作目錄。衝突只會發生在 MR，那是該解決它的地方。
- **一個任務 = 一個 issue = 一個 branch = 一個 worktree。** Claude Code 的對話是依啟動目錄分開存的，所以在任務的 worktree 裡啟動，這個任務的對話自然和別的任務分開。
- **要留下來的東西都進 Git。** 對話紀錄、個人記憶、plan 檔都在個人的狀態目錄，別人看不到，過期會被清掉。決定、計畫、學到的規則，要寫進 issue、MR 或 repo 裡的文件。

### 11.2 一個任務從頭到尾

```mermaid
%%{init: {"sequence": {"mirrorActors": false}}}%%
sequenceDiagram
    autonumber
    actor L as lead
    box rgba(139, 92, 246, 0.10) 程式碼的唯一來源
        participant GL as GitLab
    end
    box rgba(59, 130, 246, 0.10) 共用 Linux server：/proj/acme01
        actor A as alice
        participant CA as alice 的 Claude Code<br/>（她的 worktree）
        actor Bo as bob（reviewer）
        participant R as reference/
    end

    rect rgba(128, 128, 128, 0.12)
    Note over L,A: 一、分派
    L->>GL: 開 issue 123，排進 milestone，指派給 alice
    end

    rect rgba(128, 128, 128, 0.12)
    Note over GL,CA: 二、動工（都在 alice 自己的 clone）
    A->>GL: git fetch
    A->>CA: cc acme01/api<br/>claude --worktree 123-rate-limit
    CA->>CA: 讀 CLAUDE.md、.claude/<br/>改程式、跑測試
    A->>CA: 看過 diff，要它 commit
    CA->>GL: git push（這個任務的 branch，用 alice 的身分）
    end

    rect rgba(128, 128, 128, 0.12)
    Note over GL,Bo: 三、review
    A->>GL: 開 MR，連到 issue 123<br/>寫：改了什麼、怎麼測的
    GL->>GL: CI：lint、測試
    Bo->>GL: 在 GitLab 上看 diff
    Bo->>Bo: 需要時：在自己的 clone 開 worktree<br/>取下那個 branch，用自己的 Claude Code 看
    Bo->>GL: 留意見 / approve
    A->>CA: 依意見修改，再 push
    end

    rect rgba(128, 128, 128, 0.12)
    Note over L,R: 四、合併
    L->>GL: merge（main 受保護，只能經 MR）
    GL->>R: CI 同步 reference/
    A->>A: 刪掉 worktree 與 branch
    end
```

### 11.3 branch 與 worktree

- **branch 名稱帶 issue 編號**，從名稱就查得到任務。
- **同時做幾個任務就開幾個 worktree**，各自跑一個 Claude Code，互不干擾。`claude --worktree 123-rate-limit` 會在 repo 的 `.claude/worktrees/123-rate-limit/` 建一個並在裡面啟動，branch 叫 `worktree-123-rate-limit`，對話也另存一組（實測）。想自己決定 branch 名稱，就先 `git worktree add -b 123-rate-limit <路徑>` 再到裡面啟動。
- **worktree 只在自己的 clone 裡開。** 不替別人開，也不在 `reference/` 開。
- **對話取名字**：`claude --name "123 rate limit"`，之後 `claude --resume` 的清單裡認得出來。
- **做完就清**：MR 合併後刪掉 worktree 與 branch。對話紀錄留在狀態目錄，到 `cleanupPeriodDays` 才清。
- **commit 是人的。** Claude 用的是這個人的 git 身分（`~/.gitconfig`）與 ssh key，所以每個 commit 都歸在一個人名下；送出前要自己看過 diff。

### 11.4 交接：把做到一半的任務給別人

程式碼和對話是兩件事，分開交：

| 交什麼 | 怎麼交 | 對方怎麼接 |
|---|---|---|
| 程式碼 | push branch（還沒做完就開 Draft MR） | 在自己的 clone `git fetch`，開 worktree 取下那個 branch |
| 做到哪、接下來要做什麼 | 寫在 MR 說明或 issue 留言。可以請 Claude 依目前的對話寫一段交接摘要 | 讀 MR / issue；把摘要貼給自己的 Claude |
| 完整的對話（需要時） | `cc share <session-id>`，把檔名貼在 MR 上 | 當參考資料讀 |

**建議以前兩項為主。** 直接用 `claude --resume <分享的檔案>` 接續別人的對話技術上可行（官方文件），但那份對話裡的路徑全是原作者的 clone（`/proj/acme01/work/alice/...`）：接手的人讀得到、寫不進去，Claude 會照著舊路徑去改而失敗。要這樣用的話，先讓 Claude 知道工作目錄換了。這一點還沒實測。

### 11.5 會影響所有人的檔案

repo 裡這幾樣東西一旦合併，**會在每個隊友的帳號底下執行或生效**：

| 檔案 | 合併之後 |
|---|---|
| `.claude/settings.json` 的 hooks | 每個人的 Claude Code 都會以他自己的身分執行那些指令 |
| `.mcp.json` | 每個人的 Claude Code 都會啟動那些 MCP server |
| `.claude/settings.json` 的權限規則 | 每個人的 Claude Code 不再詢問就能做那些事 |
| `CLAUDE.md`、skills、agents、commands | 改變每個人的 Claude 怎麼做事 |

所以：

- 這些路徑在 GitLab 設 **CODEOWNERS**，要 lead approve 才能合併。
- review 這類 MR 時，把它當成「會在我的帳號底下跑的程式」來看。
- 想更嚴，用 managed settings 的 `allowManagedHooksOnly`、`allowManagedMcpServersOnly` 直接禁止 repo 自帶 hooks 與 MCP（第 5.3 節）。

### 11.6 專案管理的東西放在 GitLab 的哪裡

| 要管的事 | 放在 | 不要放在 |
|---|---|---|
| 要做什麼、誰做 | issue（指派、label） | 某個人和 Claude 的對話裡 |
| 時程 | milestone、issue board | |
| 做到哪了 | MR（Draft → Ready → Merged）；issue 留言 | |
| 為什麼這樣做 | MR 說明；較大的決定寫 `docs/design/` | 個人的 plan 檔 |
| 專案的規則、做法 | `CLAUDE.md`、`.claude/skills/` | 個人的自動記憶 |
| 做完的版本 | tag / release | |
| 花了多少 | gateway 的報表（今天只到人；階段 2 之後到 project） | |

MR 範本建議三欄：改了什麼、怎麼測的、對應的 issue。Claude Code 的 session id 可以選填，稽核時能用它把 MR、server 上的對話和 gateway 的紀錄對起來。

### 11.7 誰做什麼

| 角色 | 在 server 上 | 在 GitLab 上 |
|---|---|---|
| 成員 | 自己的 clone 與 worktree；自己的 Claude Code；`cc share` | 開 branch、MR；review 別人的 MR |
| lead | 同成員；另可唯讀每個人的對話 | 開 issue、排 milestone；merge；`.claude/`、`.mcp.json`、`CLAUDE.md` 的 CODEOWNER |
| 稽核 | 唯讀每個人的對話 | 唯讀 |
| server 管理者（root） | 建 project、管 group、managed settings、Claude Code 的版本 | – |
| CI | 同步 `reference/` | lint、測試 |

## 12. 資源配置與 session 管理

### 12.1 要管的是哪些資源

這台 server 不跑模型，所以資源分成兩邊，各有各的上限：

| 資源 | 在哪裡 | 上限設在 | 機制 |
|---|---|---|---|
| 記憶體、CPU、行程數 | 共用 server | 每個人（跨他所有的 project 合計） | systemd 的 user slice（12.3） |
| 一個 session 的記憶體（選用） | 共用 server | 每個 session | wrapper 用 `systemd-run --scope` 啟動（12.4） |
| 放太久沒人用的 session | 共用 server | 閒置天數 | 每天掃描、終止（12.5、12.6） |
| 磁碟 | 共用 server | 每個 project 或每個人 | 檔案系統的配額（12.7） |
| 重的工作（編譯、大型測試、資料處理） | 排程系統（如果有） | 排程系統自己的規則 | 12.8 |
| token 與費用 | gateway | 每個人每天的額度、雲端上限 | gateway 既有的（10.1） |
| 同時送出的請求數 | gateway | 每個人的併發上限（地端與雲端分開算） | gateway 既有的 |

兩邊互不相干：server 的 RAM 再多，同時能有幾個請求在跑還是看 gateway 的併發上限與 GPU。

### 12.2 一台 server 放得下多少人

實測（2.1.337）：Claude Code 剛啟動、閒置時約 165 MB；連續工作 30 分鐘、對話很長時約 350 MB。保守抓每個 session 0.5 ~ 1 GB。

吃資源的不是 Claude Code，是它替使用者跑的指令：

| 工作 | 每個 session 大約 |
|---|---|
| 讀檔、改檔、git | 幾乎不增加 |
| 跑測試、Node / Python 的開發工具 | 1 ~ 4 GB |
| 編譯大型專案、language server | 4 ~ 16 GB，尖峰更高 |
| 資料處理、本機起資料庫或容器 | 沒有上限 |

以 1 TB RAM 的機器為例（留三成給系統與檔案快取）：每人抓 4 GB 約 170 人同時在線，工作偏輕、每人 2 GB 約 350 人。**這些每人預算是估計，不是量出來的**，試用時要量實際的尖峰。先滿的通常是 CPU 核心數而不是 RAM。

### 12.3 限制每個人的資源

用 systemd 對所有使用者的 slice 設同一組上限。一個檔案，全機生效（需要 cgroup v2，systemd 239 以上）：

```ini
# /etc/systemd/system/user-.slice.d/50-limits.conf
[Slice]
MemoryHigh=12G
MemoryMax=16G
MemorySwapMax=0
TasksMax=4096
CPUWeight=100
```

| 設定 | 作用 |
|---|---|
| `MemoryHigh` | 超過後這個人的行程會被放慢、記憶體被回收，但不會被殺。先感覺到慢 |
| `MemoryMax` | 硬上限。超過時核心只會在**這個人的**行程裡挑一個終止，別人不受影響 |
| `MemorySwapMax=0` | 不讓一個人把整台機器拖進 swap |
| `TasksMax` | 行程與執行緒數，擋 fork 炸彈 |
| `CPUWeight` | CPU 搶不夠時每個人分到一樣多；沒人搶時可以用到全部。比 `CPUQuota`（硬上限，例如 `800%` 是 8 核）不浪費 |

- 上限是**每個人的總量**：他在三個 project 各開一個 Claude Code，加上這些 session 跑的所有指令，合計不超過。
- 數字是起點。要給某個人更多，放一個 `user-<uid>.slice.d/` 的覆寫檔。
- 超過 `MemoryMax` 時被終止的可能是 Claude Code 本身，不一定是那個吃記憶體的指令。對話接得回來（`claude --continue`），但要讓使用者知道原因：wrapper 啟動時可以看 `memory.events` 的 `oom_kill` 計數有沒有增加。
- 這一節還沒在實機上套用過。

### 12.4 同一個人同時在不同 project：分得出來

分得出來（實測）。每個 Claude Code 行程的環境裡都有 wrapper 設的 `CLAUDE_CONFIG_DIR=/proj/<code>/.claude/users/<user>`，root 讀 `/proc/<pid>/environ` 就知道它屬於哪個 project；`/proc/<pid>/cwd` 是它在哪個目錄啟動的。一般使用者讀不到別人的 `environ`，所以只有 root 看得到全貌。

| 想分辨的 | 從哪裡看 |
|---|---|
| 哪個 project | 行程的 `CLAUDE_CONFIG_DIR`（wrapper 設的） |
| 同一個 project 裡的哪個任務 | 行程的工作目錄（哪個 clone、哪個 worktree） |
| 哪一場對話 | `<狀態目錄>/sessions/<pid>.json` 裡的 `sessionId`。這是 Claude Code 自己的內部檔案，不是文件保證的介面，版本更新後可能改 |
| 最後一次有動靜 | 那場對話的檔案 `projects/<cwd>/<sessionId>.jsonl` 的修改時間 |
| 這個 session 用了多少資源 | 它和它啟動的所有行程（行程樹）的記憶體與 CPU 時間合計 |
| gateway 那邊 | 每個請求的 `X-Project`（階段 1 之後） |

**想對每個 session 各設上限、或要乾淨地整組終止**，讓 wrapper 把每個 session 放進自己的 cgroup：

```bash
exec systemd-run --user --scope --quiet \
     --unit="claude-$code-$$" -p MemoryMax=8G \
     "$REAL" --settings "..." "$@"
```

這樣每個 session 是一個名字裡帶 project 的 scope：`systemd-cgtop` 直接看得到各自的用量，`systemctl --user stop` 一次清掉它和它啟動的所有行程（含背景的 dev server）。需要使用者的 systemd 實例在跑，而且 cgroup 的控制器有委派給它。**還沒實測。**

做不到的：**對一個 project 的總量設上限**。cgroup 的樹是先分人再分 session，「acme01 全部的人合計不超過 200 GB」沒有對應的節點。project 這一層只能做統計（把名字帶同一個 project 的 scope 加起來），不能做限制。

### 12.5 掃描：現在有哪些 session

root 執行，每個 session 一行。下面這支在測試環境跑過（同一個人在兩個 project 各開一個，另一個 project 開兩個，都分得出來）：

```python
#!/usr/bin/env python3
"""One line per running Claude Code session: who, which project, how long idle."""
import glob, json, os, pwd, sys, time

BASE = sys.argv[1] if len(sys.argv) > 1 else "/proj"
TICK = os.sysconf("SC_CLK_TCK")

def environ(pid):
    with open(f"/proc/{pid}/environ", "rb") as f:
        return dict(e.split(b"=", 1) for e in f.read().split(b"\0") if b"=" in e)

def stat(pid):                       # ppid, cpu seconds, rss MB
    f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    return int(f[1]), (int(f[11]) + int(f[12])) / TICK, int(f[21]) * os.sysconf("SC_PAGE_SIZE") / 2**20

procs = {}
for d in glob.glob("/proc/[0-9]*"):
    try: procs[int(d[6:])] = stat(d[6:])
    except OSError: pass

def tree(pid):                       # the session and everything it started
    out, todo = [], [pid]
    while todo:
        p = todo.pop(); out.append(p)
        todo += [c for c, (pp, _, _) in procs.items() if pp == p]
    return out

now = time.time()
for pid, (ppid, _, _) in sorted(procs.items()):
    try:
        cfg = environ(pid).get(b"CLAUDE_CONFIG_DIR", b"").decode()
        if not cfg.startswith(BASE + "/") or "/.claude/users/" not in cfg:
            continue
        if environ(ppid).get(b"CLAUDE_CONFIG_DIR", b"").decode() == cfg:
            continue                 # a child of the session (a tool it runs), not the session
    except OSError:
        continue
    project = cfg[len(BASE) + 1:].split("/")[0]
    user = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
    sid = "?"
    try: sid = json.load(open(f"{cfg}/sessions/{pid}.json"))["sessionId"]
    except (OSError, ValueError, KeyError): pass
    logs = glob.glob(f"{cfg}/projects/*/{'*' if sid == '?' else sid}.jsonl")
    last = max((os.stat(p).st_mtime for p in logs), default=os.stat(f"/proc/{pid}").st_mtime)
    members = tree(pid)
    print(f"{user:10} {project:10} pid={pid:<7} procs={len(members):<3} "
          f"rss={sum(procs[p][2] for p in members):6.0f}MB cpu={sum(procs[p][1] for p in members):7.1f}s "
          f"idle={(now - last) / 3600:6.2f}h session={sid} cwd={os.readlink(f'/proc/{pid}/cwd')}")
```

輸出（實測，路徑換成 `/proj`）：

```
alice      acme01     pid=5799    procs=1   rss=   161MB cpu=    0.6s idle=  0.00h session=b71b4535-… cwd=/proj/acme01/work/alice/repo2
alice      beta02     pid=5801    procs=1   rss=   164MB cpu=    0.7s idle=  0.00h session=ac085536-… cwd=/proj/beta02/work/alice/svc
alice      acme01     pid=5802    procs=1   rss=   163MB cpu=    0.7s idle=  0.00h session=85b402b1-… cwd=/proj/acme01/work/alice/repo
```

`procs`、`rss`、`cpu` 是整個行程樹的合計，所以 Claude 正在跑的編譯或測試也算在這個 session 上。

### 12.6 閒置的判定與終止

**不因為開很久就終止，只終止閒置很久的。** 閒置的 session 大約佔 200 ~ 400 MB、不用 CPU，也不佔 gateway；而終止的代價很低，因為對話是邊做邊寫進檔案的，`claude --continue` 接得回來。

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TD
    s(["每天一次：cc-scan 列出所有 session"]) --> m{{"擁有者還是這個 project 的成員？"}}
    m -- "是" --> a{{"對話檔超過 N 天沒更新？"}}
    m -- "不是" --> k
    a -- "否" --> keep("留著")
    a -- "是" --> b{{"和上一次掃描相比，<br/>行程樹的 CPU 時間有增加？"}}
    b -- "有" --> keep2("留著：對話沒動，<br/>但它在跑長時間的工作")
    b -- "沒有" --> k("終止")
    k --> t("SIGTERM<br/>30 秒後清掉行程樹裡還在的")
    t --> n("在狀態目錄留一個記號")
    n --> w("這個人下次啟動時 wrapper 告知：<br/>上次的 session 因閒置被結束，<br/>用 claude --continue 接回")

    classDef step fill:#64748b26,stroke:#64748b,stroke-width:1.5px
    classDef ask fill:#3b82f626,stroke:#3b82f6,stroke-width:1.5px
    classDef keep fill:#10b98126,stroke:#10b981,stroke-width:1.5px
    classDef stop fill:#ef444426,stroke:#ef4444,stroke-width:1.5px
    classDef tell fill:#f59e0b26,stroke:#f59e0b,stroke-width:1.5px
    class s step
    class m,a,b ask
    class keep,keep2 keep
    class k,t,n stop
    class w tell
```

顏色：藍＝判斷，綠＝留著，紅＝終止，橘＝告知本人。

| 規則 | 理由 |
|---|---|
| 兩個條件都成立才算閒置：對話檔 N 天沒更新，**而且**行程樹的 CPU 時間沒有增加 | 只看對話會誤殺「交代一個跑三天的工作後就沒再講話」的 session |
| N 建議 3 ~ 7 天 | 跨週末不會被清掉；放一個長假會 |
| 擁有者已經不是 project 成員的 session，不等 N 天 | 把人移出 group 不會影響已經在跑的行程，它仍然讀得到 project |
| 先 SIGTERM，再清剩下的 | 讓 Claude Code 有機會收尾；用了 12.4 的 scope 就改成停掉那個 scope |
| 不事先通知，事後告知 | 終止不會丟東西，事前通知只是多一封沒人看的信 |

實測：對一個 session 送 SIGTERM，只有它結束，同一個人的其他 session 不受影響。還沒測的：互動模式被終止後接回來的情形、Claude 啟動的背景行程會不會跟著結束（沒有 scope 時要靠掃描腳本清行程樹）。

另一件和資源無關、但要一起訂的事：**沒有人看著的 session 可以自己跑多久**。開著自動模式連跑好幾天的 agent 是治理問題。建議規定無人看管的工作走 12.8 的批次方式。

### 12.7 磁碟

會長大的東西：每人每個 repo 一份 clone 與 build 產物、`.claude/users/` 裡的對話紀錄與檔案歷史、`tmp/`。

- **配額設在 project**（`/proj/<code>` 一個上限）比設在人直覺：project 用多少是 lead 要管的事。做法依檔案系統而定（XFS 的 project quota；ext4 的 project quota 要另外啟用）。**未定**，和 `/proj` 放在哪裡一起決定。
- **對話紀錄**由 `cleanupPeriodDays` 自動清（5.3）。
- **每週一份用量報表**（每個 project、每個人的 `work/` 與 `.claude/users/` 各多大）給 lead，比硬擋有用。

### 12.8 重的工作與排程系統

**互動的 Claude Code session 不進排程系統。** 它大部分時間在等人打字，資源小而且不可預測；要排隊才能開始對話，只會讓人想辦法繞過去。

**排程系統管的是 Claude 啟動的重工作**，和 HPC 的 login node 同一個模式：

| | 在哪裡跑 |
|---|---|
| Claude Code 本身、讀寫檔、git、小測試 | 共用 server |
| 編譯、大型測試、模擬、資料處理 | Claude 用 `sbatch` / `bsub` 送進排程系統 |
| 無人看管的批次 agent（`claude -p`） | 排程系統的工作，不是某個人終端機裡放著跑的 session |

- 公司已經有排程系統：接上去。在 repo 的 `CLAUDE.md` 寫明「重的工作用排程送出」，再配合 12.3 的上限，直接在共用 server 上跑重工作會先撞到自己的上限。
- 沒有：不為了 Claude Code 新建一套；12.3 加 12.6 就夠。
- 重新考慮的時機：共用 server 變成多台、需要分配誰在哪一台；或開始大量跑批次 agent。

批次 agent 在排程系統的節點上執行時，同樣要經過 wrapper（狀態目錄與 `X-Project` 才會對），節點上也要有同一份 managed settings。

### 12.9 誰看什麼

| 誰 | 看什麼 | 工具 |
|---|---|---|
| server 管理者 | 每個人的用量、誰撞到上限、整機的壓力 | `systemd-cgtop`、`/proc/pressure/{cpu,memory,io}`、`cc-scan` |
| lead | 自己 project 有哪些 session、磁碟用量 | `cc-scan` 的每日輸出（依 project 篩）、12.7 的報表 |
| 使用者 | 自己開了哪些 session | `cc sessions`；被終止時 wrapper 的告知 |
| gateway 管理者 | 每個人的額度與併發 | gateway 的管理頁 |

## 13. 分階段執行與測試清單

### server 端

| 步驟 | 做什麼 | 通過條件 |
|---|---|---|
| S1 | 在一台測試機上手動建一個 project（第 4 節），兩個一般帳號加一個 lead 帳號 | 第 4.2 節的權限行為和這裡寫的一致 |
| S2 | 寫 wrapper、`cc`、建立 project 的腳本、managed settings | 下面的清單全過 |
| S3 | 一個真的 project 試用兩週 | 沒有人需要繞過 wrapper 才能工作 |

**測試清單**（S2 的通過條件；每一項都要在部署的版本上做）：

- [ ] **殘留寫入**：互動模式下完整用一輪（Bash、Edit、子代理、`/resume`、`/config`、MCP、中途強制結束），`$HOME` 底下沒有 Claude Code 自己的新檔案。方法：`strace -f -e trace=file` 過濾 home 的路徑，或 `inotifywait -m -r ~`，或啟動前 `touch` 一個標記檔之後 `find ~ -newer`。特別看 `~/.config/git/ignore`、`~/.config/anthropic`、`/tmp/claude-<uid>`。
- [ ] **header 優先序**：user settings、repo 的 settings、`settings.local.json` 各寫一個不同的 `ANTHROPIC_CUSTOM_HEADERS`，送到 gateway 的仍是 wrapper 的值。使用者自己也傳 `--settings` 時的行為。
- [ ] **ACL**：lead 讀得到上一次的對話、寫不進去；一般成員讀不到；補 mask 之前的狀態符合 4.2 的描述。`/proj` 所在的檔案系統支援 POSIX ACL。
- [ ] **project 外**：在 `/proj` 以外、在 `/proj` 本身、在不是成員的 project 裡啟動，都被拒絕，訊息看得懂。
- [ ] **apiKeyHelper**：key 用哪個 header 送出（gateway 兩種都收）；多久重新執行一次；key 被換掉後的行為；輸出有沒有被寫到磁碟。
- [ ] **首次啟動**：一個人第一次進新的 project 時看到什麼、要按幾次。
- [ ] **project 的 `.claude/`**：lead 放的 `CLAUDE.md` 與 `rules/` 在每個人的 session 生效；一般成員寫不進這一層；互動模式下的行為和 4.4 的表一致。
- [ ] **個人的 skill 與 plugin**：在自己的狀態目錄加的 skill 互動模式下也看得到、別人看不到；從內部 GitLab 的 marketplace 裝一個 plugin，落在自己的 `plugins/`；`strictKnownMarketplaces` 擋得住別的來源。
- [ ] **project 以外可讀不可寫**（7.2）：Edit 與 Bash 都寫不到工作目錄以外；讀得到系統檔案與 `reference/`；讀不到 gateway 的 key；自動記憶、plan 檔、暫存檔照常寫得進狀態目錄；sandbox 裡 `git push` 過得去；使用者自己的 settings 關不掉 sandbox。
- [ ] **分享**：`cc share` 後另一個人 `claude --resume <路徑>` 接得起來，新的對話寫在他自己的狀態目錄。
- [ ] **worktree**：兩個 worktree 各跑一個 Claude Code，互不干擾；worktree 刪掉後對話還找得到。
- [ ] **交接**：照 11.4 交一個做到一半的任務，接手的人只靠 branch 與 MR 說明接得起來。
- [ ] **資源上限**：套用 12.3 後，一個人把記憶體用到上限時只有他的行程被終止，別人的 session 沒有變慢；`systemctl show user-<uid>.slice` 看得到設定值。
- [ ] **掃描與回收**：`cc-scan` 列得出同一個人在不同 project 的每個 session；被終止的互動 session 用 `claude --continue` 接得回來；Claude 啟動的背景行程有被清掉。
- [ ] **每個 session 的 cgroup**（決定要做的話）：`systemd-run --user --scope` 在 ssh 登入的環境下可用，`systemd-cgtop` 看得到帶 project 名稱的 scope。
- [ ] **清理**：`cleanupPeriodDays` 到期後刪掉的範圍。
- [ ] **bubblewrap**（決定要做的話）：Claude Code 在裡面正常運作；內建 sandbox 能不能同時開；git push、ssh agent 還能用。
- [ ] **路徑長度**：狀態目錄很深時，`tmp/` 底下建 Unix socket 的工具有沒有因為路徑過長而失敗。
- [ ] **同一個位址**：幾個人同時用失效的 key，其他人有沒有被鎖住（10.2）。

### gateway 端

照 10.5 的階段。階段 1 可以和 S2 同時做，這樣 S3 試用時 Langfuse 就有 project。每個階段動工前先處理第 14 節對應的規則。

階段 3 的通過條件：

- **核准名單與成員**：8.2 那張表的四種情況各如所列，三種 403 的訊息分得出來；從其他位址來的請求，帶不帶 header 都和今天一樣；把人加進、移出 project 之後各 worker 多久跟上；帳號端點不受影響。
- **只走地端**：8.4 那張表的四種請求各如所列；有雲端權限的帳號從別的位址來仍然用得到雲端；被溢流的帳號從這台 server 來的請求留在地端，而且算在 local 的併發池；這些請求都經過 Guardrails 的地端範圍（開啟時）。

## 14. ⚠ 牽動規則與未決問題

**會動到規則檔（[AGENTS.md](../../AGENTS.md)、`.claude/rules/`）的規則**（動工前先決定）：

| 規則 | 牽動的地方 |
|---|---|
| `X-Gateway-Tags` 只從「代表使用者的 service account」讀，別的 key 送的完全不讀 | 階段 1 要從**個人的 key** 讀一個標籤。要嘛新增 `X-Project` 這一條專屬規則，要嘛放寬原規則；是擁有者的決定 |
| Prometheus 的 label 不帶 client 送來的字串 | project 永遠不是 label；要看數字去 `usage_logs` |
| client 送來的文字不能用來路由、限制、拒絕 | 階段 3 會依 `X-Project` 拒絕請求（D14），這是第一個例外，要明寫範圍（只針對登記的位址） |
| 雲端模型用「不列出、要了就改由地端處理」來隱藏，不用錯誤；模型清單不依帳號或應用程式另外過濾 | D17 依**來源位址**把雲端模型藏起來、把 `/azure`、`/aws` 擋成 403。是新的一種過濾，要寫成規則 |
| 尖峰溢流以帳號為單位，請求路徑上不逐一決定 | D17 讓被溢流的帳號從這台 server 來的請求留在地端。依據是位址，不是負載；同一場對話不會因此來回換邊（它一直在地端） |
| `/v1` 的 dispatch 規則要同時進併發池的 resolver | D17 的判斷要放在兩邊共用的函式裡 |
| `usage_daily` 的鍵、`aggregate` 的維度 | 階段 2 加一個維度，做法同 `via_user_id`；「彙總前後數字一致」的測試要涵蓋 |
| 模型 API 只收 API key | 階段 4 的「綁定 project 的憑證」如果是 token，就是改這一條 |
| gateway 不放 client 端工具的腳本與安裝程式 | server 端的腳本放哪裡：這個 repo 的 `setup/`（和 Windows 安裝程式並列），還是管這台 server 的另一個 repo |

**未決問題**

1. project 的成員誰是來源：gateway 的名單、server 上的 Unix group，還是 Keycloak 的 group（8.2）？由誰維護：gateway 管理者、lead，還是 server 管理者？
2. 核准名單讀不到時，從這台 server 來的請求放行還是拒絕？
3. project 在 gateway 除了核准名單與成員之外還要做到哪裡：報表（階段 2）、預算（階段 4）？
4. 內容檢查（Guardrails 的地端範圍）什麼時候開啟、什麼時候改成 `block`（D18）？它是整個 gateway 的設定，改之前要看過 `monitor` 累積的判定有多少誤判。
5. 從這台 server 指定雲端模型時，是照現有做法改由地端處理（8.4 的寫法），還是直接拒絕讓使用者知道？
6. 同時屬於多個 project 的人要不要硬隔離（bubblewrap）？取決於 project 之間有沒有保密需求。
7. 個人自己加的 plugin、MCP、hook 鎖到什麼程度（5.3、5.5）：只限內部的 marketplace？MCP 只能用核准的？
8. project 的 `.claude/` 由 lead 直接改，還是內容放 GitLab、由 CI 同步進去（4.4）？
9. 個人的 skills 每個 project 各一份（目前的設計），要不要提供從 home 帶過來的指令（5.5）？
10. `work/<user>/` 要不要讓同 project 的成員讀（目前寫 2750）？
11. apiKeyHelper 第一次怎麼拿到 key、key 被換掉後怎麼辦（10.4）？
12. 預設模型放在 managed（全機固定）還是讓每個人自己設？
13. 對話保存幾天（`cleanupPeriodDays`），和 CMP-6 的資料保存政策怎麼對齊？
14. `reference/` 要不要、由誰同步？
15. `/proj` 放在本機磁碟還是 NFS（影響 ACL，4.2）？
16. project 的費用和部門的費用（roadmap BIL-1 的成本中心）是什麼關係：一個 project 屬於一個成本中心，還是兩個獨立的維度？
17. 每個人的資源上限訂多少（12.3 的數字是起點）？閒置幾天回收（12.6 的 N）？
18. 公司有沒有現成的排程系統可以接（12.8）？
19. 磁碟配額設在 project 還是人、用哪一種機制（12.7）？

## 15. 來源與確認程度

**實測**（2026-12-07，Claude Code 2.1.337，Linux，ext4；真正的 binary 對著本機的假 gateway）

- 對話檔是 `0600`，`projects/` 是 `0700`。
- default ACL 之下 mask 歸零、lead 讀不到；擁有者 `chmod g+rX` 後 lead 讀得到、寫不進，一般成員仍讀不到；sticky 目錄下別人 `mv` 不動。
- 只 `export ANTHROPIC_CUSTOM_HEADERS`：header 有送到。user settings 寫了同名 `env`：送到的是 user settings 的值。`--settings` 對上 user settings：送到的是 `--settings` 的值。
- 第 6.1 節的 wrapper 片段以一般使用者執行：project 外拒絕；狀態目錄的內容如 5.1 所列；`$HOME` 沒有新檔案（`-p` 模式、一個請求）。
- 請求帶有 `x-claude-code-session-id`，值等於對話檔的檔名；key 來自 `ANTHROPIC_API_KEY` 時用 `x-api-key` 送。
- `claude --worktree 123-demo`：worktree 建在 `<repo>/.claude/worktrees/123-demo`，branch 是 `worktree-123-demo`，對話存在另一個以該路徑命名的目錄。
- `claude --help` 列有 `-n, --name`、`--add-dir`、`-r, --resume`、`--fork-session`（只看了說明，沒有實際用這些旗標跑過）。
- `bwrap --bind / / … --tmpfs /proj --bind /proj/<code> /proj/<code>` 以一般使用者執行：只看得到自己的 project（裡面只跑了 `ls`、`touch`）。
- 記憶體：剛啟動、閒置的 session 約 165 MB（RSS）；連續工作 30 分鐘、對話很長的約 350 MB。非互動模式量的。
- 第 12.5 節的掃描腳本：以 root 執行，列出同一個使用者在兩個 project 的三個 session，project、工作目錄、session id 各自正確；以一般使用者執行看不到別人的。對其中一個送 SIGTERM，只有它結束。
- `<狀態目錄>/sessions/<pid>.json` 存在，內容有 `pid`、`sessionId`、`cwd`、`status`、`updatedAt`。
- gateway 的程式：讀 `x-title`、`x-session-id` 與 `x-claude-code-session-id`（最後一個 2026-12-30 加上；`app/services/observability.py`），沒有任何地方讀 `X-Project`。
- 啟動目錄上層的 `.claude/`：4.4 的表（git repo、repo 的子目錄、非 git 的目錄各送一個請求，看送出的 prompt 裡有沒有各個檔案的標記字串；上層 `settings.json` 的 `env` 沒有變成 header、它的 SessionStart hook 沒有執行）。
- `.claude/` 設 `3750` 加 `g:<lead>:rwx`、`users/` 與 `shared/` 設 `3770`、`users/` 加 default ACL：lead 建得了 `.claude/CLAUDE.md` 與 `rules/`，一般成員建不了、也改不了 lead 的檔案；成員在 `users/` 建得了自己的目錄；別的成員讀不到、寫不進、改不了名；lead 讀得到、寫不進；lead 改不了 `users/` 的名字、刪不掉 `shared/`。
- 狀態目錄設在 `.claude/users/<user>` 可以正常運作；放在 `users/alice/skills/` 的 skill 出現在 alice 的請求裡，不在 bob 的請求裡。
- 2.1.337 的 binary 裡有 7.2 草稿用到的每一個鍵名（只比對了字串，沒有驗證行為）。

**官方文件**（code.claude.com/docs，2026-12-07 查閱；沒有在實機上逐條驗證）

- `CLAUDE_CONFIG_DIR` 涵蓋 `~/.claude` 底下的所有路徑與 `.claude.json`；`CLAUDE_CONFIG_DIR`、`CLAUDE_CODE_TMPDIR` 寫在 settings 的 `env` 裡會被忽略。
- 設定的優先序；settings 的 `env` 會蓋掉 shell 的同名變數。
- managed settings 的路徑（含 `managed-settings.d/`、`managed-mcp.json`）與第 5.3 節用到的鍵名。
- `sandbox` 只限制 Bash 與 Monitor；Linux 需要 bubblewrap 與 socat；巢狀時的 `enableWeakerNestedSandbox`。
- sandbox 的預設：讀得到整台機器（含 `~/.ssh` 這類金鑰），只能寫工作目錄、暫存目錄與另外加的目錄，網路預設連不到任何主機；`sandbox.filesystem.*`、`sandbox.network.allowedDomains`、`failIfUnavailable`、`allowUnsandboxedCommands` 的意思；`denyRead` 不管 Read 工具。
- `permissions.blockReadsOutsideWorkingDirectories`（2.1.257 起）、`blockWritesOutsideWorkingDirectories`（2.1.314 起）；Read / Edit 的 deny 規則管得到哪些 Bash 指令、管不到哪些；權限規則與 sandbox 的路徑寫法不同；`allowManagedPermissionRulesOnly` 會丟掉 `--settings` 帶的規則；`strictKnownMarketplaces` 的形狀。
- `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`、`DISABLE_UPDATES` 的範圍；`cleanupPeriodDays` 的預設、最小值與刪除範圍。
- `claude --resume <絕對路徑>`；對話目錄的命名規則；子代理對話的位置。
- `~/.config/git/ignore`、`~/.config/anthropic` 會被寫入。
- `apiKeyHelper` 可以放在 managed settings；和 `forceLoginMethod` 併用會被拒絕。

**未確認**

- `apiKeyHelper` 的輸出用哪個 header 送、會不會落到磁碟（文件沒寫）。
- 略過首次啟動引導的方法（文件沒有）。
- 互動模式下 `$HOME` 的殘留寫入。
- 第 7.2 節的整份設定（sandbox、`blockWritesOutsideWorkingDirectories`、deny 規則）：測試機沒有接真的模型，工具的行為測不了。
- plugin 的安裝（離線、內部 marketplace）；互動模式下 4.4 與 5.5 的行為。
- 個人 skills 用 symlink 連回 home 是否可行。
- 在 bubblewrap 裡跑 Claude Code。
- 用 `claude --resume` 接續別人分享的對話時，舊路徑造成的問題（11.4）。
- NFS 上的 ACL 行為。
- 第 12.3、12.4 節的 systemd 設定（`user-.slice.d`、`systemd-run --user --scope`）：測試環境沒有 systemd，整段沒有跑過。
- 互動模式的 session 被 SIGTERM 之後接回來的情形；它啟動的背景行程會不會一起結束。
- 每人 2 ~ 4 GB 的容量估算。
