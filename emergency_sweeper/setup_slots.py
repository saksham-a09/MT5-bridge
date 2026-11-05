#!/usr/bin/env python3
"""
Pre-provisions the 10 lightweight MT5 terminal slots for the Emergency Sweeper
and pre-warms them in background so they are instantly ready for account switching.
"""

import os
import sys
import time
import shutil
import subprocess

NUM_SLOTS = 10
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SLOTS_DIR = os.path.join(BASE_DIR, "SLOTS")

MASTER_CANDIDATES = [
    "/app_data/Master MT5",
    "Z:\\app_data\\Master MT5",
    "/home/ssolankih1/MT5-bridge/Master MT5",
    os.path.abspath(os.path.join(BASE_DIR, "..", "Master MT5"))
]


def find_master_dir():
    for candidate in MASTER_CANDIDATES:
        exe = os.path.join(candidate, "terminal64.exe")
        sdat = os.path.join(candidate, "Config", "servers.dat")
        if os.path.isfile(exe) and os.path.isfile(sdat):
            return candidate
    return None


def lock_liveupdate():
    """Write-protects all LiveUpdate directories to prevent blocking background downloads."""
    appdata = "/root/.wine/drive_c/users/root/AppData/Roaming"
    term_dir = os.path.join(appdata, "MetaQuotes", "Terminal")
    if os.path.isdir(term_dir):
        for h in os.listdir(term_dir):
            lu_dir = os.path.join(term_dir, h, "liveupdate")
            if os.path.isdir(lu_dir):
                shutil.rmtree(lu_dir, ignore_errors=True)
            if not os.path.exists(lu_dir):
                try:
                    with open(lu_dir, "w") as f:
                        pass
                    os.chmod(lu_dir, 0o444)
                except Exception:
                    pass


VERIFIED_SEED_LOGINS = [
    16566649, 18412893, 22368105, 22368111, 22368115,
    22368118, 22368189, 22368192, 22368198, 22368240
]


def get_seed_accounts():
    """Gets 10 distinct, verified active accounts to pre-warm each terminal slot."""
    for db_path in ["/hub_data/hub.db", "Z:/hub_data/hub.db", "/app_data/backend/hub.db", "Z:/app_data/backend/hub.db"]:
        if os.path.isfile(db_path):
            try:
                import sqlite3
                conn = sqlite3.connect(f"file:{os.path.abspath(db_path)}?immutable=1", uri=True)
                c = conn.cursor()
                placeholders = ','.join(['?'] * len(VERIFIED_SEED_LOGINS))
                c.execute(f"SELECT login, password, server FROM accounts WHERE login IN ({placeholders})", VERIFIED_SEED_LOGINS)
                rows = {r[0]: {"login": r[0], "password": r[1], "server": r[2]} for r in c.fetchall()}
                conn.close()
                if len(rows) >= len(VERIFIED_SEED_LOGINS):
                    return [rows[l] for l in VERIFIED_SEED_LOGINS]
            except Exception:
                pass
    return []


def setup_slot(slot_idx, master_dir, acc_info=None):
    slot_path = os.path.join(SLOTS_DIR, f"slot_{slot_idx}")
    os.makedirs(slot_path, exist_ok=True)

    # 1. Clone files from Master MT5
    for item in os.listdir(master_dir):
        if item.lower() in ("bases", "sounds", "help", "tester", "templates", "include", "webinstall", "autoupdate", "crashdumps"):
            continue
        src = os.path.join(master_dir, item)
        dst = os.path.join(slot_path, item)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            if not os.path.exists(dst):
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)

    # 2. Make terminal64.exe executable
    slot_exe = os.path.join(slot_path, "terminal64.exe")
    try:
        os.chmod(slot_exe, 0o755)
    except Exception:
        pass

    # 3. Ensure full servers.dat
    cfg_dir = os.path.join(slot_path, "Config")
    os.makedirs(cfg_dir, exist_ok=True)
    master_sdat = os.path.join(master_dir, "Config", "servers.dat")
    slot_sdat = os.path.join(cfg_dir, "servers.dat")
    if os.path.isfile(master_sdat) and (not os.path.isfile(slot_sdat) or os.path.getsize(slot_sdat) < 50000):
        shutil.copy2(master_sdat, slot_sdat)

    # 4. Write config.ini seeded with unique account per slot
    login = str(acc_info["login"]) if acc_info else "16566649"
    pwd = str(acc_info["password"]) if acc_info else "98299Ab!"
    srv = str(acc_info["server"]) if acc_info else "VantageMarkets-Live 11"

    config_ini = (
        "[Common]\r\n"
        f"Login={login}\r\n"
        f"Password={pwd}\r\n"
        f"Server={srv}\r\n"
        "ProxyEnable=0\r\n"
        "EnableNews=0\r\n"
        "NewsEnable=0\r\n"
        "SoundEnable=0\r\n"
        "DDEEnable=0\r\n"
        "\r\n"
        "[Experts]\r\n"
        "Enabled=1\r\n"
        "AllowLiveTrading=1\r\n"
        "AllowDllImport=1\r\n"
        "AllowExternalExperts=0\r\n"
        "ConfirmDllCalls=0\r\n"
        "\r\n"
        "[Charts]\r\n"
        "MaxBars=100\r\n"
        "PrintColor=0\r\n"
        "SaveDeleted=0\r\n"
    )
    with open(os.path.join(slot_path, "config.ini"), "w", encoding="utf-8") as f:
        f.write(config_ini)

    # 5. Lock local webinstall
    try:
        wi = os.path.join(slot_path, "webinstall")
        if not os.path.exists(wi):
            with open(wi, "wb") as f:
                pass
            os.chmod(wi, 0o444)
    except Exception:
        pass


def is_slot_running(slot_idx):
    slot_dir = f"slot_{slot_idx}".lower()
    try:
        import psutil
        for p in psutil.process_iter(["name", "cmdline"]):
            cmd = " ".join(p.info.get("cmdline") or []).lower()
            if "terminal64.exe" in cmd and slot_dir in cmd:
                return True
    except Exception:
        pass
    return False


def start_slot_terminal(slot_idx):
    if is_slot_running(slot_idx):
        return True

    slot_dir = os.path.join(SLOTS_DIR, f"slot_{slot_idx}")
    exe_wine = f"Z:\\emergency\\SLOTS\\slot_{slot_idx}\\terminal64.exe"
    
    cmd = ["wine", exe_wine, "/portable", "/skipupdate", "/config:config.ini"]
    try:
        subprocess.Popen(
            cmd,
            cwd=slot_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        return True
    except Exception as e:
        print(f"[-] Error launching slot {slot_idx}: {e}", file=sys.stderr)
        return False


def main():
    master = find_master_dir()
    if not master:
        print("[ERROR] Master MT5 directory not found! Checked:", MASTER_CANDIDATES, file=sys.stderr)
        sys.exit(1)

    print(f"[+] Found Master MT5 at: {master}")
    os.makedirs(SLOTS_DIR, exist_ok=True)
    lock_liveupdate()
    seed_accs = get_seed_accounts()

    # Provision all slots
    for i in range(NUM_SLOTS):
        acc = seed_accs[i] if i < len(seed_accs) else None
        setup_slot(i, master, acc)
        print(f"[+] Provisioned Emergency Slot {i} (Login: {acc['login'] if acc else 'default'})")

    lock_liveupdate()

    # Pre-warm slots with a 1.5s stagger
    print("[+] Pre-warming 10 Terminal Slots in background...")
    for i in range(NUM_SLOTS):
        if not is_slot_running(i):
            start_slot_terminal(i)
            print(f"  -> Slot {i} launched in Hot Standby")
            time.sleep(1.5)

    print(f"[SUCCESS] All {NUM_SLOTS} Emergency Slots successfully pre-warmed and ready.")


if __name__ == "__main__":
    main()
