#!/bin/bash
# LLM Gateway 主機檢查：會讓服務停掉、或讓資料救不回來的幾件事，有問題就通知
#
# 用法:
#   bash deploy/host-check.sh            # 手動：把每一項的結果列出來。只讀，不寫任何檔案
#   bash deploy/host-check.sh --notify   # 給 cron：只在有變化時輸出，沒事就安靜
#
# 檢查：
#   gateway   每個 instance 自己的 /readyz（直接問它的 port，不經過 nginx）
#   容器      PostgreSQL 與 oauth2-proxy 在執行
#   憑證      nginx 現在送出的 TLS 憑證還有幾天（換了檔案但沒 reload nginx 也看得出來）
#   磁碟      系統、資料庫、備份、log、Docker 所在的磁碟用了多少
#   備份      最近一份資料庫備份與設定檔備份多久以前
#   log       上次檢查之後新增的「計費沒寫進去」「排程工作失敗」
#
# 通知（--notify）：出現新的問題、問題恢復、log 有新的失敗時輸出一次；還沒解決的每
# REMIND_HOURS 小時再提醒一次。輸出由 cron 寄給 MAILTO；主機沒有 MTA，或要送到別的地方時，
# 設 HOST_CHECK_NOTIFY。內容只有主機名稱、路徑和數字，沒有使用者、金鑰或 log 原文。
#
# 它跑在同一台主機上：整台關機或斷網時，它也發不出通知。那要靠另一台機器定期問
# https://<gateway>/readyz。
#
# 可用環境變數覆蓋：
#   GATEWAY_PORTS      instance 的 port，空白分隔（預設 "8050 8051 8052 8053"；以容器執行時是
#                      deploy/.env 的 GATEWAY_PORT，預設 8050）。和 rolling-restart.sh 用同一個值
#   CHECK_CONTAINERS   要在執行的容器（預設 "llm-gateway-pg llm-gateway-oauth2-proxy"）
#   CHECK_TLS          憑證的網域名稱，可加 :port，連的是本機（預設從 NGINX_SITE 讀 server_name；
#                      0 = 不檢查，例如 TLS 在別台機器上）
#   NGINX_SITE         nginx 的站台設定（預設 /etc/nginx/sites-enabled/llm-gateway）
#   CERT_WARN_DAYS     憑證剩幾天以內算有問題（預設 30）
#   DISK_WARN_PCT      磁碟用到百分之幾算有問題（預設 85）
#   BACKUP_DIR         備份目錄（預設 ~/backup/llm-gateway，和 backup-db.sh 相同）
#   BACKUP_MAX_AGE_H   備份超過幾小時算太舊（預設 26：每天一次，加上執行的時間）
#   BACKUP_CONFIG      0 = 這台不備份設定檔（和 backup-db.sh 相同）
#   CHECK_BACKUP       0 = 不檢查備份（備份在別台做）
#   ENV_FILE           deploy/.env 的位置（預設和 backup-db.sh 同一種找法）
#   REMIND_HOURS       沒解決的問題多久再提醒一次（預設 24）
#   HOST_CHECK_NOTIFY  一行指令，通知的內容從它的 stdin 進去；失敗時下一次重送
#   HOST_CHECK_STATE   記住上次結果的檔案（預設 ~/.local/state/llm-gateway/host-check）
#
# 結束碼：0 沒有問題；1 有問題；2 用法錯誤，或通知送不出去。
set -uo pipefail   # 不用 -e：一項檢查失敗時要繼續做下一項

NOTIFY=0
case "${1:-}" in
    "") ;;
    --notify) NOTIFY=1 ;;
    *) echo "用法: bash deploy/host-check.sh [--notify]" >&2; exit 2 ;;
esac

if [ -t 1 ]; then
    RED='\033[0;31m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'
else
    RED=''; GREEN=''; CYAN=''; NC=''
fi
# 每個問題有一個不變的代號：用量從 86% 變 87% 仍是同一個問題，不會再通知一次
KEYS=(); UNKNOWN=(); declare -A TEXT=()
problem() { KEYS+=("$1"); TEXT["$1"]="$2"; [ "$NOTIFY" -eq 1 ] || echo -e "  ${RED}✘${NC} $2"; }
# 這次查不到的一類問題：之前有的留著，不當成已經恢復（nginx 沒跑時，憑證並沒有變新）
unknown() { UNKNOWN+=("$1"); }
ok()      { [ "$NOTIFY" -eq 1 ] || echo -e "  ${GREEN}✔${NC} $*"; }
info()    { [ "$NOTIFY" -eq 1 ] || echo -e "  ${CYAN}▸${NC} $*"; }

for tool in curl openssl flock timeout; do
    command -v "$tool" >/dev/null || { echo "找不到 $tool 指令" >&2; exit 2; }
done

# ── 安裝目錄與設定 ──
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${ENV_FILE:-}" ]; then
    ENV_FILE="$SCRIPT_DIR/.env"
    [ -f "$ENV_FILE" ] || ENV_FILE="$HOME/opt/llm-gateway/deploy/.env"
fi
DEPLOY_DIR="$(cd "$(dirname "$ENV_FILE")" 2>/dev/null && pwd || echo "$SCRIPT_DIR")"
APP_DIR="$(dirname "$DEPLOY_DIR")"
env_value() { grep -E "^$1=" "$2" 2>/dev/null | tail -n1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
# 設定裡的路徑：~ 是家目錄，相對路徑以 $2 為準
path_of() { case "$1" in "~"*) echo "$HOME${1#\~}" ;; /*) echo "$1" ;; *) echo "$2/$1" ;; esac; }

BACKUP_DIR="${BACKUP_DIR:-$HOME/backup/llm-gateway}"
BACKUP_MAX_AGE_H="${BACKUP_MAX_AGE_H:-26}"
CERT_WARN_DAYS="${CERT_WARN_DAYS:-30}"
DISK_WARN_PCT="${DISK_WARN_PCT:-85}"
REMIND_HOURS="${REMIND_HOURS:-24}"
NGINX_SITE="${NGINX_SITE:-/etc/nginx/sites-enabled/llm-gateway}"
STATE="${HOST_CHECK_STATE:-$HOME/.local/state/llm-gateway/host-check}"
LOG_DIR="$(path_of "$(env_value LOG_DIR "$APP_DIR/.env" || true)" "$APP_DIR")"
[ "$LOG_DIR" != "$APP_DIR/" ] || LOG_DIR="$APP_DIR/logs"
# 以容器執行（deploy/migration/）：在跑就是；停著時，這台沒有裝 systemd 的 unit 才算。
# 容器把 log 寫到掛載的 logs/，.env 的 LOG_DIR 在那裡沒有作用
IN_CONTAINER=0
case "$(timeout 20 docker inspect -f '{{.State.Running}}' llm-gateway 2>/dev/null)" in
    true) IN_CONTAINER=1 ;;
    false) [ -f "$HOME/.config/systemd/user/llm-gateway@.service" ] || IN_CONTAINER=1 ;;
esac
[ "$IN_CONTAINER" -eq 0 ] || LOG_DIR="$APP_DIR/logs"
now="$(date +%s)"

# ── gateway ──
check_gateway() {
    local ports port code round waiting deploying=0 ready=0 told
    if [ -n "${GATEWAY_PORTS:-}" ]; then
        read -r -a ports <<< "$GATEWAY_PORTS"
    elif [ "$IN_CONTAINER" -eq 1 ]; then
        ports=("$(env_value GATEWAY_PORT "$ENV_FILE")"); [ -n "${ports[0]}" ] || ports=(8050)
    else
        ports=(8050 8051 8052 8053)
    fi
    declare -A answer=()
    waiting=("${ports[@]}")
    # 一次沒回應不算：隔 5 秒再問，三次都不行才算
    for round in 1 2 3; do
        [ "$round" -eq 1 ] || sleep "${CHECK_RETRY_S:-5}"
        local still=()
        for port in "${waiting[@]}"; do
            code="$(curl --silent --output /dev/null --noproxy '*' --max-time 5 --write-out '%{http_code}' \
                "http://127.0.0.1:$port/readyz" 2>/dev/null)"
            answer[$port]="$code"
            if [ "$code" = "200" ]; then ready=$((ready + 1)); else still+=("$port"); fi
        done
        waiting=(${still[@]+"${still[@]}"})
        [ ${#waiting[@]} -gt 0 ] || break
    done
    # 輪流重啟時本來就有一個不在，等串流結束可以到 5 分鐘
    pgrep -f 'deploy/rolling-restart\.sh' >/dev/null 2>&1 && deploying=1
    if [ "$ready" -eq 0 ]; then
        problem gateway "沒有一個 gateway instance 能服務：服務中斷"
    elif [ ${#waiting[@]} -eq 0 ]; then
        ok "gateway：${#ports[@]} 個 instance 都就緒（${ports[*]}）"
    elif [ "$deploying" -eq 1 ]; then
        info "gateway：正在輪流重啟，$ready 個就緒，還沒好的：${waiting[*]}"
        unknown "gateway:"
        return
    fi
    for port in ${waiting[@]+"${waiting[@]}"}; do
        case "${answer[$port]}" in
            000) told="沒有回應" ;;
            503) told="回 503（連不上資料庫）" ;;
            *)   told="回 ${answer[$port]}" ;;
        esac
        problem "gateway:$port" "gateway 的 instance :$port $told"
    done
}

# ── 容器 ──
check_containers() {
    local name state
    if ! timeout 20 docker version >/dev/null 2>&1; then
        unknown "container:"
        problem docker "Docker 沒有回應（服務沒跑，或這個使用者不能用 docker）"
        return
    fi
    for name in ${CHECK_CONTAINERS-llm-gateway-pg llm-gateway-oauth2-proxy}; do
        state="$(docker inspect -f '{{.State.Status}}{{if .State.Health}} {{.State.Health.Status}}{{end}}' "$name" 2>/dev/null)" \
            || state="找不到這個容器"
        case "$state" in
            running|"running healthy"|"running starting") ok "容器 $name：$state" ;;
            *) problem "container:$name" "容器 $name 沒有正常執行：$state" ;;
        esac
    done
}

# ── 憑證 ──
check_tls() {
    local name="${CHECK_TLS:-}" port=443 end days
    if [ "$name" = "0" ]; then info "憑證：不檢查（CHECK_TLS=0）"; return; fi
    if [ -z "$name" ]; then
        # 有 443 ssl 的那個 server 的名稱；80 的那個可以是別的
        name="$(awk '/^[[:space:]]*server[[:space:]]*\{/ { n = ""; tls = 0 }
            /^[[:space:]]*listen[[:space:]].*443.*ssl/ { tls = 1 }
            /^[[:space:]]*server_name[[:space:]]/ { n = $2; sub(/;.*/, "", n) }
            tls && n != "" { print n; exit }' "$NGINX_SITE" 2>/dev/null)"
        if [ -z "$name" ]; then
            problem tls-unknown "憑證沒有檢查到：在 $NGINX_SITE 讀不到 443 的網域名稱（設 CHECK_TLS=網域，或 CHECK_TLS=0 不檢查）"
            return
        fi
    fi
    case "$name" in *:*) port="${name##*:}"; name="${name%:*}" ;; esac
    end="$(timeout 15 openssl s_client -connect "127.0.0.1:$port" -servername "$name" </dev/null 2>/dev/null \
        | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)"
    if [ -z "$end" ]; then
        unknown tls
        problem https "本機的 $port 沒有送出 $name 的 TLS 憑證（nginx 沒在跑？）"
        return
    fi
    days=$(( ($(date -d "$end" +%s) - now) / 86400 ))
    if [ "$(date -d "$end" +%s)" -le "$now" ]; then
        problem tls "TLS 憑證已經過期（$name，$(date -d "$end" '+%Y-%m-%d')）：client 連不上"
    elif [ "$days" -lt "$CERT_WARN_DAYS" ]; then
        problem tls "TLS 憑證剩 $days 天（$name，$(date -d "$end" '+%Y-%m-%d') 到期；換好後要 reload nginx）"
    else
        ok "TLS 憑證：$name 剩 $days 天"
    fi
}

# ── 磁碟 ──
check_disk() {
    local dir pgdata seen=" " size used avail pct mount
    pgdata="$(env_value PGDATA_DIR "$ENV_FILE")"
    while read -r dir; do
        [ -n "$dir" ] && [ -e "$dir" ] || continue
        # 檔案系統 大小 已用 可用 百分比 掛載點
        read -r _ size used avail pct mount < <(df -Pk "$dir" 2>/dev/null | tail -n1)
        [ -n "${mount:-}" ] || continue
        case "$seen" in *" $mount "*) continue ;; esac
        seen="$seen$mount "
        pct="${pct%\%}"
        if [ "$pct" -ge "$DISK_WARN_PCT" ]; then
            problem "disk:$mount" "磁碟 $mount 用了 $pct%，剩 $((avail / 1048576)) GB（$dir 在上面）"
        else
            ok "磁碟 $mount：用了 $pct%，剩 $((avail / 1048576)) GB"
        fi
    done <<< "/
$(path_of "${pgdata:-./pgdata}" "$DEPLOY_DIR")
$BACKUP_DIR
$LOG_DIR
$(docker info -f '{{.DockerRootDir}}' 2>/dev/null)"
}

# ── 備份 ──
newest() { ls -1 "$@" 2>/dev/null | sort | tail -n1; }
check_backup_of() {
    local key="$1" what="$2" file="$3" none="$4" hours
    if [ -z "$file" ]; then problem "$key" "$none"; return; fi
    hours=$(( (now - $(stat -c %Y "$file")) / 3600 ))
    if [ "$hours" -ge "$BACKUP_MAX_AGE_H" ]; then
        problem "$key" "最近一份$what是 $hours 小時前（$(basename "$file")）：備份的 cron 沒跑或失敗，看它的 log"
    else
        ok "$what：$hours 小時前（$(basename "$file")）"
    fi
}
check_backup() {
    if [ "${CHECK_BACKUP:-1}" = "0" ]; then info "備份：不檢查（CHECK_BACKUP=0）"; return; fi
    local daily="$BACKUP_DIR/daily"
    check_backup_of backup "資料庫備份" "$(newest "$daily"/llm-gateway-*.dump "$daily"/llm-gateway-*.dump.gpg)" \
        "$daily 裡沒有資料庫備份（目錄不同時設 BACKUP_DIR）"
    if [ "${BACKUP_CONFIG:-1}" = "0" ]; then info "設定檔備份：不檢查（BACKUP_CONFIG=0）"; return; fi
    check_backup_of backup-config "設定檔備份" "$(newest "$daily"/config-*.tar.gz.gpg)" \
        "設定檔從來沒有備份：backup-db.sh 要設 BACKUP_GPG_RECIPIENT_FILE 才會備份它們"
}

# ── log ──
# 這兩件事發生後就過去了，不是「現在還有沒有問題」，所以看的是上次之後新增的行。
# 記的是每個檔讀到哪裡，不是時間：容器和主機的時區可以不同
declare -A LOG_SEEN=() LOG_NOW=()
EVENTS=()
check_logs() {
    local file size from new billing=0 jobs=0 n
    if ! [ -d "$LOG_DIR" ]; then
        problem logs "找不到 log 目錄 $LOG_DIR：看不到計費或排程工作的失敗"
        return
    fi
    for file in "$LOG_DIR"/gateway_*.log; do
        [ -f "$file" ] && [ -r "$file" ] || continue
        size="$(stat -c %s "$file")"
        LOG_NOW["$file"]="$size"
        from=0
        if [ "$NOTIFY" -eq 1 ]; then
            [ "$FIRST_RUN" -eq 0 ] || continue       # 第一次只記位置：以前的失敗不是新的事
            from="${LOG_SEEN[$file]:-0}"
            [ "$from" -le "$size" ] || from=0        # 輪替過，是新的檔
            [ "$from" -lt "$size" ] || continue
        fi
        n="$(tail -c "+$((from + 1))" "$file" | head -c "$((size - from))" | grep -cF '| Failed to log usage for ')"
        billing=$((billing + n))
        n="$(tail -c "+$((from + 1))" "$file" | head -c "$((size - from))" \
            | grep -cE '\| (Scheduled job [^|]*failed|Usage rollup failed) \|')"
        jobs=$((jobs + n))
    done
    if [ "$NOTIFY" -eq 0 ]; then
        info "log（$LOG_DIR，還沒輪替的部分）：計費沒寫進去 $billing 次、排程工作失敗 $jobs 次"
        return
    fi
    [ "$billing" -eq 0 ] || EVENTS+=("有 $billing 個請求的用量沒寫進資料庫，不會計費（log 的 Failed to log usage）")
    [ "$jobs" -eq 0 ] || EVENTS+=("排程工作失敗 $jobs 次，下一輪會重試（log 的 Scheduled job ... failed / Usage rollup failed）")
}

# ── 上次的結果 ──
declare -A BEFORE=()
NOTIFIED=0
FIRST_RUN=1
if [ "$NOTIFY" -eq 1 ]; then
    umask 077
    mkdir -p "$(dirname "$STATE")" || { echo "無法建立 $(dirname "$STATE")" >&2; exit 2; }
    # 一次不到一分鐘；還沒跑完就是卡住了（例如 NAS 不回應），要說出來，不能安靜地跳過
    exec 9> "$STATE.lock"
    flock -n 9 || { echo "上一次的主機檢查還沒跑完，這次沒有檢查" >&2; exit 2; }
    if [ -f "$STATE" ]; then
        FIRST_RUN=0
        while IFS=$'\t' read -r kind key value; do
            case "$kind" in
                problem) BEFORE["$key"]="$value" ;;
                log) LOG_SEEN["$key"]="$value" ;;
                notified) NOTIFIED="$key" ;;
            esac
        done < "$STATE"
    fi
else
    echo "LLM Gateway 主機檢查（$(hostname)，$(date '+%Y-%m-%d %H:%M')）"
fi

check_gateway
check_containers
check_tls
check_disk
check_backup
check_logs

if [ "$NOTIFY" -eq 0 ]; then
    if [ ${#KEYS[@]} -eq 0 ]; then echo "沒有問題"; exit 0; fi
    echo "${#KEYS[@]} 個問題"
    exit 1
fi

# ── 通知：只說有變化的 ──
new=""; still=""; gone=""; events=""
for key in ${KEYS[@]+"${KEYS[@]}"}; do
    if [ -n "${BEFORE[$key]+x}" ]; then still="$still  - ${TEXT[$key]}"$'\n'; else new="$new  - ${TEXT[$key]}"$'\n'; fi
done
for key in ${BEFORE[@]+"${!BEFORE[@]}"}; do
    [ -z "${TEXT[$key]+x}" ] || continue
    for prefix in ${UNKNOWN[@]+"${UNKNOWN[@]}"}; do
        [[ "$key" == "$prefix"* ]] || continue
        KEYS+=("$key"); TEXT["$key"]="${BEFORE[$key]}"
        still="$still  - ${BEFORE[$key]}（這次查不到，沿用上次的結果）"$'\n'
        continue 2
    done
    gone="$gone  - ${BEFORE[$key]}"$'\n'
done
for line in ${EVENTS[@]+"${EVENTS[@]}"}; do events="$events  - $line"$'\n'; done

remind=0
[ -n "$still" ] && [ $((now - NOTIFIED)) -ge $((REMIND_HOURS * 3600)) ] && remind=1
if [ -n "$new$gone$events" ] || [ "$remind" -eq 1 ]; then
    message="LLM Gateway 主機檢查：$(hostname)，$(date '+%Y-%m-%d %H:%M')"$'\n'
    [ -z "$new" ] || message="$message"$'\n'"新的問題"$'\n'"$new"
    [ -z "$events" ] || message="$message"$'\n'"上次檢查之後發生過"$'\n'"$events"
    [ -z "$still" ] || message="$message"$'\n'"還沒解決"$'\n'"$still"
    [ -z "$gone" ] || message="$message"$'\n'"已經恢復"$'\n'"$gone"
    printf '%s' "$message"
    if [ -n "${HOST_CHECK_NOTIFY:-}" ]; then
        # 沒送出去就不記：下一次還是「新的」，會再送
        if ! printf '%s' "$message" | timeout 60 bash -c "$HOST_CHECK_NOTIFY" 9>&-; then
            echo "通知送不出去（HOST_CHECK_NOTIFY 失敗），下一次重送" >&2
            exit 2
        fi
    fi
    NOTIFIED="$now"
fi

{
    printf 'notified\t%s\n' "$NOTIFIED"
    for key in ${KEYS[@]+"${KEYS[@]}"}; do printf 'problem\t%s\t%s\n' "$key" "${TEXT[$key]}"; done
    for file in ${LOG_NOW[@]+"${!LOG_NOW[@]}"}; do printf 'log\t%s\t%s\n' "$file" "${LOG_NOW[$file]}"; done
} > "$STATE.new" && mv "$STATE.new" "$STATE" || { echo "無法寫入 $STATE" >&2; exit 2; }

[ ${#KEYS[@]} -eq 0 ] && [ ${#EVENTS[@]} -eq 0 ]
