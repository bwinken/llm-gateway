# Keycloak 的設定

[← MCP Gateway 文件](README.md)

給 Keycloak 管理者：MCP gateway 在 Keycloak 裡需要什麼、怎麼一步一步設、每一步怎麼確認設對了。gateway 這一邊的設定在 [setup.md](setup.md)。

## Keycloak 裡有什麼

全部在**同一個 realm**。各應用程式的 client 與角色不動；gateway 既有的 client `llm_gateway`（網頁登入用的那個）多開一個能力（Standard token exchange）；新增兩樣：一個給人登入的公開 client（`llm_gateway_tools`）、一個 client scope（`llm-gateway-access`）。**MCP 沒有自己的 client**（[D6](design.md#決策紀錄)）。

**誰能用 MCP，和誰能用 gateway 一致**：這個人要有 `llm_gateway` 的 `read` 角色（`admin` 也算），和 dashboard、帳號端點、`POST /auth/api-key` 同一個條件。沒有的人即使在某個應用程式有角色，也會被 403，gateway 不會替他建帳號。所以 token 1 要帶著 `llm_gateway` 的角色（放在 `resource_access.llm_gateway.roles`），`aud` 寫 `llm_gateway`。**應用程式的角色不必在 token 1 裡**：gateway 用 token exchange 向 Keycloak 問這個人在各應用程式有什麼角色（[D7](design.md#決策紀錄)）。這張 token 和網頁登入的 token 是同一種：gateway 的每個收 SSO token 的入口都收它。

```mermaid
flowchart TB
    subgraph realm["Keycloak realm（同一個）"]
        direction TB

        subgraph existing["既有"]
            lg["llm_gateway<br/>gateway 唯一的 client（機密，有密鑰）<br/>網頁登入（oauth2-proxy）<br/>新開：Standard token exchange<br/>Full scope allowed: On"]
            appa["app-a<br/>roles: viewer, editor"]
            appb["app-b<br/>roles: reader"]
            appc["app-c<br/>roles: editor"]
        end

        subgraph added["新增"]
            cli["llm_gateway_tools<br/>公開 client（沒有密鑰），PKCE<br/>給使用者電腦上的工具登入用"]
            scope["client scope: llm-gateway-access<br/>1. 把 llm_gateway 放進 aud<br/>2. 帶出 llm_gateway 的 read / admin"]
        end

        cli -->|"預設帶這個 scope"| scope
        scope -->|"aud ＋ 角色對應（read / admin）"| lg
        lg -.->|"看得到這些 client 的角色，<br/>可以為它們換 token"| appa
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
    s["client scope: llm-gateway-access"]
    subgraph m["M 個下游：各登記一次"]
        d1["app-a"]
        d2["app-b"]
        d3["app-c"]
    end
    c1 --> s
    c2 --> s
    s --> g["llm_gateway<br/>（一次）"]
    g --> d1
    g --> d2
    g --> d3
```

- 新增一種 client：建一個 client，把 `llm-gateway-access` scope 指給它。**不必碰任何下游。**
- 新增一個下游：在 gateway 的設定加一筆。應用程式的 client 與角色本來就在，**不必碰任何 client，也不必碰 `llm-gateway-access` scope。**
- 給某人某個下游的權限：在該應用程式的 client 上給他角色，和今天給網頁權限的動作一樣。
- 讓某人能用 MCP：他本來就要有 `llm_gateway` 的 `read`（能開 dashboard 的人都有），不必另外給。

### 每個 client 的設定

| Client | 類型 | 重點設定 | 為什麼 |
|---|---|---|---|
| `llm_gateway_tools` | 公開（Client authentication **Off**） | Standard flow **On**，其餘流程 Off；PKCE 方法 `S256`；Valid redirect URIs `http://localhost/callback`、`http://127.0.0.1/callback`；Consent **Off**；預設 scope 加 `llm-gateway-access` 和 `offline_access`、**拿掉 `roles`**；Full scope allowed **Off** | 裝在使用者電腦上，不能有密鑰，所以靠 PKCE，也因此不能直接用 `llm_gateway` 登入。拿掉預設的 `roles` scope，token 1 的 `aud` 才只有 `llm_gateway`（那個 scope 的 audience resolve 會把有角色的 client 都加進 `aud`，token 1 就能直接拿去打 App A，繞過 gateway） |
| `llm_gateway`（既有） | 機密（Client authentication **On**） | 登入的設定不動（它本來就是 oauth2-proxy 用的）；**Standard token exchange On**；**Full scope allowed On**（預設值）；預設 scope 保留 **`roles`** | 它是 token 1 的 audience，也是換 token 的請求者。換出來的 token 的角色是照**這個** client 的 scope 算出來的，和 token 1 帶了什麼無關：這兩個設定少一個，gateway 就看不到任何人在應用程式的角色，Keycloak 的回應和「沒有角色」一樣。密鑰就是 oauth2-proxy 用的那一把，gateway 另外放在 `KEYCLOAK_CLIENT_SECRET` |
| `llm-gateway-access`（client scope） | Default | Mapper 1：Audience → `llm_gateway`（加到 access token）；Mapper 2：User Client Role → `resource_access.${client_id}.roles`；Scope 分頁：對應 `llm_gateway` 的 `read`、`admin`，不放應用程式的角色 | 一個 scope 同時決定「token 是給 gateway 的」和「這個人能不能用 gateway」 |
| `app-a` … | 既有 | 不動。**要確認的只有一件事**：它驗證 token 時看的是 `aud` 包含自己（token 2 會符合），而不是 `azp` 等於自己（token 2 的 `azp` 是 `llm_gateway`，不會符合） | 見[未決問題 Q1](design.md#未決問題) |

## 逐步設定與驗證

**目的**：在動任何 gateway 的設定之前，確認 Keycloak 真的發得出這兩張 token，而且應用程式收。這一步錯了後面全錯，而它只需要 Keycloak 的管理介面和 `curl`。

**在哪裡做**：先用一個拋棄式的 Keycloak 26.8.2 container 走一遍（不碰正式環境），再到正式的 realm 做同樣的設定。正式的 Keycloak 版本低於 26.2 時要先升級（standard token exchange 是 26.2 才正式支援）。

### 這一步在驗證什麼

數字對應下面的通過條件。

```mermaid
sequenceDiagram
    actor Y as 你（終端機 + 瀏覽器）
    participant K as Keycloak
    participant A as App A 既有的 API

    Note over Y,K: 先在管理介面設好 llm_gateway、llm-gateway-access scope、llm_gateway_tools（步驟 1 到 5）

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

### 步驟

1. 在既有的 `llm_gateway`（網頁登入用的 client）上，把 Capability config 裡的 **Standard Token Exchange** 打開。其餘不動；它的密鑰就是 oauth2-proxy 在用的那一把（Credentials 分頁）。不必另外建 client。
2. 建 client scope `llm-gateway-access`（類型 Default）：
   - Mapper：Audience，Included Client Audience = `llm_gateway`，Add to access token On。
   - Mapper：User Client Role，Token Claim Name = `resource_access.${client_id}.roles`，Multivalued On，Add to access token On。
   - Scope 分頁：加入 `llm_gateway` 的 `read` 和 `admin`（gateway 用它判斷這個人能不能用 MCP）。應用程式的角色不用加。
3. 建 `llm_gateway_tools`：Client authentication Off，只開 Standard flow，Valid redirect URIs `http://localhost/callback` 和 `http://127.0.0.1/callback`，PKCE Method `S256`，Consent Off。Client scopes：加入 `llm-gateway-access`（Default），把內建的 `offline_access` 從 Optional 改成 **Default**（[為什麼](#多久要重新登入一次)），**移除 `roles`**。Dedicated scope 的 Full scope allowed Off。
4. 確認 `llm_gateway` 看得到應用程式的角色：Client scopes → 它的 dedicated scope → Scope → **Full scope allowed 是 On**（預設），而且 Client scopes 裡 **`roles` 是 Default**。Full scope allowed 一定要關著的站台，就得把每個應用程式的角色逐一加進 `llm_gateway` 自己的 dedicated scope。
   scope 的名稱只是給管理者看的標籤：gateway 不讀它，只看 token 的 `aud`、`azp` 和角色。叫 `llm-gateway-access` 是因為它做的事就是「帶著它的 token 可以用 gateway」，不只 MCP：同一張 token 也讀這個人的帳號端點，開了 API token 時也呼叫模型（[keycloak-setup.zh-TW.md](../keycloak-setup.zh-TW.md#11-api-token選用)）。接下游不會改到這個 scope。
5. 用 `llm_gateway_tools` 的 **Client scopes → Evaluate**，選一個測試使用者，看 Generated access token：`aud` 應該只有 `llm_gateway`（出現 `app-a` 之類的應用程式，就是 `roles` scope 沒拿掉），`resource_access` 有 `llm_gateway: ["read"]`。沒有應用程式的角色是對的。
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

7. 換 token 2（先不帶 `audience` 問一次角色，就是 gateway 決定給他看哪些下游時問的）：

   ```bash
   read -rs GATEWAY_SECRET    # 貼上 llm_gateway 的密鑰，不會顯示也不會進 shell 歷史
   exchange() {
     curl -s "$KC/protocol/openid-connect/token" \
       -d grant_type=urn:ietf:params:oauth:grant-type:token-exchange \
       -d client_id=llm_gateway --data-urlencode "client_secret=$GATEWAY_SECRET" \
       --data-urlencode "subject_token=$1" \
       -d subject_token_type=urn:ietf:params:oauth:token-type:access_token \
       -d requested_token_type=urn:ietf:params:oauth:token-type:access_token \
       ${2:+-d audience="$2"}
   }
   peek "$(exchange "$T1" | jq -r .access_token)" | jq .resource_access    # 這個人在每個應用程式的角色
   T2=$(exchange "$T1" app-a | jq -r .access_token)
   peek "$T2" | jq '{azp, aud, preferred_username, resource_access}'
   ```

8. 拿 token 2 去打 App A 既有的 API（任何一個需要登入的端點），確認它收：

   ```bash
   curl -si https://app-a.company.com/api/whoami -H "Authorization: Bearer $T2" | head -20
   ```

### 通過條件

| # | 檢查 | 預期 |
|---|---|---|
| 1 | token 1 的 `azp` / `aud` | `llm_gateway_tools` / 只有 `llm_gateway`。多出各應用程式就是 `llm_gateway_tools` 的 `roles` scope 沒拿掉：gateway 仍然收，但那張 token 可以直接拿去打應用程式，要改 |
| 2 | token 1 的 `resource_access`；不帶 `audience` 換出來的 `resource_access` | 前者的 `llm_gateway` 有 `read`（或 `admin`）；後者有這個人有角色的每個應用程式，角色正確（少了就看步驟 4） |
| 3 | token 2 的 `azp` / `aud` | `llm_gateway` / `app-a` |
| 4 | token 2 的 `resource_access` | 只有 `app-a`（沒有 `llm_gateway`：token 2 是給應用程式的，不該帶 gateway 的角色） |
| 5 | App A 收 token 2 | 200，而且認得是這個人 |
| 6 | **應該失敗**：App A 收 token 1 | 401 / 403（`aud` 不對）。如果通過，代表 App A 沒檢查 `aud`，要先修 |
| 7 | **應該失敗**：`exchange "$T1" app-b`（這個人在 app-b 沒有角色） | 400，`Requested audience not available` |
| 8 | **應該失敗**：用別的 client 拿到、`aud` 沒有 `llm_gateway` 的 token 當 subject_token（例如拿掉 `llm-gateway-access` scope 的測試 client） | 被拒：`llm_gateway` 不在它的 `aud` 裡 |
| 9 | **應該失敗**：在 Keycloak 停用這個使用者後再換一次 | 被拒 |

### 用 preflight 一次看完

上面第 1 到 4、7、8 點，gateway 主機上的 `scripts/mcp_preflight.py` 可以代勞（它只讀不寫，`MCP_GATEWAY_ENABLED` 還沒開也能跑）。把 token 1 存成檔案（不要貼在命令列上）：

```bash
umask 077; printf '%s' "$T1" > /tmp/t1.txt
uv run python scripts/mcp_preflight.py --token /tmp/t1.txt --exchange app-a --exchange app-b
rm /tmp/t1.txt
```

它逐項列出 token 1 的 `aud`、`azp`、gateway 的 `read` 角色，用 gateway 自己的檢查判斷放不放行，向 Keycloak 問這個人在各應用程式的角色，再以 `llm_gateway` 的身分向 Keycloak 換 app-a、app-b 的 token 並說明換到的內容（不顯示任何 token）。app-b 那一行應該是 `FAIL`（第 7 點：這個人在 app-b 沒有角色），其餘不該有 `FAIL`。第 5、6 點（應用程式收不收）仍要自己用 `curl` 打應用程式。

第 5 點沒過最常見的原因是應用程式檢查 `azp` 等於自己。那是[Q1](design.md#未決問題)，要和應用程式團隊談（改成檢查 `aud`），不是改 gateway。

## 多久要重新登入一次

access token 過期（預設 5 分鐘）不用重新登入：client 自己拿 refresh token 向 Keycloak 換新的。要重新登入，是因為 **refresh token 也失效了**，而它能活多久看它綁在哪一種 session 上：

| `llm_gateway_tools` 的 `offline_access` | refresh token 綁在 | 什麼時候要重新登入（Keycloak 預設值） |
|---|---|---|
| Optional（Keycloak 的預設） | 登入時的 SSO session | 閒置 30 分鐘、登入滿 10 小時，或 SSO session 被結束（登出） |
| **Default**（建議） | 另外建立的一筆 offline session | 30 天沒有續期過（每次續期重新起算），或管理者撤銷它 |

**只要在 Keycloak 設定，gateway 不用改**，`MCP_SCOPES` 也留空：

1. 確認使用者有 realm role `offline_access`（Users → 使用者 → Role mapping，要顯示繼承來的角色）。它預設包在 `default-roles-<realm>` 裡；改過預設角色的 realm，挑一個 AD 同步進來的人看。**先做這一步**：沒有這個角色的人會整個登入失敗（`Offline tokens not allowed for the user or client`），不會退回一般的 refresh token。
2. `llm_gateway_tools` → Client scopes：`offline_access` 改成 **Default**。只改這個 client，不要改 realm 的預設 scope，也不要加在 `llm_gateway` 上，不然其他應用程式和網頁登入也會產生 offline session。
3. 決定閒置多久要重新登入（不設就是 realm 的 30 天）。只改這個 client：`llm_gateway_tools` → Advanced → Advanced settings 的 **Client Offline Session Idle**，例如 7 天。要整個 realm 一起改：Realm settings → Sessions 的 Offline Session Idle。要「不管有沒有在用，滿幾天一定重新登入」，先開 realm 的 Offline Session Max Limited、設 Offline Session Max（影響所有 offline session），要更短再設 client 的 Client Offline Session Max。改了之後，已經登入的人下次續期就照新的算（實測），不必重新登入。
4. 已經登入的人重新登入一次才會換成新的：Claude Code 裡 `/mcp` → 選這個 server → Clear authentication，再登入。

設好後，登入拿到的 `refresh_expires_in` 從 1800 變成 2592000（秒），Keycloak 上這個 client 的 Sessions 會有 Offline 的 session。

**代價。** 這張 refresh token 長期放在使用者的電腦上，拿到它的人可以用那個人的身分換 access token；在瀏覽器登出也不再讓它失效。電腦遺失時，管理者要撤銷那個人的 offline session。帳號在 Keycloak 停用後，續期和 token exchange 都會被拒，和原本一樣。

**為什麼不用別的做法**

- 在 `llm_gateway_tools` 上把 client session 調長：Keycloak 不接受超過 realm 的 SSO Session 的值。
- 調長 realm 的 SSO Session Idle / Max：有效，但整個 realm 的應用程式一起變長。
- 調長 Access Token Lifespan：沒有幫助，過期的不是它。
- gateway 設 `MCP_SCOPES="openid offline_access"`，讓 client 自己要求：也有效，只影響會照登入資訊要求 scope 的 client。已經設成 Default 就不需要。要用時以**空格**分隔，寫成逗號 Keycloak 會回 `invalid_scope`。

## 每接一個下游，Keycloak 要有的東西

gateway 這邊登記一個下游只要位址和 audience；它能不能用，取決於 Keycloak 裡這五件事。前兩件是整個 gateway 做一次，後三件每個下游各一次。少了哪一件，管理頁的 *Test*（Admin → *Settings* → *MCP servers*）和 preflight 的 `--source` 會停在對應的那一步。

| # | 要有的東西 | 在哪裡設 | 少了它，測試會說 |
|---|---|---|---|
| 1 | `llm_gateway` 開了 **Standard Token Exchange**，而且 gateway 的 `.env` 有它的密鑰（`KEYCLOAK_CLIENT_SECRET`）。整個 gateway 做一次 | [步驟 1](#步驟)；[setup.md](setup.md#設定一覽) | 換 token 那一步失敗，Keycloak 的錯誤代碼原樣顯示：例如 `invalid_client`（密鑰或 client 不對），或說明裡有 not enabled / not allowed（沒開） |
| 2 | `llm_gateway` 看得到應用程式的角色：**Full scope allowed On**，而且 `roles` 是它的預設 scope。整個 gateway 做一次 | [步驟 4](#步驟) | 「你的角色」那一步說你沒有角色，但你在 Keycloak 上明明有。preflight 的 clients 那一段也會指出來 |
| 3 | 應用程式在**同一個 realm** 有自己的 client（登記表的 `audience` 就是它的 client id），上面至少有一個 client role | 通常已經有：就是它的網頁在用的那個 client | 「你的角色」那一步說沒有角色；`--exchange` 會說 `Audience not found`（沒有這個 client） |
| 4 | **人**有這個應用程式的 client role | 該應用程式的 client → Roles，或經由群組。和給網頁權限是同一個動作 | 「你的角色」那一步說沒有角色（真的沒有）；從 client 看不到這個來源 |
| 5 | 應用程式驗證 token 時看 **`aud` 包含自己**，不是 `azp` 等於自己（token 2 的 `azp` 是 `llm_gateway`） | 應用程式自己的程式（[Q1](design.md#未決問題)） | 工具清單那一步失敗：下游回 401 |

登記表的 `roles` 留空時，應用程式的任何一個角色都算；填了就只認那幾個。這是 gateway 這邊的收斂，Keycloak 不用跟著改。

管理頁的 *Test* 用的是**管理者自己網頁登入的那張 token**（`azp` 是 `llm_gateway`，請求者就是這張 token 發給的那個 client；Keycloak 26.8.2 這樣可以換）。MCP client 用的 token 是 `llm_gateway_tools` 要來的。兩種 token 問出來的角色一樣，因為角色是照 `llm_gateway` 的 scope 算的；差別只在 token 1 自己的 `aud`，所以第一個下游建議兩種都測：頁面上按 *Test*，再用 `llm_gateway_tools` 拿一張 token 跑 `--source`。

## 之後要加東西時

| 要做的事 | 在 Keycloak 做什麼 | 在 gateway 做什麼 |
|---|---|---|
| 讓某個人能用 MCP | 他有 `llm_gateway` 的 `read` 角色就可以（能開 dashboard 的人都有） | 無 |
| 讓某個人用得到某個應用程式的工具 | 在該應用程式的 client 上給他角色，和給網頁權限的動作一樣 | 無 |
| 多一種裝在使用者電腦上的工具 | 通常不用：共用 `llm_gateway_tools` | 無 |
| 多一個網頁型的 client（例如公司自己的聊天網頁） | 把 `llm-gateway-access` scope 指給它的 client（Default），拿掉它的 `roles` scope，Full scope allowed Off | 把它的 client id 加進 `MCP_ALLOWED_CLIENTS`（[setup.md](setup.md#設定一覽)） |
| 多一個下游 | 通常不用動：確認[上面那張表](#每接一個下游keycloak-要有的東西)的第 3 到 5 點 | 在登記表加一筆（管理頁的 *MCP servers* 卡片，或改檔案），按 *Test* 或用 preflight 的 `--source` 檢查（[downstream.md](downstream.md#接一個下游的步驟)） |

## Keycloak 方面要注意的設定

讀 26.8.2 的文件與原始碼整理的；標「實測」的在拋棄式的 26.8.2 上試過（用密碼登入取得 token 1，不是瀏覽器）。照上面的步驟在自己的 realm 逐項確認。

- 實驗功能 `resource-indicators`、`cimd` **保持關閉**；不要套用 `oauth-2-1-for-public-client` 這個 client policy profile（它會強制 DPoP、拒絕 `localhost` 轉址）。
- Standard token exchange 自 26.2 起正式支援；請求者必須是機密 client，而且必須在 subject token 的 `aud` 裡。
- 使用者在目標應用程式沒有角色時，交換回 400（`invalid_request`，`Requested audience not available`）；沒有這個 client 是 `invalid_client`，`Audience not found`（實測）。
- 換出來的 token 的角色照請求者（`llm_gateway`）的 scope 和使用者**當下**的角色算，和 subject token 帶了什麼無關；群組給的角色也算（實測）。
- 不帶 `audience` 時，換到的 token 帶著這個人在每個應用程式的角色，`aud` 也是那些應用程式全部（實測）。gateway 用它一次問完角色，讀完就丟，不快取也不送出去。一次帶好幾個 `audience` 不行：有一個沒角色，整個就是 400（實測）。
- 不帶 `audience` 換到的 token 還會有 Keycloak 內建的 `account` client 的角色（每個人預設都有）。gateway 判斷下游時只看登記的 `audience`，`whoami` 與 preflight 顯示時略過它（實測）。
- 使用者登出後，舊的 token 1 換不到東西：400 `Invalid token`（實測）。
- `offline_access` 是 `llm_gateway_tools` 的 Default scope 時，登入沒有要求任何 scope 也會拿到 offline 的 refresh token；SSO session 結束後仍能續期，換來的 token 1 的 `aud` 仍只有 `llm_gateway`，也照樣能換 token 2（實測，瀏覽器登入流程）。
- 撤銷 token 1 不會連帶撤銷已換出的 token 2，所以 token 2 的期限要短（它不超過 token 1 的到期時間）。
