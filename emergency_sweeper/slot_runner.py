#!/usr/bin/env python3
"""
Single-Slot Runner for the Emergency Sweeper.
Connects to an existing pre-warmed slot terminal and rapidly cycles logins to
audit or liquidate positions.
"""

import os
import sys
import json
import time
import argparse
import subprocess

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None


def get_filling_mode(symbol):
    if not mt5:
        return 0
    try:
        s_info = mt5.symbol_info(symbol)
        if s_info:
            flags = getattr(s_info, "filling_mode", 0)
            if flags & 2:  # SYMBOL_FILLING_IOC
                return mt5.ORDER_FILLING_IOC
            if flags & 1:  # SYMBOL_FILLING_FOK
                return mt5.ORDER_FILLING_FOK
            return mt5.ORDER_FILLING_RETURN
    except Exception:
        pass
    return mt5.ORDER_FILLING_IOC


def is_terminal_running(slot_dir):
    try:
        import psutil
        slot_name = os.path.basename(slot_dir).lower()
        for p in psutil.process_iter(["cmdline"]):
            cmd = " ".join(p.info.get("cmdline") or []).lower()
            if "terminal64.exe" in cmd and slot_name in cmd:
                return True
    except Exception:
        pass
    return False


def ensure_terminal_alive(slot_dir, slot_exe):
    if is_terminal_running(slot_dir):
        return True

    cmd_str = f'start "" "{slot_exe}" /portable /skipupdate /config:config.ini'
    try:
        subprocess.Popen(cmd_str, cwd=slot_dir, shell=True)
        time.sleep(10)
        return is_terminal_running(slot_dir)
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="Emergency Sweeper Slot Runner")
    parser.add_argument("--slot", type=int, required=True, help="Slot ID (0-9)")
    parser.add_argument("--slot-dir", type=str, required=True, help="Path to slot MT5 directory")
    parser.add_argument("--accounts-file", type=str, required=True, help="Path to assigned accounts JSON")
    parser.add_argument("--action", choices=["audit", "panic-close"], default="panic-close")
    parser.add_argument("--symbol", type=str, default="", help="Optional symbol filter")
    parser.add_argument("--deviation", type=int, default=100, help="Slippage tolerance in points")
    args = parser.parse_args()

    if not mt5:
        print(json.dumps({"type": "fatal", "slot": args.slot, "error": "MetaTrader5 module not installed"}), flush=True)
        sys.exit(1)

    # 1. Load accounts
    if not os.path.isfile(args.accounts_file):
        print(json.dumps({"type": "fatal", "slot": args.slot, "error": f"Accounts file not found: {args.accounts_file}"}), flush=True)
        sys.exit(1)

    with open(args.accounts_file, "r", encoding="utf-8") as f:
        accounts = json.load(f)

    slot_exe = os.path.join(args.slot_dir, "terminal64.exe")
    if not os.path.isfile(slot_exe):
        print(json.dumps({"type": "fatal", "slot": args.slot, "error": f"terminal64.exe missing at {slot_exe}"}), flush=True)
        sys.exit(1)

    # 2. Ensure terminal is running
    ensure_terminal_alive(args.slot_dir, slot_exe)

    # 3. Bind to Slot Terminal
    try:
        mt5.shutdown()
    except Exception:
        pass
    time.sleep(0.3)

    init_ok = mt5.initialize(path=slot_exe, portable=True, timeout=15000)
    if not init_ok:
        try:
            mt5.shutdown()
            time.sleep(1.0)
            init_ok = mt5.initialize(path=slot_exe, portable=True, timeout=15000)
        except Exception:
            pass

    if not init_ok:
        # Auto-recovery: If slot terminal hung or has stale authorization, restart it
        try:
            import psutil
            slot_name = os.path.basename(args.slot_dir).lower()
            for p in psutil.process_iter(["cmdline"]):
                cmd = " ".join(p.info.get("cmdline") or []).lower()
                if "terminal64.exe" in cmd and slot_name in cmd:
                    p.kill()
            time.sleep(1.5)
            cmd_str = f'start "" "{slot_exe}" /portable /skipupdate /config:config.ini'
            subprocess.Popen(cmd_str, cwd=args.slot_dir, shell=True)
            for _ in range(6):
                time.sleep(2.0)
                init_ok = mt5.initialize(path=slot_exe, portable=True, timeout=8000)
                if init_ok:
                    break
        except Exception:
            pass

    if not init_ok:
        print(json.dumps({
            "type": "fatal",
            "slot": args.slot,
            "error": f"Failed to initialize MT5 slot {args.slot}: {mt5.last_error()}"
        }), flush=True)
        sys.exit(1)

    print(json.dumps({"type": "slot_ready", "slot": args.slot, "accounts_count": len(accounts)}), flush=True)

    # 4. Small slot stagger (300ms) to prevent hammering broker gateway simultaneously
    time.sleep(args.slot * 0.3)

    # 5. Process accounts sequentially in this slot
    for acc in accounts:
        login = int(acc["login"])
        pwd = str(acc["password"])
        srv = str(acc["server"])
        name = acc.get("name", f"Account {login}")

        t_start = time.time()
        login_res = mt5.login(login=login, password=pwd, server=srv, timeout=20000)
        if not login_res and mt5.last_error()[0] in (-10005, -10004):
            time.sleep(1.0)
            login_res = mt5.login(login=login, password=pwd, server=srv, timeout=20000)
        login_ms = round((time.time() - t_start) * 1000, 1)

        if not login_res:
            err = mt5.last_error()
            print(json.dumps({
                "type": "account_failed",
                "slot": args.slot,
                "login": login,
                "name": name,
                "server": srv,
                "error": f"{err[0]}: {err[1]}",
                "login_ms": login_ms,
                "ms": login_ms
            }), flush=True)
            continue

        # ACTION: AUDIT ONLY
        if args.action == "audit":
            a_info = mt5.account_info()
            positions = mt5.positions_get() or ()
            orders = mt5.orders_get() or ()
            balance = round(getattr(a_info, "balance", 0.0), 2) if a_info else 0.0
            equity = round(getattr(a_info, "equity", 0.0), 2) if a_info else 0.0
            profit = round(getattr(a_info, "profit", 0.0), 2) if a_info else 0.0

            pos_symbols = [p.symbol for p in positions]
            print(json.dumps({
                "type": "audit_result",
                "slot": args.slot,
                "login": login,
                "name": name,
                "server": srv,
                "balance": balance,
                "equity": equity,
                "profit": profit,
                "positions_count": len(positions),
                "orders_count": len(orders),
                "symbols": list(set(pos_symbols)),
                "login_ms": login_ms,
                "total_ms": round((time.time() - t_start) * 1000, 1)
            }), flush=True)
            continue

        # ACTION: PANIC CLOSE ALL
        positions = mt5.positions_get() or ()
        closed_details = []

        for p in positions:
            if args.symbol and p.symbol.lower() != args.symbol.lower():
                continue

            # Determine opposite order type & execution price
            if p.type == mt5.POSITION_TYPE_BUY:
                close_type = mt5.ORDER_TYPE_SELL
                tick = mt5.symbol_info_tick(p.symbol)
                price = tick.bid if tick else p.price_current
            else:
                close_type = mt5.ORDER_TYPE_BUY
                tick = mt5.symbol_info_tick(p.symbol)
                price = tick.ask if tick else p.price_current

            filling_mode = get_filling_mode(p.symbol)

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": p.symbol,
                "volume": p.volume,
                "type": close_type,
                "position": p.ticket,
                "price": price,
                "deviation": args.deviation,
                "magic": 999999,
                "comment": "PANIC_CLOSE",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": filling_mode
            }

            t_c0 = time.time()
            res = mt5.order_send(req)
            c_ms = round((time.time() - t_c0) * 1000, 1)

            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                closed_details.append({
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "volume": p.volume,
                    "status": "closed",
                    "retcode": res.retcode,
                    "ms": c_ms
                })
            else:
                err_msg = res.comment if res else str(mt5.last_error())
                closed_details.append({
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "volume": p.volume,
                    "status": "failed",
                    "retcode": res.retcode if res else -1,
                    "comment": err_msg,
                    "ms": c_ms
                })

        # Cancel pending orders
        orders = mt5.orders_get() or ()
        cancelled_details = []
        for o in orders:
            if args.symbol and o.symbol.lower() != args.symbol.lower():
                continue
            req = {
                "action": mt5.TRADE_ACTION_REMOVE,
                "order": o.ticket,
                "comment": "PANIC_CANCEL"
            }
            t_rem0 = time.time()
            res = mt5.order_send(req)
            rem_ms = round((time.time() - t_rem0) * 1000, 1)
            cancelled_details.append({
                "ticket": o.ticket,
                "retcode": res.retcode if res else -1,
                "ms": rem_ms
            })

        # Verify final remaining positions
        rem_positions = mt5.positions_get() or ()
        rem_filtered = [rp for rp in rem_positions if not args.symbol or rp.symbol.lower() == args.symbol.lower()]

        tot_ms = round((time.time() - t_start) * 1000, 1)
        print(json.dumps({
            "type": "panic_result",
            "slot": args.slot,
            "login": login,
            "name": name,
            "server": srv,
            "closed": len(closed_details),
            "closed_details": closed_details,
            "cancelled": len(cancelled_details),
            "remaining": len(rem_filtered),
            "login_ms": login_ms,
            "total_ms": tot_ms
        }), flush=True)

    try:
        mt5.shutdown()
    except Exception:
        pass

    print(json.dumps({"type": "slot_finished", "slot": args.slot}), flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
