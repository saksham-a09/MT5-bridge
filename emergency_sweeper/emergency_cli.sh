#!/bin/bash
# ==============================================================================
# High-Speed MT5 Emergency Sweeper CLI
# Triggers instant parallel audit or emergency liquidation across all accounts.
# ==============================================================================

CONTAINER_NAME="mt5-emergency-sweeper"
WINE_PYTHON="C:\\Program Files\\Python311\\python.exe"
export PYTHONIOENCODING=utf-8

# If container is not running, start it
if ! docker ps --format '{{.Names}}' | grep -q "^${CONTAINER_NAME}$"; then
    echo "[!] Container ${CONTAINER_NAME} is not running. Starting via docker-compose..."
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    docker compose -f "${SCRIPT_DIR}/docker-compose.emergency.yml" up -d
    echo "[+] Waiting for container to initialize..."
    sleep 3
fi

# Pass all arguments through to sweeper.py inside the container
docker exec -e PYTHONIOENCODING=utf-8 "${CONTAINER_NAME}" wine "${WINE_PYTHON}" sweeper.py "$@"
