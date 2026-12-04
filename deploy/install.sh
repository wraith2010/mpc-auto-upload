#!/usr/bin/env bash
# Container-side install for service-upload. Run as root INSIDE the LXC
# container, from a checkout of this repo:
#
#     sudo ./deploy/install.sh
#
# Idempotent: safe to re-run for upgrades. It never overwrites an existing
# config or credentials, and only enables the timer once a token is present.
#
# Override any of these from the environment if your layout differs.
set -euo pipefail

SERVICE_USER="${SERVICE_USER:-svcupload}"
VIDEO_ROOT="${VIDEO_ROOT:-/srv/video}"           # the backup=0 data mount
STATE_DIR="${STATE_DIR:-/var/lib/service-upload}" # rootfs, backed up
CONFIG_DIR="${CONFIG_DIR:-/etc/service-upload}"
INSTALL_DIR="${INSTALL_DIR:-/opt/service-upload}"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -f "$REPO_DIR/pyproject.toml" ]] || { echo "can't find repo at $REPO_DIR" >&2; exit 1; }

log "Installing OS packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends ffmpeg python3 python3-venv ca-certificates

log "Service account: $SERVICE_USER"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

log "Directories"
if ! mountpoint -q "$VIDEO_ROOT"; then
    warn "$VIDEO_ROOT is not a mountpoint. It should be the backup=0 data mount (see docs/lxc-spec.md)."
fi
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"
install -d -m 0755 "$CONFIG_DIR" "$INSTALL_DIR"
for d in incoming work done assets; do
    if ! install -d -m 0775 -o "$SERVICE_USER" -g "$SERVICE_USER" "$VIDEO_ROOT/$d"; then
        warn "could not create/chown $VIDEO_ROOT/$d (on an unprivileged CT, fix ownership from the host with the mapped uid)"
    fi
done

log "Python venv in $INSTALL_DIR/venv"
[[ -x "$INSTALL_DIR/venv/bin/python" ]] || python3 -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade "$REPO_DIR"
install -m 0644 "$REPO_DIR/README.md" "$INSTALL_DIR/README.md"

log "Config"
if [[ -f "$CONFIG_DIR/config.yaml" ]]; then
    log "  keeping existing $CONFIG_DIR/config.yaml"
else
    sed -e "s#/PATH/TO/video#${VIDEO_ROOT}#g" \
        -e "s#/PATH/TO/state#${STATE_DIR}#g" \
        "$REPO_DIR/config.example.yaml" > "$CONFIG_DIR/config.yaml"
    chmod 0644 "$CONFIG_DIR/config.yaml"
    log "  wrote $CONFIG_DIR/config.yaml from the example; review it"
fi

log "systemd units"
install -m 0644 "$REPO_DIR/systemd/service-upload.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload.timer" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-web.service" /etc/systemd/system/
for unit in service-upload.service service-upload-web.service; do
    if [[ "$VIDEO_ROOT" != /srv/video || "$STATE_DIR" != /var/lib/service-upload ]]; then
        sed -i -e "s#/srv/video#${VIDEO_ROOT}#g" -e "s#/var/lib/service-upload#${STATE_DIR}#g" \
            "/etc/systemd/system/$unit"
    fi
    if [[ "$SERVICE_USER" != svcupload ]]; then
        sed -i "s#=svcupload\$#=${SERVICE_USER}#" "/etc/systemd/system/$unit"
    fi
done
systemctl daemon-reload

log "Dashboard"
if [[ ! -f "$CONFIG_DIR/env" ]]; then
    install -m 0640 -o root -g "$SERVICE_USER" /dev/null "$CONFIG_DIR/env"
    echo "# WEB_PASSWORD=change-me   # uncomment to require a password for the dashboard" > "$CONFIG_DIR/env"
    log "  wrote $CONFIG_DIR/env (dashboard password, off by default)"
fi
if [[ -d /etc/polkit-1/rules.d ]]; then
    sed "s#\"svcupload\"#\"${SERVICE_USER}\"#" "$REPO_DIR/deploy/50-service-upload.rules" \
        > /etc/polkit-1/rules.d/50-service-upload.rules
    log "  polkit rule installed: the dashboard's Run now button can start a run"
else
    warn "polkit isn't installed, so the dashboard's Run now button won't work (apt-get install polkitd, then re-run)"
fi
systemctl enable service-upload-web.service
systemctl restart service-upload-web.service
log "  dashboard: http://$(hostname -I 2>/dev/null | awk '{print $1}'):8086/ (port is dashboard.port in the config)"

missing=()
for f in "$STATE_DIR/client_secrets.json" "$STATE_DIR/token.json" \
         "$VIDEO_ROOT/assets/intro.mp4" "$VIDEO_ROOT/assets/preroll.mp4"; do
    [[ -f "$f" ]] || missing+=("$f")
done
for f in "$STATE_DIR/client_secrets.json" "$STATE_DIR/token.json"; do
    if [[ -f "$f" ]]; then chown "$SERVICE_USER:$SERVICE_USER" "$f"; chmod 0600 "$f"; fi
done

if ((${#missing[@]})); then
    warn "timer NOT enabled; still missing:"
    printf '         %s\n' "${missing[@]}" >&2
    echo "Copy them in, then re-run this script (or: systemctl enable --now service-upload.timer)."
else
    systemctl enable --now service-upload.timer
    log "timer enabled"
fi

log "Self-check"
runuser -u "$SERVICE_USER" -- env SERVICE_UPLOAD_CONFIG="$CONFIG_DIR/config.yaml" \
    "$INSTALL_DIR/venv/bin/service-upload" check || warn "check reported problems (see above)"
