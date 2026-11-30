#!/usr/bin/env bash
set -euo pipefail

# Story-Rework v7 Cloud Supervisor (keeps ComfyUI :8188 + Backend :8765 alive)
STORY_ROOT="${STORY_ROOT:-/root/story-rework}"
VENV_DIR="${VENV_DIR:-/root/story-venv}"
COMFY_DIR="${COMFY_DIR:-/root/ComfyUI}"
COMFY_PY="${COMFY_PY:-/root/miniconda3/envs/comfyui/bin/python3.12}"
STORY_DATA_DIR="${STORY_DATA_DIR:-${STORY_ROOT}/backend/data}"
LOG_DIR="${STORY_DATA_DIR}/logs"

mkdir -p "${LOG_DIR}"

if [ -f "${STORY_ROOT}/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${STORY_ROOT}/.env"
    set +a
fi

start_comfy_loop() {
    while true; do
        if ! curl -sf http://127.0.0.1:8188/system_stats >/dev/null 2>&1; then
            echo "[$(date -Is)] Starting ComfyUI on :8188..." >> "${LOG_DIR}/comfyui.log"
            (cd "${COMFY_DIR}" && "${COMFY_PY}" main.py --listen 127.0.0.1 --port 8188 --mmap-torch-files --disable-pinned-memory >> "${LOG_DIR}/comfyui.log" 2>&1) || true
        fi
        sleep 5
    done
}

start_backend_loop() {
    while true; do
        echo "[$(date -Is)] Starting Story-Rework backend on :8765..." >> "${LOG_DIR}/backend.log"
        "${VENV_DIR}/bin/python" "${STORY_ROOT}/backend/server.py" \
            --port 8765 \
            --comfy-url http://127.0.0.1:8188 \
            --data-dir "${STORY_DATA_DIR}" \
            >> "${LOG_DIR}/backend.log" 2>&1 || true
        echo "[$(date -Is)] Backend exited; restarting in 3s..." >> "${LOG_DIR}/backend.log"
        sleep 3
    done
}

if command -v tmux >/dev/null 2>&1; then
    tmux has-session -t story_rework 2>/dev/null && tmux kill-session -t story_rework
    tmux new-session -d -s story_rework -n comfy "bash -lc '$(declare -f start_comfy_loop); COMFY_DIR=${COMFY_DIR} COMFY_PY=${COMFY_PY} LOG_DIR=${LOG_DIR} start_comfy_loop'"
    tmux new-window -t story_rework -n backend "bash -lc 'set -a; [ -f ${STORY_ROOT}/.env ] && source ${STORY_ROOT}/.env; set +a; $(declare -f start_backend_loop); STORY_ROOT=${STORY_ROOT} VENV_DIR=${VENV_DIR} STORY_DATA_DIR=${STORY_DATA_DIR} LOG_DIR=${LOG_DIR} start_backend_loop'"
    echo "Started tmux session 'story_rework' (windows: comfy, backend). Logs in ${LOG_DIR}"
else
    nohup bash -c "$(declare -f start_comfy_loop); COMFY_DIR=${COMFY_DIR} COMFY_PY=${COMFY_PY} LOG_DIR=${LOG_DIR} start_comfy_loop" >/dev/null 2>&1 &
    nohup bash -c "set -a; [ -f ${STORY_ROOT}/.env ] && source ${STORY_ROOT}/.env; set +a; $(declare -f start_backend_loop); STORY_ROOT=${STORY_ROOT} VENV_DIR=${VENV_DIR} STORY_DATA_DIR=${STORY_DATA_DIR} LOG_DIR=${LOG_DIR} start_backend_loop" >/dev/null 2>&1 &
    echo "Started background loops (comfy + backend). Logs in ${LOG_DIR}"
fi
