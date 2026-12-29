#!/bin/bash
set -euo pipefail
umask 077
export PATH="/usr/local/bin:/opt/homebrew/bin:$HOME/.docker/bin:$PATH"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
STATE="$HOME/.quantdinger/desktop"
PROJECT=quantdinger-desktop
HELPER=python:3.12-slim-bookworm
volumes=(postgres_data backend_data backend_logs celery_redis_data kafka_data)
research_volumes=(research_db research_token research_reader research_writer)
ports=(FRONTEND_PORT MOBILE_PORT BACKEND_PORT DB_PORT REDIS_BIND KAFKA_PORT)
action="${1:-menu}"
language="${QD_LAUNCHER_LANG:-$(defaults read -g AppleLocale 2>/dev/null || echo en)}"
field=2
case "$language" in zh*) field=3;; esac
msg() { awk -F '\t' -v k="$1" -v f="$field" '$1==k {sub(/\r$/,"",$f);print $f}' "$ROOT/scripts/launcher/messages.tsv"; }
fail() { msg "$1" >&2; exit 1; }
ask() { msg "$1"; read -r answer; if [[ "$answer" != YES ]]; then msg cancel; exit 0; fi; }
new_slot() { printf 'qd%s' "$(openssl rand -hex 8)"; }
stack() {
    local dir="$STATE/$1"
    shift
    local opts=(compose -p "$PROJECT" --env-file "$dir/.env" -f "$dir/compose.yml" -f "$dir/storage.yml")
    if [[ "$1" = base ]]; then shift; else opts+=(-f "$dir/images.yml"); fi
    docker "${opts[@]}" "$@"
}
state_task() {
    local task="$1" id="$2" name spec
    shift 2
    local opts=(run --rm --network none --read-only --security-opt no-new-privileges
        --mount "type=bind,source=$STATE,target=/state"
        --mount "type=bind,source=$ROOT/scripts/launcher/state.py,target=/kit/state.py,readonly"
        --mount "type=bind,source=$ROOT/scripts/bootstrap_env.py,target=/kit/bootstrap_env.py,readonly"
        --mount "type=bind,source=$ROOT/.env.example,target=/kit/.env.example,readonly"
        --mount "type=bind,source=$ROOT/docker-compose.ghcr.yml,target=/kit/docker-compose.ghcr.yml,readonly")
    case "$task" in
        init|backup|restore)
            for name in "${volumes[@]}" "${research_volumes[@]}"; do
                spec="type=volume,source=${id}_$name,target=/volumes/$name"
                if [[ "$task" = backup ]]; then spec="$spec,readonly"; fi
                opts+=(--mount "$spec")
            done ;;
    esac
    docker "${opts[@]}" "$HELPER" python -B /kit/state.py "$task" "$id" "$@"
}
connect_desktop() {
    msg engine
    if ! command -v docker >/dev/null; then
        open 'https://www.docker.com/products/docker-desktop/' || true
        fail install
    fi
    [[ -z "${DOCKER_HOST:-}" ]] || fail local
    case "$(docker context show)" in desktop-linux|default) ;; *) fail local;; esac
    case "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" in unix://*) ;; *) fail local;; esac
    if ! docker info >/dev/null 2>&1; then
        open -a Docker || fail offline
        for ((i=0; i<60; i++)); do
            if docker info >/dev/null 2>&1; then break; fi
            sleep 2
        done
    fi
    [[ "$(docker info --format '{{.OSType}}')" = linux ]] || fail offline
    docker compose version
}
latest() {
    msg release
    version=$(curl -fsS --max-time 20 https://api.github.com/repos/OpenByteInc/QuantDinger/releases/latest |
        sed -nE 's/.*"tag_name":[[:space:]]*"v?([0-9]+\.[0-9]+\.[0-9]+)".*/\1/p')
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail invalid
    echo "$(msg stable) $version"
}
setting() {
    awk -v k="$2" 'index($0,k"=")==1 {sub(/^[^=]+=/,"");gsub(/^"|"$/,"");v=$0;n++} END{if(n!=1)exit 1;print v}' "$STATE/$1/.env"
}
occupied() { nc -z -w 1 127.0.0.1 "$1" >/dev/null 2>&1; }
choose_ports() {
    local base p
    picked=()
    for base in 8888 8889 5000 5432 6379 29092; do
        p=$base
        while occupied "$p" || [[ " ${picked[*]-} " = *" $p "* ]]; do
            p=$((p+1))
            [[ "$p" -le $((base+100)) ]] || fail port
        done
        if [[ "$p" != "$base" ]]; then echo "$(msg port) $base -> $p"; fi
        picked+=("$p")
    done
}
healthy() {
    local route
    for route in /health /api/health; do
        [[ "$(curl --noproxy '*' -s --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1$route")" = 200 ]] || return 1
    done
}
service_checks() {
    local id="$1" services="$2" mode="$3" legacy=0 name result rows key port probe
    if [[ "$mode" = diagnose ]]; then
        for key in desktop mobile; do
            if [[ "$key" = mobile ]]; then port=$(setting "$id" MOBILE_PORT); else port=$(setting "$id" FRONTEND_PORT); fi
            [[ "$port" =~ ^[0-9]{4,5}$ ]] || fail invalid
            if healthy "$port"; then result=ready; else result=unavailable; fi
            echo "$(msg "$key") ($port) - $(msg "$result")"
        done
        rows=$(stack "$id" ps -a --format '{{.Service}}|{{.State}}|{{.Health}}')
    fi
    for name in chart-stream research-init research-db research-api research-collector; do
        if ! grep -Fxq "$name" <<<"$services"; then
            legacy=1
            echo "$name - $(msg absent)"
            continue
        fi
        # The initializer finishes before the database starts.
        if [[ "$mode" != diagnose || "$name" = research-init ]]; then continue; fi
        result=inactive
        if grep -Fxq "$name|running|healthy" <<<"$rows"; then
            result=ready
        elif grep -Fq "$name|running|" <<<"$rows"; then
            result=unavailable
            if [[ "$name" = research-collector ]]; then
                result=running
            elif [[ "$name" = research-api ]]; then
                # GET cannot start a research job. The reader returns 405 before authentication.
                probe="import http.client as h; c=h.HTTPConnection('127.0.0.1',8080,timeout=2); c.request('GET','/research/v1/context'); raise SystemExit(c.getresponse().status!=405)"
                if stack "$id" exec -T "$name" python -c "$probe" >/dev/null 2>&1; then result=ready; fi
            fi
        fi
        echo "$name - $(msg "$result")"
    done
    if [[ "$legacy" = 1 ]]; then msg legacy; fi
}
lock_images() {
    msg pull
    stack "$1" base config --lock-image-digests -o "$STATE/$1/images.yml"
    stack "$1" config --quiet
    stack "$1" pull
}
start_app() {
    local id="$1" web running key port i
    web=$(setting "$id" FRONTEND_PORT)
    [[ "$web" =~ ^[0-9]{4,5}$ ]] || fail invalid
    running=$(stack "$id" ps --status running --services)
    if [[ -z "$running" ]]; then
        for key in "${ports[@]}"; do
            port=$(setting "$id" "$key")
            port="${port##*:}"
            [[ "$port" =~ ^[0-9]{4,5}$ ]] || fail invalid
            if occupied "$port"; then echo "$(msg port) $port"; exit 1; fi
        done
    fi
    msg boot
    if ! grep -qx frontend <<<"$running" || ! healthy "$web"; then
        stack "$id" up -d --pull missing
    fi
    for ((i=0; i<60; i++)); do
        if healthy "$web"; then
            echo "$(msg ready) http://localhost:$web/"
            if [[ -f "$STATE/$id/first-login" ]]; then
                msg admin
                read -r answer
                if [[ "$answer" = [Yy] ]]; then
                    setting "$id" ADMIN_PASSWORD
                    rm "$STATE/$id/first-login"
                fi
            fi
            open "http://localhost:$web/"
            return
        fi
        sleep 2
    done
    fail timeout
}

if [[ "$action" = menu ]]; then
    labels=$(msg actions)
    selected=$(osascript - "$(msg maintenance)" "$labels" <<'APPLESCRIPT'
on run argv
    set AppleScript's text item delimiters to "|"
    set choices to text items of (item 2 of argv)
    set answer to choose from list choices with title "QuantDinger" with prompt (item 1 of argv) default items {item 1 of choices}
    if answer is false then return 0
    repeat with i from 1 to count of choices
        if (item i of choices) is (item 1 of answer) then return i
    end repeat
end run
APPLESCRIPT
)
    commands=(cancel start update stop diagnose backup restore)
    action="${commands[$selected]}"
fi
case "$action" in cancel) exit 0;; start|update|stop|diagnose|backup|restore) ;; *) fail invalid;; esac
connect_desktop
mkdir -p "$STATE"
cd "$STATE"
for key in "${ports[@]}" POSTGRES_DATA_SOURCE POSTGRES_PGDATA POSTGRES_PASSWORD IMAGE_TAG BACKEND_TAG FRONTEND_TAG MOBILE_TAG IMAGE_PREFIX FRONTEND_HOST MOBILE_HOST BACKEND_IMAGE FRONTEND_IMAGE MOBILE_IMAGE KAFKA_IMAGE REDIS_IMAGE POSTGRES_IMAGE COMPOSE_FILE COMPOSE_ENV_FILES; do
    if [[ -n "${!key:-}" ]]; then echo "$key"; fail wrong; fi
done
mkdir "$STATE/lock" 2>/dev/null || fail busy
trap 'rmdir "$STATE/lock"' EXIT
trap 'msg failed >&2' ERR
msg config
slot=''
if [[ -f current ]]; then
    slot=$(cat current)
    [[ "$slot" =~ ^qd[a-f0-9]{16}$ ]] || fail invalid
fi
owned=$(docker ps -a --format '{{.Names}}' --filter "label=com.docker.compose.project=$PROJECT")
existing=$(docker ps -a --format '{{.Names}}' --filter 'name=^/quantdinger-')
for name in $existing; do
    if ! grep -Fxq "$name" <<<"$owned"; then
        if [[ -z "$slot" && ( "$action" = start || "$action" = restore ) ]]; then fail conflict; fi
        if [[ "$action" = diagnose ]]; then msg conflict; fi
    fi
done

if [[ "$action" = diagnose ]]; then
    msg diagnose
    echo "$STATE"
    [[ -n "$slot" ]] || fail empty
    services=$(stack "$slot" config --services)
    stack "$slot" ps -a --format 'table {{.Service}}\t{{.State}}\t{{.Health}}\t{{.Ports}}'
    echo "$(msg version) $(setting "$slot" BACKEND_TAG)"
    service_checks "$slot" "$services" diagnose
    exit 0
fi
if [[ -z "$slot" && "$action" = start ]]; then
    [[ -z "$owned" ]] || fail conflict
    latest
    choose_ports
    slot=$(new_slot)
    state_task init "$slot" "$version" "${picked[@]}"
    lock_images "$slot"
    state_task activate "$slot"
fi
if [[ -z "$slot" && "$action" != restore ]]; then fail empty; fi
if [[ -n "$slot" ]]; then
    services=$(stack "$slot" config --services)
    if [[ "$action" != stop && "$action" != restore ]]; then
        names=()
        for name in "${volumes[@]}"; do names+=("${slot}_$name"); done
        if grep -q '^  research_db:' "$STATE/$slot/storage.yml"; then
            for name in "${research_volumes[@]}"; do names+=("${slot}_$name"); done
        fi
        docker volume inspect --format '{{.Name}}' "${names[@]}" >/dev/null
    fi
fi
if [[ "$action" = start ]]; then
    service_checks "$slot" "$services" start
    start_app "$slot"
    exit 0
fi
if [[ "$action" = update ]]; then
    installed=$(setting "$slot" BACKEND_TAG)
    echo "$(msg version) $installed"
    latest
    awk -v old="$installed" -v new="$version" 'BEGIN{split(old,a,"[.]"); split(new,b,"[.]"); for(i=1;i<=3;i++)if(a[i]+0!=b[i]+0)exit(a[i]+0>b[i]+0)}' || fail invalid
    ask update
fi
if [[ "$action" = restore ]]; then
    for f in backups/*/complete.json; do
        [[ -f "$f" ]] || fail empty
        basename "$(dirname "$f")"
    done
    msg restore
    read -r backup
    [[ "$backup" =~ ^[0-9]{8}-[0-9]{6}-[a-f0-9]{6}$ ]] && [[ -f "backups/$backup/complete.json" ]] || fail invalid
fi
ask confirm
if [[ -n "$slot" ]]; then
    stack "$slot" stop
    running=$(stack "$slot" ps -q --status running)
    [[ -z "$running" ]] || fail failed
    msg stopped
fi
if [[ "$action" = stop ]]; then exit 0; fi
if [[ "$action" = update || "$action" = backup ]]; then
    backup="$(date +%Y%m%d-%H%M%S)-$(openssl rand -hex 3)"
    echo "$(msg backup) $STATE/backups/$backup"
    state_task backup "$slot" "$backup"
    msg saved
    if [[ "$action" = backup ]]; then exit 0; fi
fi
next=$(new_slot)
state_task restore "$next" "$backup"
if [[ "$action" = update ]]; then
    state_task prepare "$next" "$version"
    lock_images "$next"
fi
stack "$next" config --quiet
if [[ -n "$slot" ]]; then stack "$slot" down; fi
state_task activate "$next"
if [[ "$action" = restore ]]; then msg restored; exit 0; fi
start_app "$next"
