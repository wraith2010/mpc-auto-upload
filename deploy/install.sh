#!/usr/bin/env bash
# Container-side install for service-upload. Run as root INSIDE the LXC
# container, from a checkout of this repo:
#
#     sudo ./deploy/install.sh
#
# Idempotent: safe to re-run for upgrades. It never overwrites an existing
# config or credentials, and never turns the upload timer on or off: that's yours
# (systemctl enable --now service-upload.timer), so a stopped timer survives deploys.
# Once installed from a git checkout, service-upload-deploy.timer re-runs it
# for every commit on main that passes CI (see deploy/auto-deploy.sh).
# AUTO_DEPLOY=0 leaves that timer off.
#
# Override any of these from the environment if your layout differs.
set -euo pipefail

SERVICE_USER="${SERVICE_USER:-svcupload}"
VIDEO_ROOT="${VIDEO_ROOT:-/srv/video}"           # the backup=0 data mount (work, done, assets)
WATCH_DIR="${WATCH_DIR:-/mnt/mpcstream}"         # the NAS share OBS records to, bind-mounted into the CT
STATE_DIR="${STATE_DIR:-/var/lib/service-upload}" # rootfs, backed up
CONFIG_DIR="${CONFIG_DIR:-/etc/service-upload}"
INSTALL_DIR="${INSTALL_DIR:-/opt/service-upload}"
AUTO_DEPLOY="${AUTO_DEPLOY:-1}"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }

# A dead network mount (the NAS share, or the data mount) makes anything that
# touches it block, so probe with a time limit. Prints ok, missing or hung.
PROBE_SECONDS="${PROBE_SECONDS:-15}"
probe() {
    local rc=0
    timeout -k 5 "$PROBE_SECONDS" stat -t -- "$1" >/dev/null 2>&1 || rc=$?
    case $rc in
        0) echo ok ;;
        124 | 137) echo hung ;;
        *) echo missing ;;
    esac
}
is_mount() { timeout -k 5 "$PROBE_SECONDS" mountpoint -q -- "$1" 2>/dev/null; }
hung_help() {
    warn "$1 isn't responding after ${PROBE_SECONDS}s: the network share behind it has probably dropped."
    warn "  on the Proxmox host: timeout 5 ls $2 || { umount -l $2; mount $2; }   then: pct reboot <ctid>"
}

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -f "$REPO_DIR/pyproject.toml" ]] || { echo "can't find repo at $REPO_DIR" >&2; exit 1; }

log "Installing OS packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends ffmpeg python3 python3-venv ca-certificates git fonts-dejavu-core

log "Service account: $SERVICE_USER"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

log "Directories"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"
install -d -m 0755 "$CONFIG_DIR" "$INSTALL_DIR"

video_state="$(probe "$VIDEO_ROOT")"
if [[ $video_state == hung ]]; then
    hung_help "$VIDEO_ROOT" "<the host path behind $VIDEO_ROOT>"
    warn "skipping $VIDEO_ROOT/work and $VIDEO_ROOT/assets; re-run once it responds"
else
    if ! is_mount "$VIDEO_ROOT"; then
        warn "$VIDEO_ROOT is not a mountpoint. It should be the backup=0 data mount (see docs/lxc-spec.md)."
    fi
    for d in work assets media shorts; do
        if ! timeout -k 5 "$PROBE_SECONDS" install -d -m 0775 -o "$SERVICE_USER" -g "$SERVICE_USER" "$VIDEO_ROOT/$d"; then
            warn "could not create/chown $VIDEO_ROOT/$d (on an unprivileged CT, fix ownership from the host with the mapped uid)"
        fi
    done
fi

log "NAS share: $WATCH_DIR"
watch_state="$(probe "$WATCH_DIR")"
case $watch_state in
    hung) hung_help "$WATCH_DIR" /mnt/nas/mpcstream ;;
    missing)
        warn "$WATCH_DIR doesn't exist. It should be the NAS share, bind-mounted from the host:"
        warn "  pct set <ctid> -mpN /mnt/nas/mpcstream,mp=$WATCH_DIR,backup=0,ro=1   (then restart the CT)"
        ;;
    ok)
        if is_mount "$WATCH_DIR"; then
            log "  mounted and responding"
        else
            warn "$WATCH_DIR is a plain folder, not the NAS share bind-mounted from the host"
        fi
        ;;
esac

log "Python venv in $INSTALL_DIR/venv"
[[ -x "$INSTALL_DIR/venv/bin/python" ]] || python3 -m venv "$INSTALL_DIR/venv"
# Exactly the versions CI tested, so rolling back to an older commit restores its packages too.
"$INSTALL_DIR/venv/bin/pip" install -q --require-hashes -r "$REPO_DIR/requirements.lock"
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade --no-deps "$REPO_DIR"
"$INSTALL_DIR/venv/bin/pip" check
install -m 0644 "$REPO_DIR/README.md" "$INSTALL_DIR/README.md"
# What's installed, for the dashboard's footer and System page.
if git -C "$REPO_DIR" rev-parse --verify -q HEAD >/dev/null; then
    git -C "$REPO_DIR" log -1 --format='%H%n%h%n%s%n%ct' |
        python3 -c 'import json, sys, time
c, short, subject, ts = sys.stdin.read().splitlines()[:4]
print(json.dumps({"commit": c, "short": short, "subject": subject, "committed_at": int(ts), "installed_at": int(time.time())}))'         > "$INSTALL_DIR/build.json"
fi

log "Config"
if [[ -f "$CONFIG_DIR/config.yaml" ]]; then
    log "  keeping existing $CONFIG_DIR/config.yaml"
    # The wait after OBS finishes went from 10 minutes to an hour. Matches only the line this
    # script wrote originally, so a value set by hand is left alone.
    if grep -qE "^  min_age_minutes: 10 +# file must be this old AND" "$CONFIG_DIR/config.yaml"; then
        cp -p "$CONFIG_DIR/config.yaml" "$CONFIG_DIR/config.yaml.bak-$(date +%Y%m%d-%H%M%S)"
        sed -i -E "s/^  min_age_minutes: 10 +# file must be this old AND.*/  min_age_minutes: 60             # wait this long after the last write/"             "$CONFIG_DIR/config.yaml"
        log "  min_age_minutes changed from 10 to 60 (backup kept next to the config)"
    fi
    old_watch="$VIDEO_ROOT/incoming"
    if grep -qE "^  watch_dir: ${old_watch}( |$)" "$CONFIG_DIR/config.yaml"; then
        if [[ $watch_state == ok ]] && is_mount "$WATCH_DIR"; then
            cp -p "$CONFIG_DIR/config.yaml" "$CONFIG_DIR/config.yaml.bak-$(date +%Y%m%d-%H%M%S)"
            sed -i "s#^  watch_dir: ${old_watch}#  watch_dir: ${WATCH_DIR}#" "$CONFIG_DIR/config.yaml"
            log "  watch_dir moved from $old_watch to $WATCH_DIR (backup kept next to the config)"
        else
            warn "config still watches $old_watch; mount the NAS share at $WATCH_DIR and re-run to switch"
        fi
    fi
else
    sed -e "s#/PATH/TO/incoming#${WATCH_DIR}#g" \
        -e "s#/PATH/TO/video#${VIDEO_ROOT}#g" \
        -e "s#/PATH/TO/state#${STATE_DIR}#g" \
        "$REPO_DIR/config.example.yaml" > "$CONFIG_DIR/config.yaml"
    chmod 0644 "$CONFIG_DIR/config.yaml"
    log "  wrote $CONFIG_DIR/config.yaml from the example; review it"
fi

log "systemd units"
# The shorts timers are turned on once, when first installed; after that they're yours.
new_shorts=0
[[ -f /etc/systemd/system/service-upload-publish.timer ]] || new_shorts=1
new_alerts=0
[[ -f /etc/systemd/system/service-upload-alerts.timer ]] || new_alerts=1
install -m 0644 "$REPO_DIR/systemd/service-upload.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload.timer" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-web.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-shorts.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-shorts.timer" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-publish.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-publish.timer" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-alerts.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-alerts.timer" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-deploy.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/service-upload-deploy.timer" /etc/systemd/system/
install -d -m 0755 "$INSTALL_DIR/bin"
install -m 0755 "$REPO_DIR/deploy/auto-deploy.sh" "$INSTALL_DIR/bin/auto-deploy"
for unit in service-upload.service service-upload-web.service service-upload-shorts.service \
    service-upload-publish.service service-upload-alerts.service; do
    if [[ "$VIDEO_ROOT" != /srv/video || "$STATE_DIR" != /var/lib/service-upload ||
          "$WATCH_DIR" != /mnt/mpcstream ]]; then
        sed -i -e "s#/srv/video#${VIDEO_ROOT}#g" -e "s#/var/lib/service-upload#${STATE_DIR}#g" \
            -e "s#/mnt/mpcstream#${WATCH_DIR}#g" \
            "/etc/systemd/system/$unit"
    fi
    if [[ "$SERVICE_USER" != svcupload ]]; then
        sed -i "s#=svcupload\$#=${SERVICE_USER}#" "/etc/systemd/system/$unit"
    fi
done
systemctl daemon-reload

if ((new_shorts)); then
    systemctl enable --now service-upload-shorts.timer service-upload-publish.timer
    log "  shorts jobs on: nothing is published until someone approves it on the dashboard"
fi

if ((new_alerts)); then
    systemctl enable --now service-upload-alerts.timer
    log "  alerts on: set the admin email on the dashboard's System page"
fi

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

log "Continuous deployment"
if [[ ! -f "$CONFIG_DIR/deploy.env" ]]; then
    cat > "$CONFIG_DIR/deploy.env" <<EOF
# Settings for service-upload-deploy (deploy/auto-deploy.sh).
SRC_DIR=$REPO_DIR
BRANCH=main
GITHUB_REPO=wraith2010/mpc-auto-upload
# Only check runs whose names start with this must pass.
CHECK_PREFIX=test
# No deploys on these days between these local times (the service).
FREEZE_DAYS="Sun"
FREEZE_FROM=0700
FREEZE_TO=1400
SERVICE_USER=$SERVICE_USER
STATE_DIR=$STATE_DIR
CONFIG_DIR=$CONFIG_DIR
INSTALL_DIR=$INSTALL_DIR
VIDEO_ROOT=$VIDEO_ROOT
WATCH_DIR=$WATCH_DIR
# GITHUB_TOKEN=   # only if the repo becomes private (read-only, checks scope)
EOF
    chmod 0600 "$CONFIG_DIR/deploy.env"
    log "  wrote $CONFIG_DIR/deploy.env"
fi
if [[ $AUTO_DEPLOY == 0 ]]; then
    systemctl disable --now service-upload-deploy.timer 2>/dev/null || true
    log "  auto-deploy off (AUTO_DEPLOY=0)"
elif git -C "$REPO_DIR" rev-parse --verify -q HEAD >/dev/null; then
    systemctl enable --now service-upload-deploy.timer
    log "  auto-deploy on: commits to main that pass CI install themselves (journalctl -u service-upload-deploy)"
else
    warn "$REPO_DIR isn't a git checkout, so auto-deploy stays off"
fi

missing=()
for f in "$STATE_DIR/client_secrets.json" "$STATE_DIR/token.json"; do
    [[ -f "$f" ]] || missing+=("$f")
done
if [[ $video_state == hung ]]; then
    missing+=("$VIDEO_ROOT/assets/intro.mp4 (couldn't check: $VIDEO_ROOT isn't responding)")
elif [[ $(probe "$VIDEO_ROOT/assets/intro.mp4") != ok ]]; then
    missing+=("$VIDEO_ROOT/assets/intro.mp4")
fi
for f in "$STATE_DIR/client_secrets.json" "$STATE_DIR/token.json"; do
    if [[ -f "$f" ]]; then chown "$SERVICE_USER:$SERVICE_USER" "$f"; chmod 0600 "$f"; fi
done

if ((${#missing[@]})); then
    warn "still missing:"
    printf '         %s\n' "${missing[@]}" >&2
    echo "Upload them on the dashboard's System page, or copy them in and re-run this script."
fi
if systemctl is-active -q service-upload.timer; then
    log "Upload timer: on"
else
    log "Upload timer: off (turn it on with: systemctl enable --now service-upload.timer)"
fi

log "Self-check"
if [[ $video_state == hung || $watch_state == hung ]]; then
    warn "skipped: it would hang on the share that isn't responding (see above)"
else
    timeout -k 5 120 runuser -u "$SERVICE_USER" -- env SERVICE_UPLOAD_CONFIG="$CONFIG_DIR/config.yaml" \
        "$INSTALL_DIR/venv/bin/service-upload" check || warn "check reported problems (see above)"
fi
