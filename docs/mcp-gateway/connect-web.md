# 用自己的網頁或後端程式連接

[← MCP Gateway 文件](README.md)

給開發者：自己寫的程式怎麼呼叫 `https://your-gateway/mcp`。這裡不收 API key，只收使用者在 Keycloak 登入後拿到的 access token。連上之後有哪些工具，見 [connect-claude-code.md](connect-claude-code.md#連上之後有什麼)。

適用於使用者本來就用 Keycloak 登入的網頁（例如公司內部的聊天網頁）：後端拿使用者登入時得到的 access token 直接呼叫 `/mcp`，不需要另外登入一次，也不需要 service account。

## 先請管理員做三件事

1. 在 Keycloak 把 `llm-gateway-access` 這個 client scope 指給你網頁的 client（設成 Default）。這樣使用者登入後拿到的 token 才是「發給 gateway 的」，並且帶著他在 gateway 的角色。他在各應用程式的角色由 gateway 向 Keycloak 問，不必放進 token。
2. 把你網頁的 client id 加進 gateway 的 `MCP_ALLOWED_CLIENTS`。沒加的話每個人都是 `403`。
3. 確認使用者有 gateway 的 `read` 角色。

## token 的保管

- access token 和 refresh token 放在**後端**的 session 裡，不要交給瀏覽器裡的 JavaScript。由後端呼叫 `/mcp`。
- access token 幾分鐘就過期。收到 `401` 時用 refresh token 向 Keycloak 換新的，再送一次：

  ```bash
  curl https://keycloak.company.com/realms/company/protocol/openid-connect/token \
    -d grant_type=refresh_token \
    -d client_id=chat-web \
    --data-urlencode "client_secret=$CHAT_WEB_SECRET" \
    --data-urlencode "refresh_token=$REFRESH_TOKEN"
  ```

  換不到（refresh token 也過期了、使用者被停用）就請使用者重新登入。

## 協定

每個請求是一個 `POST`，內容是一則 JSON-RPC 訊息，回應是一則 JSON：

- 沒有連線階段：不需要先送 `initialize`，沒有 `Mcp-Session-Id`，每個請求各自獨立。
- 回應一定是 `application/json`，不會是 event stream；`GET /mcp` 是 `405`。
- 一個請求一則訊息（不收批次），內容最多 1 MB。
- 通知（沒有 `id` 的訊息，例如 `notifications/initialized`）回 `202`，沒有內容。

### 列出工具

```bash
curl https://your-gateway/mcp \
  -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
```

### 找工具

```bash
curl https://your-gateway/mcp \
  -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 2, "method": "tools/call",
       "params": {"name": "gateway__search_tools", "arguments": {"query": "who am I"}}}'
```

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "result": {
    "content": [{"type": "text", "text": "{ ...和 structuredContent 相同的內容，寫成文字... }"}],
    "structuredContent": {
      "tools": [
        {
          "name": "gateway__whoami",
          "source": "gateway",
          "title": "Who the gateway thinks you are",
          "description": "Diagnostic. Shows what the MCP gateway read from your sign-in: ...",
          "inputSchema": {"type": "object", "properties": {}, "additionalProperties": false}
        }
      ],
      "matches": 2,
      "hint": "Call one with gateway__call_tool: its name, and arguments that follow its inputSchema."
    },
    "isError": false
  }
}
```

### 呼叫找到的工具

外層是 `gateway__call_tool`，裡面才是要呼叫的工具和它的參數：

```bash
curl https://your-gateway/mcp \
  -H "Authorization: Bearer $KEYCLOAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 3, "method": "tools/call",
       "params": {"name": "gateway__call_tool",
                  "arguments": {"name": "gateway__whoami", "arguments": {}}}}'
```

### 工具回錯誤時

工具不存在、沒有權限或參數不對時，HTTP 仍然是 `200`，結果帶 `"isError": true`：

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "content": [{"type": "text", "text": "{\n  \"error\": \"unknown_tool\",\n  \"message\": \"Unknown tool. Find tools with gateway__search_tools and use the name it returns.\"\n}"}],
    "structuredContent": {
      "error": "unknown_tool",
      "message": "Unknown tool. Find tools with gateway__search_tools and use the name it returns."
    },
    "isError": true
  }
}
```

這種結果要**原樣交給模型**，不要當成程式錯誤丟掉：模型讀了會重新搜尋或修正參數。

## Python 範例

一個使用者一個物件，處理 token 過期和三種回應：

```python
import httpx

GATEWAY_MCP = "https://your-gateway/mcp"

class McpGateway:
    """One person's connection to the MCP gateway, by their Keycloak access token."""

    def __init__(self, get_token, renew_token):
        self.get_token = get_token      # returns the person's current access token
        self.renew_token = renew_token  # renews it at Keycloak; raises when the person must sign in again
        self._id = 0

    def _post(self, message):
        return httpx.post(GATEWAY_MCP, json=message, timeout=120, headers={
            "Authorization": f"Bearer {self.get_token()}",
            "Accept": "application/json",
            "MCP-Protocol-Version": "2025-11-25",
        })

    def request(self, method, params=None):
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        response = self._post(message)
        if response.status_code == 401:  # the token expired: renew it once and send again
            self.renew_token()
            response = self._post(message)
        response.raise_for_status()      # 403: this person may not use it; show them the "detail"
        answer = response.json()
        if "error" in answer:            # the message was wrong, or the gateway failed
            raise RuntimeError(answer["error"]["message"])
        return answer["result"]

    def tools(self):
        """The gateway's tools, in the shape an OpenAI-style chat request takes."""
        return [
            {"type": "function", "function": {
                "name": tool["name"], "description": tool["description"], "parameters": tool["inputSchema"],
            }}
            for tool in self.request("tools/list")["tools"]
        ]

    def call(self, name, arguments):
        """Run a tool the model asked for. The text is the tool's result for the model,
        also when it is an error: the model reads it and corrects itself."""
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        return result["content"][0]["text"]
```

### 接上模型

把 `tools()` 放進對話請求，模型要呼叫工具時用 `call()` 執行，把結果放回對話，直到模型不再呼叫工具為止。

```python
import json
from openai import OpenAI

llm = OpenAI(base_url="https://your-gateway/v1", api_key=credential)   # 見下方「模型請求用什麼憑證」
gateway = McpGateway(get_token, renew_token)

messages = [{"role": "user", "content": question}]
for _ in range(10):   # 給工具呼叫的輪數一個上限
    reply = llm.chat.completions.create(model="your-model", messages=messages, tools=gateway.tools())
    message = reply.choices[0].message
    messages.append(message)
    if not message.tool_calls:
        break
    for tool_call in message.tool_calls:
        text = gateway.call(tool_call.function.name, json.loads(tool_call.function.arguments or "{}"))
        messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": text})
```

`McpGateway` 對著 gateway 的測試環境跑過（列工具、搜尋、呼叫、過期後換新重送）；接模型的這段迴圈是 OpenAI SDK 的一般寫法，沒有對真的模型跑過。

## 模型請求用什麼憑證

工具請求一定是使用者自己的 token。模型請求有兩種做法：

| 做法 | 模型請求帶什麼 | 什麼時候用 |
|---|---|---|
| 使用者的 token | 同一張 access token，放在 API key 的位置（見 client guide 的[用短期 token 代替 key](../client-guide.zh-TW.md#用短期-token-代替-key)） | 站台有開 API token。最簡單：一種憑證，用量記在使用者帳上 |
| 應用程式的 service account | service account 的 key，加 `X-On-Behalf-Of: <使用者>`（見 client guide 的[有自己使用者的應用](../client-guide.zh-TW.md#有自己使用者的應用x-on-behalf-of)） | 站台沒開 API token。用量一樣記在使用者帳上 |

service account 的 key 不能用來呼叫 `/mcp`：那裡要的是使用者本人登入的證明。

## 為什麼工具請求不用 `X-On-Behalf-Of`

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
    K-->>W: wang 的 token（帶 llm-gateway-access scope → aud 含 llm_gateway）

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

站台開了 API token（`API_KEYCLOAK_TOKEN_ENABLED`）時有更簡單的做法：模型請求也帶 wang 的那張 token，放在 API key 的位置，gateway 一樣記在 wang 的帳上，網頁就不需要 service account。兩種做法的比較在上面的[模型請求用什麼憑證](#模型請求用什麼憑證)。

## 別人做的網頁型 client

| 哪一種 | 能不能連 |
|---|---|
| 廠商雲端上的網頁（在廠商的網站上加自訂 connector） | 通常不行：連線是從廠商的伺服器發出的，連不到公司內網的 gateway |
| 公司自己架的網頁介面 | 要看那個軟體：它必須支援 MCP 的 HTTP 連線和登入（OAuth），而且能填一個預先建立的 client id。管理員會在 Keycloak 為它建一個 client，並加進 `MCP_ALLOWED_CLIENTS` |
| Claude Desktop | 只有管理員以「第三方部署模式」派送設定時，才會從你的電腦直接連。一般的自訂 connector 是從雲端連的，連不到 |

這幾種都還沒有實際測過，要用之前先找管理員確認。

## 收到錯誤時

| 你收到的 | 原因 | 怎麼辦 |
|---|---|---|
| `401`，header 有 `WWW-Authenticate` | 沒有 token，或 token 過期、無效 | 用 refresh token 換新的再送一次；換不到就請使用者重新登入 |
| `401`，剛登入完也一樣 | token 不是發給 gateway 的 | 你的 client 沒有帶 `llm-gateway-access` scope：找 Keycloak 管理者 |
| `403` `Insufficient scope: 'read' required.` | 這個人沒有 gateway 的使用權限 | 把 `detail` 顯示給使用者；請他申請 gateway 的 `read` 角色 |
| `403` `The program that signed you in is not one this gateway accepts.` | 你的 client id 不在 `MCP_ALLOWED_CLIENTS` | 找 gateway 管理者 |
| `404` | 站台沒有開 MCP gateway | 找 gateway 管理者 |
| `200`，內容有 `error` | 訊息本身不對（方法不存在、`params` 格式錯），或 gateway 內部錯誤 | 修程式；`error.message` 說明原因 |
| `200`，`result.isError` 是 `true` | 工具回的錯誤 | 原樣交給模型 |

gateway 每一種情況怎麼回、等多久，在 [how-it-works.md](how-it-works.md#逾時與失敗處理)。
