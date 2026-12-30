#!/bin/bash
# LLM Gateway 線上備份：資料庫，以及設定檔（一鍵執行，可放進 cron）
#
# 用法:
#   bash deploy/backup-db.sh                 # 備份到 ~/backup/llm-gateway
#   bash deploy/backup-db.sh /mnt/nas/llmgw  # 備份到指定目錄
#   bash deploy/backup-db.sh --check FILE    # 只檢查某個備份檔能否讀取（.gpg 需要私鑰；設定檔的備份也可以）
#
# 線上備份：pg_dump 在一個快照交易裡讀完整個資料庫，備份內容一致，
# 不會擋住 gateway 的一般讀寫，服務不用停。它只會擋住改表結構的動作，
# 所以不要和 `alembic upgrade` / `deploy/setup.sh` 同時執行。
#
# 產出：
#   <備份目錄>/daily/llm-gateway-YYYY-MM-DD_HHMMSS.dump   （pg_dump -Fc 壓縮格式）
#   <備份目錄>/daily/llm-gateway-YYYY-MM-DD_HHMMSS.dump.gpg（設了加密時，取代上一行）
#   <備份目錄>/daily/config-YYYY-MM-DD_HHMMSS.tar.gz.gpg   （設定檔；和同一時間的 dump 是一對）
#   <備份目錄>/monthly/...                                （每月第一份另存一份）
#
# 設定檔的備份：config.toml、guardrails.toml、client_settings.json、mcp_servers.toml、
# .env、deploy/.env、deploy/llm-gateway.nginx.conf（config.toml 和 .env 一定要有，其他的沒有就略過）。裡面有下游的
# 金鑰與所有密碼，所以只在設了加密時才做：沒有公鑰就只提醒，不會留下明文，連暫存檔都沒有。
# 它排在資料庫備份之後：失敗時資料庫的備份照樣完成、照樣複製到異地，最後以非 0 結束。
# 解開：gpg --decrypt config-....tar.gz.gpg | tar -xzf - -C <空目錄>（見 deploy/README）
#
# 加密（建議開啟）：用 GnuPG 公鑰加密，備份主機上只放公鑰。私鑰由負責人另外保管
# （離線），所以備份主機或 NAS 被拿走時，備份內容仍讀不到。驗證在加密前做，
# 未加密的暫存檔驗證完立刻刪除，只有加密檔會留下或複製到異地。
# 保留：最新 KEEP_DAILY 份每日備份、KEEP_MONTHLY 份每月備份，其餘刪除。
#
# 可用環境變數覆蓋：
#   BACKUP_DIR      備份目錄（預設 ~/backup/llm-gateway；第一個參數優先）
#   KEEP_DAILY      保留幾份每日備份（預設 30）
#   KEEP_MONTHLY    保留幾份每月備份（預設 12）
#   PG_CONTAINER    PostgreSQL 容器名稱（預設 llm-gateway-pg）
#   ENV_FILE        讀取 PG_USER / PG_DB 的檔案（預設 deploy/.env）
#   BACKUP_CONFIG   設成 0 就不備份設定檔（例如這台主機只有資料庫，沒有 gateway）
#   APP_DIR         gateway 的安裝目錄（預設是 ENV_FILE 所在目錄的上一層）
#   BACKUP_COPY_TO  備份完成後再用 rsync 複製到此（例如 user@nas:/backup/llmgw/），留空則不複製
#   BACKUP_GPG_RECIPIENT_FILE  加密用的公鑰檔（gpg --export --armor 匯出的 .asc）；免匯入 keyring
#   BACKUP_GPG_RECIPIENT       或：已匯入本機 keyring 的公鑰（指紋或 email）
#                              兩者都沒設時不加密，並提醒；設定檔則不備份
#
# 還原演練（建議每季）：bash deploy/restore-drill.sh，還原到一次性的容器並留下紀錄。
# 還原（到一個新的資料庫，詳見 deploy/README.md 的「資料庫備份」）：
#   docker exec -i llm-gateway-pg pg_restore -U <PG_USER> --create -d postgres < FILE
#   加密檔先解密：gpg --decrypt FILE.gpg | docker exec -i llm-gateway-pg pg_restore ...
#
# 結束碼：0 成功；非 0 失敗（資料庫或設定檔任一個；失敗時不會留下不完整的備份檔）。
set -euo pipefail

# ── 顏色（輸出到終端機時才上色，cron log 保持乾淨）──
if [ -t 1 ]; then
    RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
else
    RED=''; GREEN=''; YELLOW=''; CYAN=''; NC=''
fi
ts()   { date '+%Y-%m-%d %H:%M:%S'; }
info() { echo -e "$(ts) ${CYAN}▸${NC} $*"; }
ok()   { echo -e "$(ts) ${GREEN}✔${NC} $*"; }
warn() { echo -e "$(ts) ${YELLOW}⚠${NC} $*"; }
fail() { echo -e "$(ts) ${RED}✘${NC} $*" >&2; }
die()  { fail "$@"; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PG_CONTAINER="${PG_CONTAINER:-llm-gateway-pg}"
KEEP_DAILY="${KEEP_DAILY:-30}"
KEEP_MONTHLY="${KEEP_MONTHLY:-12}"

# 設定檔的備份不需要資料庫，所以在找容器之前就檢查：主機重建、還沒有 PostgreSQL 時也能用
if [ "${1:-}" = "--check" ] && [[ "${2:-}" == *.tar.gz.gpg ]]; then
    [ -f "$2" ] || die "用法: bash deploy/backup-db.sh --check FILE"
    command -v gpg >/dev/null || die "找不到 gpg 指令，無法解密 $2"
    gpg --quiet --decrypt "$2" | tar -tzf - || die "備份檔無法讀取或已損毀: $2"
    ok "備份檔可讀取: $2"
    exit 0
fi

command -v docker >/dev/null || die "找不到 docker 指令"
docker inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null | grep -q true \
    || die "PostgreSQL 容器 $PG_CONTAINER 沒有在執行（docker ps 確認名稱，或設 PG_CONTAINER）"

# 備份檔可讀：pg_restore --list 能完整列出內容（.gpg 先解密，需要私鑰）
check_dump() {
    if [[ "$1" == *.gpg ]]; then
        command -v gpg >/dev/null || die "找不到 gpg 指令，無法解密 $1"
        gpg --quiet --decrypt "$1" | docker exec -i "$PG_CONTAINER" pg_restore --list > /dev/null
    else
        docker exec -i "$PG_CONTAINER" pg_restore --list < "$1" > /dev/null
    fi
}

if [ "${1:-}" = "--check" ]; then
    [ -f "${2:-}" ] || die "用法: bash deploy/backup-db.sh --check FILE"
    check_dump "$2" && ok "備份檔可讀取: $2" || die "備份檔無法讀取或已損毀: $2"
    exit 0
fi

# ── 加密設定（先檢查，免得 dump 完才發現公鑰有問題）──
GPG_ARGS=()
if [ -n "${BACKUP_GPG_RECIPIENT_FILE:-}" ]; then
    [ -r "$BACKUP_GPG_RECIPIENT_FILE" ] || die "讀不到 BACKUP_GPG_RECIPIENT_FILE: $BACKUP_GPG_RECIPIENT_FILE"
    GPG_ARGS=(--recipient-file "$BACKUP_GPG_RECIPIENT_FILE")
elif [ -n "${BACKUP_GPG_RECIPIENT:-}" ]; then
    GPG_ARGS=(--recipient "$BACKUP_GPG_RECIPIENT" --trust-model always)
fi
if [ ${#GPG_ARGS[@]} -gt 0 ]; then
    command -v gpg >/dev/null || die "設了 BACKUP_GPG_RECIPIENT(_FILE) 但找不到 gpg 指令"
    # 用一小段資料試加密：公鑰不存在、過期或不能加密時在這裡就失敗
    echo probe | gpg --batch --quiet --yes "${GPG_ARGS[@]}" --encrypt > /dev/null 2>&1 \
        || die "無法用指定的公鑰加密（檢查 BACKUP_GPG_RECIPIENT(_FILE)，或 gpg --list-keys）"
fi

# ── 讀 PG_USER / PG_DB ──
if [ -z "${ENV_FILE:-}" ]; then
    for f in "$SCRIPT_DIR/.env" "$HOME/opt/llm-gateway/deploy/.env"; do
        [ -f "$f" ] && { ENV_FILE="$f"; break; }
    done
fi
[ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ] || die "找不到 deploy/.env（設 ENV_FILE 指定）"
env_value() { grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
PG_USER="$(env_value PG_USER)"
PG_DB="$(env_value PG_DB)"
[ -n "$PG_USER" ] && [ -n "$PG_DB" ] || die "$ENV_FILE 裡缺少 PG_USER 或 PG_DB"

BACKUP_DIR="${1:-${BACKUP_DIR:-$HOME/backup/llm-gateway}}"
DAILY_DIR="$BACKUP_DIR/daily"
MONTHLY_DIR="$BACKUP_DIR/monthly"

# 備份檔含 API key 與個資：只有自己讀得到
umask 077
mkdir -p "$DAILY_DIR" "$MONTHLY_DIR"
chmod 700 "$BACKUP_DIR" "$DAILY_DIR" "$MONTHLY_DIR"

psql_value() {
    docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -At -c "$1"
}

# ── 不要和 migration 同時跑 ──
if pgrep -f "alembic upgrade" >/dev/null 2>&1; then
    die "偵測到 alembic upgrade 正在執行，請等它結束再備份"
fi

# ── 空間檢查：至少要有資料庫大小的空間（壓縮後通常小很多）──
db_bytes="$(psql_value "SELECT pg_database_size(current_database())")" \
    || die "無法連線到資料庫 $PG_DB（使用者 $PG_USER）"
free_bytes="$(( $(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}') * 1024 ))"
if [ "$free_bytes" -lt "$db_bytes" ]; then
    die "備份目錄剩餘空間 $((free_bytes / 1048576)) MB，小於資料庫大小 $((db_bytes / 1048576)) MB"
fi

stamp="$(date '+%Y-%m-%d_%H%M%S')"
final="$DAILY_DIR/llm-gateway-$stamp.dump"
[ ${#GPG_ARGS[@]} -gt 0 ] && final="$final.gpg"
# 暫存檔以 . 開頭：不會被每月另存、保留期清理當成備份
tmp="$DAILY_DIR/.llm-gateway-$stamp.dump.partial"
tmp_enc="$DAILY_DIR/.llm-gateway-$stamp.dump.gpg.partial"
trap 'rm -f "$tmp" "$tmp_enc"' EXIT

info "開始備份 $PG_DB（容器 $PG_CONTAINER，資料庫約 $((db_bytes / 1048576)) MB）"
start=$(date +%s)
docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc > "$tmp" \
    || die "pg_dump 失敗，未產生備份"
[ -s "$tmp" ] || die "pg_dump 產生的檔案是空的"
check_dump "$tmp" || die "備份檔驗證失敗（pg_restore --list 讀不了）"
if [ ${#GPG_ARGS[@]} -gt 0 ]; then
    gpg --batch --quiet --yes "${GPG_ARGS[@]}" --output "$tmp_enc" --encrypt "$tmp" \
        || die "gpg 加密失敗，未產生備份"
    [ -s "$tmp_enc" ] || die "加密後的檔案是空的"
    rm -f "$tmp"
    mv "$tmp_enc" "$final"
else
    mv "$tmp" "$final"
fi
trap - EXIT
elapsed=$(( $(date +%s) - start ))

size="$(du -h "$final" | cut -f1)"
users="$(psql_value "SELECT count(*) FROM users" 2>/dev/null || echo '?')"
version="$(psql_value "SELECT version_num FROM alembic_version" 2>/dev/null || echo '?')"
ok "備份完成：$final（$size，${elapsed}s，users=$users，schema=$version）"
if [ ${#GPG_ARGS[@]} -eq 0 ]; then
    warn "未設定 BACKUP_GPG_RECIPIENT_FILE：備份沒有加密，內含所有 API key 與個資"
fi

# ── 設定檔 ──
# gateway 實際讀的 CONFIG_DIR：執行中的容器掛載的目錄（compose 會蓋掉 .env 寫的），
# 否則 .env 的 CONFIG_DIR，否則安裝目錄的 config/（容器部署）或安裝目錄本身
find_config_dir() {
    local dir
    if [ "$(docker inspect -f '{{.State.Running}}' llm-gateway 2>/dev/null)" = "true" ]; then
        dir="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/config"}}{{.Source}}{{end}}{{end}}' llm-gateway)"
        [ -n "$dir" ] && { echo "$dir"; return 0; }
    fi
    dir="$(ENV_FILE="$APP_DIR/.env" env_value CONFIG_DIR 2>/dev/null || true)"
    case "$dir" in
        "") ;;
        "~"*) echo "$HOME${dir#\~}"; return 0 ;;
        /*) echo "$dir"; return 0 ;;
        *) echo "$APP_DIR/$dir"; return 0 ;;
    esac
    if [ -f "$APP_DIR/config/config.toml" ]; then echo "$APP_DIR/config"; else echo "$APP_DIR"; fi
}

# 失敗時回傳非 0，不結束腳本：資料庫的備份已經完成，還要複製到異地
backup_config() {
    local dir f missing="" conf_files=() app_files=()
    APP_DIR="${APP_DIR:-$(cd "$(dirname "$ENV_FILE")/.." && pwd)}"
    dir="$(find_config_dir)"
    [ -f "$dir/config.toml" ] || { fail "設定檔沒有備份：$dir 裡沒有 config.toml（用 APP_DIR 指定安裝目錄）"; return 1; }
    [ -f "$APP_DIR/.env" ] || { fail "設定檔沒有備份：找不到 $APP_DIR/.env（用 APP_DIR 指定安裝目錄）"; return 1; }
    for f in config.toml guardrails.toml client_settings.json mcp_servers.toml; do
        if [ -f "$dir/$f" ]; then conf_files+=("$f"); else missing="$missing $f"; fi
    done
    for f in .env deploy/.env deploy/llm-gateway.nginx.conf; do
        if [ -f "$APP_DIR/$f" ]; then app_files+=("$f"); else missing="$missing $f"; fi
    done
    # tar 直接接給 gpg，明文不落地。CONFIG_DIR 的檔案不論原本在哪裡，解開後都在 config/；
    # -h、--hard-dereference：是連結時存它指向的內容。任何一個檔讀不到，tar 就是非 0
    if ! tar -czhf - --hard-dereference --transform 's,^\([a-z_]*\.\(toml\|json\)\)$,config/\1,' \
            -C "$dir" "${conf_files[@]}" -C "$APP_DIR" "${app_files[@]}" \
            | gpg --batch --quiet --yes "${GPG_ARGS[@]}" --output "$config_tmp" --encrypt \
        || [ ! -s "$config_tmp" ]; then
        rm -f "$config_tmp"
        fail "設定檔打包或加密失敗，未產生設定檔的備份"
        return 1
    fi
    mv "$config_tmp" "$config_final" || return 1
    ok "設定檔已備份：$config_final（$dir：${conf_files[*]}；$APP_DIR：${app_files[*]}）"
    [ -z "$missing" ] || info "沒有這些檔，略過：${missing# }"
}

config_final=""
config_failed=0
if [ "${BACKUP_CONFIG:-1}" = "0" ]; then
    info "BACKUP_CONFIG=0：不備份設定檔"
elif [ ${#GPG_ARGS[@]} -eq 0 ]; then
    warn "設定檔沒有備份：裡面有下游金鑰與密碼，要設 BACKUP_GPG_RECIPIENT_FILE 才會（加密後）備份"
else
    config_final="$DAILY_DIR/config-$stamp.tar.gz.gpg"
    config_tmp="$DAILY_DIR/.config-$stamp.tar.gz.gpg.partial"
    trap 'rm -f "$config_tmp"' EXIT
    backup_config || { config_failed=1; config_final=""; }
    trap - EXIT
fi

# ── 每月第一份另存 ──
# 兩種分開看：設定檔當月第一次失敗時，之後成功的那一份補上
month="$(date '+%Y-%m')"
if ! ls "$MONTHLY_DIR"/llm-gateway-"$month"-*.dump* >/dev/null 2>&1; then
    cp -p "$final" "$MONTHLY_DIR/"
    ok "已另存為 $month 的每月備份"
fi
if [ -n "$config_final" ] && ! ls "$MONTHLY_DIR"/config-"$month"-*.tar.gz.gpg >/dev/null 2>&1; then
    cp -p "$config_final" "$MONTHLY_DIR/"
    ok "設定檔已另存為 $month 的每月備份"
fi

# ── 保留期：刪掉最舊的 ──
prune() {
    local keep="$1" old
    shift
    # 前綴後面就是時間，加密與未加密的備份一起依時間排序
    old="$(ls -1 "$@" 2>/dev/null | sort | head -n -"$keep" || true)"
    [ -z "$old" ] && return 0
    echo "$old" | while read -r f; do rm -f "$f"; info "已刪除過期備份 $(basename "$f")"; done
}
# 資料庫與設定檔各自算份數：其中一種連續失敗時，不會因此把它剩下的舊備份刪掉
prune "$KEEP_DAILY" "$DAILY_DIR"/llm-gateway-*.dump "$DAILY_DIR"/llm-gateway-*.dump.gpg
prune "$KEEP_MONTHLY" "$MONTHLY_DIR"/llm-gateway-*.dump "$MONTHLY_DIR"/llm-gateway-*.dump.gpg
prune "$KEEP_DAILY" "$DAILY_DIR"/config-*.tar.gz.gpg
prune "$KEEP_MONTHLY" "$MONTHLY_DIR"/config-*.tar.gz.gpg

# ── 異地複製（選用）──
if [ -n "${BACKUP_COPY_TO:-}" ]; then
    command -v rsync >/dev/null || die "設了 BACKUP_COPY_TO 但找不到 rsync"
    rsync -a "$final" ${config_final:+"$config_final"} "$BACKUP_COPY_TO" || die "複製到 $BACKUP_COPY_TO 失敗（本機備份已完成：$final）"
    ok "已複製到 $BACKUP_COPY_TO"
else
    warn "未設定 BACKUP_COPY_TO：備份只在本機，主機壞掉時會一起遺失"
fi

[ "$config_failed" -eq 0 ] || die "資料庫備份完成，但設定檔的備份失敗（原因在上面）"
