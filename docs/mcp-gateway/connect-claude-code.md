# 用 Claude Code 連接

[← MCP Gateway 文件](README.md)

只有站台開啟這個功能時才能用（請問管理員；前提是登入已經走 Keycloak）。gateway 有一個 MCP 端點 `https://your-gateway/mcp`，MCP client（Claude Code、自己寫的聊天網頁等）連上它，就能用公司各個應用程式提供的工具，看到的資料是你自己在那些應用程式裡能看的。

和模型 API 不一樣的地方：

- **這裡不收 API key**，只收你在 Keycloak 登入後拿到的 access token。放 key 會得到 401。
- 你要有 gateway 的使用權限（`read` 角色，和開 dashboard 是同一個）。
- 不計費，也不佔每日額度。
- beta：可能會改，不在 `v1` 的保證裡。

## 連上之後有什麼

工具清單固定是三個，不管後面接了多少資料來源：

| 工具 | 參數 | 用途 |
|---|---|---|
| `gateway__search_tools` | `query`（要找什麼，最多 200 字元）、`source`（選填：只找這個資料來源）、`limit`（1 到 10，預設 5） | 找工具。回傳每個工具的名稱、說明和參數格式 |
| `gateway__list_sources` | 無 | 列出你可以用的資料來源 |
| `gateway__call_tool` | `name`（搜尋回傳的名稱，例如 `app-a__search_orders`）、`arguments`（照那個工具的參數格式） | 呼叫找到的工具 |

各應用程式的工具不會直接出現在清單裡：先搜尋，再用 `gateway__call_tool` 呼叫。你只找得到自己有權限的應用程式的工具；沒有權限的對你來說等於不存在。

目前（beta）後面只有 gateway 自己的兩個診斷工具，用來確認登入有沒有設好：`gateway__whoami`（gateway 從你的登入讀到什麼）和 `gateway__exchange_check`（gateway 能不能以你的身分連到某個應用程式）。

## 設定與登入

加一筆設定，然後登入一次。你的 dashboard 的 *MCP* 分頁（beta）有填好位址的指令可以直接複製，也列出你能用的應用程式。用指令：

```bash
claude mcp add --scope user --transport http --client-id llm_gateway_tools company https://your-gateway/mcp; claude mcp login company --no-browser
```

或寫在專案的 `.mcp.json`（整個團隊共用同一份）：

```json
{
  "mcpServers": {
    "company": {
      "type": "http",
      "url": "https://your-gateway/mcp",
      "oauth": {
        "clientId": "llm_gateway_tools"
      }
    }
  }
}
```

- 這一行做兩件事：加設定、登入，本機和 SSH 主機都適用（在用 Claude Code 的那台機器上執行）。`--scope user` 讓每個目錄都看得到它；不加的話只有執行指令時所在的專案有。cmd.exe 不認得 `;`，請分兩行執行。沒有 `claude mcp login` 的舊版請先更新 Claude Code，或照下面用 `/mcp` 登入。
- `company` 是這個 server 在 Claude Code 裡的名字，可以自己取。管理員可以用 `MCP_CLIENT_NAME` 決定 dashboard 指令裡的名字。
- `llm_gateway_tools` 是 Keycloak 上給「裝在使用者電腦上的工具」登入用的 client。實際的名字以管理員給的為準。
- 設定裡**沒有密碼、沒有 key、也沒有 Keycloak 的位址**：都不需要。

用上面那一行時，它會印出一個網址：在自己電腦的瀏覽器打開整段網址並登入。Claude Code 在本機的話會自動完成；在遠端的話，瀏覽器會停在打不開的 `http://localhost:...` 頁面，把那一頁的網址貼回終端機。

用 `.mcp.json`，或之後要重新登入：

1. 在 Claude Code 裡輸入 `/mcp`，選 `company`，選登入。
2. 瀏覽器開啟公司的 Keycloak 登入頁。登入後自動跳回，Claude Code 顯示已連線。
3. 之後 token 過期由 Claude Code 自己換新，不用再登入，直到 Keycloak 上的 session 結束（多久由管理員設定）。閒置幾十分鐘就要重新登入的話，請管理員看[多久要重新登入一次](keycloak.md#多久要重新登入一次)；管理員改好後，在 `/mcp` 選 `company` → Clear authentication，再登入一次。

在 SSH 進去的主機上沒有瀏覽器：Claude Code 會印出一個網址。在自己電腦的瀏覽器開它、登入，再把瀏覽器最後停住的那個網址整段貼回終端機。

確認有沒有通：請它「用 gateway 的工具查一下我是誰」。它會先搜尋、再呼叫 `gateway__whoami`，結果類似：

```json
{
  "username": "alice",
  "signed_in_through": "llm_gateway_tools",
  "token_audiences": ["llm_gateway"],
  "roles": {"llm_gateway": ["read"], "app-a": ["viewer"]},
  "token_expires_in_s": 299,
  "gateway_audience": "llm_gateway",
  "gateway_roles": ["read"]
}
```

`roles` 裡有哪些應用程式，就代表你找得到哪些應用程式的工具。

**Claude Code 怎麼知道去哪裡登入。** 你不用告訴它，gateway 會說：

1. Claude Code 第一次連 `/mcp` 時沒有 token，gateway 回 `401`，header 裡附一個網址：
   `WWW-Authenticate: Bearer resource_metadata="https://your-gateway/.well-known/oauth-protected-resource/mcp"`
2. Claude Code 讀那個網址，得到 Keycloak 的位址：
   ```json
   {
     "resource": "https://your-gateway/mcp",
     "authorization_servers": ["https://keycloak.company.com/realms/company"],
     "bearer_methods_supported": ["header"],
     "resource_name": "LLM Gateway MCP"
   }
   ```
3. 它向 Keycloak 問登入頁和換 token 的位址，用設定裡的 client id 開瀏覽器。
4. 登入後拿到 token，重送剛才的請求。

這整段是 Claude Code 的程式做的，不會經過模型；模型只看得到工具的結果。所以 Keycloak 換位址時你不用改設定，但你的電腦要連得到 Keycloak。

要注意的地方：

- **不要在設定裡加 `Authorization` header 或 API key**：加了它就不會走登入，只會得到 401。
- 要換 client id 或網址：先 `claude mcp remove company`，再照上面重加。
- 管理員說公司的 Keycloak 比 26.4 舊時，`oauth` 裡要多一行 `"authServerMetadataUrl": "https://keycloak.company.com/realms/company/.well-known/openid-configuration"`（位址問管理員）。
- 工具在 Claude Code 裡的全名會帶上 server 的名字，例如 `mcp__company__gateway__search_tools`。
- 上面的設定寫法取自 Claude Code 的文件。版本不同時以 `claude mcp add --help` 為準。

## 其他要知道的

- callback 的 port 不必固定：`llm_gateway_tools` 登記的是不含 port 的 `http://localhost/callback`，Keycloak 對 loopback 位址不比對 port。要固定也可以，在 `oauth` 裡加 `"callbackPort"`。
- access token 只有 5 分鐘時，需要 Claude Code 2.1.336 以上（較舊的版本每次請求前都重新換 token）。
- 模型可用的工具名稱最長 64 個字元，所以 server 的名字（例子裡的 `company`）取短一點。
- 沒有人在場的程式（排程、`claude -p`、CI）目前不能用：它們跑不了瀏覽器登入。

## Claude Desktop

只有管理者以「第三方部署模式」派送設定（`managedMcpServers`）時，Claude Desktop 才會從你的電腦直接連 gateway；這種情況你不用做任何設定。一般的自訂 connector 是從 Anthropic 的雲端連線，連不到公司內網的 gateway。這一項還沒有實際測過。

## 連不上時

| 你看到的 | 原因 | 怎麼辦 |
|---|---|---|
| `401` | 沒有 token、token 過期，或放的是 API key | 重新登入或換新 token；把設定裡的 key 拿掉 |
| `401`，而且剛登入完還是這樣 | token 不是發給 gateway 的 | 找管理員：登入用的 client 沒有帶 `llm-gateway-access` scope |
| `403` `Insufficient scope: 'read' required.` | 你沒有 gateway 的使用權限 | 申請 gateway 的 `read` 角色 |
| `403` `The program that signed you in is not one this gateway accepts.` | 登入用的 client 不在 gateway 允許的名單裡 | 找管理員 |
| `403`（帳號停用） | 你的 gateway 帳號被停用 | 找管理員 |
| `404` | 站台沒有開 MCP gateway | 找管理員 |
| Claude Code 顯示連線失敗，沒有跳出登入 | 多半是 gateway 前面的 proxy 設定不對（回的是登入頁而不是 `401`） | 找管理員 |
| 搜尋找不到該有的工具 | 你在那個應用程式沒有角色，或關鍵字不對 | 用 `gateway__list_sources` 看你有哪些資料來源；換個說法再找 |
| 工具結果帶 `isError` | 工具本身回的錯誤（參數不對、查不到、沒權限） | 讀訊息；模型通常會自己修正 |
