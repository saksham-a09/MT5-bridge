#!/usr/bin/env python3
import os
import sys
import re
import json
import time
import datetime
import argparse
import subprocess
import shutil
import threading
import logging
import psutil

# Check if MetaTrader5 is installed
try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

ORDER_TYPE_NAMES = {
    0: "BUY",
    1: "SELL",
    2: "BUY_LIMIT",
    3: "SELL_LIMIT",
    4: "BUY_STOP",
    5: "SELL_STOP",
    6: "BUY_STOP_LIMIT",
    7: "SELL_STOP_LIMIT"
}

ORDER_TYPE_PENDING_MAP = {
    "BUY_LIMIT": 2,
    "SELL_LIMIT": 3,
    "BUY_STOP": 4,
    "SELL_STOP": 5,
    "BUY_STOP_LIMIT": 6,
    "SELL_STOP_LIMIT": 7
}

SYMBOL_ALIAS_GROUPS = [
    {"XAUUSD", "GOLD", "GOLDMICRO"},
    {"XAGUSD", "SILVER", "SILVERMICRO"},
    {"US30", "DJ30", "WS30", "DOW30", "DOW", "USA30"},
    {"USTEC", "NAS100", "NDX100", "US100", "NQ100", "USA100", "USTECH"},
    {"US500", "SPX500", "SP500", "USA500", "SPX"},
    {"DE40", "GER40", "DAX40", "GER30", "DE30", "DAX30", "DAX"},
    {"UK100", "FTSE100", "FTSE"},
    {"FR40", "FRA40", "CAC40"},
    {"JP225", "JPN225", "NIKKEI", "N225"},
    {"HK50", "HKG50", "HSI"},
    {"AU200", "AUS200", "ASX200"},
    {"USOIL", "WTI", "XTIUSD", "USOUSD", "CRUDE", "OIL"},
    {"UKOIL", "BRENT", "XBRUSD", "UKOUSD"},
    {"NGAS", "XNGUSD", "NATGAS"},
    {"BTCUSD", "BITCOIN", "XBTUSD"},
    {"ETHUSD", "ETHEREUM"},
    {"USDX", "DXY", "DOLLAR"},
]
SYMBOL_ALIAS_MAP = {
    alias: f"__ALIAS_{idx}__"
    for idx, group in enumerate(SYMBOL_ALIAS_GROUPS)
    for alias in group
}
_KNOWN_WORD_SUFFIXES = (
    "MICRO", "CENT", "MINI", "PRIME", "ZERO", "CASH", "STD", "PRO", "ECN", "RAW", "VIP", "FX"
)
_KNOWN_CHAR_SUFFIXES = set("CMPIRSZABKX")


def _extract_symbol_keys(symbol_name: str):
    """Returns ordered (tier, key) tuples for matching broker/cent symbol variants."""
    if not symbol_name:
        return []
    raw = symbol_name.strip().upper()
    raw_no_slash = raw.replace("/", "")
    alnum = re.sub(r"[^A-Z0-9]", "", raw_no_slash)
    sep_left = re.split(r"[._\-#+]", raw_no_slash, maxsplit=1)[0]
    sep_base = re.sub(r"[^A-Z0-9]", "", sep_left)
    if len(sep_base) < 3:
        sep_base = alnum

    stem = sep_base
    changed = True
    while changed:
        changed = False
        for word in _KNOWN_WORD_SUFFIXES:
            if stem.endswith(word) and len(stem) - len(word) >= 4:
                stem = stem[:-len(word)]
                changed = True
                break
    # Strip trailing 1-char suffix (e.g. XAUUSDc, US30c, GOLDc) without truncating 6-char FX pairs like EURGBP/USDZAR
    if len(stem) >= 4 and stem not in SYMBOL_ALIAS_MAP and stem[-1] in _KNOWN_CHAR_SUFFIXES:
        prefix = stem[:-1]
        if len(stem) >= 7 or prefix[-1].isdigit() or prefix in SYMBOL_ALIAS_MAP:
            stem = prefix

    keys = []
    if alnum:
        keys.append((1, alnum))
    if sep_base and sep_base != alnum:
        keys.append((2, sep_base))
    if stem and stem not in (alnum, sep_base):
        keys.append((3, stem))
    for cand in (stem, sep_base, alnum):
        alias_key = SYMBOL_ALIAS_MAP.get(cand)
        if alias_key:
            keys.append((4, alias_key))
            break
    return keys

def is_wine():
    """Detect if we are running under Wine compatibility layer."""
    import ctypes
    try:
        return hasattr(ctypes.windll.ntdll, 'wine_get_version')
    except Exception:
        pass
    for env_var in ["WINEPREFIX", "WINELOADERNOEXEC", "WINEARCH"]:
        if env_var in os.environ:
            return True
    return False

def validate_terminal_executable(path: str) -> tuple[bool, str]:
    """Validates that a terminal executable path exists and is a valid Windows PE binary (not a Git LFS pointer or empty file)."""
    if not path or not os.path.isfile(path):
        return False, f"Executable not found at path: {path}"
    try:
        size = os.path.getsize(path)
        if size == 0:
            return False, f"Executable file is 0 bytes: {path}"
        with open(path, "rb") as f:
            header = f.read(128)
        if header.startswith(b"version https://git-lfs"):
            return False, (
                f"File '{path}' is a Git LFS pointer text file ({size} bytes), NOT a real binary! "
                "Run 'sudo apt-get install -y git-lfs && git lfs install && git lfs pull' on your Linux host."
            )
        if not header.startswith(b"MZ"):
            return False, f"File '{path}' does not have a valid Windows PE header (expected 'MZ', found {header[:4]!r})."
        if size < 5 * 1024 * 1024:
            return False, f"File '{path}' is suspiciously small ({size} bytes) for an MT5 terminal executable."
        return True, "Valid"
    except Exception as e:
        return False, f"Failed to inspect executable '{path}': {e}"

def update_ini_template(template_content, login, password, server, expert=None, symbol=None, period=None):
    """Case-preserving config.ini generator. Omits empty/invalid Expert to prevent 'Cannot load config on start'."""
    lines = template_content.splitlines()
    new_lines = []
    in_common = False
    in_startup = False
    
    updated_common_fields = {"login": False, "password": False, "server": False}
    updated_startup_fields = {"expert": False, "symbol": False, "period": False}

    valid_expert = str(expert).strip() if expert and str(expert).strip() else None
    valid_symbol = str(symbol).strip() if symbol and str(symbol).strip() else "XAUUSD"
    valid_period = str(period).strip() if period and str(period).strip() else "M1"
    
    for line in lines:
        stripped = line.strip()
        
        if stripped.startswith("[") and stripped.endswith("]"):
            section_name = stripped[1:-1].strip().lower()
            
            if in_common:
                for key in ["login", "password", "server"]:
                    if not updated_common_fields[key]:
                        val = login if key == "login" else (password if key == "password" else server)
                        new_lines.append(f"{key.capitalize()}={val}")
                        updated_common_fields[key] = True
                in_common = False
                
            if in_startup:
                if valid_expert and not updated_startup_fields["expert"]:
                    new_lines.append(f"Expert={valid_expert}")
                    updated_startup_fields["expert"] = True
                if valid_symbol and not updated_startup_fields["symbol"]:
                    new_lines.append(f"Symbol={valid_symbol}")
                    updated_startup_fields["symbol"] = True
                if valid_period and not updated_startup_fields["period"]:
                    new_lines.append(f"Period={valid_period}")
                    updated_startup_fields["period"] = True
                in_startup = False
                
            if section_name == "common":
                in_common = True
            elif section_name == "startup":
                in_startup = True
        
        if in_common and "=" in line and not stripped.startswith(";"):
            key, val = line.split("=", 1)
            key_stripped = key.strip().lower()
            if key_stripped == "login":
                new_lines.append(f"Login={login}")
                updated_common_fields["login"] = True
                continue
            elif key_stripped == "password":
                new_lines.append(f"Password={password}")
                updated_common_fields["password"] = True
                continue
            elif key_stripped == "server":
                new_lines.append(f"Server={server}")
                updated_common_fields["server"] = True
                continue
                
        if in_startup and "=" in line and not stripped.startswith(";"):
            key, val = line.split("=", 1)
            key_stripped = key.strip().lower()
            if key_stripped == "expert":
                if valid_expert:
                    new_lines.append(f"Expert={valid_expert}")
                    updated_startup_fields["expert"] = True
                # If no valid expert, omit this line completely
                continue
            elif key_stripped == "symbol" and valid_symbol:
                new_lines.append(f"Symbol={valid_symbol}")
                updated_startup_fields["symbol"] = True
                continue
            elif key_stripped == "period" and valid_period:
                new_lines.append(f"Period={valid_period}")
                updated_startup_fields["period"] = True
                continue
        
        new_lines.append(line)
        
    if in_common:
        for key in ["login", "password", "server"]:
            if not updated_common_fields[key]:
                val = login if key == "login" else (password if key == "password" else server)
                new_lines.append(f"{key.capitalize()}={val}")
                updated_common_fields[key] = True
                
    if in_startup:
        if valid_expert and not updated_startup_fields["expert"]:
            new_lines.append(f"Expert={valid_expert}")
            updated_startup_fields["expert"] = True
        if valid_symbol and not updated_startup_fields["symbol"]:
            new_lines.append(f"Symbol={valid_symbol}")
            updated_startup_fields["symbol"] = True
        if valid_period and not updated_startup_fields["period"]:
            new_lines.append(f"Period={valid_period}")
            updated_startup_fields["period"] = True
                
    return "\n".join(new_lines)


def trim_working_set(pid=None):
    """Trims unused working set memory pages on Windows to minimize physical RAM footprint."""
    if os.name != "nt" or is_wine():
        return
    try:
        import ctypes
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_SET_QUOTA = 0x0100
        target_pid = pid or os.getpid()
        h_proc = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, target_pid)
        if h_proc:
            ctypes.windll.psapi.EmptyWorkingSet(h_proc)
            ctypes.windll.kernel32.CloseHandle(h_proc)
    except Exception:
        pass


def patch_mt5_experts_config(clone_dir, logger=None):
    """Ensures MT5 terminal Config/common.ini and terminal.ini are configured with AutoTrading / Experts enabled
    and optimized for minimal RAM, CPU, and disk usage (disables news, sound, DDE, and caps chart bars)."""
    cfg_dir = os.path.join(clone_dir, "Config")
    os.makedirs(cfg_dir, exist_ok=True)
    
    desired_settings = {
        "experts": {
            "Enabled": "1",
            "Account": "0",
            "Profile": "0",
            "Chart": "0",
            "AllowLiveTrading": "1",
            "AllowDllImport": "1",
            "ConfirmDllCalls": "0",
            "Notifications": "0",
            "Sound": "0"
        },
        "common": {
            "NewsEnable": "0",
            "EnableNews": "0",
            "SoundEnable": "0",
            "DDEEnable": "0",
            "FtpEnable": "0",
            "MailEnable": "0",
            "CertificatesEnable": "0",
            "CommunityEnable": "0",
            "PushEnable": "0",
            "ProxyEnable": "0"
        },
        "charts": {
            "MaxBars": "100",
            "PrintColor": "0",
            "SaveDeleted": "0",
            "ShowTradeLevels": "0",
            "ShowOHLC": "0",
            "ShowVolumes": "0",
            "ColorMode": "0"
        }
    }

    for filename in ["common.ini", "terminal.ini"]:
        filepath = os.path.join(cfg_dir, filename)
        encoding = "utf-16le"
        content = ""
        if os.path.isfile(filepath):
            for enc in ["utf-16le", "utf-8", "cp1252"]:
                try:
                    with open(filepath, "r", encoding=enc) as f:
                        test_str = f.read()
                    if test_str and ("[" in test_str or len(test_str) > 0):
                        content = test_str
                        encoding = enc
                        break
                except Exception:
                    continue

        lines = content.splitlines() if content else []
        new_lines = []
        cur_sec = None
        seen_keys = {s: set() for s in desired_settings}
        present_sections = set()

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if cur_sec in desired_settings:
                    for k, v in desired_settings[cur_sec].items():
                        if k.lower() not in seen_keys[cur_sec]:
                            new_lines.append(f"{k}={v}")
                            seen_keys[cur_sec].add(k.lower())
                sec_name = stripped[1:-1].strip().lower()
                cur_sec = sec_name
                if sec_name in desired_settings:
                    present_sections.add(sec_name)
                new_lines.append(line)
                continue

            if cur_sec in desired_settings and "=" in stripped and not stripped.startswith(";"):
                k, _ = stripped.split("=", 1)
                k_clean = k.strip()
                k_lower = k_clean.lower()
                target_key = None
                for dk in desired_settings[cur_sec]:
                    if dk.lower() == k_lower:
                        target_key = dk
                        break

                if target_key:
                    target_val = desired_settings[cur_sec][target_key]
                    new_lines.append(f"{target_key}={target_val}")
                    seen_keys[cur_sec].add(k_lower)
                    continue

            new_lines.append(line)

        if cur_sec in desired_settings:
            for k, v in desired_settings[cur_sec].items():
                if k.lower() not in seen_keys[cur_sec]:
                    new_lines.append(f"{k}={v}")
                    seen_keys[cur_sec].add(k.lower())

        for sec_name, sec_dict in desired_settings.items():
            if sec_name not in present_sections:
                new_lines.append("")
                new_lines.append(f"[{sec_name.capitalize()}]")
                for k, v in sec_dict.items():
                    new_lines.append(f"{k}={v}")

        try:
            out_text = "\n".join(new_lines) + "\n"
            with open(filepath, "w", encoding=encoding) as f:
                f.write(out_text)
            if logger:
                logger.info(f"Configured {filename} (Experts Enabled, low-RAM tuned) ({encoding})")
        except Exception as e:
            if logger:
                logger.warning(f"Could not write {filename}: {e}")


def ensure_servers_dat(clone_dir, master_terminal_path=None, logger=None):
    """Guarantees clone Config/servers.dat exists and contains full broker network definitions (>50KB)."""
    cfg_dir = os.path.join(clone_dir, "Config")
    os.makedirs(cfg_dir, exist_ok=True)
    dst_servers = os.path.join(cfg_dir, "servers.dat")

    if os.path.isfile(dst_servers) and os.path.getsize(dst_servers) >= 50000:
        return True

    candidates = []
    if master_terminal_path:
        m_dir = os.path.dirname(master_terminal_path) if os.path.isfile(master_terminal_path) else master_terminal_path
        candidates.append(os.path.join(m_dir, "Config", "servers.dat"))
    candidates.extend([
        "/app_data/Master MT5/Config/servers.dat",
        "Z:\\app\\master_mt5\\Config\\servers.dat",
        "Z:\\app_data\\Master MT5\\Config\\servers.dat",
        r"C:\master_mt5\Config\servers.dat"
    ])

    for cand in candidates:
        if os.path.isfile(cand) and os.path.getsize(cand) >= 50000:
            try:
                shutil.copy2(cand, dst_servers)
                if logger:
                    logger.info(f"Auto-synced servers.dat ({os.path.getsize(dst_servers)} bytes) from {cand}")
                return True
            except Exception as e:
                if logger:
                    logger.warning(f"Failed to copy servers.dat from {cand}: {e}")
    if logger:
        logger.error("Could not find a valid master servers.dat (>50KB) to sync to clone.")
    return False


class MT5Worker:
    def __init__(self, login_id, password, server, terminal_path, clone_dir,
                 config_template_path, sync_interval=5, expert=None, symbol=None, timeframe=None):
        self.login_id = int(login_id)
        self.password = str(password)
        self.server = str(server)
        self.terminal_path = os.path.abspath(os.path.normpath(terminal_path))
        self.clone_dir = os.path.abspath(os.path.normpath(clone_dir))
        self.config_template_path = os.path.abspath(os.path.normpath(config_template_path)) if config_template_path else None
        self.sync_interval = sync_interval
        
        self.expert = str(expert).strip() if expert and str(expert).strip() else ""
        self.symbol = str(symbol).strip() if symbol and str(symbol).strip() else "XAUUSD"
        self.timeframe = str(timeframe).strip() if timeframe and str(timeframe).strip() else "M1"
        
        self.telemetry_file = os.path.join(self.clone_dir, "telemetry.json")
        self.mt5_process = None
        self.stop_event = threading.Event()
        self.monitor_thread = None
        
        os.makedirs(self.clone_dir, exist_ok=True)
        self.cmd_dir = os.path.join(self.clone_dir, "commands")
        self.results_dir = os.path.join(self.clone_dir, "results")
        os.makedirs(self.cmd_dir, exist_ok=True)
        os.makedirs(self.results_dir, exist_ok=True)
        self.executed_commands = set()  # Cache of executed cmd_ids to prevent re-execution
        self.last_pos_sig = None
        self.last_telemetry_data = {}
        self.last_mem_trim = 0
        self.last_deals_time = 0
        self.cached_deals = None
        self.cached_daily_closed_pnl = 0.0
        self.urgent_telemetry_file = os.path.join(self.clone_dir, "urgent_telemetry.json")
        self.ready_file = os.path.join(self.clone_dir, "worker_ready.flag")
        if os.path.isfile(self.ready_file):
            try:
                os.remove(self.ready_file)
            except Exception:
                pass
        self._last_autotrading_toggle = 0
        self._resolved_symbol_cache = {}
        self._symbol_index = {}
        self._symbol_index_ts = 0.0
        self._recently_closed_master_tickets = {}

        log_file = os.path.join(self.clone_dir, f"worker_{self.login_id}.log")
        
        self.logger = logging.getLogger(f"Worker_{self.login_id}")
        self.logger.setLevel(logging.INFO)
        if not self.logger.handlers:
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
            self.logger.addHandler(fh)
            if sys.stdout is not None:
                sh = logging.StreamHandler(sys.stdout)
                sh.setFormatter(logging.Formatter(f'[Worker {self.login_id}] %(asctime)s - %(levelname)s - %(message)s'))
                self.logger.addHandler(sh)
        
        self.logger.info("Worker instance initialized.")
        patch_mt5_experts_config(self.clone_dir, self.logger)

    def optimize_process_priority(self):
        """Sets BELOW_NORMAL priority for terminal and worker process to prevent CPU starvation under high multi-terminal density."""
        try:
            cur_p = psutil.Process(os.getpid())
            if os.name == "nt":
                cur_p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            else:
                cur_p.nice(10)
        except Exception:
            pass

        try:
            term_proc = self.get_terminal_process()
            if term_proc:
                if os.name == "nt":
                    term_proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                else:
                    term_proc.nice(10)
        except Exception:
            pass

    def prune_market_watch(self):
        """Hides untraded symbols from Market Watch so MT5 stops receiving and processing unnecessary tick streams on CPU."""
        if not mt5:
            return
        try:
            active_symbols = set()
            if self.symbol:
                active_symbols.add(self.symbol.strip().upper())

            positions = mt5.positions_get()
            if positions:
                for p in positions:
                    if p.symbol:
                        active_symbols.add(p.symbol.strip().upper())

            orders = mt5.orders_get()
            if orders:
                for o in orders:
                    if o.symbol:
                        active_symbols.add(o.symbol.strip().upper())

            if not active_symbols:
                active_symbols.add("XAUUSD")

            # Keep active symbols enabled
            for sym in active_symbols:
                mt5.symbol_select(sym, True)

            # Prune all other selected symbols
            all_selected = mt5.symbols_get(selected=True) or ()
            hidden = 0
            for s in all_selected:
                if s.name.upper() not in active_symbols:
                    if mt5.symbol_select(s.name, False):
                        hidden += 1
            if hidden > 0:
                self.logger.info(f"CPU Tuning: Pruned {hidden} inactive symbols from Market Watch (Active: {list(active_symbols)}).")
        except Exception as e:
            self.logger.debug(f"Market Watch pruning skipped: {e}")

    def ensure_autotrading_enabled(self):
        """Checks if MT5 terminal has AlgoTrading (automated trading) enabled. If not, auto-enables via Win32."""
        if not mt5:
            return False
        try:
            t_info = mt5.terminal_info()
            if t_info and getattr(t_info, "trade_allowed", False):
                return True

            # Throttle toggle attempts to avoid rapid oscillating toggles
            now = time.time()
            if hasattr(self, "_last_autotrading_toggle") and (now - self._last_autotrading_toggle < 5.0):
                return False

            self.logger.warning("MT5 AutoTrading is DISABLED (trade_allowed=False). Auto-enabling via Windows GUI message...")
            import ctypes
            user32 = ctypes.windll.user32

            target_pids = set()
            if self.mt5_process and self.mt5_process.pid:
                target_pids.add(self.mt5_process.pid)
            proc = self.get_terminal_process()
            if proc and proc.pid:
                target_pids.add(proc.pid)

            hwnds = []
            def enum_proc(hwnd, lparam):
                if user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
                    pid = ctypes.c_ulong()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value in target_pids:
                        hwnds.append(hwnd)
                return True

            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            user32.EnumWindows(WNDENUMPROC(enum_proc), 0)

            # Fallback: if no hwnds found by PID, check by window title/class
            # CRITICAL: Must strictly match THIS login_id to avoid toggling other terminals!
            if not hwnds:
                login_str = str(self.login_id)
                def enum_fallback(hwnd, lparam):
                    if user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
                        buf = ctypes.create_unicode_buffer(512)
                        user32.GetWindowTextW(hwnd, buf, 512)
                        cbuf = ctypes.create_unicode_buffer(256)
                        user32.GetClassNameW(hwnd, cbuf, 256)
                        if login_str in buf.value and ("MetaTrader" in buf.value or "MetaQuotes" in cbuf.value):
                            hwnds.append(hwnd)
                    return True
                user32.EnumWindows(WNDENUMPROC(enum_fallback), 0)

            if not hwnds:
                self.logger.warning(f"Could not locate HWND for terminal {self.login_id} to enable AutoTrading.")
                return False

            # Verify trade_allowed is still False before sending toggle command
            t_info_check = mt5.terminal_info()
            if t_info_check and getattr(t_info_check, "trade_allowed", False):
                return True

            self._last_autotrading_toggle = now
            WM_COMMAND = 0x0111
            MT5_CMD_AUTOTRADING = 32851  # ID_EXPERTS_ENABLE

            for h in hwnds:
                user32.PostMessageW(h, WM_COMMAND, MT5_CMD_AUTOTRADING, 0)

            time.sleep(0.5)
            t_info2 = mt5.terminal_info()
            if t_info2 and getattr(t_info2, "trade_allowed", False):
                self.logger.info("Successfully enabled AutoTrading on MT5 terminal!")
                return True
            else:
                self.logger.warning(
                    "AutoTrading toggle sent. If still disabled, please click 'Algo Trading' (Ctrl+E) in MT5 terminal."
                )
                return False
        except Exception as e:
            self.logger.warning(f"Could not auto-toggle AutoTrading: {e}")
            return False

    def _has_executable(self):
        for name in ["terminal64.exe", "terminal.exe"]:
            p = os.path.join(self.clone_dir, name)
            if os.path.isfile(p):
                valid, reason = validate_terminal_executable(p)
                if valid:
                    return True
                else:
                    self.logger.warning(f"Corrupted or invalid executable in clone dir '{p}': {reason}. Removing to force re-clone.")
                    try:
                        os.remove(p)
                    except Exception:
                        pass
        return False

    def _get_executable(self):
        for name in ["terminal64.exe", "terminal.exe"]:
            p = os.path.join(self.clone_dir, name)
            if os.path.isfile(p):
                valid, _ = validate_terminal_executable(p)
                if valid:
                    return p
                else:
                    try:
                        os.remove(p)
                    except Exception:
                        pass

        if os.path.isfile(self.terminal_path):
            valid, reason = validate_terminal_executable(self.terminal_path)
            if not valid:
                self.logger.critical(f"Master terminal executable invalid: {reason}")
                return None
            shutil_dest = os.path.join(self.clone_dir, os.path.basename(self.terminal_path))
            try:
                if os.path.exists(shutil_dest):
                    try:
                        os.remove(shutil_dest)
                    except Exception:
                        pass
                try:
                    os.link(self.terminal_path, shutil_dest)
                    self.logger.info(f"Hardlinked terminal executable to {shutil_dest}")
                except OSError:
                    shutil.copy2(self.terminal_path, shutil_dest)
                    self.logger.info(f"Copied terminal executable to {shutil_dest}")
                return shutil_dest
            except Exception as e:
                self.logger.error(f"Failed to copy/link terminal executable: {e}")
                return None
        return None

    def launch_mt5(self):
        """Starts the MT5 terminal process in portable mode with cleared charts."""
        # 1. Clone directory if executable missing
        if not self._has_executable():
            master_dir = os.path.dirname(self.terminal_path) if os.path.isfile(self.terminal_path) else self.terminal_path
            self.logger.info(f"Clone directory does not contain terminal. Cloning from master: {master_dir}")
            if not os.path.isdir(master_dir):
                self.logger.error(f"Master MT5 directory '{master_dir}' does not exist.")
                return False

            # Pre-check master executable validity before cloning
            for exe_name in ["terminal64.exe", "terminal.exe"]:
                m_exe = os.path.join(master_dir, exe_name)
                if os.path.isfile(m_exe):
                    m_valid, m_reason = validate_terminal_executable(m_exe)
                    if not m_valid:
                        self.logger.critical(f"Master MT5 binary is invalid: {m_reason}")
                        return False
                    break

            try:
                def _ignore_bloat(path, names):
                    # Exclude heavy non-essential folders to save disk space and RAM
                    ignored = []
                    for name in names:
                        if name.lower() in ("bases", "sounds", "help", "tester", "templates", "include", "webinstall", "autoupdate"):
                            ignored.append(name)
                    return ignored

                def _smart_link_copy(src, dst):
                    if os.path.exists(dst):
                        try:
                            os.remove(dst)
                        except Exception:
                            pass
                    try:
                        os.link(src, dst)
                    except OSError:
                        shutil.copy2(src, dst)

                shutil.copytree(
                    master_dir,
                    self.clone_dir,
                    ignore=_ignore_bloat,
                    copy_function=_smart_link_copy,
                    dirs_exist_ok=True
                )
                self.logger.info(f"Successfully cloned master MT5 structure to {self.clone_dir} (hardlinked / resource optimized)")
            except Exception as e:
                self.logger.error(f"Failed to clone master MT5 directory: {e}")
                return False

        executable = self._get_executable()
        if not executable:
            self.logger.error("No valid MT5 terminal executable found.")
            return False

        # If existing executable is a duplicate file, replace with hardlink to save ~45MB
        if os.path.isfile(self.terminal_path) and os.path.isfile(executable):
            try:
                if os.stat(executable).st_ino != os.stat(self.terminal_path).st_ino:
                    os.remove(executable)
                    try:
                        os.link(self.terminal_path, executable)
                        self.logger.info(f"Reclaimed disk space: replaced duplicate binary with hardlink for {executable}")
                    except OSError:
                        shutil.copy2(self.terminal_path, executable)
            except Exception:
                pass

        valid, reason = validate_terminal_executable(executable)
        if not valid:
            self.logger.critical(f"Aborting launch: {reason}")
            return False

        # 2. Generate config.ini
        if self.config_template_path and os.path.exists(self.config_template_path):
            try:
                with open(self.config_template_path, "r", encoding="utf-8") as f:
                    template_content = f.read()
                
                updated_content = update_ini_template(
                    template_content,
                    str(self.login_id),
                    self.password,
                    self.server,
                    expert=self.expert if self.expert else None,
                    symbol=self.symbol if self.symbol else None,
                    period=self.timeframe if self.timeframe else None
                )
                dest_ini_path = os.path.join(self.clone_dir, "config.ini")
                with open(dest_ini_path, "w", encoding="utf-8") as f:
                    f.write(updated_content)
                self.logger.info(f"Wrote config.ini for {self.login_id} ({self.server})")
            except Exception as e:
                self.logger.error(f"Failed to generate config.ini: {e}")
                return False

        # 3. Clear chart profiles (crucial to keep memory usage minimal)
        for charts_root in [
            os.path.join(self.clone_dir, "MQL5", "Profiles", "Charts"),
            os.path.join(self.clone_dir, "Profiles", "Charts")
        ]:
            if not os.path.isdir(charts_root):
                continue
            for profile_name in os.listdir(charts_root):
                profile_dir = os.path.join(charts_root, profile_name)
                if not os.path.isdir(profile_dir):
                    continue
                try:
                    for item in os.listdir(profile_dir):
                        if item.endswith(".chr"):
                            os.remove(os.path.join(profile_dir, item))
                except Exception as e:
                    self.logger.warning(f"Could not clear charts in {profile_dir}: {e}")

        # 4. Clear stale temp lock files and unnecessary cache folders
        for bloat_dir in ["temp", "CrashDumps", "Tester", "Sounds", "Help"]:
            p = os.path.join(self.clone_dir, bloat_dir)
            if os.path.isdir(p):
                try:
                    shutil.rmtree(p, ignore_errors=True)
                except Exception:
                    pass

        # Ensure AutoTrading is configured in terminal ini files with low-RAM parameters
        patch_mt5_experts_config(self.clone_dir, self.logger)
        ensure_servers_dat(self.clone_dir, self.terminal_path, self.logger)

        # 4.5 Permanently disable MT5 auto-updates & bloat downloads
        # (a) Wine APPDATA WebInstall lock
        appdata = os.environ.get("APPDATA")
        if appdata:
            try:
                mq_dir = os.path.join(appdata, "MetaQuotes")
                os.makedirs(mq_dir, exist_ok=True)
                wi_appdata = os.path.join(mq_dir, "WebInstall")
                if os.path.isdir(wi_appdata):
                    shutil.rmtree(wi_appdata, ignore_errors=True)
                if not os.path.exists(wi_appdata):
                    with open(wi_appdata, "wb") as f:
                        pass
                    os.chmod(wi_appdata, 0o444)
            except Exception:
                pass

        # (b) Local clone webinstall lock
        try:
            local_wi = os.path.join(self.clone_dir, "webinstall")
            if os.path.isdir(local_wi):
                shutil.rmtree(local_wi, ignore_errors=True)
            if not os.path.exists(local_wi):
                with open(local_wi, "wb") as f:
                    pass
                os.chmod(local_wi, 0o444)
        except Exception:
            pass

        # (c) Dummy 0-byte read-only files for MetaEditor/MetaTester to prevent downloading 138MB bloat
        for dummy_bin in ["MetaEditor64.exe", "metatester64.exe", "metaeditor.exe", "metatester.exe"]:
            p = os.path.join(self.clone_dir, dummy_bin)
            try:
                # If previously downloaded bloat binary (>1KB), delete it to reclaim disk space
                if os.path.isfile(p) and os.path.getsize(p) > 1024:
                    os.remove(p)
                    self.logger.info(f"Reclaimed disk space: removed unwanted {dummy_bin}")
                if not os.path.exists(p):
                    with open(p, "wb") as f:
                        pass
                    os.chmod(p, 0o444)
            except Exception:
                pass

        # (d) Clean any cached liveupdate directories in Wine profile
        if appdata:
            try:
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
            except Exception:
                pass

        # (e) Write-protect terminal64.exe so LiveUpdate cannot overwrite it
        if os.path.isfile(executable):
            try:
                os.chmod(executable, 0o555)
            except Exception:
                pass

        # 5. Launch terminal in portable mode with auto-updates disabled
        creation_flags = 0
        if os.name == "nt" and not is_wine():
            creation_flags = subprocess.CREATE_NEW_CONSOLE

        abs_executable = os.path.abspath(executable)
        abs_clone_dir = os.path.abspath(self.clone_dir)

        # In portable mode with cwd=abs_clone_dir, /skipupdate prevents checking for updates, /config loads config
        cmd_str = f'"{abs_executable}" /portable /skipupdate /config:config.ini'
        self.logger.info(f"Launching MT5: {cmd_str} in cwd: {abs_clone_dir}")

        try:
            self.mt5_process = subprocess.Popen(
                cmd_str,
                cwd=abs_clone_dir,
                creationflags=creation_flags
            )
            self.logger.info(f"MT5 spawned (PID: {self.mt5_process.pid})")

            # Active readiness polling instead of blind 18s sleep
            # Initial 1.5s grace period guarantees Wine has cleanly forked and mapped binary (prevents collision)
            time.sleep(1.5)
            max_wait = 12 if is_wine() else 8
            start_wait = time.time()
            while time.time() - start_wait < max_wait:
                if self.is_terminal_running():
                    time.sleep(0.5)
                    break
                time.sleep(0.5)
            return True
        except Exception as e:
            self.logger.error(f"Failed to launch MT5 process: {e}")
            return False

    def connect_mt5(self):
        """Initializes connection to the MT5 terminal via MetaTrader5 python API."""
        if mt5 is None:
            self.logger.error("MetaTrader5 python module is not available in this environment.")
            return False

        executable = self._get_executable()
        if not executable:
            return False

        # If previous broker auth permanently rejected this account, respect 15m backoff
        if getattr(self, "_auth_failed", False):
            if time.time() - getattr(self, "_auth_fail_time", 0) < 900:
                return False
            self._auth_failed = False

        max_attempts = 5
        timeout_ms = 25000
        retry_delay = 4

        for attempt in range(1, max_attempts + 1):
            if not self.is_terminal_running():
                self.logger.warning("Terminal process is not running. Aborting API binding attempt.")
                return False

            # Explicitly clean prior IPC state before every initialize call
            try:
                mt5.shutdown()
            except Exception:
                pass
            time.sleep(0.5)

            success = False
            try:
                # Direct bind to running instance
                success = mt5.initialize(
                    path=executable,
                    timeout=timeout_ms,
                    portable=True
                )
                if not success:
                    # Fallback with explicit credentials
                    success = mt5.initialize(
                        path=executable,
                        login=self.login_id,
                        password=self.password,
                        server=self.server,
                        timeout=timeout_ms,
                        portable=True
                    )
            except Exception as e:
                self.logger.error(f"Exception during mt5.initialize(): {e}")
                success = False

            if success:
                self.logger.info("Bound to MetaTrader5 API successfully.")
                self._consecutive_ipc_timeouts = 0
                acc = mt5.account_info()
                if acc is None or acc.login != self.login_id:
                    self.logger.info(f"Logging explicitly into {self.login_id}...")
                    if not mt5.login(self.login_id, password=self.password, server=self.server, timeout=timeout_ms):
                        err_code, err_msg = mt5.last_error()
                        self.logger.warning(f"mt5.login() error (attempt {attempt}/{max_attempts}): ({err_code}, '{err_msg}')")
                        is_auth_err = (err_code == -6 or "authorization failed" in str(err_msg).lower())
                        if attempt < max_attempts:
                            time.sleep(retry_delay)
                            continue
                        if is_auth_err:
                            self.logger.error(f"Broker authorization rejected for {self.login_id}: {err_msg}. Entering 15m backoff.")
                            self._auth_failed = True
                            self._auth_fail_time = time.time()
                            self.collect_telemetry(force_error=f"Authorization failed: {err_msg}")
                        return False
                    self.logger.info(f"Logged into MT5 account {self.login_id}.")
                self._auth_failed = False
                self.ensure_autotrading_enabled()
                self.prune_market_watch()
                self.optimize_process_priority()
                try:
                    with open(self.ready_file, "w", encoding="utf-8") as rf:
                        rf.write(f"ready:{time.time()}")
                except Exception:
                    pass
                return True
            else:
                err_code, err_msg = mt5.last_error()
                self.logger.warning(f"MT5 init attempt {attempt}/{max_attempts} failed: ({err_code}, '{err_msg}')")
                if err_code == -6 or "authorization failed" in str(err_msg).lower():
                    if attempt < max_attempts:
                        time.sleep(retry_delay)
                        continue
                    self.logger.error(f"Broker authorization rejected for {self.login_id}: ({err_code}, '{err_msg}'). Entering 15m backoff.")
                    self._auth_failed = True
                    self._auth_fail_time = time.time()
                    self.collect_telemetry(force_error=f"Authorization failed: {err_msg}")
                    return False
                if attempt < max_attempts:
                    time.sleep(retry_delay)

        # Track consecutive IPC timeouts and auto-recover terminal
        self._consecutive_ipc_timeouts = getattr(self, "_consecutive_ipc_timeouts", 0) + 1
        if self._consecutive_ipc_timeouts >= 3:
            self.logger.error("Persistent IPC timeout detected (3 consecutive cycles). Forcing hard terminal restart and auto-repair...")
            self._consecutive_ipc_timeouts = 0
            self.restart_terminal()

        return False

    def get_terminal_process(self):
        """Finds active terminal process running from this clone directory."""
        try:
            my_pid = os.getpid()
            clone_dir_abs = os.path.abspath(self.clone_dir).lower()
            clone_name = os.path.basename(self.clone_dir).lower()
            try:
                procs = list(psutil.process_iter())
            except Exception:
                procs = []
            for proc in procs:
                try:
                    if proc.pid == my_pid:
                        continue
                    exe = None
                    try:
                        exe = proc.exe()
                    except Exception:
                        pass
                    if exe and os.path.abspath(exe).lower().startswith(clone_dir_abs):
                        return proc
                    cmdline = []
                    try:
                        cmdline = proc.cmdline() or []
                    except Exception:
                        pass
                    cmdline_str = " ".join(cmdline).lower()
                    if "worker.py" in cmdline_str:
                        continue
                    name = ''
                    try:
                        name = (proc.name() or '').lower()
                    except Exception:
                        pass
                    if ("terminal" in name or "wine" in name) and (clone_dir_abs in cmdline_str or clone_name in cmdline_str):
                        return proc
                except Exception:
                    pass
        except Exception:
            pass
        return None

    def is_terminal_running(self):
        if self.mt5_process is not None and self.mt5_process.poll() is None:
            return True
        proc = self.get_terminal_process()
        if proc is not None and proc.is_running():
            return True
        try:
            if mt5 and mt5.terminal_info() is not None:
                return True
        except Exception:
            pass
        return False

    def check_connection(self):
        try:
            if not mt5:
                return False
            t_info = mt5.terminal_info()
            a_info = mt5.account_info()
            return bool(t_info and a_info and t_info.connected)
        except Exception:
            return False

    def collect_telemetry(self, force_error=None):
        """Extracts complete telemetry and writes to local atomic JSON."""
        data = {
            "login": self.login_id,
            "is_connected": False,
            "broker_name": "",
            "server": self.server,
            "currency": "USD",
            "leverage": 100,
            "balance": 0.0,
            "equity": 0.0,
            "profit": 0.0,
            "margin": 0.0,
            "margin_free": 0.0,
            "margin_level": 0.0,
            "ping": 0,
            "open_positions": [],
            "pending_orders": [],
            "deals_history": [],
            "daily_closed_pnl": 0.0,
            "error_message": force_error or "",
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }

        try:
            if mt5:
                t_info = mt5.terminal_info()
                a_info = mt5.account_info()

                if t_info and a_info:
                    trade_allowed = bool(getattr(t_info, "trade_allowed", False))
                    data["is_connected"] = bool(t_info.connected)
                    data["trade_allowed"] = trade_allowed
                    data["account_trade_allowed"] = bool(getattr(a_info, "trade_allowed", False))
                    data["ping"] = getattr(t_info, "ping_last", 0)
                    data["broker_name"] = getattr(a_info, "company", "")
                    data["currency"] = getattr(a_info, "currency", "USD")
                    data["leverage"] = getattr(a_info, "leverage", 100)
                    data["balance"] = round(getattr(a_info, "balance", 0.0), 2)
                    data["equity"] = round(getattr(a_info, "equity", 0.0), 2)
                    data["profit"] = round(getattr(a_info, "profit", 0.0), 2)
                    data["margin"] = round(getattr(a_info, "margin", 0.0), 2)
                    data["margin_free"] = round(getattr(a_info, "margin_free", 0.0), 2)
                    data["margin_level"] = round(getattr(a_info, "margin_level", 0.0), 2)

                    if not trade_allowed:
                        data["error_message"] = "AutoTrading disabled in MT5 (click Algo Trading or Ctrl+E)"

                    # Open positions & pending orders (None = IPC/API error, distinct from empty tuple ())
                    positions = mt5.positions_get()
                    orders = mt5.orders_get()
                    if positions is None or orders is None:
                        data["is_connected"] = False
                        data["error_message"] = force_error or "Transient MT5 API read returned None"
                        if self.last_telemetry_data:
                            data["open_positions"] = self.last_telemetry_data.get("open_positions", [])
                            data["pending_orders"] = self.last_telemetry_data.get("pending_orders", [])
                    else:
                        pos_list = []
                        for p in positions:
                            pos_list.append({
                                "ticket": p.ticket,
                                "symbol": p.symbol,
                                "type": "BUY" if p.type == 0 else "SELL",
                                "volume": p.volume,
                                "price_open": p.price_open,
                                "price_current": p.price_current,
                                "sl": p.sl,
                                "tp": p.tp,
                                "profit": round(p.profit, 2),
                                "swap": round(p.swap, 2),
                                "comment": p.comment,
                                "time": datetime.datetime.fromtimestamp(p.time, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                            })
                        data["open_positions"] = pos_list

                        # Pending orders (Limits & Stops only, exclude transient market orders BUY=0, SELL=1)
                        orders_list = []
                        for o in orders:
                            if getattr(o, "type", None) in (0, 1):
                                continue  # Exclude transient market orders (BUY=0, SELL=1)
                            type_name = ORDER_TYPE_NAMES.get(o.type, "PENDING")
                            orders_list.append({
                                "ticket": o.ticket,
                                "symbol": o.symbol,
                                "type": type_name,
                                "volume": o.volume_current if getattr(o, "volume_current", 0) > 0 else o.volume_initial,
                                "price_open": o.price_open,
                                "price_current": getattr(o, "price_current", 0.0),
                                "sl": o.sl,
                                "tp": o.tp,
                                "stoplimit": getattr(o, "price_stoplimit", 0.0),
                                "comment": o.comment,
                                "time": datetime.datetime.fromtimestamp(o.time_setup, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if getattr(o, "time_setup", 0) else ""
                            })
                        data["pending_orders"] = orders_list

                    # Recent history deals (last 5) & today's closed PnL - cached every 15s to conserve CPU
                    now_ts = time.time()
                    if now_ts - self.last_deals_time >= 15.0 or self.cached_deals is None:
                        self.last_deals_time = now_ts
                        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                        date_to = now + datetime.timedelta(days=1)
                        date_from = now - datetime.timedelta(days=7)
                        deals = mt5.history_deals_get(date_from, date_to)
                        recent_deals = []
                        today_utc_date = datetime.datetime.now(datetime.timezone.utc).date()
                        today_local_date = datetime.datetime.now().date()
                        today_closed_sum = 0.0
                        if deals:
                            for d in deals:
                                if d.entry in (1, 2, 3) and getattr(d, "symbol", ""):
                                    deal_utc = datetime.datetime.fromtimestamp(d.time, datetime.timezone.utc).date()
                                    deal_loc = datetime.datetime.fromtimestamp(d.time).date()
                                    if deal_utc in (today_utc_date, today_local_date) or deal_loc in (today_utc_date, today_local_date):
                                        p = float(getattr(d, "profit", 0.0) or 0.0)
                                        sw = float(getattr(d, "swap", 0.0) or 0.0)
                                        comm = float(getattr(d, "commission", 0.0) or 0.0)
                                        fee = float(getattr(d, "fee", 0.0) or 0.0)
                                        today_closed_sum += (p + sw + comm + fee)

                            for d in reversed(deals[-10:]):
                                if d.entry in (1, 2, 3) and d.symbol:
                                    p = float(getattr(d, "profit", 0.0) or 0.0)
                                    sw = float(getattr(d, "swap", 0.0) or 0.0)
                                    comm = float(getattr(d, "commission", 0.0) or 0.0)
                                    fee = float(getattr(d, "fee", 0.0) or 0.0)
                                    recent_deals.append({
                                        "ticket": d.ticket,
                                        "symbol": d.symbol,
                                        "type": "BUY" if d.type == 0 else "SELL",
                                        "volume": d.volume,
                                        "price": d.price,
                                        "profit": round(p + sw + comm + fee, 2),
                                        "time": datetime.datetime.fromtimestamp(d.time, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                                    })
                        self.cached_daily_closed_pnl = round(today_closed_sum, 2)
                        self.cached_deals = recent_deals[:5]
                    data["deals_history"] = self.cached_deals or []
                    data["daily_closed_pnl"] = getattr(self, "cached_daily_closed_pnl", 0.0)
                else:
                    data["error_message"] = force_error or "Terminal or Account info is null."
        except Exception as e:
            data["error_message"] = force_error or str(e)

        if force_error:
            data["error_message"] = force_error

        # Write atomically with retry for Windows file locks
        self.last_telemetry_data = data.copy()
        temp_path = f"{self.telemetry_file}.tmp"
        written = False
        for attempt in range(4):
            try:
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(temp_path, self.telemetry_file)
                written = True
                break
            except (PermissionError, OSError):
                time.sleep(0.04)

        if not written:
            try:
                with open(self.telemetry_file, "w", encoding="utf-8") as f:
                    json.dump(data, f)
            except Exception as e:
                self.logger.error(f"Failed to write telemetry file: {e}")

        # Periodic working set memory trim (every 60s)
        now_ts = time.time()
        if now_ts - self.last_mem_trim >= 60.0:
            self.last_mem_trim = now_ts
            trim_working_set(os.getpid())
            proc = self.get_terminal_process()
            if proc and proc.pid:
                trim_working_set(proc.pid)
            try:
                import gc
                gc.collect()
            except Exception:
                pass

    def check_fast_position_changes(self):
        """High-frequency (15ms) scanner to detect trade open/close/modify and pending orders instantly."""
        if not mt5 or not self.is_terminal_running():
            return

        try:
            positions = mt5.positions_get()
            orders = mt5.orders_get()
        except Exception:
            return

        if positions is None or orders is None:
            return

        pos_sig = tuple(sorted(
            (p.ticket, p.symbol, p.type, round(p.volume, 2), round(p.price_open, 5), round(p.sl, 5), round(p.tp, 5))
            for p in (positions or ())
        ))
        order_sig = tuple(sorted(
            (o.ticket, o.symbol, o.type, round(getattr(o, 'volume_current', o.volume_initial), 2), round(o.price_open, 5), round(o.sl, 5), round(o.tp, 5), round(getattr(o, "price_stoplimit", 0.0), 5))
            for o in (orders or ())
            if getattr(o, "type", None) not in (0, 1)
        ))
        curr_sig = (pos_sig, order_sig)

        if self.last_pos_sig is None:
            self.last_pos_sig = curr_sig
            return

        if curr_sig != self.last_pos_sig:
            old_pos_count = len(self.last_pos_sig[0]) if self.last_pos_sig else 0
            if len(pos_sig) < old_pos_count:
                self.last_deals_time = 0
            self.last_pos_sig = curr_sig
            self.write_urgent_positions(positions or (), orders or ())

    def write_urgent_positions(self, positions, orders=None):
        """Emits an immediate high-priority telemetry payload when trade state or pending orders change."""
        pos_list = []
        for p in positions:
            pos_list.append({
                "ticket": p.ticket,
                "symbol": p.symbol,
                "type": "BUY" if p.type == 0 else "SELL",
                "volume": p.volume,
                "price_open": p.price_open,
                "price_current": p.price_current,
                "sl": p.sl,
                "tp": p.tp,
                "profit": round(p.profit, 2),
                "swap": round(p.swap, 2),
                "comment": p.comment,
                "time": datetime.datetime.fromtimestamp(p.time, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            })

        orders_list = []
        if orders is None and mt5:
            try:
                orders = mt5.orders_get() or ()
            except Exception:
                orders = ()
        for o in (orders or ()):
            if getattr(o, "type", None) in (0, 1):
                continue  # Exclude transient market orders (BUY=0, SELL=1)
            type_name = ORDER_TYPE_NAMES.get(o.type, "PENDING")
            orders_list.append({
                "ticket": o.ticket,
                "symbol": o.symbol,
                "type": type_name,
                "volume": o.volume_current if getattr(o, "volume_current", 0) > 0 else o.volume_initial,
                "price_open": o.price_open,
                "price_current": getattr(o, "price_current", 0.0),
                "sl": o.sl,
                "tp": o.tp,
                "stoplimit": getattr(o, "price_stoplimit", 0.0),
                "comment": o.comment,
                "time": datetime.datetime.fromtimestamp(o.time_setup, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if getattr(o, "time_setup", 0) else ""
            })

        payload = self.last_telemetry_data.copy() if self.last_telemetry_data else {
            "login": self.login_id,
            "is_connected": True,
            "broker_name": "",
            "server": self.server,
            "currency": "USD",
            "leverage": 100,
            "balance": 0.0,
            "equity": 0.0,
            "profit": 0.0,
            "margin": 0.0,
            "margin_free": 0.0,
            "margin_level": 0.0,
            "ping": 0,
            "open_positions": [],
            "pending_orders": [],
            "deals_history": [],
            "daily_closed_pnl": getattr(self, "cached_daily_closed_pnl", 0.0),
            "error_message": ""
        }
        payload["login"] = self.login_id
        if mt5:
            try:
                t_info = mt5.terminal_info()
                if t_info is not None:
                    payload["is_connected"] = bool(t_info.connected)
                    payload["trade_allowed"] = bool(getattr(t_info, "trade_allowed", False))
            except Exception:
                pass
        payload["open_positions"] = pos_list
        payload["pending_orders"] = orders_list
        payload["daily_closed_pnl"] = getattr(self, "cached_daily_closed_pnl", 0.0)
        payload["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        temp_u = f"{self.urgent_telemetry_file}.tmp"
        try:
            with open(temp_u, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(temp_u, self.urgent_telemetry_file)

            temp_t = f"{self.telemetry_file}.tmp"
            with open(temp_t, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(temp_t, self.telemetry_file)
        except Exception:
            pass

    def kill_process(self):
        """Terminates active MT5 processes running from this clone folder."""
        if self.mt5_process:
            try:
                if self.mt5_process.poll() is None:
                    self.mt5_process.terminate()
                    self.mt5_process.wait(timeout=3)
            except Exception:
                try:
                    self.mt5_process.kill()
                except Exception:
                    pass
            finally:
                self.mt5_process = None

        try:
            my_pid = os.getpid()
            clone_dir_abs = os.path.abspath(self.clone_dir).lower()
            clone_name = os.path.basename(self.clone_dir).lower()
            try:
                procs = list(psutil.process_iter())
            except Exception:
                procs = []
            for proc in procs:
                try:
                    if proc.pid == my_pid:
                        continue
                    cmdline = []
                    try:
                        cmdline = proc.cmdline() or []
                    except Exception:
                        pass
                    cmdline_str = " ".join(cmdline).lower()
                    if "worker.py" in cmdline_str:
                        continue
                    exe = None
                    try:
                        exe = proc.exe()
                    except Exception:
                        pass
                    name = ''
                    try:
                        name = (proc.name() or '').lower()
                    except Exception:
                        pass
                    matches_dir = exe and os.path.abspath(exe).lower().startswith(clone_dir_abs)
                    matches_cmd = ("terminal" in name or "wine" in name) and (clone_dir_abs in cmdline_str or clone_name in cmdline_str)
                    if matches_dir or matches_cmd:
                        proc.kill()
                        proc.wait(timeout=2)
                except Exception:
                    pass
        except Exception as e:
            self.logger.error(f"Error terminating processes: {e}")

    def _is_symbol_tradeable(self, info):
        disabled_mode = getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0)
        return getattr(info, "trade_mode", 1) != disabled_mode

    def _refresh_symbol_index(self, force=False):
        now = time.time()
        if not force and self._symbol_index and (now - self._symbol_index_ts < 300.0):
            return
        all_syms = mt5.symbols_get() or ()
        idx = {}
        for s in all_syms:
            s_name = getattr(s, "name", "")
            if not s_name:
                continue
            tradeable = self._is_symbol_tradeable(s)
            for tier, key in _extract_symbol_keys(s_name):
                idx.setdefault(key, []).append((tier, tradeable, s_name))
        if idx:
            self._symbol_index = idx
            self._symbol_index_ts = now

    def resolve_symbol(self, requested_symbol):
        """Resolves master symbol (e.g. XAUUSD, GOLD, EURUSDc) to the slave broker's equivalent symbol."""
        if not requested_symbol:
            return requested_symbol
        req = str(requested_symbol).strip()
        if not mt5 or not req:
            return req

        cached = self._resolved_symbol_cache.get(req)
        if cached:
            mt5.symbol_select(cached, True)
            return cached

        # 1. Fast exact match if tradeable
        mt5.symbol_select(req, True)
        exact_info = mt5.symbol_info(req)
        if exact_info and self._is_symbol_tradeable(exact_info):
            self._resolved_symbol_cache[req] = exact_info.name
            return exact_info.name

        # 2. Search broker symbol index by normalized stem & alias groups
        self._refresh_symbol_index()
        req_keys = _extract_symbol_keys(req)
        best_candidate = None  # (rank_tuple, symbol_name)
        for req_tier, key in req_keys:
            for sym_tier, tradeable, sym_name in self._symbol_index.get(key, ()):
                # Prefer tradeable symbols first, then closest tier match, then shorter names
                rank = (0 if tradeable else 1, req_tier, sym_tier, len(sym_name), sym_name)
                if best_candidate is None or rank < best_candidate[0]:
                    best_candidate = (rank, sym_name)

        if best_candidate:
            resolved = best_candidate[1]
            mt5.symbol_select(resolved, True)
            info = mt5.symbol_info(resolved)
            if info and (self._is_symbol_tradeable(info) or exact_info is None):
                self._resolved_symbol_cache[req] = resolved
                if resolved != req:
                    self.logger.info(f"Auto-mapped symbol '{req}' -> '{resolved}'")
                return resolved

        if exact_info:
            self._resolved_symbol_cache[req] = exact_info.name
            return exact_info.name
        return req

    def _get_symbol_info_and_tick(self, symbol):
        """Selects symbol and fetches symbol_info + live tick (brief wait on newly subscribed symbols)."""
        mt5.symbol_select(symbol, True)
        symbol_info = mt5.symbol_info(symbol)
        if not symbol_info:
            return None, None
        tick = mt5.symbol_info_tick(symbol)
        if not tick:
            for _ in range(5):
                time.sleep(0.05)
                tick = mt5.symbol_info_tick(symbol)
                if tick:
                    break
        return symbol_info, tick

    def _close_position_volume(self, target_pos, close_vol, comment, deviation):
        """Executes a full or partial position close with tick lookup and filling-mode fallback."""
        pos_info, pos_tick = self._get_symbol_info_and_tick(target_pos.symbol)
        if not pos_tick:
            return None, f"No tick price available for {target_pos.symbol}"

        close_type = mt5.ORDER_TYPE_SELL if target_pos.type == 0 else mt5.ORDER_TYPE_BUY
        close_price = pos_tick.bid if target_pos.type == 0 else pos_tick.ask

        close_deviation = int(deviation)
        if "BTC" in target_pos.symbol.upper() or "ETH" in target_pos.symbol.upper() or (pos_tick.bid > 1000):
            close_deviation = max(close_deviation, 300)

        close_filling_modes = [mt5.ORDER_FILLING_IOC]
        f_mode = getattr(pos_info, "filling_mode", 0) if pos_info else 0
        if f_mode & 1:
            close_filling_modes.append(mt5.ORDER_FILLING_FOK)
        close_filling_modes.append(mt5.ORDER_FILLING_RETURN)
        close_filling_modes = list(dict.fromkeys(close_filling_modes))

        res = None
        for f in close_filling_modes:
            close_request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": target_pos.ticket,
                "symbol": target_pos.symbol,
                "volume": close_vol,
                "type": close_type,
                "price": close_price,
                "deviation": close_deviation,
                "magic": target_pos.magic,
                "comment": comment,
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": f
            }
            res = mt5.order_send(close_request)
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                return res, None
            if res and res.retcode != getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030):
                break
        return res, f"Close failed: retcode={getattr(res, 'retcode', 'N/A')}"

    def execute_trade_command(self, cmd_id, cmd):
        """Executes a trade order (OPEN, CLOSE, PARTIAL_CLOSE, MODIFY_SLTP, PENDING) with auto symbol resolution."""
        if not mt5 or not self.check_connection():
            return {"status": "failed", "error": "MT5 terminal not connected"}

        # Ensure automated trading is allowed
        t_info = mt5.terminal_info()
        if t_info and not getattr(t_info, "trade_allowed", False):
            self.ensure_autotrading_enabled()
            t_info = mt5.terminal_info()
            if t_info and not getattr(t_info, "trade_allowed", False):
                err = "AutoTrading disabled by client in MT5. Please click 'Algo Trading' (Ctrl+E) in MT5 terminal."
                self.logger.error(err)
                return {"status": "failed", "error": err}

        start_time = time.time()
        action = str(cmd.get("action", "")).upper()

        # 1. OPEN NEW POSITION
        if action == "OPEN":
            master_ticket = cmd.get("master_ticket")
            if master_ticket:
                closed_ts = self._recently_closed_master_tickets.get(int(master_ticket))
                if closed_ts and (time.time() - closed_ts) < 60.0:
                    self.logger.warning(
                        f"Skipping late OPEN for Master #{master_ticket}: CLOSE was already received {time.time() - closed_ts:.2f}s ago."
                    )
                    return {
                        "status": "success",
                        "action": "OPEN",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": master_ticket,
                            "skipped": True
                        }
                    }

                tag = f"C:{master_ticket}"
                open_positions = mt5.positions_get() or ()
                existing = next((p for p in open_positions if tag in p.comment), None)
                if existing:
                    self.logger.warning(
                        f"Position with tag '{tag}' already exists on terminal (Ticket #{existing.ticket}). Skipping duplicate OPEN."
                    )
                    return {
                        "status": "success",
                        "action": "OPEN",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": master_ticket,
                            "slave_ticket": existing.ticket,
                            "slave_deal": getattr(existing, 'deal', 0),
                            "symbol": existing.symbol,
                            "order_type": cmd.get("order_type", "BUY"),
                            "master_volume": cmd.get("volume"),
                            "slave_volume": existing.volume,
                            "master_open_price": cmd.get("master_open_price", 0.0),
                            "slave_open_price": existing.price_open,
                            "execution_ms": 0
                        }
                    }

            req_symbol = cmd.get("symbol", self.symbol)
            symbol = self.resolve_symbol(req_symbol)
            symbol_info, tick = self._get_symbol_info_and_tick(symbol)
            if not symbol_info:
                return {"status": "failed", "action": "OPEN", "error": f"Symbol {req_symbol} not found on broker"}
            if not tick:
                return {"status": "failed", "action": "OPEN", "error": f"No tick price available for {symbol}"}

            order_type_str = str(cmd.get("order_type", "BUY")).upper()
            mt5_order_type = mt5.ORDER_TYPE_BUY if order_type_str == "BUY" else mt5.ORDER_TYPE_SELL
            price = tick.ask if order_type_str == "BUY" else tick.bid

            # Volume normalization
            req_vol = float(cmd.get("volume", 0.01))
            step = symbol_info.volume_step or 0.01
            norm_vol = max(symbol_info.volume_min, min(symbol_info.volume_max, round(round(req_vol / step) * step, 2)))

            digits = getattr(symbol_info, "digits", 5)
            raw_sl = float(cmd.get("sl", 0.0) or 0.0)
            raw_tp = float(cmd.get("tp", 0.0) or 0.0)
            sl = round(raw_sl, digits) if raw_sl > 0 else 0.0
            tp = round(raw_tp, digits) if raw_tp > 0 else 0.0
            deviation = int(cmd.get("deviation", 20))
            # Crypto and high-volatility symbols like BTCUSD need wider deviation to avoid requotes
            if "BTC" in symbol.upper() or "ETH" in symbol.upper() or "CRYPTO" in symbol.upper() or (tick.bid > 1000):
                deviation = max(deviation, 300)

            magic = int(cmd.get("magic", 888000))
            comment = str(cmd.get("comment", f"C:{cmd.get('master_ticket', '')}"))

            # Determine best filling mode supported by broker
            filling_modes = []
            f_mode = getattr(symbol_info, "filling_mode", 0)
            if f_mode & 2:
                filling_modes.append(mt5.ORDER_FILLING_IOC)
            if f_mode & 1:
                filling_modes.append(mt5.ORDER_FILLING_FOK)
            filling_modes.append(mt5.ORDER_FILLING_RETURN)
            filling_modes = list(dict.fromkeys(filling_modes))

            last_result = None
            for f in filling_modes:
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": symbol,
                    "volume": norm_vol,
                    "type": mt5_order_type,
                    "price": price,
                    "sl": sl,
                    "tp": tp,
                    "deviation": deviation,
                    "magic": magic,
                    "comment": comment,
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": f
                }
                res = mt5.order_send(request)
                last_result = res
                if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                    exec_ms = int((time.time() - start_time) * 1000)
                    self.logger.info(f"OPEN SUCCESS Ticket #{res.order} (deal: {res.deal}) in {exec_ms}ms")
                    return {
                        "status": "success",
                        "action": "OPEN",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": cmd.get("master_ticket"),
                            "slave_ticket": res.order,
                            "slave_deal": res.deal,
                            "symbol": symbol,
                            "order_type": order_type_str,
                            "master_volume": cmd.get("volume"),
                            "slave_volume": norm_vol,
                            "master_open_price": cmd.get("master_open_price", 0.0),
                            "slave_open_price": res.price or price,
                            "execution_ms": exec_ms
                        }
                    }
                if res and res.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                    break

            err_msg = f"order_send failed: retcode={getattr(last_result, 'retcode', 'N/A')}, comment={getattr(last_result, 'comment', 'N/A')}"
            self.logger.error(err_msg)
            return {"status": "failed", "action": "OPEN", "error": err_msg}

        # 2. CLOSE EXISTING POSITION
        elif action == "CLOSE":
            slave_ticket = cmd.get("slave_ticket")
            master_ticket = cmd.get("master_ticket")

            target_pos = None
            open_positions = mt5.positions_get() or ()
            if slave_ticket:
                target_pos = next((p for p in open_positions if p.ticket == int(slave_ticket)), None)
            if not target_pos and master_ticket:
                tag = f"C:{master_ticket}"
                target_pos = next((p for p in open_positions if tag in p.comment), None)

            if not target_pos:
                pending_orders = mt5.orders_get() or ()
                target_order = None
                if slave_ticket:
                    target_order = next((o for o in pending_orders if o.ticket == int(slave_ticket)), None)
                if not target_order and master_ticket:
                    tag = f"C:{master_ticket}"
                    target_order = next((o for o in pending_orders if tag in o.comment), None)
                if target_order:
                    cancel_req = {
                        "action": getattr(mt5, "TRADE_ACTION_REMOVE", 8),
                        "order": target_order.ticket
                    }
                    mt5.order_send(cancel_req)
                    return {
                        "status": "success",
                        "action": "CLOSE",
                        "data": {
                            "master_ticket": master_ticket,
                            "slave_ticket": target_order.ticket,
                            "profit": 0.0
                        }
                    }
                if master_ticket:
                    now_ts = time.time()
                    self._recently_closed_master_tickets = {
                        k: v for k, v in self._recently_closed_master_tickets.items() if (now_ts - v) < 60.0
                    }
                    self._recently_closed_master_tickets[int(master_ticket)] = now_ts
                self.logger.warning(f"Position for close not found (slave: {slave_ticket}, master: {master_ticket}). Already closed.")
                return {
                    "status": "success",
                    "action": "CLOSE",
                    "data": {
                        "slave_login": self.login_id,
                        "master_ticket": master_ticket,
                        "slave_ticket": slave_ticket,
                        "profit": 0.0
                    }
                }

            close_comment = f"Close C:{master_ticket}" if master_ticket else "Manual Close"
            res, err_msg = self._close_position_volume(
                target_pos, target_pos.volume, close_comment, cmd.get("deviation", 20)
            )
            if not err_msg:
                exec_ms = int((time.time() - start_time) * 1000)
                self.logger.info(f"CLOSE SUCCESS Ticket #{target_pos.ticket} ({target_pos.symbol}) in {exec_ms}ms")
                return {
                    "status": "success",
                    "action": "CLOSE",
                    "data": {
                        "slave_login": self.login_id,
                        "master_ticket": master_ticket,
                        "slave_ticket": target_pos.ticket,
                        "profit": target_pos.profit,
                        "execution_ms": exec_ms
                    }
                }
            return {"status": "failed", "action": "CLOSE", "error": err_msg}

        # 2B. PARTIAL CLOSE EXISTING POSITION
        elif action == "PARTIAL_CLOSE":
            slave_ticket = cmd.get("slave_ticket")
            master_ticket = cmd.get("master_ticket")

            target_pos = None
            open_positions = mt5.positions_get() or ()
            if slave_ticket:
                target_pos = next((p for p in open_positions if p.ticket == int(slave_ticket)), None)
            if not target_pos and master_ticket:
                tag = f"C:{master_ticket}"
                target_pos = next((p for p in open_positions if tag in p.comment), None)

            if not target_pos:
                return {"status": "failed", "action": "PARTIAL_CLOSE", "error": "Position not found for partial close"}

            pos_info = mt5.symbol_info(target_pos.symbol)
            step = (getattr(pos_info, "volume_step", 0.01) or 0.01) if pos_info else 0.01
            vol_min = (getattr(pos_info, "volume_min", 0.01) or 0.01) if pos_info else 0.01
            req_close_vol = float(cmd.get("close_volume", 0.0) or 0.0)
            target_rem_vol = float(cmd.get("target_remaining_volume", 0.0) or 0.0)
            step_close_vol = round(round(req_close_vol / step) * step, 2)
            if step_close_vol < vol_min:
                if target_rem_vol >= vol_min:
                    return {
                        "status": "failed",
                        "action": "PARTIAL_CLOSE",
                        "error": f"Partial close volume {req_close_vol} below broker minimum {vol_min}"
                    }
                close_vol = target_pos.volume
            else:
                close_vol = min(target_pos.volume, step_close_vol)
                if target_pos.volume - close_vol < vol_min:
                    if target_rem_vol >= vol_min and target_pos.volume - vol_min >= vol_min:
                        close_vol = round(target_pos.volume - vol_min, 2)
                    else:
                        close_vol = target_pos.volume

            res, err_msg = self._close_position_volume(
                target_pos, close_vol, f"PClose C:{master_ticket}", cmd.get("deviation", 20)
            )
            if not err_msg:
                exec_ms = int((time.time() - start_time) * 1000)
                rem_vol = round(max(0.0, target_pos.volume - close_vol), 2)
                self.logger.info(
                    f"PARTIAL_CLOSE SUCCESS Ticket #{target_pos.ticket} ({target_pos.symbol}: closed {close_vol}L, remaining {rem_vol}L) in {exec_ms}ms"
                )
                return {
                    "status": "success",
                    "action": "PARTIAL_CLOSE",
                    "data": {
                        "group_id": cmd.get("group_id"),
                        "master_login": cmd.get("master_login"),
                        "slave_login": self.login_id,
                        "master_ticket": master_ticket,
                        "slave_ticket": target_pos.ticket,
                        "closed_volume": close_vol,
                        "remaining_volume": rem_vol,
                        "execution_ms": exec_ms
                    }
                }
            return {"status": "failed", "action": "PARTIAL_CLOSE", "error": err_msg}

        # 3. MODIFY SL/TP
        elif action == "MODIFY_SLTP":
            slave_ticket = cmd.get("slave_ticket")
            master_ticket = cmd.get("master_ticket")

            target_pos = None
            open_positions = mt5.positions_get() or ()
            if slave_ticket:
                target_pos = next((p for p in open_positions if p.ticket == int(slave_ticket)), None)
            if not target_pos and master_ticket:
                tag = f"C:{master_ticket}"
                target_pos = next((p for p in open_positions if tag in p.comment), None)

            if not target_pos:
                return {"status": "failed", "action": "MODIFY_SLTP", "error": "Position not found"}

            pos_info = mt5.symbol_info(target_pos.symbol)
            digits = getattr(pos_info, "digits", 5) if pos_info else 5
            raw_sl = float(cmd.get("sl", 0.0) or 0.0)
            raw_tp = float(cmd.get("tp", 0.0) or 0.0)
            mod_request = {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": target_pos.ticket,
                "symbol": target_pos.symbol,
                "sl": round(raw_sl, digits) if raw_sl > 0 else 0.0,
                "tp": round(raw_tp, digits) if raw_tp > 0 else 0.0
            }
            res = mt5.order_send(mod_request)
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                return {"status": "success", "action": "MODIFY_SLTP", "data": {"slave_ticket": target_pos.ticket}}
            return {"status": "failed", "action": "MODIFY_SLTP", "error": f"Modify failed: retcode={getattr(res, 'retcode', 'N/A')}"}

        # 4. PLACE PENDING ORDER
        elif action in ("PLACE_PENDING", "PENDING"):
            master_ticket = cmd.get("master_ticket")
            if master_ticket:
                tag = f"C:{master_ticket}"
                pending_orders = mt5.orders_get() or ()
                existing_ord = next((o for o in pending_orders if tag in o.comment), None)
                if existing_ord:
                    self.logger.warning(
                        f"Pending order with tag '{tag}' already exists on terminal (Ticket #{existing_ord.ticket}). Skipping duplicate."
                    )
                    return {
                        "status": "success",
                        "action": "PLACE_PENDING",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": master_ticket,
                            "slave_ticket": existing_ord.ticket,
                            "symbol": existing_ord.symbol,
                            "order_type": cmd.get("order_type"),
                            "master_volume": cmd.get("volume"),
                            "slave_volume": existing_ord.volume_initial,
                            "master_open_price": cmd.get("master_open_price", 0.0),
                            "slave_open_price": existing_ord.price_open,
                            "execution_ms": 0
                        }
                    }
                # Also check if it already triggered and became a position
                open_positions = mt5.positions_get() or ()
                existing_pos = next((p for p in open_positions if tag in p.comment), None)
                if existing_pos:
                    self.logger.warning(
                        f"Order with tag '{tag}' already triggered into position #{existing_pos.ticket}. Skipping duplicate pending."
                    )
                    return {
                        "status": "success",
                        "action": "PLACE_PENDING",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": master_ticket,
                            "slave_ticket": existing_pos.ticket,
                            "symbol": existing_pos.symbol,
                            "order_type": cmd.get("order_type"),
                            "master_volume": cmd.get("volume"),
                            "slave_volume": existing_pos.volume,
                            "master_open_price": cmd.get("master_open_price", 0.0),
                            "slave_open_price": existing_pos.price_open,
                            "execution_ms": 0
                        }
                    }

            req_symbol = cmd.get("symbol", self.symbol)
            symbol = self.resolve_symbol(req_symbol)
            symbol_info, _ = self._get_symbol_info_and_tick(symbol)
            if not symbol_info:
                return {"status": "failed", "action": "PLACE_PENDING", "error": f"Symbol {req_symbol} not found on broker"}

            order_type_str = str(cmd.get("order_type", "BUY_LIMIT")).upper()
            mt5_order_type = ORDER_TYPE_PENDING_MAP.get(order_type_str)
            if mt5_order_type is None:
                try:
                    mt5_order_type = int(cmd.get("order_type"))
                except Exception:
                    return {"status": "failed", "error": f"Invalid pending order type: {order_type_str}"}

            price = float(cmd.get("price", cmd.get("master_open_price", 0.0)))
            digits = getattr(symbol_info, "digits", 5)
            price = round(price, digits)

            # Volume normalization
            req_vol = float(cmd.get("volume", 0.01))
            step = symbol_info.volume_step or 0.01
            norm_vol = max(symbol_info.volume_min, min(symbol_info.volume_max, round(round(req_vol / step) * step, 2)))

            sl = round(float(cmd.get("sl", 0.0)), digits) if float(cmd.get("sl", 0.0)) > 0 else 0.0
            tp = round(float(cmd.get("tp", 0.0)), digits) if float(cmd.get("tp", 0.0)) > 0 else 0.0
            deviation = int(cmd.get("deviation", 20))
            magic = int(cmd.get("magic", 888000))
            comment = str(cmd.get("comment", f"C:{cmd.get('master_ticket', '')}"))
            stoplimit = float(cmd.get("stoplimit", 0.0))

            filling_modes = [getattr(mt5, "ORDER_FILLING_RETURN", 2)]
            f_mode = getattr(symbol_info, "filling_mode", 0)
            if f_mode & 2:
                filling_modes.append(getattr(mt5, "ORDER_FILLING_IOC", 1))
            if f_mode & 1:
                filling_modes.append(getattr(mt5, "ORDER_FILLING_FOK", 0))
            filling_modes = list(dict.fromkeys(filling_modes))

            last_result = None
            for f in filling_modes:
                request = {
                    "action": getattr(mt5, "TRADE_ACTION_PENDING", 5),
                    "symbol": symbol,
                    "volume": norm_vol,
                    "type": mt5_order_type,
                    "price": price,
                    "sl": sl,
                    "tp": tp,
                    "deviation": deviation,
                    "magic": magic,
                    "comment": comment,
                    "type_time": getattr(mt5, "ORDER_TIME_GTC", 0),
                    "type_filling": f
                }
                if stoplimit > 0:
                    request["stoplimit"] = round(stoplimit, digits)

                res = mt5.order_send(request)
                last_result = res
                if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                    exec_ms = int((time.time() - start_time) * 1000)
                    self.logger.info(f"PLACE_PENDING SUCCESS Ticket #{res.order} in {exec_ms}ms")
                    return {
                        "status": "success",
                        "action": "PLACE_PENDING",
                        "data": {
                            "group_id": cmd.get("group_id"),
                            "master_login": cmd.get("master_login"),
                            "slave_login": self.login_id,
                            "master_ticket": cmd.get("master_ticket"),
                            "slave_ticket": res.order,
                            "symbol": symbol,
                            "order_type": order_type_str,
                            "master_volume": cmd.get("volume"),
                            "slave_volume": norm_vol,
                            "master_open_price": cmd.get("master_open_price", 0.0),
                            "slave_open_price": price,
                            "execution_ms": exec_ms
                        }
                    }
                if res and res.retcode != getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030):
                    break

            err_msg = f"order_send (pending) failed: retcode={getattr(last_result, 'retcode', 'N/A')}, comment={getattr(last_result, 'comment', 'N/A')}"
            self.logger.error(err_msg)
            return {"status": "failed", "action": "PLACE_PENDING", "error": err_msg}

        # 5. MODIFY PENDING ORDER
        elif action == "MODIFY_PENDING":
            slave_ticket = cmd.get("slave_ticket")
            master_ticket = cmd.get("master_ticket")

            target_order = None
            pending_orders = mt5.orders_get() or ()
            if slave_ticket:
                target_order = next((o for o in pending_orders if o.ticket == int(slave_ticket)), None)
            if not target_order and master_ticket:
                tag = f"C:{master_ticket}"
                target_order = next((o for o in pending_orders if tag in o.comment), None)

            if not target_order:
                return {"status": "failed", "action": "MODIFY_PENDING", "error": "Pending order not found"}

            ord_symbol_info = mt5.symbol_info(target_order.symbol)
            digits = getattr(ord_symbol_info, "digits", 5) if ord_symbol_info else 5
            new_price = round(float(cmd.get("price", target_order.price_open)), digits)
            new_sl = round(float(cmd.get("sl", target_order.sl)), digits) if float(cmd.get("sl", target_order.sl)) > 0 else 0.0
            new_tp = round(float(cmd.get("tp", target_order.tp)), digits) if float(cmd.get("tp", target_order.tp)) > 0 else 0.0
            new_stoplimit = float(cmd.get("stoplimit", getattr(target_order, "price_stoplimit", 0.0)))

            mod_request = {
                "action": getattr(mt5, "TRADE_ACTION_MODIFY", 3),
                "order": target_order.ticket,
                "price": new_price,
                "sl": new_sl,
                "tp": new_tp,
                "type_time": getattr(mt5, "ORDER_TIME_GTC", 0)
            }
            if new_stoplimit > 0:
                mod_request["stoplimit"] = round(new_stoplimit, digits)

            res = mt5.order_send(mod_request)
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                return {
                    "status": "success",
                    "action": "MODIFY_PENDING",
                    "data": {
                        "slave_ticket": target_order.ticket,
                        "master_ticket": master_ticket,
                        "price": new_price,
                        "sl": new_sl,
                        "tp": new_tp
                    }
                }
            return {
                "status": "failed",
                "action": "MODIFY_PENDING",
                "error": f"Modify pending failed: retcode={getattr(res, 'retcode', 'N/A')}, comment={getattr(res, 'comment', 'N/A')}"
            }

        # 6. CANCEL PENDING ORDER
        elif action in ("CANCEL_PENDING", "DELETE_PENDING"):
            slave_ticket = cmd.get("slave_ticket")
            master_ticket = cmd.get("master_ticket")

            target_order = None
            pending_orders = mt5.orders_get() or ()
            if slave_ticket:
                target_order = next((o for o in pending_orders if o.ticket == int(slave_ticket)), None)
            if not target_order and master_ticket:
                tag = f"C:{master_ticket}"
                target_order = next((o for o in pending_orders if tag in o.comment), None)

            if not target_order:
                self.logger.warning(
                    f"Pending order for cancel not found (slave: {slave_ticket}, master: {master_ticket}). Already removed."
                )
                return {
                    "status": "success",
                    "action": "CANCEL_PENDING",
                    "data": {
                        "slave_login": self.login_id,
                        "master_ticket": master_ticket,
                        "slave_ticket": slave_ticket
                    }
                }

            cancel_request = {
                "action": getattr(mt5, "TRADE_ACTION_REMOVE", 8),
                "order": target_order.ticket
            }
            res = mt5.order_send(cancel_request)
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                exec_ms = int((time.time() - start_time) * 1000)
                self.logger.info(f"CANCEL_PENDING SUCCESS Ticket #{target_order.ticket} in {exec_ms}ms")
                return {
                    "status": "success",
                    "action": "CANCEL_PENDING",
                    "data": {
                        "slave_login": self.login_id,
                        "master_ticket": master_ticket,
                        "slave_ticket": target_order.ticket,
                        "execution_ms": exec_ms
                    }
                }
            else:
                err_msg = f"Cancel pending failed: retcode={getattr(res, 'retcode', 'N/A')}, comment={getattr(res, 'comment', 'N/A')}"
                return {"status": "failed", "action": "CANCEL_PENDING", "error": err_msg}

        # 7. CLOSE ALL OPEN POSITIONS ON TERMINAL
        elif action == "CLOSE_ALL_POSITIONS":
            open_positions = mt5.positions_get() or ()
            closed_tickets = []
            errors = []
            total_profit = 0.0
            for pos in open_positions:
                _, err_msg = self._close_position_volume(
                    pos, pos.volume, "Manual Close All", cmd.get("deviation", 20)
                )
                if not err_msg:
                    closed_tickets.append(pos.ticket)
                    total_profit += float(getattr(pos, "profit", 0.0) or 0.0)
                else:
                    errors.append(f"#{pos.ticket}: {err_msg}")
            exec_ms = int((time.time() - start_time) * 1000)
            self.logger.info(
                f"CLOSE_ALL_POSITIONS completed: closed={len(closed_tickets)}, failed={len(errors)} in {exec_ms}ms"
            )
            status_val = "failed" if (errors and not closed_tickets) else "success"
            return {
                "status": status_val,
                "action": "CLOSE_ALL_POSITIONS",
                "error": "; ".join(errors) if errors else "",
                "data": {
                    "slave_login": self.login_id,
                    "closed_count": len(closed_tickets),
                    "failed_count": len(errors),
                    "closed_tickets": closed_tickets,
                    "profit": round(total_profit, 2),
                    "execution_ms": exec_ms
                }
            }

        # 8. CANCEL ALL PENDING ORDERS ON TERMINAL
        elif action == "CANCEL_ALL_ORDERS":
            all_orders = mt5.orders_get() or ()
            pending_orders = [o for o in all_orders if getattr(o, "type", None) not in (0, 1)]
            cancelled_tickets = []
            errors = []
            for ord_obj in pending_orders:
                cancel_request = {
                    "action": getattr(mt5, "TRADE_ACTION_REMOVE", 8),
                    "order": ord_obj.ticket
                }
                res = mt5.order_send(cancel_request)
                if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                    cancelled_tickets.append(ord_obj.ticket)
                else:
                    errors.append(f"#{ord_obj.ticket}: retcode={getattr(res, 'retcode', 'N/A')}")
            exec_ms = int((time.time() - start_time) * 1000)
            self.logger.info(
                f"CANCEL_ALL_ORDERS completed: cancelled={len(cancelled_tickets)}, failed={len(errors)} in {exec_ms}ms"
            )
            status_val = "failed" if (errors and not cancelled_tickets) else "success"
            return {
                "status": status_val,
                "action": "CANCEL_ALL_ORDERS",
                "error": "; ".join(errors) if errors else "",
                "data": {
                    "slave_login": self.login_id,
                    "cancelled_count": len(cancelled_tickets),
                    "failed_count": len(errors),
                    "cancelled_tickets": cancelled_tickets,
                    "execution_ms": exec_ms
                }
            }

        return {"status": "failed", "error": f"Unknown action: {action}"}

    def process_command_queue(self):
        """Scans for incoming trade commands from Worker Manager and executes instantly."""
        if not os.path.isdir(self.cmd_dir):
            return False
        executed_any = False
        try:
            action_rank = {
                "OPEN": 0,
                "PLACE_PENDING": 0,
                "PENDING": 0,
                "MODIFY_SLTP": 1,
                "MODIFY_PENDING": 1,
                "PARTIAL_CLOSE": 1,
                "CLOSE": 2,
                "CLOSE_ALL_POSITIONS": 2,
                "CANCEL_PENDING": 2,
                "DELETE_PENDING": 2,
                "CANCEL_ALL_ORDERS": 2,
            }
            queued_items = []
            for fname in os.listdir(self.cmd_dir):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(self.cmd_dir, fname)
                cmd_id = fname[:-5]
                if cmd_id in self.executed_commands:
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
                    continue
                try:
                    mtime = os.path.getmtime(fpath)
                    with open(fpath, "r", encoding="utf-8") as f:
                        cmd_data = json.load(f)
                    prio = action_rank.get(str(cmd_data.get("action", "")).upper(), 1)
                    queued_items.append((mtime, prio, fname, fpath, cmd_id, cmd_data))
                except FileNotFoundError:
                    continue
                except Exception as e:
                    self.logger.error(f"Error reading command {fname}: {e}")

            queued_items.sort(key=lambda item: (item[0], item[1], item[2]))
            for _, _, fname, fpath, cmd_id, cmd_data in queued_items:
                try:
                    # Execute immediately (< 10ms)!
                    result = self.execute_trade_command(cmd_id, cmd_data)
                    self.executed_commands.add(cmd_id)
                    executed_any = True
                    if len(self.executed_commands) > 1000:
                        self.executed_commands = set(list(self.executed_commands)[-500:])

                    # Write result
                    res_path = os.path.join(self.results_dir, f"{cmd_id}.json")
                    temp_res = f"{res_path}.tmp"
                    with open(temp_res, "w", encoding="utf-8") as f:
                        json.dump(result, f, indent=2)
                    os.replace(temp_res, res_path)

                    # Remove command file
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
                except Exception as e:
                    self.logger.error(f"Error processing command {fname}: {e}")
            if executed_any:
                self.check_fast_position_changes()
        except Exception:
            pass
        return executed_any

    def monitor_loop(self):
        """High-speed supervision, command execution and telemetry collection loop."""
        self.logger.info("Entering high-speed copier monitor loop...")
        consecutive_failures = 0

        self.launch_mt5()
        self.connect_mt5()

        fast_poll_interval = float(os.environ.get("FAST_POLL_INTERVAL", "0.08"))
        telemetry_interval = float(os.environ.get("TELEMETRY_INTERVAL", "2.0"))

        last_telemetry_time = 0

        while not self.stop_event.is_set():
            did_work = False
            try:
                # 1. Process any pending trade commands INSTANTLY
                did_work = self.process_command_queue()

                # 2. Ultra-fast position scanner to catch master trade events instantly
                self.check_fast_position_changes()

                now = time.time()
                # 3. Check connection and full telemetry every telemetry_interval (default 2.0s)
                if now - last_telemetry_time >= telemetry_interval:
                    proc_running = self.is_terminal_running()
                    connected = False

                    if proc_running:
                        connected = self.check_connection()
                        if not connected:
                            try:
                                if mt5 and mt5.terminal_info() is None and not getattr(self, "_auth_failed", False):
                                    self.logger.warning("MT5 API detached. Reconnecting...")
                                    if self.connect_mt5():
                                        connected = self.check_connection()
                            except Exception:
                                pass

                    if connected:
                        t_info = mt5.terminal_info() if mt5 else None
                        if t_info and not getattr(t_info, "trade_allowed", False):
                            self.ensure_autotrading_enabled()
                        self.collect_telemetry()
                        consecutive_failures = 0
                    else:
                        err_msg = "MT5 terminal disconnected from broker"
                        if getattr(self, "_auth_failed", False):
                            err_msg = "Authorization failed (Invalid account / password)"
                        elif not proc_running:
                            err_msg = "MT5 terminal process is not running"
                        self.collect_telemetry(force_error=err_msg)

                        consecutive_failures += 1
                        if not getattr(self, "_auth_failed", False) and consecutive_failures >= 30:
                            self.logger.error("Persistent connection failure. Restarting terminal...")
                            self.restart_terminal()
                            consecutive_failures = 0

                    last_telemetry_time = now

            except Exception as e:
                self.logger.error(f"Monitor loop error: {e}")

            # If commands were just executed, loop immediately with zero sleep to handle bursts.
            # Otherwise, sleep fast_poll_interval (default 80ms) to keep CPU load low while maintaining ultra-fast responsiveness.
            if not did_work:
                self.stop_event.wait(fast_poll_interval)

        # Cleanup on stop
        self.logger.info("Stopping worker...")
        if mt5:
            try:
                mt5.shutdown()
            except Exception:
                pass
        self.kill_process()
        self.logger.info("Worker stopped.")

    def restart_terminal(self):
        self.logger.info("Restarting MT5 terminal...")
        if os.path.isfile(self.ready_file):
            try:
                os.remove(self.ready_file)
            except Exception:
                pass
        if mt5:
            try:
                mt5.shutdown()
            except Exception:
                pass
        self.kill_process()
        time.sleep(2)
        ensure_servers_dat(self.clone_dir, self.terminal_path, self.logger)
        patch_mt5_experts_config(self.clone_dir, self.logger)
        if self.launch_mt5():
            self.connect_mt5()

    def start(self):
        self.stop_event.clear()
        self.monitor_thread = threading.Thread(target=self.monitor_loop, daemon=True)
        self.monitor_thread.start()

    def stop(self):
        self.stop_event.set()
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Dedicated MT5 Account Worker")
    parser.add_argument("--login", required=True, help="MT5 login ID")
    parser.add_argument("--password", required=True, help="MT5 password")
    parser.add_argument("--server", required=True, help="MT5 broker server")
    parser.add_argument("--terminal-path", required=True, help="Master terminal template path")
    parser.add_argument("--clone-dir", required=True, help="Folder for this cloned instance")
    parser.add_argument("--config-template", required=True, help="Path to config.ini template")
    parser.add_argument("--interval", type=int, default=5, help="Telemetry poll interval in seconds")
    parser.add_argument("--expert", default="", help="EA Expert name")
    parser.add_argument("--symbol", default="XAUUSD", help="Symbol")
    parser.add_argument("--timeframe", default="M1", help="Timeframe")

    args = parser.parse_args()

    worker = MT5Worker(
        login_id=args.login,
        password=args.password,
        server=args.server,
        terminal_path=args.terminal_path,
        clone_dir=args.clone_dir,
        config_template_path=args.config_template,
        sync_interval=args.interval,
        expert=args.expert,
        symbol=args.symbol,
        timeframe=args.timeframe
    )

    worker.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping worker...")
        worker.stop()
        print("Worker stopped.")
