#!/usr/bin/env bash
# Continuous deployment, pull-based. Runs as root on the container from
# service-upload-deploy.timer. Nothing reaches in: no open ports, no SSH keys,
# no secrets in GitHub.
#
# Each pass:
#   1. fetch the branch; nothing new -> done
#   2. ask GitHub whether CI passed for the new commit; not yet -> try later
#   3. not during the Sunday freeze window, not while a pipeline run holds the lock
#   4. check out the commit, run deploy/install.sh, smoke-test
#   5. on failure, check out the previous commit, reinstall, and skip the bad
#      commit until a newer one arrives
#
# What it did is written to $STATE_DIR/deploy.json (and the install output to
# deploy.log) for the dashboard, and to the journal:
#     journalctl -u service-upload-deploy -e
#
# Settings: /etc/service-upload/deploy.env (written by install.sh).
#
# The whole body is a function so bash has read all of it before install.sh
# replaces this file mid-run.
set -euo pipefail

main() {
    SRC_DIR=/opt/service-upload/src
    BRANCH=main
    GITHUB_REPO=wraith2010/mpc-auto-upload
    CHECK_PREFIX="test"
    FREEZE_DAYS="Sun"   # no deploys on these days (date +%a) ...
    FREEZE_FROM=0700    # ... between these local times (HHMM)
    FREEZE_TO=1400
    SERVICE_USER=svcupload
    STATE_DIR=/var/lib/service-upload
    CONFIG_DIR=/etc/service-upload
    INSTALL_DIR=/opt/service-upload
    local env_file=${DEPLOY_ENV:-/etc/service-upload/deploy.env}
    if [[ -f $env_file ]]; then
        set -a
        # shellcheck source=/dev/null
        . "$env_file"
        set +a
    fi
    STATUS_FILE=$STATE_DIR/deploy.json
    LOG_FILE=$STATE_DIR/deploy.log
    LOCK_FILE=${LOCK_FILE:-$STATE_DIR/state.json.lock}

    cd "$SRC_DIR" || { record error "source checkout $SRC_DIR is missing"; return 1; }
    if ! git fetch --quiet origin "$BRANCH"; then
        record error "git fetch from origin failed"
        return 1
    fi
    local current target
    current=$(git rev-parse HEAD)
    target=$(git rev-parse FETCH_HEAD)

    if [[ $current == "$target" ]]; then
        record up-to-date "running $(describe "$current")" commit="$current" target=
        return 0
    fi
    if [[ $target == "$(field failed_commit)" ]]; then
        record blocked "$(describe "$target") failed to deploy and was rolled back; waiting for a newer commit" \
            target="$target"
        return 0
    fi

    local ci
    ci=$(python3 "$SRC_DIR/deploy/ci_status.py" "$GITHUB_REPO" "$target" "$CHECK_PREFIX") || ci=error
    case $ci in
        success) ;;
        pending)
            record waiting "CI hasn't finished for $(describe "$target")" target="$target"
            return 0 ;;
        failure)
            record ci-failed "CI failed for $(describe "$target"); not deploying it" target="$target"
            return 0 ;;
        *)
            record error "couldn't read CI status from GitHub for $(describe "$target")" target="$target"
            return 1 ;;
    esac

    if in_freeze; then
        record frozen "$(describe "$target") is ready; holding it until after the service ($FREEZE_DAYS $FREEZE_FROM-$FREEZE_TO)" \
            target="$target"
        return 0
    fi
    if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
        record error "$SRC_DIR has local edits; not touching it (git stash or git checkout -- . there)" target="$target"
        return 1
    fi

    # The pipeline takes this lock for each run (and for release). Holding it
    # means no render or upload is cut off by the reinstall.
    if [[ ! -e $LOCK_FILE ]]; then
        install -m 0644 -o "$SERVICE_USER" -g "$SERVICE_USER" /dev/null "$LOCK_FILE"
    fi
    exec 9<"$LOCK_FILE"
    if ! flock -n 9; then
        record busy "a pipeline run is in progress; will deploy $(describe "$target") after it" target="$target"
        return 0
    fi
    # Nor while shorts are being made or published.
    local job fd
    for job in make publish; do
        local lock=$STATE_DIR/shorts-$job.lock
        [[ -e $lock ]] || install -m 0644 -o "$SERVICE_USER" -g "$SERVICE_USER" /dev/null "$lock"
        exec {fd}<"$lock"
        if ! flock -n "$fd"; then
            record busy "shorts are being worked on; will deploy $(describe "$target") after" target="$target"
            return 0
        fi
    done

    record deploying "deploying $(describe "$target")" target="$target" previous="$current"
    : >"$LOG_FILE"
    chmod 0644 "$LOG_FILE"
    if install_at "$target"; then
        record deployed "deployed $(describe "$target")" commit="$target" target= failed_commit= \
            deployed_at="$(date +%s)"
        return 0
    fi

    echo "=== deploy failed; rolling back to $(describe "$current")" | tee -a "$LOG_FILE"
    if install_at "$current"; then
        record rolled-back "$(describe "$target") failed to deploy; rolled back to $(describe "$current")" \
            commit="$current" target= failed_commit="$target"
    else
        record broken "$(describe "$target") failed and the rollback to $(describe "$current") failed too; needs a person" \
            failed_commit="$target"
    fi
    return 1
}

# Check out a commit, install it, and make sure it runs.
install_at() {
    local sha=$1
    {
        echo "=== $(date '+%F %T') installing $(describe "$sha")"
        git -c advice.detachedHead=false checkout --quiet --detach "$sha" &&
            "$SRC_DIR/deploy/install.sh" &&
            smoke_test
    } 2>&1 | tee -a "$LOG_FILE"
}

smoke_test() {
    echo "=== smoke test"
    runuser -u "$SERVICE_USER" -- env SERVICE_UPLOAD_CONFIG="$CONFIG_DIR/config.yaml" \
        "$INSTALL_DIR/venv/bin/service-upload" status >/dev/null || { echo "service-upload status failed"; return 1; }
    sleep 3
    systemctl is-active --quiet service-upload-web || { echo "service-upload-web isn't running"; return 1; }
    echo "ok"
}

in_freeze() {
    local day now
    day=$(LC_ALL=C date +%a)
    now=$(date +%H%M)
    [[ " $FREEZE_DAYS " == *" $day "* ]] && ((10#$now >= 10#$FREEZE_FROM && 10#$now < 10#$FREEZE_TO))
}

describe() {
    git log -1 --format='%h "%s"' "$1" 2>/dev/null || echo "${1:0:7}"
}

field() {
    python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")
except Exception: print("")' "$STATUS_FILE" "$1"
}

# record STATUS MESSAGE [key=value ...]: update deploy.json (empty value clears a key).
record() {
    python3 - "$STATUS_FILE" "$@" <<'PY'
import json, os, sys, time
path, status, message, *pairs = sys.argv[1:]
try:
    with open(path) as fh:
        data = json.load(fh)
except Exception:
    data = {}
data.update(status=status, message=message, checked_at=time.time())
for pair in pairs:
    key, _, value = pair.partition("=")
    data[key] = value or None
tmp = path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(data, fh, indent=2)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
    echo "$1: $2"
}

main "$@"
exit $?
