#!/bin/bash
set -e

echo "=========================================================="
echo " Starting MT5 Emergency Sweeper Container (Wine + Xvfb)    "
echo "=========================================================="

export DISPLAY=:105
export WINEDEBUG=-all
export WINEARCH=win64
export WINEPREFIX=/root/.wine
export PYTHONIOENCODING=utf-8

# 1. Clean stale X11 lock files and start Xvfb on display :105
rm -f /tmp/.X105-lock /tmp/.X11-unix/X105
Xvfb :105 -screen 0 1024x768x16 -nolisten tcp -maxclients 2048 &
XVFB_PID=$!
sleep 1

echo "[+] Virtual X11 display started on :105 (PID: $XVFB_PID)"

# 2. Pre-provision the 10 terminal slots if not already prepared
echo "[+] Pre-provisioning / checking 10 Emergency Terminal Slots..."
python3 setup_slots.py

WINE_PYTHON="C:\\Program Files\\Python311\\python.exe"

# 3. If arguments provided, run command and exit
if [ "$#" -gt 0 ] && [ "$1" != "--daemon" ]; then
    echo "[+] Running Emergency Sweeper command: $@"
    wine "$WINE_PYTHON" sweeper.py "$@"
    EXIT_CODE=$?
    echo "[+] Execution complete (Exit code: $EXIT_CODE)"
    exit $EXIT_CODE
fi

# 4. Standby Daemon Mode (Hot Standby & Trigger File Watcher)
echo "[+] Emergency Sweeper is now in HOT STANDBY mode."
echo "[+] Waiting for trigger file (/emergency/PANIC_TRIGGER) or direct docker exec commands..."

TRIGGER_FILE="/emergency/PANIC_TRIGGER"
HOST_TRIGGER="/app_data/emergency_sweeper/PANIC_TRIGGER"

while true; do
    if [ -f "$TRIGGER_FILE" ] || [ -f "$HOST_TRIGGER" ]; then
        echo "[!] PANIC TRIGGER DETECTED! INITIATING EMERGENCY LIQUIDATION..."
        rm -f "$TRIGGER_FILE" "$HOST_TRIGGER"
        wine "$WINE_PYTHON" sweeper.py --panic-close || true
        echo "[+] Panic Liquidation complete. Resuming standby."
    fi
    sleep 0.5
done
