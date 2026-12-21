# Keycloak 設定：一步一步

[English](keycloak-setup.md)

這份文件帶你把 gateway 接上 Keycloak，從 Keycloak 管理介面的第一個按鈕到登入正式上線那天（下面說的「切換」：把 oauth2-proxy 和 gateway 都指到 realm 的那一天）。Keycloak 是 gateway 唯一的 SSO。做完之後：

- 網頁（dashboard、admin）用 Keycloak 登入；
- gateway 每小時向 Keycloak 查詢離職與調職的人。

API 使用者完全不受影響：他們用的是 API key，帳號、key、額度、用量都不變。

> 管理介面的選單名稱以 Keycloak 19 之後的新版介面為準，各版本的字樣可能略有不同。這份文件沒有在你們的 Keycloak 上實際操作過，所以每做完一段就跑一次 preflight（第 7 步），由它告訴你對不對。

## 先看整體

要在 Keycloak 建**兩個 client**，用途不同，不要共用：

| Client | 用途 | 誰拿它的 secret | 權限 |
|---|---|---|---|
| `llm_gateway` | 人的登入 | oauth2-proxy（`deploy/.env`） | 它的 client role：`read`、`admin`（或你在第 3 步列出的名稱） |
| `llm-gateway-directory` | 讀 realm 的使用者：誰被停用、誰換部門、preflight | gateway（`.env`） | 唯讀：`view-users`、`view-clients`、`view-realm` |

**建議的順序**：Keycloak 端一次設定好（第 1 ~ 6 步），preflight 全部通過後，再分兩次上線。

1. 先開離職檢查（第 8 步）。它不動登入，沒有人會察覺，而且會用真實資料驗證連線與帳號名稱。
2. 再切換登入（第 9 步）。原本用別的 SSO 登入的站（第 10 步），這一步所有人要重新登入一次。

如果 preflight 沒有任何 FAIL，兩步同一天做也可以；分開做只是讓切換當天少一個變數。

## 1. 事前確認

動手前先確定這四件事，後面的步驟都用得到：

| 要確認的 | 為什麼 |
|---|---|
| Realm 的 URL：`https://<keycloak>/realms/<realm>` | 所有設定都以它為準，必須跟 token 裡的 `iss` 一字不差 |
| Keycloak 上的 **username** 跟 gateway 的帳號名稱相同 | 帳號靠 username 對應。不同的話，那個人登入會進到一個新的空帳號 |
| 離職的人在 Keycloak 是被**停用**（Enabled 關閉），不是被刪除 | 離職檢查只認「已停用」 |
| Keycloak 的憑證是誰簽的（公開 CA，還是公司內部 CA） | 內部 CA 要另外給 gateway 和 oauth2-proxy 一份 CA 憑證 |

Keycloak 會把 username 轉成小寫。先在 gateway 的資料庫查有沒有大寫的帳號：

```sql
SELECT username FROM users WHERE username <> lower(username) AND NOT is_service_account;
```

有的話切換前要先改成小寫（preflight 也會列出來）。

## 2. 建立登入用的 client

*Clients* → *Create client*

| 頁面 | 欄位 | 值 |
|---|---|---|
| General settings | Client type | `OpenID Connect` |
| | Client ID | `llm_gateway` |
| Capability config | Client authentication | **On** |
| | Authorization | Off |
| | Standard flow | **勾選** |
| | Direct access grants | **取消勾選** |
| | 其他 flow | 都不勾 |
| Login settings | Valid redirect URIs | `https://<gateway 的網域>/oauth2/callback` |
| | Web origins | 留空 |

存檔後到 *Credentials* 分頁，複製 **Client secret**。這是切換當天要填進 `deploy/.env` 的 `OAUTH2_CLIENT_SECRET`。

- Redirect URI 寫完整的那一個網址，不要用 `*`：萬用字元會讓別的網站也能接到登入結果。
- Direct access grants 關閉：它讓程式可以拿使用者的密碼換 token，gateway 用不到。

## 3. 建立兩個 client role

*Clients* → `llm_gateway` → *Roles* 分頁 → *Create role*，建兩個：

| Role name | 意義 | Description（建議填） |
|---|---|---|
| `read` | 可以登入 dashboard、用終端工具換取自己的 API key | `LLM Gateway: sign in to the dashboard` |
| `admin` | 可以開啟 admin 頁面 | `LLM Gateway: administer accounts, limits and models` |

沒有另外設定的話，gateway 讀的就是這兩個名稱。要用別的名稱、同一個權限要認好幾個名稱，或是要給子公司的人一個自己的角色：見下面的〈換角色名稱〉。

### 角色名稱要不要取得正式一點？

不用，而且不建議改：

- 它們是 **client role**，在 Keycloak 裡的全名本來就是 `llm_gateway` / `read`，不會跟別的系統的角色混淆。Realm role 才需要靠命名來區分。
- gateway 刻意**不讀 realm role**：realm 層級叫 `admin` 的角色是別的系統的權限，不能因此打開 gateway 的 admin 頁面。

該做得正式的是**怎麼指派**，不是名稱：

| 建議 | 做法 |
|---|---|
| 用群組指派，不要逐人指派 | 建 `llm-gateway-users`、`llm-gateway-admins` 兩個群組，把 role 掛在群組上 |
| admin 群組要小，而且有名有姓 | 兩到三個人。admin 可以看到任何人的 API key、改任何人的額度 |
| 每個 role 和群組都填 Description | 之後做存取審查時，看得出這個權限是什麼 |
| 異動走申請流程 | 誰加入 admin 群組，在 Keycloak 的 Admin events 會留紀錄（Realm settings → Events 要開啟） |

如果公司的 Keycloak 有強制的角色命名規則（例如一定要有前綴），不必遷就，把你的名稱寫進 gateway 的設定就好：見下一節。

### 換角色名稱、子公司的人、過渡期

`llm_gateway` 的哪些角色讓誰進來，是 gateway `.env` 裡的三份清單，各是用逗號分隔的角色名稱，寫法要和 Keycloak 裡一樣（大小寫有別）：

| 設定 | 預設 | 有其中任何一個角色的人 |
|---|---|---|
| `KEYCLOAK_ADMIN_ROLES` | `admin` | 可以開啟 admin 頁面 |
| `KEYCLOAK_USER_ROLES` | `read` | 可以使用 gateway：**主公司**的人 |
| `KEYCLOAK_SUBSIDIARY_ROLES` | （無） | 可以使用 gateway：**子公司**的人 |

兩種使用者目前的權限完全一樣。差別只在紀錄：這個人是哪一種，會在登入時寫在他的 gateway 帳號上，管理員看得到（Users 表格裡的 *Subsidiary* 標記，以及 *Parent company* / *Subsidiary* / *not known yet* 三個篩選）。所以可以現在就先把子公司的人掛上自己的角色，之後要區別對待時資料已經在了。

```bash
KEYCLOAK_ADMIN_ROLES=admin
KEYCLOAK_USER_ROLES=read,user-parent
KEYCLOAK_SUBSIDIARY_ROLES=user-subsidiary
```

要知道的規則：

- **清單裡任何一個角色都算數。** 清單留空等於預設值，不會變成「沒有人」。
- 同時有兩份使用者清單裡的角色的人，算**子公司**。下面的改名流程就是靠這一點：子公司的人在拿到 `user-subsidiary` 的時候，手上還有舊的 `read`。
- 同一個角色同時寫在 admin 清單**和**使用者清單裡，**不會**被當成 admin（打錯字不能讓所有人變成管理員）。gateway 啟動時會在 log 寫出來，preflight 會標成 `FAIL`。
- admin 不需要另外有使用者角色。只有 admin 角色的人，會顯示成 *not known yet*。
- 這些設定在啟動時讀取：改了要**重啟**。

**換角色名稱而不把任何人擋在外面**（以 `read` → `user-parent`，並新增 `user-subsidiary` 為例）：

1. 在 Keycloak 的 *Clients* → `llm_gateway` → *Roles* 建立新的 client role。舊的先留著。
2. 在 `.env` 把新舊名稱都列上（如上面的範例）並重啟。從這一刻起兩個名稱都有效。跑 preflight：`client roles` 會說清單裡哪些角色存在，`who has <role>` 會說每個角色有誰。
3. 在 Keycloak 把新角色掛到群組上（或預設角色）：子公司的群組掛 `user-subsidiary`，其他人掛 `user-parent`。這段期間沒有人會失去權限，因為舊角色還算數。
4. 等 preflight 顯示已經沒有人只靠舊角色進來，再把舊角色從群組拿掉，然後從 `.env` 拿掉（重啟），最後在 Keycloak 刪除。順序不能反：`.env` 先拿掉名稱、而還有人只有那個角色的話，他們會被擋下（403）。

已經發出的 token 帶的是發出當時的角色，會在 realm 的 *Access Token Lifespan*（預設 5 分鐘）內被新的取代。

在 Keycloak **直接改角色的名稱**（編輯 role 的 name）也可以，這時所有持有的人會同時換成新名稱：請**先**在 `.env` 把新舊名稱都列上並重啟，再去改名，token 一開始帶新名稱 gateway 就認得。

### 把角色掛到群組上

*Groups* → *Create group* → `llm-gateway-admins` → 進入群組 → *Role mapping* → *Assign role* → 篩選改成 *Filter by clients* → 搜尋 `llm_gateway` → 勾 `admin` → *Assign*。再到 *Members* 加入管理員。

`read` 有兩種給法，擇一：

| 給誰 | 做法 |
|---|---|
| **只給申請的人** | 建群組 `llm-gateway-users`，掛上 `read`，把人加進去 |
| **全公司** | *Realm settings* → *User registration* → *Default roles* → *Assign role* → *Filter by clients* → `llm_gateway` 的 `read`。realm 裡每個人就都有 |

給全公司的話，任何人第一次登入就會自動在 gateway 建立帳號（用預設的每日額度）。請先確認這是你要的。

admin 的人**也要有 `read`**嗎？不用：gateway 裡 `admin` 包含 `read`。

## 4. 把部門放進 token（選用，建議做）

gateway 用部門代碼（`org_code`）決定 IP allowlist 的部門規則，以及 service account 的擁有者是否還在該部門。登入時從 token 讀取。

*Clients* → `llm_gateway` → *Client scopes* 分頁 → 點 `llm_gateway-dedicated` → *Add mapper* → *By configuration* → *User Attribute*

| 欄位 | 值 |
|---|---|
| Name | `org code` |
| User Attribute | Keycloak 使用者身上存放部門代碼的欄位名稱 |
| Token Claim Name | `org_code` |
| Claim JSON Type | `String` |
| Add to access token | **On** |
| Add to ID token / userinfo | Off |

不確定欄位叫什麼？先跳過，第 7 步的 preflight 做完後執行 `uv run python scripts/offboarding_check.py --everyone`，它會列出使用者身上有哪些欄位。

欄位的值必須跟現在 gateway 上看到的部門代碼是同一種格式（Users 表格上的那種），不然每個人登入後部門都會被改掉。

## 5. Realm 的兩個開關

*Realm settings* → *Login* 分頁：

| 設定 | 值 | 原因 |
|---|---|---|
| User registration | **Off** | 能自己註冊就能自己選 username |
| Edit username | **Off** | 能改 username 的人，可以把自己改成別人的帳號名稱，登入後就拿到那個人的 API key |

*Realm settings* → *Tokens* 分頁，記下 **Access Token Lifespan**（預設 5 分鐘）。切換時 oauth2-proxy 的更新間隔要比它短。

如果 realm 的使用者是從 AD / LDAP 同步來的，這兩項通常已經是關的。

## 6. 建立檢查用的 client

*Clients* → *Create client*

| 頁面 | 欄位 | 值 |
|---|---|---|
| General settings | Client ID | `llm-gateway-directory` |
| | Description | `LLM Gateway, read-only: who left, who changed department, and the preflight`（離職、調職、preflight） |
| Capability config | Client authentication | **On** |
| | Service accounts roles | **勾選** |
| | Standard flow、Direct access grants | **都取消勾選** |

存檔後：

1. *Credentials* 分頁 → 複製 Client secret。
2. *Service accounts roles* 分頁 → *Assign role* → 選 client roles（對話框裡的 *Filter by clients*；較新的介面 *Assign role* 本身是選單，選 *Client roles*）→ 搜尋**角色名稱** `view-users`（搜尋框找不到 client 的名稱；結果那一列會標示它屬於 `realm-management`，在 `master` realm 操作的話是 `master-realm`），勾選：

| Role | 用途 | 什麼時候可以拿掉 |
|---|---|---|
| `view-users` | 讀使用者清單（誰被停用、部門） | 一直要留 |
| `view-clients` | preflight 檢查登入 client 的設定 | 切換完成後 |
| `view-realm` | preflight 檢查 token 效期與 realm 開關 | 切換完成後 |

這三個都是唯讀，改不了任何東西。後兩個沒給的話，preflight 會把那幾項標成 `skip`，不會當成通過。

**之前用舊名稱 `llm-gateway-offboarding` 建好的 client** 可以直接改名：*Clients* → 點進去 → *Settings* → 把 *Client ID* 改成 `llm-gateway-directory`，順便更新 *Description* → *Save*。secret 和角色都不會變。接著在 gateway 的 `.env` 設 `OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory` 並重啟；兩個步驟之間，每小時的檢查最多失敗一次（admin 頁面會顯示），不會改動任何東西。設定名稱維持 `OFFBOARDING_KEYCLOAK_*` 不變。

3. **Keycloak 26.8 以上：** client 的 *Client scopes* 分頁 → *Add client scope* → 勾 `kc-admin-api` → *Add* → 選 **Default**。從這個版本起，Admin API 只接受「發給 Admin API」的 token；升級時 Keycloak 只幫自己的 client（`admin-cli`、`security-admin-console`）加上這個 scope，自己建的 client 不會有。沒加的話 client 登入成功，讀使用者清單卻回 **HTTP 401**，角色給再多也一樣（少角色是 403）。在 26.8.2 上遇過；較舊的 Keycloak 沒有這個 scope，這一步不用做。

## 7. 填入設定，跑 preflight

在 gateway 主機的 `.env` 加上：

```bash
# 登入（沒有 realm 網址的話 gateway 不會啟動）
KEYCLOAK_ISSUER_URL=https://<keycloak>/realms/<realm>
KEYCLOAK_CLIENT_ID=llm_gateway

# 離職與調職檢查
OFFBOARDING_KEYCLOAK_URL=https://<keycloak>/realms/<realm>
OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory
OFFBOARDING_KEYCLOAK_CLIENT_SECRET=<第 6 步的 secret>
```

然後執行（只讀，不會改任何東西，也不用重啟）：

```bash
uv run python scripts/keycloak_preflight.py
```

它會逐項檢查並告訴你怎麼修：

| 區塊 | 檢查什麼 |
|---|---|
| Settings | 設定有沒有填、格式對不對 |
| Keycloak's certificate | 這台主機信不信任 Keycloak 的憑證；不信任的話是哪個 CA 簽的 |
| The realm | realm 自稱的 issuer 跟設定是否一字不差；簽章金鑰讀不讀得到 |
| oauth2-proxy | 切換當天 `deploy/.env` 要改成什麼 |
| Accounts | 哪些帳號有大寫、哪些在 Keycloak 找不到、哪些已被停用 |
| The sign-in client | client 的設定、redirect URI、兩個 role、誰有 admin、部門 mapper |
| A real token | 見下方 |

每一行的狀態：`ok` 通過；`FAIL` 一定要修；`WARN` 請看一下；`todo` 是切換當天要做的事；`skip` 是沒辦法檢查（會說原因），**不代表通過**。

### 簽章金鑰（JWKS）要設定嗎？

不用。每個 realm 都會自動把簽章用的公鑰公開在 `<realm URL>/protocol/openid-connect/certs`，gateway 自己去讀，金鑰輪替時也會自己更新。沒有金鑰檔要複製。

唯一要設定的情況：gateway 連 Keycloak 用的位址，跟 token 裡 `iss` 的位址不一樣（例如對外是 `login.company.com`，gateway 只能走內部位址）。這時 `KEYCLOAK_ISSUER_URL` 填 token 裡的那個，另外設 `KEYCLOAK_JWKS_URL` 指向 gateway 連得到的位址。preflight 的 *The realm* 區塊會告訴你需不需要。

### 憑證是內部 CA 簽的

preflight 會顯示類似這樣：

```
[ FAIL ] TLS to keycloak.company.com:443: not trusted (unable to get local issuer certificate): ...
         → This host does not trust that CA. Save the certificate of CN=Company Root CA as a PEM file ...
```

處理方式：

1. 向管理 CA 的人要那張 CA 憑證（PEM 格式）。如果拿到的是 `.cer` / `.der`：`openssl x509 -inform der -in ca.cer -out ca.pem`。
2. 放到 gateway 主機，例如 `/etc/ssl/company-ca.pem`，在 `.env` 設定 `KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem`。離職檢查會沿用同一個檔案。
3. 再跑一次 preflight。它會檢查這個檔案：是不是 PEM、裡面是不是 CA、有沒有過期、有沒有不小心放了私鑰，以及用它能不能驗證 Keycloak。

拿不到 CA 憑證時，可以先把伺服器送出的 CA 存下來：

```bash
uv run python scripts/keycloak_preflight.py --save-ca keycloak-ca.pem
```

這份憑證**沒有經過驗證**。指令會印出每張的 SHA-256，一定要跟管理 CA 的人核對過才能使用。

兩種常見的狀況：

- **「the CA is trusted, but a certificate in the chain is refused」**：CA 是對的，但憑證本身不符合 RFC 5280（常見的是缺少 key identifier）。Python 3.13 之後預設會拒絕，gateway 也一樣。要請 CA 重新簽發憑證，換 CA 檔沒有用。
- **「None of them is a CA」**：你給的是伺服器自己的憑證，不是簽它的 CA。現在能用，但伺服器憑證一換新就會失效。

### 用一個真人的 token 做最後確認

設定對不對，最準的是拿一個真人的 access token 給 gateway 自己的檢查程式看。

不用登入就能做的版本：*Clients* → `llm_gateway` → *Client scopes* 分頁 → *Evaluate* → 選一個使用者 → *Generated access token*，把顯示的 JSON 存成檔案：

```bash
uv run python scripts/keycloak_preflight.py --token payload.json
```

它會告訴你這個人登入後會是哪個帳號、是不是 admin、部門是什麼、gateway 上有沒有這個帳號。請至少試一個一般使用者和一個 admin。

如果手上有真正簽過章的 access token，同樣用 `--token` 給它，還會多驗證簽章與效期（token 只有幾分鐘，拿到就要馬上跑）。token 請放在檔案或用 `--token -` 從 stdin 給，不要打在指令列上。

## 8. 開啟離職與調職檢查

preflight 的 *Accounts* 區塊沒問題後，在 `.env` 加上並重啟 gateway：

```bash
OFFBOARDING_MODE=monitor
# OFFBOARDING_KEYCLOAK_ORG_ATTR=<部門欄位>    # 要順便更新換部門的人才設
```

之後 admin 頁面的 *Needs attention* 會列出「登入已停用、帳號還有效」的人，由你手動停用。名單準確一段時間後再改成 `enforce`。細節見 [deploy/README.zh-TW.md](../deploy/README.zh-TW.md#離職者的帳號)。

這一步跟登入無關，可以比切換早很多天做。

## 9. 切換登入

事前：

- [ ] preflight 沒有 `FAIL`，`skip` 的項目都看過原因
- [ ] 用 `--token` 試過一個一般使用者和一個 admin
- [ ] *Accounts* 區塊列出的大寫帳號、Keycloak 找不到的帳號都處理完
- [ ] 至少一個你自己能登入的帳號有 `admin`
- [ ] 通知使用者：切換後要重新登入一次；API key 不受影響
- [ ] 有人在用終端工具登入（`POST /auth/api-key`）的話，工具要同時改成向 Keycloak 取得 token

**(1) oauth2-proxy：`deploy/.env`**

```bash
OIDC_ISSUER_URL=https://<keycloak>/realms/<realm>
OAUTH2_CLIENT_ID=llm_gateway
OAUTH2_CLIENT_SECRET=<第 2 步的 secret>
# 要比 Access Token Lifespan 短，不然第一個 token 過期後網頁全部變成 401
OAUTH2_COOKIE_REFRESH=4m
# 登出時一併結束 Keycloak 的登入（{id_token} 照寫：oauth2-proxy 會自己填入）
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://<keycloak>/realms/<realm>/protocol/openid-connect/logout?id_token_hint={id_token}
```

最後一行的原因：*Logout*（`/oauth2/sign_out`）刪掉的是 oauth2-proxy 的 cookie，在 gateway 的網域上。Keycloak 自己的登入是 Keycloak 網域上的 cookie，gateway 碰不到，所以下一頁會被送去 Keycloak，不用輸密碼又直接登回來：看起來像按了 Logout 沒反應。加了這行，oauth2-proxy 刪 cookie 時也會從伺服器端帶著這個 session 的 ID token 呼叫 Keycloak 的登出端點，由 Keycloak 結束它的登入（這個瀏覽器裡經由它登入的其他系統也一起登出）。它信任 Keycloak 憑證的方式和登入相同（下面的 CA）。Keycloak 主控台不用另外設定。preflight 會給出你這個 realm 的那一行（*oauth2-proxy* → *Logout*）。

Keycloak 是內部 CA 的話，oauth2-proxy 也要拿到那張 CA 憑證。它的容器只認公開的 CA，**看不到這台主機的信任清單**，所以就算主機已經信任公司的 CA，容器還是不認得。沒給的話 oauth2-proxy 會起不來（`docker logs llm-gateway-oauth2-proxy` 顯示 `x509: certificate signed by unknown authority`），所有網頁都回 500。在 `deploy/.env` 填主機上 CA 憑證（PEM）的絕對路徑：

```bash
OAUTH2_PROXY_PROVIDER_CA_FILES=/etc/ssl/company-ca.pem
```

`deploy/docker-compose.yml` 會把這個檔案掛進容器的同一個路徑，並把變數傳進去。檔案要讓其他使用者讀得到（`chmod 644`），因為容器不是用 root 跑的。主機本身已經信任這個 CA 的話，可以直接用主機的 CA 總表（Debian / Ubuntu 是 `/etc/ssl/certs/ca-certificates.crt`，RHEL 是 `/etc/pki/tls/certs/ca-bundle.crt`）。不用時把整行拿掉，不要留空值。

preflight 會事先告訴你需不需要（*oauth2-proxy* → *Keycloak's CA*），也會實際用你給的檔案試一次。

**nginx：兩個 `/oauth2` 的 location 要加大緩衝區。** Keycloak 的 session 一個 cookie 放不下（oauth2-proxy 的 log 會有 *Multiple cookies are required for this session as it exceeds the 4kb cookie limit*），nginx 預設的緩衝區裝不下。在網站設定檔的 `location /oauth2/` 和 `location = /oauth2/auth` **兩個都**加上（範例檔已經有）：

```nginx
        proxy_buffer_size       16k;
        proxy_buffers           8 16k;
        proxy_busy_buffers_size 32k;
```

同一個網站設定檔的 `server` 區塊（有 `listen 443` 的那個）也要讓請求帶得回這些 cookie（預設每行 header 上限 8k，瀏覽器會把它們放在同一行 `Cookie` 送來；沒加的話 nginx 回 `400 Request Header Or Cookie Too Large`）：

```nginx
    large_client_header_buffers 4 32k;
```

然後 `sudo nginx -t`、`sudo systemctl reload nginx`。沒加緩衝區的話，在 Keycloak 登入本身會成功，但回來時瀏覽器會從 `/oauth2/callback` 拿到 502（error log：`upstream sent too big header`），cookie 沒設成功，下一個請求又被要求登入。只加第一個的話，登入會成功，之後每一頁都是 500。

**(2) gateway：`.env`**

不用再加東西：第 7 步的 `KEYCLOAK_ISSUER_URL` 和 `KEYCLOAK_CLIENT_ID` 就是 gateway 這一半，要和 (1) 指向同一個 realm、同一個 client。原本用 AuthCenter 登入的站，這裡有幾行要刪：見第 10 步。

**(3) 兩邊一起套用**（中間這幾秒網頁會回 401）

```bash
docker compose -f deploy/docker-compose.yml up -d    # 用容器跑 gateway 的主機：bash deploy/migration/compose.sh up -d
bash deploy/rolling-restart.sh
```

**(4) 驗證**

- [ ] 用自己的帳號登入 dashboard：是原本的帳號，API key 沒變
- [ ] 有 `admin` 的帳號打得開 `/admin`；沒有的回 403
- [ ] 等超過 Access Token Lifespan（預設 5 分鐘）再重新整理一次，還是登入狀態
- [ ] 按 *Logout*，再打開 dashboard：Keycloak 要求輸入密碼
- [ ] 一個 API 請求照常成功（API key 不受影響）
- [ ] 再跑一次 `scripts/keycloak_preflight.py`：沒有 `FAIL`，oauth2-proxy 區塊全部 `ok`

常見錯誤與處理在 [deploy/README.zh-TW.md](../deploy/README.zh-TW.md#用-keycloak-登入) 的最後。

切換完成後，可以把第 6 步的 `view-clients`、`view-realm` 從檢查用 client 拿掉。

## 10. 從還在用 AuthCenter 登入的版本升級

AuthCenter 那一套 token 檢查已經不在 gateway 裡，也沒有設定可以把它開回來。還在跑那種版本的站，第 1 ~ 8 步都可以先在舊版上做完，任何人都不受影響。切換當天：

1. 把 gateway 的程式更新到這個版本（和平常更新一樣先 `alembic upgrade head`）。
2. 從 `.env` 刪掉 `SSO_PROVIDER`、`AUTH_BASE_URL`、`AUTH_CENTER_APP_ID`、`AUTH_CENTER_PUBLIC_KEY_PATH`。`SSO_PROVIDER` 還寫著別的提供者時 gateway 不會啟動，preflight 也會 `FAIL`（不設或 `keycloak` 都可以）；三個 `AUTH_*` 不再讀取（啟動時一行警告），`keys/public.pem` 也一樣。
3. 做第 9 步：改 oauth2-proxy 的 `deploy/.env`，再兩邊一起套用。

帳號、key、用量都不會因為切換而改變：帳號靠 username 對回來。離職檢查不受影響，繼續開著。

## 11. API token（選用）

不屬於切換登入的一部分，前面的步驟也不依賴它。它讓程式可以**在放 API key 的位置改送 Keycloak 的短期 access token**，用在模型 API（`/v1/*`、`/azure/v1/*`、`/aws/v1/*`）。API key 照常可用。前提是登入已經切到 Keycloak（第 9 步）。

**Keycloak 不需要新增任何東西。** 這張 token 就是 gateway 自己的：第 2 步那個登入用 client `llm_gateway` 的 access token，而且這個人有第 3 步的 `read` 角色。gateway 驗它的方式和驗網頁登入完全一樣。沒有第二個 client，沒有要設定的 audience，也沒有 client scope。

請求算在這個人自己的帳號上，和用 key 完全一樣：同樣的每日額度、雲端權限、IP 白名單和帳單。不同的只有憑證：它幾分鐘後自己過期，由程式向 Keycloak 更新。

1. **打開**：在 `.env` 加上下面這行並重啟 gateway。只有這一個設定：

   ```bash
   API_KEYCLOAK_TOKEN_ENABLED=true
   ```

   啟動時 log 會寫 `API tokens: accepted on the model API | client=llm_gateway`，或寫出為什麼不收。nginx 不用改：token 走的是 key 原本的路。
2. **試一次**：用測試帳號真正簽過的 access token（第 7 步 *Evaluate* 顯示的 JSON 不算：它沒有簽章）：

   ```bash
   curl https://<gateway>/v1/models -H "Authorization: Bearer $ACCESS_TOKEN"
   ```

   `200` 並回傳這個人的模型。`401`：過期、不是 access token，或不是發給 `llm_gateway` 的。`403`：訊息會說是哪一種：沒有 `read` 角色、帳號被停用、位址不在 IP 白名單內，或是別的網站的網頁送來的寫入請求。

**程式怎麼拿到這張 token。** gateway 收的就是登入會收的那一種：access token（不是 ID token），發給 `llm_gateway`（`azp`）或 `aud` 裡有 `llm_gateway`，而且 `resource_access.llm_gateway.roles` 裡有 `read`。現在拿 token 去 `POST /auth/api-key` 換 key 的程式，手上已經有這張 token，可以直接送到模型 API。誰拿得到，要看第 2 步那個 client 的設定：

| 誰 | 怎麼拿 |
|---|---|
| 從 gateway 同一個網域提供的網頁 | 不用做任何事：人已經登入，proxy 會把 session cookie 換成 token（nginx 範例的 `location /dashboard/v1/`） |
| 能保管 client secret 的伺服器端程式 | 直接用 `llm_gateway` 讓人登入：把它的 callback 加進 *Valid redirect URIs*，或在 client 上勾選 *OAuth 2.0 Device Authorization Grant* |
| 裝在使用者電腦上的工具 | 沒辦法保管 secret，而 `llm_gateway` 開了 client authentication。它要用現在呼叫 `POST /auth/api-key` 的那種方式取得；別的 client 發的 token，只有 `aud` 裡有 `llm_gateway` 而且帶著它的角色時才收。gateway 給這類工具登入用的公開 client（`llm_gateway_tools`：沒有密鑰，靠 PKCE；建立步驟見 [mcp-gateway/keycloak.md](mcp-gateway/keycloak.md#逐步設定與驗證) 的第 2、3、5 步：client scope `llm-gateway-access` 和這個 client；只為了 API token 的話，不必開 token exchange，scope 裡也不必放其他應用程式的角色）就是這樣設的，Claude Code 這類 MCP client 也是用它登入：MCP gateway 沒有自己的 client，它收的就是這張 token |

要知道的事：

- 瀏覽器的 session 就是這樣的一張 token。開了這個功能、又啟用 `location /dashboard/v1/` 那段時，gateway 同網域的網頁可以替登入中的人呼叫模型，算在他的額度上。別的網站的網頁送來的寫入請求會被拒絕（403）；用 API key 的請求不會被問這件事。
- 在模型 API 上，token 的待遇和 key 一樣：IP 白名單照樣適用，帳號被停用就拒絕，不管 token 帶什麼角色。在帳號端點（`/v1/me` 等）上，同一張 token 本來就是登入，現在也還是，照 dashboard 的規則；那裡沒有任何改變。
- token 的有效時間是 realm 的 *Access Token Lifespan*（預設 5 分鐘；client 的 *Advanced* 頁可以另外設）。gateway 用 realm 的簽章金鑰離線驗證，不會每次去問 Keycloak，所以人在 Keycloak 被停用後，已發出的 token 在過期前仍然有效。在 gateway 停用帳號則立刻生效。
- 已經在串流的請求不會因為 token 過期被切斷：token 只在請求開始時檢查。
- 這是給人用的。client-credentials token 沒有指向任何人，什麼都開不了；程式繼續用它的 service account 的 API key。
- 要關掉就拿掉 `API_KEYCLOAK_TOKEN_ENABLED` 並重啟。不論開關，key 都不受影響。

## 12. 應用程式指名的使用者（選用）

給「代替使用者送請求」的 service account 用（`X-On-Behalf-Of`，見 [architecture.md](architecture.md#acting-for-a-user-x-on-behalf-of)）。這類應用程式每個請求都會指名是替誰送的，而 gateway 會拒絕它沒有帳號的名字。帳號是在本人第一次登入時建立的，所以從沒開過 dashboard 的人，透過應用程式會拿到 403。

打開這個功能後，gateway 遇到沒有帳號的名字會去問 AD 偵測服務的 API（AD detector 模組，見 [architecture.md](architecture.md#ad-detector-appservicesad_detectorpy)），偵測服務列出**恰好一個**這個名字的人，而且下面三件事都成立，才建立帳號：

- 這個人是**啟用**的，
- 在偵測服務給 gateway 的 client 看的範圍內（`in_scope`），
- 有 `llm_gateway` 底下讓人進來的角色：第 3 步三份清單裡的任何一個，以偵測服務替這個人列出的角色為準。

這就是第一次登入本來會要求的條件，也是 AD 偵測服務的 resync 與角色檢查建立帳號時用的同一個判斷。其他人和以前一樣被拒絕。帳號用**小寫**的名字建立（Keycloak 讓人登入用的就是小寫）：名字裡有大寫會被拒絕。

**它依賴 AD detector 模組**（之前是用第 6 步的檢查用 client 去問 Keycloak；owner 的決定，2026-12-21）。模組有開（`AD_DETECTOR_ENABLED` 加上它的 secret），而且偵測服務的 API 設定齊全（`AD_DETECTOR_API_URL`，以及模組自己的 client：`AD_DETECTOR_KEYCLOAK_URL` / `_CLIENT_ID` / `_CLIENT_SECRET`）才會查。先確認這一點：`uv run python scripts/ad_detector_preflight.py` 的 settings 有一行 `ON_BEHALF_LOOKUP_ENABLED`，它檢查 token 和 API 的那兩段就是查詢會做的兩個呼叫。

**Keycloak 端：**這一步不用做任何事。去問的是模組自己的 client，第 6 步的檢查用 client 用不到：不需要為了這個留 `view-clients`，`OFFBOARDING_KEYCLOAK_*` 的設定也不會被讀。

**先拿一個名字試。** 只讀不寫，開關還沒打開時也能跑：

```bash
uv run python scripts/ad_detector_preflight.py --lookup <username>
```

它會印出偵測服務 API 的回答，以及會不會建立帳號。請試一個從沒開過 dashboard 的人、一個沒有角色的人，以及一個故意寫成大寫的名字。

**打開**：在 `.env` 加上下面這行並重啟 gateway：

```bash
ON_BEHALF_LOOKUP_ENABLED=true
```

啟動時 log 會寫 `On-behalf lookup: a named user without an account is looked up at the AD detector's API`，或寫出為什麼不查（AD detector 模組沒開，或它的 API 少了設定：只是一行 error，不會讓啟動失敗）。Admin → *Status* → *Outside services and files* 有它的一列 *On-behalf lookup*，就在 AD 偵測服務的 API 後面。和 `OFFBOARDING_MODE` 無關。

要知道的事：

- **應用程式會收到什麼。** 帳號建好後是 `200`。目錄裡沒有這個名字、名字裡有大寫、這個人被停用、不在偵測服務給 client 看的範圍內，或沒有角色，都是 `403`，全部是同一句訊息（"the company's directory does not list that name"），所以拿應用程式的 key 沒辦法探出誰被停用；實際是哪一種寫在 gateway 的 log。問不到偵測服務時（連不上、拒絕 client、回答裡沒有這個人的角色清單或 `enabled` 欄位、同一個名字有兩個人）是 `503` 加 `Retry-After`：讀取失敗絕不會建立帳號。
- **建出來的帳號**和第一次登入建的一樣：預設的每日額度、沒有雲端權限、這個人的姓名，以及偵測服務回報的部門（`AD_DETECTOR_LEAVER_ORG_CODES` 列的代碼不會寫入：離職者被移去的單位不是任何人的部門）。每一個都會記在稽核紀錄裡，記在造成它的 service account 名下。這個人之後登入，進的就是同一個帳號。
- **每個人只會問偵測服務一次**，在他第一次透過應用程式送請求時（兩個呼叫：模組的 client 向 Keycloak 登入，再問 API）。已經有帳號的人不會被查，偵測服務停擺時也照常服務。「不行」的答案會記 5 分鐘，所以剛拿到角色的人最多要等這麼久。
- **它不能證明什麼。** 目錄只確認這個名字是公司裡可以用 gateway 的人，沒辦法確認坐在應用程式前面的就是他。打開之後，拿到 service account key 的人可以花掉**任何**可以用 gateway 的人的每日額度，不再只限於已經登入過的人。請替應用程式的伺服器設一條 IP 白名單規則。
- **角色只在建立帳號時檢查，之後不會再查。** 之後角色被拿掉的人，帳號仍然有效，直到管理員停用；有開 AD 偵測服務的角色檢查（`AD_DETECTOR_ROLE_CHECK_ENABLED`）的話，則到它發現角色不見、依它的模式處理為止。登入被停用的人則由離職檢查（第 8 步）處理。
- 要關掉就拿掉 `ON_BEHALF_LOOKUP_ENABLED` 並重啟。已經建立的帳號會保留。
