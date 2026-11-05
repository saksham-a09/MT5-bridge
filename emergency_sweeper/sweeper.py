#!/usr/bin/env python3
"""
Emergency Sweeper Master Coordinator.
Partitions accounts across a 10-slot MT5 terminal pool and triggers parallel
high-speed audits or emergency position liquidations.
"""

import os
import sys
import json
import time
import queue
import sqlite3
import argparse
import threading
import subprocess
from datetime import datetime

# Ensure stdout/stderr handle UTF-8 cleanly under Wine console
try:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SLOTS_DIR = os.path.join(BASE_DIR, "SLOTS")
TMP_DIR = os.path.join(BASE_DIR, "tmp")
LOGS_DIR = os.path.join(BASE_DIR, "logs")

DEFAULT_DB_CANDIDATES = [
    "/hub_data/hub.db",
    "Z:/hub_data/hub.db",
    r"Z:\hub_data\hub.db",
    "/app_data/backend/hub.db",
    "Z:/app_data/backend/hub.db",
    r"Z:\app_data\backend\hub.db",
    "/app_data/data/hub.db",
    "/app_data/hub.db",
    "/home/ssolankih1/MT5-bridge/backend/hub.db",
    os.path.abspath(os.path.join(BASE_DIR, "..", "backend", "hub.db"))
]


def resolve_python_cmd():
    """Finds the Wine or native Python command capable of executing slot_runner with MetaTrader5."""
    if sys.platform == "win32":
        return [sys.executable]
    
    try:
        import MetaTrader5
        return [sys.executable]
    except ImportError:
        pass

    wine_candidates = [
        r"C:\Program Files\Python311\python.exe",
        "/root/.wine/drive_c/Program Files/Python311/python.exe"
    ]
    for wc in wine_candidates:
        if os.path.isfile(wc) or os.path.isfile(wc.replace("\\", "/")):
            return ["wine", r"C:\Program Files\Python311\python.exe"]

    return [sys.executable]


def open_db_readonly(db_path):
    """Safely connects to SQLite database in read-only/immutable mode."""
    candidates = [
        f"file:{db_path}?immutable=1",
        f"file:{os.path.abspath(db_path)}?immutable=1",
        f"file:{db_path}?mode=ro",
        db_path
    ]
    for uri in candidates:
        try:
            conn = sqlite3.connect(uri, uri=True if uri.startswith("file:") else False)
            c = conn.cursor()
            c.execute("SELECT 1")
            return conn
        except Exception:
            continue
    return sqlite3.connect(db_path)


def fetch_accounts(db_path=None, json_path=None, group_id=None):
    """Retrieves target accounts from SQLite or offline fallback JSON."""
    # 1. Try explicit JSON file
    if json_path and os.path.isfile(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            return json.load(f)

    # 2. Try SQLite DB
    target_db = None
    if db_path and os.path.isfile(db_path):
        target_db = db_path
    else:
        for cand in DEFAULT_DB_CANDIDATES:
            if os.path.isfile(cand):
                target_db = cand
                break

    if target_db:
        try:
            conn = open_db_readonly(target_db)
            c = conn.cursor()
            if group_id:
                query = """
                    SELECT a.login, a.password, a.server, a.name 
                    FROM accounts a 
                    JOIN copy_group_slaves s ON a.login = s.slave_login 
                    WHERE s.group_id = ?
                    ORDER BY a.login
                """
                c.execute(query, (group_id,))
            else:
                query = """
                    SELECT login, password, server, name 
                    FROM accounts 
                    WHERE status = 'active'
                    ORDER BY login
                """
                c.execute(query)
            
            rows = c.fetchall()
            conn.close()
            accounts = []
            for r in rows:
                accounts.append({
                    "login": r[0],
                    "password": r[1],
                    "server": r[2],
                    "name": r[3] or f"Account {r[0]}"
                })
            if accounts:
                try:
                    for cache_p in ["/emergency/emergency_accounts.json", "/app_data/emergency_accounts.json"]:
                        os.makedirs(os.path.dirname(cache_p), exist_ok=True)
                        with open(cache_p, "w", encoding="utf-8") as f:
                            json.dump(accounts, f, indent=2)
                except Exception:
                    pass
                return accounts
        except Exception as e:
            print(f"[!] Warning: Failed to query database {target_db}: {e}", file=sys.stderr)

    # 3. Try offline cache file in app_data
    for cache_candidate in [
        "/app_data/emergency_accounts.json",
        os.path.join(BASE_DIR, "emergency_accounts.json")
    ]:
        if os.path.isfile(cache_candidate):
            try:
                with open(cache_candidate, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass

    return []


def stream_slot_output(proc, slot_idx, event_queue):
    """Reads stdout lines from a slot runner sub-process and pushes into the main event queue."""
    for line in iter(proc.stdout.readline, ''):
        if not line:
            break
        line_str = line.strip()
        if not line_str:
            continue
        try:
            data = json.loads(line_str)
            event_queue.put(data)
        except Exception:
            event_queue.put({"type": "raw_log", "slot": slot_idx, "message": line_str})
    proc.stdout.close()


def main():
    parser = argparse.ArgumentParser(description="High-Speed MT5 Emergency Sweeper")
    parser.add_argument("--action", choices=["audit", "panic-close"], default="panic-close",
                        help="Action to perform: 'audit' (dry run scan) or 'panic-close' (liquidate all)")
    parser.add_argument("--audit", action="store_true", help="Shortcut for --action audit")
    parser.add_argument("--panic-close", action="store_true", help="Shortcut for --action panic-close")
    parser.add_argument("--db", type=str, default="", help="Path to hub.db SQLite database")
    parser.add_argument("--file", type=str, default="", help="Path to offline accounts JSON file")
    parser.add_argument("--group", type=int, default=None, help="Filter by Copy Group ID")
    parser.add_argument("--symbol", type=str, default="", help="Filter by specific symbol (e.g. BTCUSD.sc)")
    parser.add_argument("--slots", type=int, default=10, help="Number of concurrent terminal slots (1-10)")
    parser.add_argument("--deviation", type=int, default=100, help="Panic close slippage tolerance in points")
    args = parser.parse_args()

    action = "audit" if args.audit else ("panic-close" if args.panic_close else args.action)
    num_slots = max(1, min(10, args.slots))

    os.makedirs(TMP_DIR, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)

    # 1. Fetch Accounts
    accounts = fetch_accounts(db_path=args.db, json_path=args.file, group_id=args.group)
    if not accounts:
        print("[ERROR] No accounts found to process! Check database connection or accounts file.", file=sys.stderr)
        sys.exit(1)

    print("=" * 70)
    print(f"  [***] HIGH-SPEED MT5 EMERGENCY SWEEPER - PARALLEL POOL [***]")
    print(f"  Mode:            {action.upper()}")
    print(f"  Target Accounts: {len(accounts)}")
    print(f"  Parallel Slots:  {num_slots}")
    if args.group:
        print(f"  Filter Group:    #{args.group}")
    if args.symbol:
        print(f"  Filter Symbol:   {args.symbol}")
    print(f"  Start Time:      {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)

    # 2. Partition accounts across slots (Round-Robin)
    slot_buckets = {i: [] for i in range(num_slots)}
    for idx, acc in enumerate(accounts):
        slot_id = idx % num_slots
        slot_buckets[slot_id].append(acc)

    # 3. Write temp account payloads
    runner_script = os.path.join(BASE_DIR, "slot_runner.py")
    py_cmd = resolve_python_cmd()

    processes = []
    event_queue = queue.Queue()
    threads = []

    t_wall_start = time.time()

    # 4. Launch slot runners in parallel
    for i in range(num_slots):
        b_accs = slot_buckets[i]
        if not b_accs:
            continue

        acc_file = os.path.join(TMP_DIR, f"accounts_slot_{i}.json")
        with open(acc_file, "w", encoding="utf-8") as f:
            json.dump(b_accs, f)

        slot_dir = os.path.join(SLOTS_DIR, f"slot_{i}")
        cmd = py_cmd + [
            runner_script,
            "--slot", str(i),
            "--slot-dir", slot_dir,
            "--accounts-file", acc_file,
            "--action", action,
            "--deviation", str(args.deviation)
        ]
        if args.symbol:
            cmd.extend(["--symbol", args.symbol])

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
        processes.append((i, proc))

        t = threading.Thread(target=stream_slot_output, args=(proc, i, event_queue), daemon=True)
        t.start()
        threads.append(t)

    # 5. Live stream events and aggregate results
    results = {
        "action": action,
        "start_time": datetime.now().isoformat(),
        "total_accounts": len(accounts),
        "accounts_processed": 0,
        "logins_failed": 0,
        "positions_closed": 0,
        "orders_cancelled": 0,
        "accounts": [],
        "errors": []
    }

    slots_running = len(processes)

    while slots_running > 0:
        try:
            evt = event_queue.get(timeout=0.2)
        except queue.Empty:
            # Check if all processes terminated
            alive = sum(1 for _, p in processes if p.poll() is None)
            if alive == 0 and event_queue.empty():
                break
            continue

        evt_type = evt.get("type")

        if evt_type == "slot_ready":
            print(f" [Slot {evt['slot']}] Ready. Processing {evt['accounts_count']} accounts...")

        elif evt_type == "account_failed":
            results["accounts_processed"] += 1
            results["logins_failed"] += 1
            results["errors"].append(evt)
            ms = evt.get("login_ms", evt.get("ms", 0))
            print(f" \033[91m[Slot {evt.get('slot')}] [FAIL] Login {evt.get('login')} ({evt.get('server')}): {evt.get('error')} ({ms}ms)\033[0m")

        elif evt_type == "audit_result":
            results["accounts_processed"] += 1
            results["accounts"].append(evt)
            pos_cnt = evt.get("positions_count", 0)
            pos_str = f"{pos_cnt} open" if pos_cnt > 0 else "FLAT"
            bal = evt.get("balance", 0.0)
            eq = evt.get("equity", 0.0)
            tot_ms = evt.get("total_ms", 0)
            print(f" [Slot {evt.get('slot')}] Login {evt.get('login')} | Balance: ${bal:,.2f} | Eq: ${eq:,.2f} | Positions: {pos_str} ({tot_ms}ms)")

        elif evt_type == "panic_result":
            results["accounts_processed"] += 1
            results["positions_closed"] += evt.get("closed", 0)
            results["orders_cancelled"] += evt.get("cancelled", 0)
            results["accounts"].append(evt)
            closed_cnt = evt.get("closed", 0)
            cancelled_cnt = evt.get("cancelled", 0)
            rem_cnt = evt.get("remaining", 0)
            tot_ms = evt.get("total_ms", 0)
            status_color = "\033[92m" if rem_cnt == 0 else "\033[93m"
            print(f" {status_color}[Slot {evt.get('slot')}] Login {evt.get('login')} | Closed: {closed_cnt} | Cancelled: {cancelled_cnt} | Remaining: {rem_cnt} ({tot_ms}ms)\033[0m")

        elif evt_type == "slot_finished":
            slots_running -= 1

        elif evt_type == "fatal":
            print(f" \033[91m[FATAL Slot {evt.get('slot')}] {evt.get('error')}\033[0m", file=sys.stderr)
            slots_running -= 1

        elif evt_type == "raw_log":
            pass

    t_wall_end = time.time()
    elapsed_total = round(t_wall_end - t_wall_start, 2)
    results["elapsed_seconds"] = elapsed_total

    # Cleanup temp account files
    for i in range(num_slots):
        tf = os.path.join(TMP_DIR, f"accounts_slot_{i}.json")
        if os.path.isfile(tf):
            try:
                os.remove(tf)
            except Exception:
                pass

    # 6. Print Final Execution Report
    avg_per_account = round((elapsed_total / len(accounts)), 3) if accounts else 0
    print("\n" + "=" * 70)
    print("  [***] EMERGENCY SWEEP EXECUTION REPORT [***]")
    print("=" * 70)
    print(f"  Action Completed:      {action.upper()}")
    print(f"  Total Accounts:        {len(accounts)}")
    print(f"  Accounts Processed:    {results['accounts_processed']}")
    print(f"  Failed Logins:         {results['logins_failed']}")
    if action == "panic-close":
        print(f"  Positions Closed:      \033[92m{results['positions_closed']}\033[0m")
        print(f"  Orders Cancelled:      \033[92m{results['orders_cancelled']}\033[0m")
    print(f"  Total Wall-Clock Time: \033[96m{elapsed_total} seconds\033[0m")
    print(f"  Effective Throughput:  \033[96m{avg_per_account}s per account across {num_slots} slots\033[0m")
    print("=" * 70)

    # Save detailed JSON log
    log_name = f"emergency_{action}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    log_file = os.path.join(LOGS_DIR, log_name)
    with open(log_file, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"[+] Full audit log saved to: {log_file}\n")


if __name__ == "__main__":
    main()
