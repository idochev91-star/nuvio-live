#!/bin/bash
# Nuvio Live hub on the NAS: Bulgarian TV guide + playback for the TVs, remote control for HA.
#
#   sudo bash install-hub.sh          first install (asks for your Elemental login)
#   sudo bash install-hub.sh update   fetch the newest hub code and rebuild
#   sudo bash install-hub.sh token    show the token Home Assistant needs
#
# Get it onto the NAS with:
#   curl -fsSL https://raw.githubusercontent.com/idochev91-star/nuvio-live/main/nas/install-hub.sh -o /volume2/media-stack/install-hub.sh
set -uo pipefail

REPO=idochev91-star/nuvio-live
STACK=/volume2/media-stack
ENVF=$STACK/settings.env
DEST=$STACK/nuvio-live
cd "$STACK" || { echo "!! $STACK not found"; exit 1; }
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
DCF="$DC --env-file $ENVF -f $STACK/docker-compose.yml"
getv() { grep -E "^$1=" "$ENVF" | head -1 | cut -d= -f2- | sed "s/^'//; s/'\$//"; }
ok() { echo "   ok  $*"; }
die() { echo "!! $*"; exit 1; }

if [ "${1:-}" = token ]; then
  echo "Home Assistant hub address: http://$(getv NAS_IP):7020"
  echo "Home Assistant hub token:   $(getv HUB_TOKEN)"
  exit 0
fi

echo "== 1. Hub code =="
tmp=$(mktemp -d)
curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/main" | tar xz -C "$tmp" \
  || die "couldn't download github.com/$REPO"
rm -rf "$DEST.new" && mv "$tmp"/nuvio-live-main "$DEST.new" && rm -rf "$DEST" && mv "$DEST.new" "$DEST"
rm -rf "$tmp"
ok "downloaded to $DEST"

if [ "${1:-}" != update ]; then
  echo "== 2. Settings =="
  if [ -z "$(getv ELEMENTAL_EMAIL)" ]; then
    read -r -p "   Elemental TV e-mail: " em
    read -r -s -p "   Elemental TV password: " pw; echo
    case "$em$pw" in *"'"*) die "the e-mail or password contains a ' character; add it to settings.env by hand";; esac
    {
      echo ""
      echo "# --- Nuvio Live hub (Elemental TV) ---"
      echo "ELEMENTAL_EMAIL='$em'"
      echo "ELEMENTAL_PASSWORD='$pw'"
    } >> "$ENVF"
    unset pw
    ok "Elemental login saved in settings.env"
  else
    ok "Elemental login already in settings.env"
  fi
  if [ -z "$(getv HUB_TOKEN)" ]; then
    echo "HUB_TOKEN=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> "$ENVF"
    ok "Home Assistant token created (sudo bash install-hub.sh token shows it)"
  fi
  grep -q '^CATCHUP_DAYS=' "$ENVF" || echo "CATCHUP_DAYS=7" >> "$ENVF"
  chmod 600 "$ENVF"

  echo "== 3. docker-compose.yml =="
  if ! grep -q "livehub:" docker-compose.yml; then
    cp docker-compose.yml "docker-compose.yml.bak-$(date +%Y%m%d%H%M)"
    cat > /tmp/livehub.yml <<'YML'
  livehub:
    build: ./nuvio-live/hub
    image: nuvio-live-hub:local
    container_name: livehub
    environment:
      TZ: ${TZ}
      ELEMENTAL_EMAIL: ${ELEMENTAL_EMAIL}
      ELEMENTAL_PASSWORD: ${ELEMENTAL_PASSWORD}
      HUB_TOKEN: ${HUB_TOKEN}
      CATCHUP_DAYS: ${CATCHUP_DAYS}
      RADARR_API_KEY: ${RADARR_API_KEY}
      SONARR_API_KEY: ${SONARR_API_KEY}
    volumes:
      - ${APPDATA}/livehub:/data
    ports:
      - "7020:7020"
    mem_limit: 256m
    restart: unless-stopped
    logging: *logging

YML
    awk 'FNR==NR{blk=blk $0 "\n"; next} /^networks:/{printf "%s", blk} {print}' /tmp/livehub.yml docker-compose.yml > /tmp/dc.new \
      && cat /tmp/dc.new > docker-compose.yml && rm -f /tmp/dc.new /tmp/livehub.yml
    ok "livehub service added (port 7020)"
  else
    ok "livehub service already in docker-compose.yml"
  fi

  # Favourites and TV names live in appdata/livehub: include them in the nightly backup.
  if [ -f nightly-backup.sh ] && ! grep -q "appdata/livehub" nightly-backup.sh; then
    sed -i 's|--ignore-failed-read settings.env|--ignore-failed-read appdata/livehub settings.env|' nightly-backup.sh \
      && grep -q "appdata/livehub" nightly-backup.sh && ok "added to the nightly backup"
  fi
fi

APPDATA=$(getv APPDATA); mkdir -p "${APPDATA:-$STACK/appdata}/livehub"
chown -R "$(getv PUID):$(getv PGID)" "${APPDATA:-$STACK/appdata}/livehub" 2>/dev/null

echo "== 4. Start =="
$DCF config -q || die "docker-compose.yml didn't validate (backup is next to it)"
$DCF build livehub >/dev/null && ok "image built"
$DCF up -d livehub >/dev/null && ok "livehub running"

echo "   waiting for the first guide download…"
for _ in $(seq 1 30); do
  st=$(curl -fs "http://127.0.0.1:7020/api/status" 2>/dev/null) && echo "$st" | grep -q '"last_refresh": [0-9]' && break
  sleep 3
done
if [ -n "${st:-}" ]; then
  echo "$st" | python3 -c '
import json,sys
s=json.load(sys.stdin)
print("   channels:", s["channels"], "| guide programmes:", s["guide"]["programmes"],
      "| days back:", s["guide_days_back"], "| sources:", s["sources_last_run"])
if s["last_error"]: print("   !! last error:", s["last_error"])' 2>/dev/null || echo "   $st"
else
  echo "!! hub not answering yet: $DC logs livehub"
fi
echo
echo "Done. On each TV: Nuvio Live → Live TV → ⚙ → hub http://$(getv NAS_IP):7020"
echo "Home Assistant token: sudo bash install-hub.sh token"
