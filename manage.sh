#!/usr/bin/env bash
# Local entry point used by maintainers and agents. Deployment installs only
# maintenance files; it does not alter or restart the daemon.
set -euo pipefail

ACTION="${1:-list}"
shift || true
HOST="${ROBOT_HOST:-reachy-mini.local}"
USER_="${ROBOT_USER:-pollen}"
TARGET="${USER_}@${HOST}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CATALOG_DIR="${REACHY_LAYER_CATALOG_DIR:-${HERE}/../reachy_mini_daemon_layers}"
MANIFEST_PATH="${CATALOG_DIR}/layers.json"
CONTROL_DIR="$(mktemp -d)"
CONTROL_PATH="${CONTROL_DIR}/ssh"
SSH_OPTS=(-o ControlMaster=auto -o "ControlPath=${CONTROL_PATH}"
          -o ControlPersist=120 -o StrictHostKeyChecking=accept-new
          -o ConnectTimeout=20)

cleanup() {
  ssh -O exit -o "ControlPath=${CONTROL_PATH}" "${TARGET}" >/dev/null 2>&1 || true
  rmdir "${CONTROL_DIR}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

ssh_() { ssh "${SSH_OPTS[@]}" "${TARGET}" "$@"; }
scp_() { scp "${SSH_OPTS[@]}" "$@"; }

deploy_manager() {
  [ -f "${MANIFEST_PATH}" ] || {
    echo "layer catalog not found: ${MANIFEST_PATH}" >&2
    echo "set REACHY_LAYER_CATALOG_DIR to the daemon-layer repository" >&2
    exit 1
  }
  local remote_tmp
  remote_tmp="$(ssh_ 'mktemp -d /tmp/reachy-layer-manager.XXXXXX')"
  case "${remote_tmp}" in
    /tmp/reachy-layer-manager.*) ;;
    *) echo "unexpected remote temporary path: ${remote_tmp}" >&2; exit 1 ;;
  esac

  ssh_ "mkdir -p '${remote_tmp}/bootstrap' '${remote_tmp}/diagnostics' '${remote_tmp}/calibration' '${remote_tmp}/face-loss-return' '${remote_tmp}/body-motor-igain' '${remote_tmp}/face-frame-sync' '${remote_tmp}/face-tracking-tuning' '${remote_tmp}/body-catch-up' '${remote_tmp}/camera-model' '${remote_tmp}/head-envelope'"
  scp_ "${HERE}/layerctl.py" "${HERE}/layer_plan.py" "${MANIFEST_PATH}" \
    "${HERE}/remote_entrypoint.sh" \
    "${TARGET}:${remote_tmp}/"
  scp_ "${HERE}/bootstrap/sitecustomize.py" \
    "${TARGET}:${remote_tmp}/bootstrap/"
  scp_ "${CATALOG_DIR}/layers/movement_diagnostics/expose_targets.py" \
    "${CATALOG_DIR}/layers/movement_diagnostics/verify_overlay.py" \
    "${CATALOG_DIR}/layers/movement_diagnostics/check_targets.py" \
    "${TARGET}:${remote_tmp}/diagnostics/"
  scp_ "${CATALOG_DIR}/layers/body_yaw_calibration/body_yaw_calibration.py" \
    "${CATALOG_DIR}/layers/body_yaw_calibration/verify.py" \
    "${TARGET}:${remote_tmp}/calibration/"
  scp_ "${CATALOG_DIR}/layers/face_loss_return/face_loss_return.py" \
    "${CATALOG_DIR}/layers/face_loss_return/verify.py" \
    "${TARGET}:${remote_tmp}/face-loss-return/"
  scp_ "${CATALOG_DIR}/layers/body_motor_igain/body_motor_igain.py" \
    "${CATALOG_DIR}/layers/body_motor_igain/verify.py" \
    "${TARGET}:${remote_tmp}/body-motor-igain/"
  scp_ "${CATALOG_DIR}/layers/face_frame_sync/face_frame_sync.py" \
    "${CATALOG_DIR}/layers/face_frame_sync/verify.py" \
    "${TARGET}:${remote_tmp}/face-frame-sync/"
  scp_ "${CATALOG_DIR}/layers/face_tracking_tuning/face_tracking_tuning.py" \
    "${CATALOG_DIR}/layers/face_tracking_tuning/verify.py" \
    "${TARGET}:${remote_tmp}/face-tracking-tuning/"
  scp_ "${CATALOG_DIR}/layers/body_catch_up/body_catch_up.py" \
    "${CATALOG_DIR}/layers/body_catch_up/bcu_core.py" \
    "${CATALOG_DIR}/layers/body_catch_up/bcu_body_controller.py" \
    "${CATALOG_DIR}/layers/body_catch_up/verify.py" \
    "${TARGET}:${remote_tmp}/body-catch-up/"
  scp_ "${CATALOG_DIR}/layers/camera_model/camera_model.py" \
    "${CATALOG_DIR}/layers/camera_model/camera_model.json" \
    "${CATALOG_DIR}/layers/camera_model/verify.py" \
    "${TARGET}:${remote_tmp}/camera-model/"
  scp_ "${CATALOG_DIR}/layers/head_envelope/head_envelope.py" \
    "${CATALOG_DIR}/layers/head_envelope/verify.py" \
    "${TARGET}:${remote_tmp}/head-envelope/"

  ssh_ "sudo install -d -m 0755 \
      /opt/reachy-mini-layer-manager \
      /opt/reachy-mini-layers/bootstrap \
      /opt/reachy-mini-layers/movement-diagnostics \
      /opt/reachy-mini-layers/body-yaw-calibration \
      /opt/reachy-mini-layers/face-loss-return \
      /opt/reachy-mini-layers/body-motor-igain \
      /opt/reachy-mini-layers/face-frame-sync \
      /opt/reachy-mini-layers/face-tracking-tuning \
      /opt/reachy-mini-layers/body-catch-up \
      /opt/reachy-mini-layers/camera-model \
      /opt/reachy-mini-layers/head-envelope \
      /etc/reachy-mini-layer-manager && \
    sudo install -m 0755 '${remote_tmp}/layerctl.py' \
      /opt/reachy-mini-layer-manager/layerctl.py && \
    sudo install -m 0644 '${remote_tmp}/layer_plan.py' \
      /opt/reachy-mini-layer-manager/layer_plan.py && \
    sudo install -m 0644 '${remote_tmp}/layers.json' \
      /etc/reachy-mini-layer-manager/layers.json && \
    sudo install -m 0644 '${remote_tmp}/bootstrap/sitecustomize.py' \
      /opt/reachy-mini-layers/bootstrap/sitecustomize.py && \
    sudo install -m 0644 '${remote_tmp}/diagnostics/'*.py \
      /opt/reachy-mini-layers/movement-diagnostics/ && \
    sudo install -m 0644 '${remote_tmp}/calibration/'*.py \
      /opt/reachy-mini-layers/body-yaw-calibration/ && \
    sudo install -m 0644 '${remote_tmp}/face-loss-return/'*.py \
      /opt/reachy-mini-layers/face-loss-return/ && \
    sudo install -m 0644 '${remote_tmp}/body-motor-igain/'*.py \
      /opt/reachy-mini-layers/body-motor-igain/ && \
    sudo install -m 0644 '${remote_tmp}/face-frame-sync/'*.py \
      /opt/reachy-mini-layers/face-frame-sync/ && \
    sudo install -m 0644 '${remote_tmp}/face-tracking-tuning/'*.py \
      /opt/reachy-mini-layers/face-tracking-tuning/ && \
    sudo install -m 0644 '${remote_tmp}/body-catch-up/'*.py \
      /opt/reachy-mini-layers/body-catch-up/ && \
    sudo install -m 0644 '${remote_tmp}/camera-model/'*.py '${remote_tmp}/camera-model/'*.json \
      /opt/reachy-mini-layers/camera-model/ && \
    sudo install -m 0644 '${remote_tmp}/head-envelope/'*.py \
      /opt/reachy-mini-layers/head-envelope/ && \
    sudo install -m 0755 '${remote_tmp}/remote_entrypoint.sh' \
      /usr/local/bin/reachy-layers && \
    rm -rf '${remote_tmp}'" || {
    echo "INSTALL FAILED: the robot may now hold files from two releases; fix the cause and run deploy again before any enable/disable/restart" >&2
    exit 1
  }

  echo "Layer manager files installed. The daemon was not changed or restarted."
  ssh_ "sudo /usr/local/bin/reachy-layers list"
}

case "${ACTION}" in
  deploy)
    [ "$#" -eq 0 ] || { echo "deploy takes no arguments" >&2; exit 2; }
    deploy_manager
    ;;
  list|verify|enable|disable|set|restart)
    quoted=""
    for arg in "$@"; do
      printf -v escaped '%q' "${arg}"
      quoted+=" ${escaped}"
    done
    ssh_ "sudo /usr/local/bin/reachy-layers '${ACTION}'${quoted}"
    ;;
  *)
    echo "usage: $0 {deploy|list|verify|restart|enable LAYER...|disable LAYER...|set [LAYER...]}" >&2
    exit 2
    ;;
esac
