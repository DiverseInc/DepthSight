#!/bin/bash

# --- DepthSight "One-Click" Universal Deployer ---
# Supports: Vultr, Contabo, DigitalOcean, and local Linux servers.
# Environment: Ubuntu 22.04+ recommended.

set -e

# Colors for UI
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}------------------------------------------------"
echo "    ____             __  __   _____ _       __    __ "
echo "   / __ \___  ____  / /_/ /_ / ___/(_)___ _/ /_  / /_"
echo "  / / / / _ \/ __ \/ __/ __ \\\\__ \/ / __ \`/ __ \/ __/"
echo " / /_/ /  __/ /_/ / /_/ / / /__/ / / /_/ / / / / /_  "
echo "/_____/\___/ .___/\__/_/ /_/____/_/\__, /_/ /_/\__/  "
echo "          /_/                     /____/             "
echo -e "------------------------------------------------${NC}"

# UI Helpers
spinner() {
    local pid=$1
    local delay=0.1
    local spinstr='|/-\'
    while [ "$(ps a | awk '{print $1}' | grep $pid)" ]; do
        local temp=${spinstr#?}
        printf " [%c]  " "$spinstr"
        local spinstr=$temp${spinstr%"$temp"}
        sleep $delay
        printf "\b\b\b\b\b\b"
    done
    printf "    \b\b\b\b"
}

run_with_progress() {
    local message=$1
    shift
    echo -n -e "${BLUE}[*] $message...${NC}"
    "$@" > /dev/null 2>&1 &
    spinner $!
    echo -e "${GREEN} DONE!${NC}"
}

# 1. Root Check
if [ "$EUID" -ne 0 ]; then
  echo -e "${RED}[!] Please run as root (use sudo).${NC}"
  exit 1
fi

# 2. Self-healing (Fix CRLF issues if files were uploaded from Windows)
echo -e "${BLUE}[*] Sanitizing file endings (CRLF -> LF)...${NC}"
find . -type f -name "*.sh" -exec sed -i 's/\r$//' {} +
find . -type f -name "Caddyfile" -exec sed -i 's/\r$//' {} +
# CRLF sanitization for .env: only the canonical filenames, NOT a broad glob.
# A previous `find -name ".env*"` once matched a literal ".env\r" file that
# Elestio's first deploy created from a CRLF template, leaving a stale shadow
# that any later .env* glob could clobber the live file with. See git history
# of this file and ops/scripts/smoke-test.sh for the regression watchdog.
for f in .env .env.example .env.local .env.production; do
    [ -f "$f" ] && sed -i 's/\r$//' "$f"
done
find . -type f -name "Dockerfile*" -exec sed -i 's/\r$//' {} +

# 3. Initial System Setup
export DEBIAN_FRONTEND=noninteractive
export UCF_FORCE_CONFFOLD=1
apt-get update > /dev/null 2>&1
run_with_progress "Updating system packages" apt-get upgrade -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"
run_with_progress "Installing base utilities" apt-get install -y -o Dpkg::Options::="--force-confold" -o Dpkg::Options::="--force-confdef" curl wget git openssl jq ufw

# Setup Swap
if [ ! -f /swapfile ]; then
    run_with_progress "Setting up 4GB swap file" sh -c "fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab"
fi

# Firewall
run_with_progress "Configuring Firewall" sh -c "ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable"

# Docker
if ! [ -x "$(command -v docker)" ]; then
    run_with_progress "Installing Docker Engine" sh -c "curl -fsSL https://get.docker.com | sh"
fi

# 3. Project Setup
if [ -f "deploy.sh" ] && [ -d "api" ]; then
    echo -e "${BLUE}[*] Detected local project files. Skipping clone...${NC}"
    PROJECT_DIR=$(pwd)
else
    PROJECT_DIR="/opt/depthsight"
    # Deploy THIS fork, never upstream. This script is inherited from upstream,
    # so its clone URL pointed at upstream: a fresh deploy onto a box with no
    # project files yet would silently install upstream's code and branding,
    # and then generate our .env on top of it.
    DEPLOY_REPO_URL="https://github.com/DiverseInc/DepthSight.git"
    DEPLOY_REPO_SLUG="DiverseInc/DepthSight"

    # Normalise a git URL to "owner/repo" so the checks below compare
    # repositories and not URL spelling (https/ssh/git@, with or without .git).
    repo_slug() {
        local slug="$1"
        slug="${slug%.git}"
        slug="${slug#ssh://git@github.com/}"
        slug="${slug#git@github.com:}"
        slug="${slug#https://github.com/}"
        slug="${slug#http://github.com/}"
        slug="${slug%/}"
        printf '%s' "$slug"
    }

    if [ "$(repo_slug "$DEPLOY_REPO_URL")" != "$DEPLOY_REPO_SLUG" ]; then
        echo -e "${RED}[!] FATAL: the configured deploy URL is not ${DEPLOY_REPO_SLUG}.${NC}"
        echo -e "${RED}[!] Refusing to deploy the wrong product.${NC}"
        exit 1
    fi

    if [ ! -d "$PROJECT_DIR/.git" ]; then
        echo -e "${BLUE}[*] Cloning DepthSight repository from ${DEPLOY_REPO_URL}...${NC}"
        apt-get update && apt-get install -y git
        if ! git clone "$DEPLOY_REPO_URL" "$PROJECT_DIR"; then
            echo -e "${RED}[!] FATAL: git clone of ${DEPLOY_REPO_URL} failed.${NC}"
            echo -e "${RED}[!] Refusing to continue: DepthSight was not installed.${NC}"
            exit 1
        fi
    fi
    cd "$PROJECT_DIR"

    # The checkout must really be this fork before .env is generated on top of
    # it: a box that already holds another repository in /opt/depthsight would
    # otherwise be deployed silently.
    ACTUAL_REPO_URL=$(git config --get remote.origin.url 2>/dev/null || echo "")
    ACTUAL_REPO_SLUG=$(repo_slug "$ACTUAL_REPO_URL")
    if [ "$ACTUAL_REPO_SLUG" != "$DEPLOY_REPO_SLUG" ]; then
        echo -e "${RED}[!] FATAL: ${PROJECT_DIR} is not a checkout of ${DEPLOY_REPO_SLUG}.${NC}"
        echo -e "${RED}[!] Found origin: ${ACTUAL_REPO_URL:-<none>}${NC}"
        echo -e "${RED}[!] Refusing to deploy the wrong product.${NC}"
        exit 1
    fi
    echo -e "${GREEN}[+] Deploying DepthSight from ${ACTUAL_REPO_URL}${NC}"
fi

# 4. Environment Configuration
if [ ! -f .env ]; then
    echo -e "${BLUE}[*] Generating secure .env configuration...${NC}"
    cp .env.example .env
    
    # Generate random secrets
    JWT_SECRET=$(openssl rand -base64 32)
    CONFIRMATION_SECRET=$(openssl rand -base64 32)
    API_SECRET=$(openssl rand -base64 32)
    FERNET_KEY=$(python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" 2>/dev/null || echo "replace_with_fernet_key")
    
    sed -i "s|JWT_SECRET_KEY=.*|JWT_SECRET_KEY=$JWT_SECRET|g" .env
    sed -i "s|CONFIRMATION_SECRET_KEY=.*|CONFIRMATION_SECRET_KEY=$CONFIRMATION_SECRET|g" .env
    sed -i "s|API_KEY_SECRET=.*|API_KEY_SECRET=$API_SECRET|g" .env
    sed -i "s|API_ENCRYPTION_KEY=.*|API_ENCRYPTION_KEY=$FERNET_KEY|g" .env
    
    # Generate unique Redis/Postgres passwords
    POSTGRES_PASS=$(openssl rand -hex 16)
    sed -i "s|POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$POSTGRES_PASS|g" .env
    
    REDIS_BASE_PASS=$(openssl rand -hex 12)
    sed -i "s|REDIS_PASSWORD=.*|REDIS_PASSWORD=$REDIS_BASE_PASS|g" .env
    
    for SVC in API WEBSOCKET BOT CELERY MARKET_DATA; do
        PASS=$(openssl rand -hex 12)
        sed -i "s|REDIS_${SVC}_PASSWORD=.*|REDIS_${SVC}_PASSWORD=$PASS|g" .env
    done
fi

# 5. Smart Networking (IP & Mode Detection)
IP=$(curl -s -4 --max-time 2 https://ifconfig.me || hostname -I | tr ' ' '\n' | grep -v ':' | head -n 1)
DOMAIN=""
EMAIL="admin@example.com"
START_BITCART="n"
PROTOCOL="http"

# We check for /dev/tty to support interactivity even in pipes (curl | bash)
if [ -c /dev/tty ]; then
    echo -e "${BLUE}[?] Are you deploying to a Public Cloud Server (Vultr/Contabo)? (y/N):${NC}"
    read -r IS_PUBLIC < /dev/tty
    IS_PUBLIC=$(echo "$IS_PUBLIC" | tr -d '\r' | tr '[:upper:]' '[:lower:]')
    case "$IS_PUBLIC" in
        *y*|*yes*|*у*|*д*|*да*)
            IS_PUBLIC="y"
            ;;
        *)
            IS_PUBLIC="n"
            ;;
    esac
    
    if [ "$IS_PUBLIC" == "y" ]; then
        echo -e "${BLUE}[?] Enter your domain (or leave blank for ${IP}.sslip.io):${NC}"
        read -r DOMAIN < /dev/tty
        DOMAIN=$(echo "$DOMAIN" | tr -d '\r' | xargs)
        [ -z "$DOMAIN" ] && DOMAIN="${IP}.sslip.io"
        PROTOCOL="https"
        SITE_ADDRESS="$DOMAIN"

        echo -e "${BLUE}[?] Enter your email for SSL alerts (Let's Encrypt):${NC}"
        read -r EMAIL < /dev/tty
        EMAIL=$(echo "$EMAIL" | tr -d '\r' | xargs)

        echo -e "${BLUE}[?] Enable Bitcart (Crypto Payments)? (y/N):${NC}"
        read -r START_BITCART < /dev/tty
        START_BITCART=$(echo "$START_BITCART" | tr -d '\r' | tr '[:upper:]' '[:lower:]')
        case "$START_BITCART" in
            *y*|*yes*|*у*|*д*|*да*)
                START_BITCART="y"
                ;;
            *)
                START_BITCART="n"
                ;;
        esac
    else
        # Local/Private mode - Fast track
        DOMAIN=$(hostname -I | awk '{print $1}')
        PROTOCOL="http"
        SITE_ADDRESS="http://$DOMAIN"
        echo -e "${GREEN}[+] Local mode detected. System will be available at http://$DOMAIN${NC}"
    fi
else
    # Truly non-interactive mode (e.g. cloud-init)
    DOMAIN="${IP}.sslip.io"
    PROTOCOL="https"
    SITE_ADDRESS="$DOMAIN"
fi

# Update .env with networking
sed -i "s|PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=$PROTOCOL://$DOMAIN|g" .env
sed -i "s|VITE_API_URL=.*|VITE_API_URL=$PROTOCOL://$DOMAIN|g" .env
if grep -q "^API_DOMAIN=" .env; then
    sed -i "s|API_DOMAIN=.*|API_DOMAIN=$DOMAIN|g" .env
else
    sed -i "s|PUBLIC_BASE_URL=.*|&\nAPI_DOMAIN=$DOMAIN|g" .env
fi
WS_PROTO="ws"
[ "$PROTOCOL" == "https" ] && WS_PROTO="wss"
sed -i "s|VITE_WS_URL=.*|VITE_WS_URL=$WS_PROTO://$DOMAIN/ws|g" .env
CORS_VAL="http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:8765,http://127.0.0.1:8765,$PROTOCOL://$DOMAIN"
sed -i "/CORS_ORIGINS=/d" .env
echo "CORS_ORIGINS=$CORS_VAL" >> .env

# Force Docker internal names and Production settings
sed -i "s|POSTGRES_HOST=.*|POSTGRES_HOST=postgres|g" .env
sed -i "s|REDIS_HOST=.*|REDIS_HOST=redis|g" .env
sed -i "s|ACTIVE_TRADING_ENVIRONMENT=.*|ACTIVE_TRADING_ENVIRONMENT=mainnet|g" .env
sed -i "s|MARKET_DATA_FANOUT_MODE=.*|MARKET_DATA_FANOUT_MODE=redis|g" .env

# Export for Caddy and other settings
sed -i "/DOMAIN=/d" .env
sed -i "/ADMIN_EMAIL=/d" .env
sed -i "/EMAIL_CONFIRMATION_ENABLED=/d" .env
sed -i "/IS_CENTRAL_HUB=/d" .env
echo "DOMAIN=$SITE_ADDRESS" >> .env
echo "ADMIN_EMAIL=$EMAIL" >> .env
echo "EMAIL_CONFIRMATION_ENABLED=false" >> .env
echo "IS_CENTRAL_HUB=false" >> .env

# 5b. The commit the running api publishes
#
# The api publishes the commit it was BUILT from as the `commit` field of
# GET /api/v1/status, and the AGPL-3.0 section 13 offer at /source points a
# reader at the archive of that commit. The commit is computed in EXACTLY ONE
# place -- ops/scripts/record_deployed_commit.sh -- and every deploy path
# that STARTS the api has to hand that value to the container.
#
# The two lines below are the product's shape:
#
#     PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
#     export PUBLISH_COMMIT
#
# The export is a SEPARATE line on purpose: `export X=$(cmd)` returns 0
# whatever `cmd` returned, so it would MASK a refused stamp and the install
# would carry on with an EMPTY commit.
#
# The stamp is taken AFTER .env exists (the stamp script refuses without it:
# .env holds the live secrets and it is the operator's file) and BEFORE the
# compose up below (the api has to be STARTED with the stamp already in its
# environment).
#
# WHY A REFUSED STAMP DOES NOT STOP THE INSTALL: the installer is the
# product and the commit is metadata. This script does NOT verify the origin
# in the "Detected local project files" branch (deploy.sh:89-91) -- it
# installs whatever checkout it finds -- and the stamp script refuses for
# reasons that have nothing to do with the origin: a directory that is not a
# git checkout at all, a checkout with local changes, a commit that is not
# published on main, and a remote it cannot reach. Stopping the install
# there would leave a fresh box with NO product at all, so the stamp step
# does not abort the install: errexit is off for the ONE line that asks for
# the stamp, a refused stamp leaves PUBLISH_COMMIT EMPTY, and the refusal is
# reported loudly below. The api then publishes NO commit -- no commit
# rather than a wrong commit.
#
# AND THE INSTALL'S OWN STATUS IS NOT A SUCCESS: OWNER'S DECISION,
# 2026-12-04 ("Yes, red badge") -- a deploy that finishes without
# publishing the commit must not report success. So an install that did not
# publish the commit ends with a non-zero status and no SUCCESS banner (see
# the end of this script), the same way the CI/CD pipeline's post-deploy
# hook now reports FAILED. The site is up either way: the containers are
# started before that status is decided.
set +e
PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
export PUBLISH_COMMIT
set -e
if [ -z "$PUBLISH_COMMIT" ]; then
    echo -e "${RED}[!] The commit stamp was REFUSED -- the reason is printed above.${NC}"
    echo -e "${RED}[!] The install continues, but the api will publish NO commit:${NC}"
    echo -e "${RED}[!] the source offer at /source will name no commit for this build.${NC}"
else
    echo -e "${GREEN}[+] This deployment publishes commit ${PUBLISH_COMMIT}${NC}"
fi

# 6. Start Engine
COMPOSE_CMD="docker compose"
if [ "$START_BITCART" == "y" ] || [ "$START_BITCART" == "Y" ]; then
    echo -e "${BLUE}[*] Starting DepthSight with Bitcart...${NC}"
    $COMPOSE_CMD -f docker-compose.yml -f docker-compose.bitcart.yml up -d --build
else
    echo -e "${BLUE}[*] Starting DepthSight (Standard)...${NC}"
    $COMPOSE_CMD up -d --build
fi

# 7. Setup Auto-Updater Cron Job on Host
echo -e "${BLUE}[*] Configuring host-side cron job for auto-updates...${NC}"
CRON_JOB="* * * * * root if [ -f $PROJECT_DIR/data/.update_trigger ]; then rm $PROJECT_DIR/data/.update_trigger && bash $PROJECT_DIR/update.sh >> $PROJECT_DIR/logs/update.log 2>&1; fi"

if ! grep -q "update_trigger" /etc/crontab; then
    echo "$CRON_JOB" >> /etc/crontab
    # Restart cron daemon to apply changes immediately
    if systemctl is-active --quiet cron; then
        systemctl restart cron
    elif systemctl is-active --quiet crond; then
        systemctl restart crond
    else
        service cron restart >/dev/null 2>&1 || service crond restart >/dev/null 2>&1 || true
    fi
    echo -e "${GREEN}[+] Cron job successfully configured in /etc/crontab${NC}"
else
    echo -e "${GREEN}[+] Cron job already configured in /etc/crontab${NC}"
fi

# 8. The install's own status
#
# OWNER'S DECISION, 2026-12-04 ("Yes, red badge"): a deploy that finishes
# without publishing the commit must not report success. The site IS up at
# this point -- the containers are running -- so this status is a true
# report of a step that did not do its job and not a false alarm about the
# site: the running build names no commit, so the source offer at /source
# cannot name the build's commit.
if [ -z "$PUBLISH_COMMIT" ]; then
    echo -e "${RED}------------------------------------------------"
    echo "[!] DepthSight is installed and running at $PROTOCOL://$DOMAIN,"
    echo "[!] but this deployment does NOT publish a commit, so the deploy"
    echo "[!] is reported FAILED. The reason is in the log above."
    echo "------------------------------------------------${NC}"
    exit 1
fi

echo -e "${GREEN}------------------------------------------------"
echo "[+] SUCCESS! DepthSight is rising."
echo "[+] URL: $PROTOCOL://$DOMAIN"
echo "------------------------------------------------${NC}"
