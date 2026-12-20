#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════╗
# ║   LLM Gateway：一次重啟一個 instance（部署不中斷）        ║
# ║   用法: bash deploy/rolling-restart.sh                   ║
# ╚══════════════════════════════════════════════════════════╝
#
# Gateway 跑成四個 instance（llm-gateway@8050 ～ llm-gateway@8053，同一份
# deploy/llm-gateway@.service），nginx 的 upstream 把請求分給它們。這支腳本
# 一次只重啟一個：
#
#   1. 重啟一個 instance。它先不再接新連線（nginx 連不上就改送另一個），等手上
#      的請求（串流）結束才離開，最多等 unit 的 TimeoutStopSec。
#   2. 等新的行程在自己的 port 回答 /readyz。
#   3. 才輪到下一個。
#
# 新的行程沒有在時限內就緒：把它停掉（不讓 nginx 再送請求給它），停在那裡，
# 以非零狀態結束。還沒輪到的 instance 沒有被動過，仍然用原來的版本服務。
#
# setup.sh 的 Step 8 呼叫它；改了 .env 或 config 之後要重啟也用它，不要用
# `systemctl --user restart 'llm-gateway@*'`（那是全部一起重啟，會中斷）。
#
# 第一次從單一的 llm-gateway.service 換過來時，它先啟動不占用舊 port 的
# instance，再停掉並移除舊的 unit，最後啟動原本那個 port 的 instance。
#
# 環境變數：
#   GATEWAY_PORTS            instance 的 port，空白分隔（預設 "8050 8051 8052 8053"）。
#                            nginx 的 upstream 要列同樣的 port。
#   GATEWAY_READY_TIMEOUT    等一個 instance 就緒的秒數（預設 120）。

set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
info()  { echo -e "${CYAN}▸${NC} $*"; }
ok()    { echo -e "${GREEN}✔${NC} $*"; }
warn()  { echo -e "${YELLOW}⚠${NC} $*"; }
err()   { echo -e "${RED}✘${NC} $*" >&2; }

read -r -a PORTS <<< "${GATEWAY_PORTS:-8050 8051 8052 8053}"
READY_TIMEOUT="${GATEWAY_READY_TIMEOUT:-120}"
UNIT_DIR="$HOME/.config/systemd/user"
LEGACY_UNIT="llm-gateway.service"
NGINX_SITE="${NGINX_SITE:-/etc/nginx/sites-enabled/llm-gateway}"

if [ "${#PORTS[@]}" -eq 0 ]; then
    err "GATEWAY_PORTS 是空的"
    exit 2
fi
for port in "${PORTS[@]}"; do
    if ! [[ "$port" =~ ^[0-9]+$ ]]; then
        err "GATEWAY_PORTS 裡的 '$port' 不是 port"
        exit 2
    fi
done
if [ ! -f "$UNIT_DIR/llm-gateway@.service" ]; then
    err "找不到 $UNIT_DIR/llm-gateway@.service：先執行 bash deploy/setup.sh（Step 8 會安裝它）"
    exit 2
fi
if ! command -v curl &>/dev/null; then
    err "需要 curl 來確認重啟後的 instance 已就緒"
    exit 2
fi

unit_of() { echo "llm-gateway@$1.service"; }

# 新的行程在自己的 port 回答 /readyz（資料庫連得上）才算就緒。直接問那個 port，
# 不經過 nginx，也不經過 shell 裡設定的 proxy。
is_ready() {
    curl --silent --fail --output /dev/null --noproxy '*' --max-time 3 "http://127.0.0.1:$1/readyz"
}

wait_ready() {
    local port="$1" waited=0
    while ! is_ready "$port"; do
        if [ "$waited" -ge "$READY_TIMEOUT" ]; then
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done
}

restart_one() {
    local port="$1" unit
    unit="$(unit_of "$port")"
    systemctl --user enable --quiet "$unit"
    info "重啟 $unit（先等它手上的請求結束，再啟動新的）"
    systemctl --user restart "$unit"
    if ! wait_ready "$port"; then
        # 沒就緒的行程不留在 nginx 的輪替裡：它可能開著 port 卻答不了請求。停掉它，
        # nginx 連不上就全部送給還在服務的那一個。
        systemctl --user stop "$unit" 2>/dev/null || true
        err "$unit 在 ${READY_TIMEOUT} 秒內沒有就緒（http://127.0.0.1:$port/readyz），已把它停掉，停在這裡。"
        err "  還沒輪到的 instance 沒有被重啟，仍在服務；已經重啟好的也是。"
        err "  查原因：journalctl --user -u $unit -n 50"
        err "  修好之後再執行一次：bash deploy/rolling-restart.sh"
        return 1
    fi
    ok "$unit 已就緒"
}

# nginx 還沒把流量分給每一個 port 時，重啟仍然可以做，只是不是不中斷的：先說一聲。
nginx_knows_every_port() {
    [ -r "$NGINX_SITE" ] || return 0   # 讀不到就不猜
    local port
    for port in "${PORTS[@]}"; do
        grep -Eq "^[^#]*127\.0\.0\.1:$port\b" "$NGINX_SITE" || return 1
    done
}
if [ "${#PORTS[@]}" -lt 2 ]; then
    warn "只有一個 instance：重啟期間沒有另一個可以接手，請求會中斷幾秒"
elif ! nginx_knows_every_port; then
    warn "nginx（$NGINX_SITE）還沒有把流量分給每一個 instance（${PORTS[*]}）："
    warn "  這次重啟和以前一樣會中斷幾秒。把 deploy/llm-gateway-example.nginx.conf 的"
    warn "  upstream 區塊併進你的 nginx 設定並 reload 之後，重啟才不中斷。"
fi

ORDER=("${PORTS[@]}")
LEGACY_ACTIVE=0
if systemctl --user is-active --quiet "$LEGACY_UNIT" 2>/dev/null; then
    LEGACY_ACTIVE=1
    # 舊的單一 unit 占著第一個 port：其他的先起來接手，第一個留到最後。
    ORDER=("${PORTS[@]:1}" "${PORTS[0]}")
    info "發現舊的 $LEGACY_UNIT 在運行：先啟動其他 instance，再換掉它"
elif [ -f "$UNIT_DIR/$LEGACY_UNIT" ]; then
    # 沒在運行但還留著（停用的、啟動失敗正在重試的）：先移除，免得它回來搶 port。
    systemctl --user disable --now "$LEGACY_UNIT" 2>/dev/null || true
    rm -f "$UNIT_DIR/$LEGACY_UNIT"
    systemctl --user daemon-reload
    info "已移除舊的 $LEGACY_UNIT（改為 llm-gateway@<port>）"
fi

retire_legacy() {
    info "停掉舊的 $LEGACY_UNIT（等它手上的請求結束）"
    systemctl --user disable --now "$LEGACY_UNIT" 2>/dev/null || true
    rm -f "$UNIT_DIR/$LEGACY_UNIT"
    systemctl --user daemon-reload
    LEGACY_ACTIVE=0
    info "已移除舊的 $LEGACY_UNIT（改為 llm-gateway@<port>）"
}

for port in "${ORDER[@]}"; do
    if [ "$LEGACY_ACTIVE" -eq 1 ] && [ "$port" = "${PORTS[0]}" ]; then
        retire_legacy
    fi
    restart_one "$port"
done

ok "Gateway 的 ${#PORTS[@]} 個 instance 都已重啟並就緒（port ${PORTS[*]}）"
