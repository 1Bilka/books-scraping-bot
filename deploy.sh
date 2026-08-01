#!/usr/bin/env bash
#
# Push the current working tree to the deploy target over SSH and restart the bot.
#
# Reads DEPLOY_HOST / DEPLOY_USER / DEPLOY_SSH_KEY (and optional DEPLOY_PATH,
# DEPLOY_PORT) from the repo-root .env, then: stops the running service, wipes
# the remote directory apart from data/ and .env, archives the tree, transfers
# it, unpacks it, rebuilds the image and starts the bot again.
#
# data/ is preserved because it holds the throttle state and the browser profile,
# which are worth more than they look - a profile a site waved through yesterday
# usually gets waved through again. .env is preserved because it is deliberately
# never transferred, so the server's copy is the only one.

set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$REPO_ROOT/.env"

# Files that make up a deployment. An explicit list rather than `tar .` so that
# secrets cannot be swept in by accident - .env and *.pem are never members.
# data/ is absent on purpose: the server's copy is the one that matters.
PAYLOAD=(
    bot
    config
    Dockerfile
    docker-compose.yml
    .dockerignore
    .env.example
    requirements.txt
    README.md
)

log()  { printf '==> %s\n' "$*"; }
die()  { printf 'deploy: %s\n' "$*" >&2; exit 1; }

# --- config -----------------------------------------------------------------

[ -f "$ENV_FILE" ] || die ".env not found at $ENV_FILE - copy .env.example to .env and fill it in."

# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a

missing=()
for var in DEPLOY_HOST DEPLOY_USER DEPLOY_SSH_KEY; do
    eval "value=\${$var:-}"
    [ -n "$value" ] || missing+=("$var")
done
[ ${#missing[@]} -eq 0 ] || die "missing in .env: ${missing[*]} (see .env.example)"

DEPLOY_PORT="${DEPLOY_PORT:-22}"
DEPLOY_PATH="${DEPLOY_PATH:-/home/$DEPLOY_USER/books-scraping-bot}"

# --- key --------------------------------------------------------------------

# expand ~, resolve relative paths against the repo
KEY="${DEPLOY_SSH_KEY/#\~/$HOME}"
case "$KEY" in /*) ;; *) KEY="$REPO_ROOT/$KEY" ;; esac
KEY_DIR="$(cd -- "$(dirname -- "$KEY")" 2>/dev/null && pwd)" \
    || die "no such directory: $(dirname -- "$KEY") (DEPLOY_SSH_KEY=$DEPLOY_SSH_KEY)"
KEY="$KEY_DIR/$(basename -- "$KEY")"
[ -f "$KEY" ] || die "SSH key not found: $KEY (DEPLOY_SSH_KEY=$DEPLOY_SSH_KEY)"

# ssh refuses a key others can read, with a wall of text that buries the fix.
mode="$(stat -f '%Lp' "$KEY" 2>/dev/null || stat -c '%a' "$KEY" 2>/dev/null || echo 600)"
case "$mode" in
    400|600|0400|0600) ;;
    *) die "SSH key $KEY has mode $mode; ssh requires 600 or stricter. Run: chmod 600 '$KEY'" ;;
esac

# --- remote path ------------------------------------------------------------

# This is rm -rf'd on the server, so refuse anything that is not plainly a
# dedicated deploy directory. "Two levels deep" is the load-bearing rule - it
# rules out /, /opt and friends in one go. The character allowlist keeps the
# path safe to single-quote into the remote commands below.
case "$DEPLOY_PATH" in
    *[!A-Za-z0-9._/-]*)     die "DEPLOY_PATH may only contain letters, digits, '.', '_', '-' and '/': $DEPLOY_PATH" ;;
    *..*)                   die "DEPLOY_PATH must not contain '..': $DEPLOY_PATH" ;;
    /home/*/?*|/Users/*/?*) ;;
    /home/*|/Users/*)       die "refusing to deploy to a bare home directory: $DEPLOY_PATH" ;;
    /*/?*)                  ;;
    *)                      die "DEPLOY_PATH must be absolute and at least two levels deep: $DEPLOY_PATH" ;;
esac

TARGET="$DEPLOY_USER@$DEPLOY_HOST"
ARCHIVE_NAME="bot-deploy.tar.gz"

# --- workspace and connection -----------------------------------------------

TMP="$(mktemp -d)"
# Kept short and outside $TMP: a control socket path over ~104 chars fails on macOS.
CTL="/tmp/.bot-deploy.$$"

cleanup() {
    ssh -O exit -o ControlPath="$CTL" "$TARGET" >/dev/null 2>&1 || true
    rm -rf -- "$TMP" "$CTL"
}
trap cleanup EXIT

# accept-new: don't hang on a prompt the first time, but still fail if a known
# host key *changes*. One multiplexed connection covers all three remote steps.
SSH_OPTS=(
    -i "$KEY"
    -o StrictHostKeyChecking=accept-new
    -o ControlMaster=auto
    -o ControlPath="$CTL"
    -o ControlPersist=60
)

# ssh takes -p, scp takes -P. -q: scp's progress meter would just restate the
# "transferring" line printed below it.
ssh_run()  { ssh -p "$DEPLOY_PORT" "${SSH_OPTS[@]}" "$TARGET" "$@"; }
scp_put()  { scp -q -P "$DEPLOY_PORT" "${SSH_OPTS[@]}" "$1" "$TARGET:$2"; }

log "deploying $REPO_ROOT -> $TARGET:$DEPLOY_PATH (port $DEPLOY_PORT)"

ssh_run "command -v docker >/dev/null 2>&1" \
    || die "docker is not installed on $TARGET"

# --- 1. stop the running service --------------------------------------------

# It bind-mounts data/, so it has to be down before the directory moves. The
# first deploy has no compose file yet, hence the `|| true`.
log "stopping the running service"
ssh_run "cd '$DEPLOY_PATH' 2>/dev/null && docker compose down --timeout 120 || true"

# --- 2. wipe the previous deployment, keeping data/ and .env ----------------

# Move-aside rather than a selective delete: the wipe stays a plain rm -rf of a
# path the checks above already vetted, and what survives is stated explicitly.
log "removing previous deployment at $DEPLOY_PATH"
ssh_run "set -e
    mkdir -p -- '$DEPLOY_PATH'
    rm -rf -- '$DEPLOY_PATH.old'
    mv -- '$DEPLOY_PATH' '$DEPLOY_PATH.old'
    mkdir -p -- '$DEPLOY_PATH'
    [ -e '$DEPLOY_PATH.old/data' ] && mv -- '$DEPLOY_PATH.old/data' '$DEPLOY_PATH/data'
    [ -e '$DEPLOY_PATH.old/.env' ] && mv -- '$DEPLOY_PATH.old/.env' '$DEPLOY_PATH/.env'
    rm -rf -- '$DEPLOY_PATH.old'
    # Created here rather than by the bind mount, which would make it root-owned
    # and unwritable by the container's uid 1000.
    mkdir -p -- '$DEPLOY_PATH/data'
    true"

# --- 3. archive -------------------------------------------------------------

log "archiving $(printf '%s ' "${PAYLOAD[@]}")"
for item in "${PAYLOAD[@]}"; do
    [ -e "$REPO_ROOT/$item" ] || die "payload item missing from repo: $item"
done

ARCHIVE="$TMP/$ARCHIVE_NAME"

# macOS bsdtar stores extended attributes (com.apple.provenance and friends) as
# pax headers that GNU tar on the server does not know. Probed rather than
# hardcoded because GNU tar has no --no-mac-metadata.
TAR_OPTS=()
for opt in --no-xattrs --no-mac-metadata --no-acls; do
    if tar "$opt" -cf /dev/null -T /dev/null >/dev/null 2>&1; then
        TAR_OPTS+=("$opt")
    fi
done

# COPYFILE_DISABLE stops macOS tar from adding ._* AppleDouble members.
# .venv/ and data/ are excluded simply by not being in PAYLOAD.
COPYFILE_DISABLE=1 tar czf "$ARCHIVE" \
    ${TAR_OPTS[@]+"${TAR_OPTS[@]}"} \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.pytest_cache' \
    --exclude='*.pem' \
    --exclude='.env' \
    -C "$REPO_ROOT" "${PAYLOAD[@]}"

# --- 4. transfer ------------------------------------------------------------

# wc -c, not du: du reports allocated blocks, which disagrees with what scp says.
log "transferring $(( $(wc -c < "$ARCHIVE") / 1024 ))KB archive"
scp_put "$ARCHIVE" "$DEPLOY_PATH/$ARCHIVE_NAME"

# --- 5. unpack and clean up the remote --------------------------------------

log "unpacking on the server"
ssh_run "tar xzf '$DEPLOY_PATH/$ARCHIVE_NAME' -C '$DEPLOY_PATH' && rm -f -- '$DEPLOY_PATH/$ARCHIVE_NAME'"

# --- 6. check the runtime config --------------------------------------------

# compose reads the bot token and the OpenRouter key from this file. It is never
# transferred, so on a fresh host it has to be put there once by hand.
ssh_run "[ -f '$DEPLOY_PATH/.env' ]" || die \
    "no .env on $TARGET:$DEPLOY_PATH - copy one there once (scp -i '$KEY' .env $TARGET:'$DEPLOY_PATH/'); later deploys preserve it."

# --- 7. build and start ------------------------------------------------------

log "building the image on the server"
ssh_run "cd '$DEPLOY_PATH' && docker compose build"

log "starting the bot"
ssh_run "cd '$DEPLOY_PATH' && docker compose up -d"

# --- 8. verify --------------------------------------------------------------

# A bot that dies on startup is otherwise indistinguishable from one nobody has
# messaged yet, so surface it here rather than an hour later.
log "service state"
ssh_run "cd '$DEPLOY_PATH' && docker compose ps && docker compose logs --tail 40 bot"

# --- local cleanup happens in the EXIT trap ---------------------------------

log "done"
