#!/usr/bin/env python
# nostop.py – dip-bot (Take Profit only, no stop losses)

import sys, os, re, math, json, time, secrets, subprocess, threading
import webbrowser, signal, traceback, shutil, asyncio
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import warnings
warnings.filterwarnings('ignore', message='.*iscoroutinefunction.*', category=DeprecationWarning)

print("dip-bot starting...", file=sys.stderr)
sys.stderr.flush()

import yfinance as yf

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo('America/New_York')
except Exception:
    ET_TZ = None
    print("WARNING: zoneinfo unavailable; volume pace disabled.", file=sys.stderr)

try:
    from pathlib import Path
    _yf_cache = Path.home() / ".cache" / "py-yfinance"
    _yf_cache.mkdir(parents=True, exist_ok=True)
    yf.set_tz_cache_location(str(_yf_cache))
except Exception as _e:
    print(f"yfinance cache setup skipped: {_e}", file=sys.stderr)

SYMBOL_RE = re.compile(r'^[A-Z0-9.\-\^]{1,10}$')

def is_valid_symbol(sym):
    return bool(sym) and bool(SYMBOL_RE.match(sym))

def _finite(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f)

def _sanitize_json(obj):
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    return obj


def _market_state_now():
    if ET_TZ is None:
        return ('unknown', datetime.now(), None)
    try:
        now_et = datetime.now(ET_TZ)
        if now_et.weekday() >= 5:
            return ('weekend', now_et, None)
        session_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        session_close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
        first_hour_end = now_et.replace(hour=10, minute=30, second=0, microsecond=0)
        if now_et < session_open:
            return ('pre_market', now_et, 0.0)
        if now_et >= session_close:
            return ('after_hours', now_et, 1.0)
        elapsed = (now_et - session_open).total_seconds()
        total = (session_close - session_open).total_seconds()
        frac = min(elapsed / total, 1.0)
        if now_et < first_hour_end:
            return ('first_hour', now_et, frac)
        return ('open', now_et, frac)
    except Exception:
        return ('unknown', datetime.now(), None)


def _compute_volume_metrics(vol_series, session_frac, market_state, today_bar_present):
    if vol_series is None or len(vol_series) < 22:
        return None
    if today_bar_present:
        tv_probe = vol_series.iloc[-1]
        if not _finite(tv_probe) or tv_probe <= 0:
            today_bar_present = False
    if today_bar_present:
        today_vol = float(vol_series.iloc[-1])
        yesterday_vol = float(vol_series.iloc[-2])
        avg_before_yesterday = vol_series.iloc[-22:-2].mean()
        avg_before_today = vol_series.iloc[-21:-1].mean()
    else:
        today_vol = None
        yesterday_vol = float(vol_series.iloc[-1])
        avg_before_yesterday = vol_series.iloc[-21:-1].mean()
        avg_before_today = avg_before_yesterday
    vol_ratio_yesterday = None
    if _finite(yesterday_vol) and _finite(avg_before_yesterday) and avg_before_yesterday > 0:
        vol_ratio_yesterday = float(yesterday_vol / avg_before_yesterday)
    vol_ratio_close = None
    last_complete = today_vol if today_bar_present else yesterday_vol
    if _finite(last_complete) and _finite(avg_before_today) and avg_before_today > 0:
        vol_ratio_close = float(last_complete / avg_before_today)
    vol_pace = None
    if today_bar_present and session_frac and session_frac > 0 and _finite(avg_before_today) and avg_before_today > 0:
        vol_pace = float((today_vol / session_frac) / avg_before_today)
    is_open = market_state in ('first_hour', 'open')
    if market_state == 'open' and vol_pace is not None:
        vol_ratio, mode = vol_pace, 'pace'
    elif is_open and vol_ratio_yesterday is not None:
        vol_ratio, mode = vol_ratio_yesterday, 'yesterday'
    elif market_state == 'after_hours' and vol_ratio_close is not None:
        vol_ratio, mode = vol_ratio_close, 'close'
    elif vol_ratio_yesterday is not None:
        vol_ratio, mode = vol_ratio_yesterday, 'yesterday_fallback'
    elif vol_ratio_close is not None:
        vol_ratio, mode = vol_ratio_close, 'close_fallback'
    else:
        vol_ratio, mode = 1.0, 'unavailable'
    return {
        'vol_ratio': float(vol_ratio),
        'vol_today': today_vol,
        'vol_avg': float(avg_before_today) if _finite(avg_before_today) else None,
        'vol_pace': vol_pace,
        'vol_mode': mode,
        'vol_time': time.time(),
    }


class YahooPriceStream:
    FRESH_S = 90
    SYNC_EVERY_S = 10
    BATCH = 100

    def __init__(self, bot):
        self.bot = bot
        self._thread = None
        self._stop = threading.Event()
        self._loop = None
        self._task = None
        self._last_tick_mono = 0.0
        self._last_seen = {}

    @property
    def symbols(self):
        return self._wanted()

    def _wanted(self):
        with self.bot.watchlist_lock:
            wanted = set(self.bot.watchlist)
        with self.bot.state_lock:
            wanted |= set(self.bot.positions.keys())
        return {s for s in wanted if is_valid_symbol(s)}

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name="YahooPriceStream")
        self._thread.start()
        self.bot.logger.info("YahooPriceStream: starting")

    def stop(self):
        self._stop.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None:
            try: loop.call_soon_threadsafe(task.cancel)
            except Exception: pass

    def is_healthy(self, max_age_s=15):
        return (time.monotonic() - self._last_tick_mono) < max_age_s

    def owns(self, sym):
        ts = self._last_seen.get(sym)
        return ts is not None and (time.monotonic() - ts) < self.FRESH_S

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._task = loop.create_task(self._stream())
            loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None
            self._loop = None
            loop.close()

    def _on_message(self, msg):
        try:
            sym = msg.get('id')
            px = msg.get('price')
            if not sym or px is None: return
            px = float(px)
            if not math.isfinite(px) or px <= 0: return
            with self.bot.data_lock:
                e = self.bot.price_data.get(sym, {})
                e['price'] = px
                e['time'] = time.time()
                e.setdefault('sma20', None)
                e.setdefault('sma200', None)
                self.bot.price_data[sym] = e
            now = time.monotonic()
            self._last_seen[sym] = now
            self._last_tick_mono = now
        except Exception as ex:
            self.bot.logger.warning(f"YahooPriceStream message error: {ex}")

    async def _sync(self, ws, subscribed):
        wanted = self._wanted()
        new = sorted(wanted - subscribed)
        gone = sorted(subscribed - wanted)
        for i in range(0, len(new), self.BATCH):
            chunk = new[i:i + self.BATCH]
            await ws.subscribe(chunk)
            subscribed.update(chunk)
            await asyncio.sleep(0.2)
        if gone:
            await ws.unsubscribe(gone)
            subscribed.difference_update(gone)
            for s in gone: self._last_seen.pop(s, None)
        if new or gone:
            self.bot.logger.info(f"YahooPriceStream: subscribed to {len(subscribed)} symbols (+{len(new)} / -{len(gone)})")

    async def _stream(self):
        if not hasattr(yf, 'AsyncWebSocket'):
            self.bot.logger.error("yfinance too old for WebSocket - run: pip install -U yfinance.")
            return
        while not self._stop.is_set():
            ws = None
            listener = None
            try:
                try: ws = yf.AsyncWebSocket(verbose=False)
                except TypeError: ws = yf.AsyncWebSocket()
                subscribed = set()
                await self._sync(ws, subscribed)
                listener = asyncio.ensure_future(ws.listen(self._on_message))
                while not self._stop.is_set():
                    await asyncio.sleep(self.SYNC_EVERY_S)
                    if listener.done():
                        exc = None
                        try: exc = listener.exception()
                        except asyncio.CancelledError: pass
                        raise RuntimeError(f"listener ended: {exc}" if exc else "listener ended")
                    await self._sync(ws, subscribed)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.bot.logger.error(f"YahooPriceStream error: {e}")
            finally:
                if listener is not None and not listener.done(): listener.cancel()
                if ws is not None:
                    try: await ws.close()
                    except Exception: pass
            if not self._stop.is_set(): await asyncio.sleep(10)


CONFIG_FILE = "config.json"
WATCHLIST_FILE = "watchlist.json"
CASH_FILE = "cash.json"
POSITIONS_FILE = "positions.json"
HISTORY_FILE = "history.json"
LOG_FILE = "bot.log"
AUTH_TOKEN_FILE = "auth_token.txt"

INITIAL_CASH = 1000.0
MIN_WRITE_INTERVAL_S = 0.25
AUTO_SAVE_INTERVAL_S = 5
STATUS_HISTORY_TAIL = 200
PRICE_CACHE_TTL = 300
STREAM_PRICE_TTL = 10
STATUS_PRICE_TTL = 3600
SMA_REFRESH_S = 6 * 3600
VOL_REFRESH_S = 600
DEAD_STRIKES = 3
DEAD_STRIKE_GAP_S = 3600
VIX_TTL_S = 300
VIX_RETRY_S = 60
TRADE_PRICE_MAX_AGE_S = 90

DEFAULT_CFG = {
    'max_pos': 50, 'max_buys': 10, 'min_trade': 2.0, 'min_hold_hours': 8,
    'reserve': 0.10, 'heartbeat_interval': 30, 'build': True, 'build_factor': 0.5,
    'pyramid_threshold': 5.0, 'pyramid_size': 0.30, 'max_pyramids': 9, 'max_builds': 9,
    'build_trigger_pct': 2.5, 'scan_size': 30,
    'dip_critical': 7.77, 'dip_high': 6.0, 'dip_elevated': 5.0, 'dip_moderate': 4.0, 'dip_low': 3.0,
    'tp_critical': 10.66, 'tp_high': 11.72, 'tp_elevated': 11.18, 'tp_moderate': 10.66, 'tp_low': 10.66,
    'size_critical': 0.056, 'size_high': 0.096, 'size_elevated': 0.084, 'size_moderate': 0.076, 'size_low': 0.076,
    'max_symbol_pct': 0.10,
    'tp_tier1_pct': 0.33, 'tp_tier1_multiplier': 1.0,
    'tp_tier2_pct': 0.66, 'tp_tier2_multiplier': 1.5,
    'tp_tier3_pct': 0.66, 'tp_tier3_multiplier': 2.0,
    'drip_rate_per_minute': 0.01,
    'min_sale': 0.01,
    'dips_shown': 10,
    'vol_ratio_min': 1.2,
    'rsi_max_buy': 40,
    'bb_lower_tolerance': 1.01,
    'vix_default': 15.0,
    'sma200_grace_mult': 1.0,
    'vix_critical': 30.0,
    'vix_high': 25.0,
    'vix_elevated': 20.0,
    'vix_moderate': 18.0,
}

CONFIG_CLAMPS = {
    'max_pos':               ('i', 1, 1000),
    'max_buys':              ('i', 1, 1000),
    'scan_size':             ('i', 1, 1000),
    'max_pyramids':          ('i', 0, 1000),
    'max_builds':            ('i', 0, 1000),
    'min_trade':             ('f', 0.01, 1e9),
    'min_hold_hours':        ('f', 0.0, 8760.0),
    'reserve':               ('f', 0.0, 0.9),
    'max_symbol_pct':        ('f', 0.01, 1.0),
    'heartbeat_interval':    ('f', 5.0, 3600.0),
    'drip_rate_per_minute':  ('f', 0.0, 100.0),
    'build_factor':          ('f', 0.01, 10.0),
    'pyramid_size':          ('f', 0.01, 10.0),
    'pyramid_threshold':     ('f', 0.1, 100.0),
    'build_trigger_pct':     ('f', 0.1, 100.0),
    'dip_critical':          ('f', 0.0, 100.0),
    'dip_high':              ('f', 0.0, 100.0),
    'dip_elevated':          ('f', 0.0, 100.0),
    'dip_moderate':          ('f', 0.0, 100.0),
    'dip_low':               ('f', 0.0, 100.0),
    'tp_critical':           ('f', 0.0, 100.0),
    'tp_high':               ('f', 0.0, 100.0),
    'tp_elevated':           ('f', 0.0, 100.0),
    'tp_moderate':           ('f', 0.0, 100.0),
    'tp_low':                ('f', 0.0, 100.0),
    'size_critical':         ('f', 0.0, 1.0),
    'size_high':             ('f', 0.0, 1.0),
    'size_elevated':         ('f', 0.0, 1.0),
    'size_moderate':         ('f', 0.0, 1.0),
    'size_low':              ('f', 0.0, 1.0),
    'tp_tier1_pct':          ('f', 0.01, 1.0),
    'tp_tier2_pct':          ('f', 0.01, 1.0),
    'tp_tier3_pct':          ('f', 0.01, 1.0),
    'tp_tier1_multiplier':   ('f', 0.01, 100.0),
    'tp_tier2_multiplier':   ('f', 0.01, 100.0),
    'tp_tier3_multiplier':   ('f', 0.01, 100.0),
    'min_sale':              ('f', 0.0, 1e9),
    'dips_shown':            ('i', 1, 100),
    'vol_ratio_min':         ('f', 0.0, 100.0),
    'rsi_max_buy':           ('f', 0.0, 100.0),
    'bb_lower_tolerance':    ('f', 0.9, 1.5),
    'vix_default':           ('f', 0.0, 100.0),
    'sma200_grace_mult':     ('f', 0.0, 10.0),
    'vix_critical':          ('f', 0.1, 100.0),
    'vix_high':              ('f', 0.1, 100.0),
    'vix_elevated':          ('f', 0.1, 100.0),
    'vix_moderate':          ('f', 0.1, 100.0),
}

DEFAULT_WATCHLIST = [
    'VT', 'XLE', 'SMH', 'VHT', 'RITM',
    'SW', 'MU', 'CF', 'TSM', 'NXPI', 'BWA', 'AVGO', 'SFM', 'ARCC',
    'MELI', 'LW', 'DAR', 'MO', 'WMT', 'TMUS', 'IRM', 'VXUS',
    'BAC', 'GM', 'AMAT', 'KLAC', 'WDC', 'STX', 'SPCX', 'VZ'
]
DEFAULT_WATCHLIST = list(dict.fromkeys(DEFAULT_WATCHLIST))


class Logger:
    def __init__(self, log_file=LOG_FILE):
        self.log_file = log_file
        self._lock = threading.Lock()
    def log(self, message, level="INFO"):
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with self._lock:
            try:
                with open(self.log_file, 'a') as f: f.write(f"[{ts}] [{level}] {message}\n")
            except Exception: pass
            print(f"[{ts}] [{level}] {message}")
    def info(self, msg): self.log(msg, "INFO")
    def error(self, msg): self.log(msg, "ERROR")
    def warning(self, msg): self.log(msg, "WARNING")
    def debug(self, msg): self.log(msg, "DEBUG")


class DipBot:
    def __init__(self):
        self.logger = Logger()
        self.running = True
        self.auth_token = self._load_or_create_auth_token()
        self.state_lock = threading.RLock()
        self.watchlist_lock = threading.RLock()
        self.buylist_lock = threading.RLock()
        self.cfg_lock = threading.RLock()
        self.data_lock = threading.RLock()
        self.cfg = DEFAULT_CFG.copy()
        self.load_config()
        self.cash = INITIAL_CASH
        self.last_drip_time = time.time()
        self.total_deposits = 0.0
        self.realized_win = 0.0
        self.realized_loss = 0.0
        self._has_persisted_totals = False
        self.positions = {}
        self.buy_time = {}
        self.tier_status = {}
        self.last_sell_time = {}
        self.trade_history = []
        self.session_id = datetime.now().strftime('%Y%m%d_%H%M%S')
        self.cur_size = self.cfg['size_low']
        self.watchlist = []
        self.load_watchlist()
        self.price_data = {}
        self.vix_value = 15.0
        self.vix_timestamp = 0
        self._vix_delta = 0.0
        self.buy_list = []
        self.scan_num = 0
        self.scan_index = 0
        self._state_dirty = False
        self._last_write_mono = 0.0
        self._rate_limit_until = 0.0
        self._dead_strikes = {}
        self._last_dips_refresh = 0.0
        self._market_state_warned = False
        self.price_stream = None
        self.load_state()
        self._init_price_stream()

    def _init_price_stream(self):
        try:
            yahoo = YahooPriceStream(self)
            yahoo.start()
            self.price_stream = yahoo
        except Exception as e:
            self.logger.error(f"PriceStream init failed: {e}")
            self.price_stream = None

    def _load_or_create_auth_token(self):
        try:
            with open(AUTH_TOKEN_FILE, 'r') as f:
                token = f.read().strip()
                if token: return token
        except FileNotFoundError: pass
        except Exception as e: self.logger.error(f"Error reading {AUTH_TOKEN_FILE}: {e}")
        token = secrets.token_urlsafe(24)
        try:
            with open(AUTH_TOKEN_FILE, 'w') as f: f.write(token)
            try: os.chmod(AUTH_TOKEN_FILE, 0o600)
            except Exception: pass
        except Exception as e: self.logger.error(f"Could not persist auth token: {e}")
        return token

    def save_config(self):
        with self.cfg_lock:
            try:
                with open(CONFIG_FILE, 'w') as f: json.dump(self.cfg, f, indent=2)
            except Exception as e: self.logger.error(f"Failed to save config: {e}")

    def load_config(self):
        with self.cfg_lock:
            try:
                with open(CONFIG_FILE, 'r') as f: saved = json.load(f)
                for k, v in saved.items():
                    if k in DEFAULT_CFG: self.cfg[k] = v
                self.logger.info(f"Loaded configuration from {CONFIG_FILE}")
            except FileNotFoundError: self.logger.info("No saved config file, using defaults")
            except Exception as e: self.logger.error(f"Error loading config: {e}")

    def save_watchlist(self):
        with self.watchlist_lock:
            try:
                with open(WATCHLIST_FILE, 'w') as f: json.dump(self.watchlist, f)
            except Exception as e: self.logger.error(f"Save watchlist failed: {e}")

    def load_watchlist(self):
        with self.watchlist_lock:
            try:
                with open(WATCHLIST_FILE, 'r') as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list) and len(loaded) > 0:
                        clean = [s.upper() for s in dict.fromkeys(loaded)
                                 if isinstance(s, str) and is_valid_symbol(s.upper())]
                        if clean:
                            self.watchlist = clean
                            self.logger.info(f"Loaded watchlist with {len(self.watchlist)} symbols")
                            return
                        self.logger.warning("watchlist.json had no valid symbols; using defaults")
            except FileNotFoundError: self.logger.info("watchlist.json not found, creating from default")
            except Exception as e: self.logger.error(f"Error loading watchlist: {e}")
            self.watchlist = DEFAULT_WATCHLIST.copy()
            self.save_watchlist()
            self.logger.info(f"Initialized watchlist with {len(self.watchlist)} default symbols")

    def add_to_watchlist(self, symbol):
        symbol = symbol.upper().strip()
        if not is_valid_symbol(symbol): return False
        with self.watchlist_lock:
            if symbol not in self.watchlist:
                self.watchlist.append(symbol)
                self.save_watchlist()
                self.logger.info(f"Added {symbol} to watchlist")
        return True

    def remove_from_watchlist(self, symbol):
        symbol = symbol.upper().strip()
        with self.watchlist_lock:
            if symbol in self.watchlist:
                self.watchlist.remove(symbol)
                self.save_watchlist()

    def reset_watchlist(self):
        with self.watchlist_lock:
            self.watchlist = DEFAULT_WATCHLIST.copy()
            self.save_watchlist()
        self.logger.info(f"Watchlist reset to default ({len(self.watchlist)} symbols)")

    def _atomic_write_json(self, filename, data):
        tmp = filename + ".tmp"
        bak = filename + ".bak"
        try:
            with open(tmp, 'w') as f: json.dump(data, f, indent=2)
            if os.path.exists(filename): shutil.copy2(filename, bak)
            os.replace(tmp, filename)
            return True
        except Exception as e:
            self.logger.error(f"Atomic write to {filename} failed: {e}")
            try:
                if os.path.exists(tmp): os.remove(tmp)
            except Exception: pass
            return False

    def _safe_load_json(self, filename, default):
        try:
            with open(filename, 'r') as f: return json.load(f)
        except FileNotFoundError:
            bak = filename + ".bak"
            try:
                with open(bak, 'r') as f:
                    data = json.load(f)
                self.logger.warning(f"Loaded {filename} from backup {bak}")
                return data
            except FileNotFoundError: pass
            except Exception as e: self.logger.error(f"Backup {bak} also corrupt: {e}")
        except json.JSONDecodeError as e:
            self.logger.error(f"{filename} is corrupt: {e}")
            bak = filename + ".bak"
            try:
                with open(bak, 'r') as f: return json.load(f)
            except Exception: pass
        except Exception as e: self.logger.error(f"Error reading {filename}: {e}")
        return default

    @staticmethod
    def _coerce_lot(raw):
        if not isinstance(raw, dict): return None
        try:
            shares = float(raw.get('shares', 0))
            price = float(raw.get('price', 0))
        except (TypeError, ValueError): return None
        if not _finite(shares) or not _finite(price) or shares <= 0 or price <= 0: return None
        def _num(key, default=0.0):
            v = raw.get(key, default)
            try: v = float(v)
            except (TypeError, ValueError): return default
            return v if math.isfinite(v) else default
        return {
            'shares': shares, 'price': price, 'add_time': _num('add_time', 0.0),
            'is_pyramid': bool(raw.get('is_pyramid', False)),
            'is_build': bool(raw.get('is_build', False)),
        }

    def save_state(self, force=True):
        with self.state_lock:
            now_mono = time.monotonic()
            if not force and (now_mono - self._last_write_mono) < MIN_WRITE_INTERVAL_S:
                self._state_dirty = True
                return
            cash_data = {'cash': self.cash, 'last_drip_time': self.last_drip_time,
                         'total_deposits': self.total_deposits,
                         'realized_win': self.realized_win,
                         'realized_loss': self.realized_loss,
                         'last_sell_time': dict(self.last_sell_time)}
            pos_data = {}
            for sym, lots in self.positions.items():
                pos_data[sym] = {
                    'lots': [dict(lot) for lot in lots],
                    'buy_time': self.buy_time.get(sym, 0),
                    'tier_status': self.tier_status.get(sym, 0),
                }
            hist_data = self.trade_history[-1000:]
            self._last_write_mono = now_mono
            self._state_dirty = False
        try:
            self._atomic_write_json(CASH_FILE, cash_data)
            self._atomic_write_json(POSITIONS_FILE, pos_data)
            self._atomic_write_json(HISTORY_FILE, hist_data)
        except Exception as e:
            self.logger.error(f"Save state failed: {e}")
            traceback.print_exc()

    def flush_state(self):
        with self.state_lock:
            if not self._state_dirty: return
        self.save_state(force=False)

    def load_state(self):
        with self.state_lock:
            cash_data = self._safe_load_json(CASH_FILE, {})
            if isinstance(cash_data, dict) and cash_data:
                try:
                    self.cash = float(cash_data.get('cash', INITIAL_CASH) or INITIAL_CASH)
                    self.last_drip_time = float(cash_data.get('last_drip_time', time.time()) or time.time())
                    self.total_deposits = float(cash_data.get('total_deposits', 0.0) or 0.0)
                except (TypeError, ValueError):
                    self.cash = INITIAL_CASH
                    self.last_drip_time = time.time()
                    self.total_deposits = 0.0
                if not _finite(self.cash): self.cash = INITIAL_CASH
                if not _finite(self.total_deposits): self.total_deposits = 0.0
                try:
                    self.realized_win = float(cash_data.get('realized_win') or 0.0)
                    self.realized_loss = float(cash_data.get('realized_loss') or 0.0)
                except (TypeError, ValueError):
                    self.realized_win = 0.0
                    self.realized_loss = 0.0
                if not _finite(self.realized_win): self.realized_win = 0.0
                if not _finite(self.realized_loss): self.realized_loss = 0.0
                self._has_persisted_totals = ('realized_win' in cash_data) or ('realized_loss' in cash_data)
                raw_ls = cash_data.get('last_sell_time')
                self.last_sell_time = {}
                if isinstance(raw_ls, dict):
                    for k, v in raw_ls.items():
                        if _finite(v):
                            self.last_sell_time[str(k)] = float(v)
            else:
                self.cash = INITIAL_CASH
                self.last_drip_time = time.time()
                self.total_deposits = 0.0
                self.realized_win = 0.0
                self.realized_loss = 0.0
                self._has_persisted_totals = False
                self.last_sell_time = {}
            self.logger.info(f"Cash: ${self.cash:.2f}, deposits: ${self.total_deposits:.2f}")
            pos_data = self._safe_load_json(POSITIONS_FILE, {})
            if isinstance(pos_data, dict) and pos_data:
                loaded = 0
                for sym, data in pos_data.items():
                    if not (isinstance(data, dict) and isinstance(data.get('lots'), list)): continue
                    clean_lots = [self._coerce_lot(r) for r in data['lots']]
                    clean_lots = [l for l in clean_lots if l is not None]
                    if clean_lots:
                        self.positions[sym] = clean_lots
                        try: self.buy_time[sym] = float(data.get('buy_time', 0) or 0)
                        except (TypeError, ValueError): self.buy_time[sym] = 0.0
                        try: self.tier_status[sym] = int(data.get('tier_status', 0) or 0)
                        except (TypeError, ValueError): self.tier_status[sym] = 0
                        loaded += 1
                self.logger.info(f"Loaded {loaded} positions")
            hist_data = self._safe_load_json(HISTORY_FILE, [])
            if isinstance(hist_data, list):
                self.trade_history = [h for h in hist_data if isinstance(h, dict)]
                self.logger.info(f"Loaded {len(self.trade_history)} history entries")
            if not self._has_persisted_totals and self.trade_history:
                w = l = 0.0
                for h in self.trade_history:
                    p = h.get('pnl')
                    if p is None: continue
                    try: p = float(p)
                    except (TypeError, ValueError): continue
                    if p > 0: w += p
                    elif p < 0: l += p
                self.realized_win = w
                self.realized_loss = l
                self._has_persisted_totals = True
                self.save_state(force=True)
                self.logger.info(f"Migrated realized totals from history: +${w:.2f} / -${abs(l):.2f}")

    def reset_all(self):
        self.logger.warning("RESET - clearing cash, drip, positions and trade history")
        with self.state_lock:
            for fname in [CASH_FILE, POSITIONS_FILE, HISTORY_FILE]:
                for path in (fname, fname + '.bak', fname + '.tmp'):
                    try: os.remove(path)
                    except FileNotFoundError: pass
                    except Exception as e: self.logger.error(f"Failed to remove {path}: {e}")
            self.cash = INITIAL_CASH
            self.last_drip_time = time.time()
            self.total_deposits = 0.0
            self.realized_win = 0.0
            self.realized_loss = 0.0
            self._has_persisted_totals = True
            self.positions = {}
            self.buy_time = {}
            self.tier_status = {}
            self.last_sell_time = {}
            self.trade_history = []
            self.session_id = datetime.now().strftime('%Y%m%d_%H%M%S')
            self.scan_num = 0
            self.scan_index = 0
            self.buy_list = []
            self.save_state(force=True)
        self.logger.info("Reset complete.")

    def add_to_history(self, entry):
        with self.state_lock:
            entry['timestamp'] = time.time()
            entry['session_id'] = self.session_id
            self.trade_history.append(entry)
            if len(self.trade_history) > 1500:
                self.trade_history = self.trade_history[-1000:]
            self._state_dirty = True

    def _apply_drip(self):
        now = time.time()
        diff = now - self.last_drip_time
        if diff >= 60:
            minutes = diff / 60.0
            rate = self.cfg.get('drip_rate_per_minute', 0.01)
            add_amount = minutes * rate
            if add_amount > 0:
                with self.state_lock:
                    self.cash += add_amount
                    self.total_deposits += add_amount
                    self.last_drip_time = now
                    self._state_dirty = True
                self.logger.info(f"💧 Drip: +${add_amount:.4f}. Cash: ${self.cash:.2f}")
                self.save_state(force=False)

    def _is_rate_limited(self):
        return time.monotonic() < self._rate_limit_until

    def _note_rate_limit(self, seconds=120):
        self._rate_limit_until = time.monotonic() + seconds
        self.logger.warning(f"⏸ yfinance rate limit – pausing for {seconds}s")

    @staticmethod
    def _looks_like_rate_limit(exc):
        msg = str(exc).lower()
        return ('429' in msg or 'too many' in msg or 'rate limit' in msg or 'ratelimit' in msg or 'yfr' in msg)

    def _update_dead_strikes(self, chunk, ok, dead):
        for s in ok: self._dead_strikes.pop(s, None)
        if not ok or len(chunk) < 2: return
        now = time.time()
        with self.state_lock: held = set(self.positions.keys())
        for s in dead:
            if s in held or (self.price_stream and self.price_stream.owns(s)): continue
            n, last = self._dead_strikes.get(s, (0, 0.0))
            if now - last < DEAD_STRIKE_GAP_S: continue
            n += 1
            self._dead_strikes[s] = (n, now)
            if n >= DEAD_STRIKES:
                self._dead_strikes.pop(s, None)
                self.logger.warning(f"🗑 Removing {s} from watchlist: no price data")
                self.remove_from_watchlist(s)

    def _needs_rest(self, sym, market_state=None):
        if market_state is None:
            market_state, _, _ = _market_state_now()
        with self.data_lock:
            pd = self.price_data.get(sym, {})
            now = time.time()
            price_age = now - pd.get('time', 0)
            sma_age = now - pd.get('sma_time', 0)
            vol_age = now - pd.get('vol_time', 0)
        is_open = market_state in ('first_hour', 'open')
        vol_stale = is_open and (vol_age > VOL_REFRESH_S)
        if self.price_stream and self.price_stream.owns(sym):
            return sma_age > SMA_REFRESH_S or vol_stale
        return price_age > PRICE_CACHE_TTL or sma_age > SMA_REFRESH_S or vol_stale

    def fetch_prices_bulk(self, symbols):
        if not symbols: return
        market_state, now_et, session_frac = _market_state_now()
        symbols = [s for s in symbols if self._needs_rest(s, market_state=market_state)]
        if not symbols: return
        if self._is_rate_limited(): return
        chunk_size = 20
        for i in range(0, len(symbols), chunk_size):
            if self._is_rate_limited(): return
            chunk = symbols[i:i + chunk_size]
            try:
                data = yf.download(tickers=chunk, period="1y", interval="1d",
                                   group_by='ticker', threads=False, progress=False, timeout=20)
                ok, dead = set(), []
                with self.data_lock:
                    for sym in chunk:
                        try:
                            if sym not in data or data[sym] is None or data[sym].empty:
                                dead.append(sym); continue
                            df = data[sym]
                            if df['Close'].dropna().empty:
                                dead.append(sym); continue
                            raw_price = df['Close'].iloc[-1]
                            if not _finite(raw_price): continue
                            price = float(raw_price)
                            if len(df) >= 20:
                                raw20 = df['Close'].rolling(20).mean().iloc[-1]
                                sma20 = float(raw20) if _finite(raw20) else price
                            else: sma20 = price
                            sma200 = None
                            if len(df) >= 200:
                                raw200 = df['Close'].rolling(200).mean().iloc[-1]
                                sma200 = float(raw200) if _finite(raw200) else None
                            bb_lower = None
                            current_rsi = 50.0
                            vol_ratio = 1.0
                            vol_metrics = None
                            if len(df) >= 20:
                                std20 = df['Close'].rolling(20).std().iloc[-1]
                                if _finite(std20):
                                    bb_lower = float(sma20 - (2 * std20))
                                delta = df['Close'].diff()
                                gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
                                loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
                                rs = gain / loss
                                rsi_series = 100 - (100 / (1 + rs))
                                if not rsi_series.empty and _finite(rsi_series.iloc[-1]):
                                    current_rsi = float(rsi_series.iloc[-1])
                                if 'Volume' in df:
                                    vol_series = df['Volume'].dropna()
                                    if len(vol_series) >= 22:
                                        try:
                                            last_ts = df.index[-1]
                                            today_dt = now_et.date() if now_et is not None else datetime.now().date()
                                            last_date = last_ts.date() if hasattr(last_ts, 'date') else today_dt
                                            today_bar_present = (last_date == today_dt)
                                        except Exception:
                                            today_bar_present = False
                                        vm = _compute_volume_metrics(
                                            vol_series, session_frac, market_state, today_bar_present
                                        )
                                        if vm:
                                            vol_ratio = vm['vol_ratio']
                                            vol_metrics = vm
                            existing = self.price_data.get(sym, {})
                            live = bool(self.price_stream and self.price_stream.owns(sym) and _finite(existing.get('price')))
                            new_entry = {
                                'price': existing['price'] if live else price,
                                'sma20': sma20, 'sma200': sma200, 'bb_lower': bb_lower,
                                'rsi': current_rsi, 'vol_ratio': vol_ratio,
                                'time': existing['time'] if live else time.time(),
                                'sma_time': time.time(),
                            }
                            if vol_metrics:
                                new_entry.update(vol_metrics)
                            self.price_data[sym] = new_entry
                            ok.add(sym)
                        except Exception as e:
                            self.logger.warning(f"Skipping {sym}: {e}")
                self._update_dead_strikes(chunk, ok, dead)
            except Exception as e:
                if self._looks_like_rate_limit(e):
                    self._note_rate_limit(120); return
                self.logger.error(f"Fetch error: {e}"); return
            if i + chunk_size < len(symbols):
                time.sleep(1.0)

    def get_price(self, sym, max_age=None):
        is_streamed = bool(self.price_stream and self.price_stream.owns(sym))
        ttl = max_age if max_age is not None else (STREAM_PRICE_TTL if is_streamed else PRICE_CACHE_TTL)
        with self.data_lock:
            if sym in self.price_data and time.time() - self.price_data[sym]['time'] < ttl:
                p = self.price_data[sym]['price']
                if _finite(p): return p
        if is_streamed: return self._last_price(sym, max_age=max_age)
        if self._is_rate_limited(): return self._last_price(sym, max_age=max_age)
        try:
            d = yf.Ticker(sym).history(period="2d")
            if not d.empty:
                raw = d['Close'].iloc[-1]
                if not _finite(raw): return None
                price = float(raw)
                with self.data_lock:
                    existing = self.price_data.get(sym, {})
                    existing['price'] = price
                    existing['time'] = time.time()
                    self.price_data[sym] = existing
                return price
        except Exception as e:
            if self._looks_like_rate_limit(e):
                self._note_rate_limit(120)
                return self._last_price(sym, max_age=max_age)
            self.logger.warning(f"get_price failed for {sym}: {e}")
        return self._last_price(sym, max_age=max_age)

    def _cached_price(self, sym, max_age=None):
        if max_age is None:
            is_streamed = bool(self.price_stream and self.price_stream.owns(sym))
            max_age = STREAM_PRICE_TTL if is_streamed else PRICE_CACHE_TTL
        with self.data_lock:
            pd = self.price_data.get(sym)
            if pd and (time.time() - pd['time']) < max_age:
                p = pd['price']
                if _finite(p): return p
        return None

    def _last_price(self, sym, max_age=None):
        with self.data_lock:
            pd = self.price_data.get(sym)
            if pd:
                p = pd.get('price')
                if _finite(p):
                    if max_age is None or (time.time() - pd.get('time', 0)) <= max_age:
                        return p
        return None

    def get_sma20(self, sym):
        with self.data_lock: return self.price_data.get(sym, {}).get('sma20')
    def get_sma200(self, sym):
        with self.data_lock: return self.price_data.get(sym, {}).get('sma200')

    def get_vix(self):
        with self.data_lock:
            if time.time() - self.vix_timestamp < VIX_TTL_S: return self.vix_value
        if self._is_rate_limited(): return self.vix_value
        try:
            d = yf.Ticker("^VIX").history(period="5d", timeout=10)
            raw = float(d['Close'].iloc[-1]) if not d.empty else self.cfg['vix_default']
            vix = raw if _finite(raw) else self.cfg['vix_default']
            with self.data_lock:
                if self.vix_timestamp > 0:
                    self._vix_delta = vix - self.vix_value
                else:
                    self._vix_delta = 0.0
                self.vix_value = vix
                self.vix_timestamp = time.time()
            return self.vix_value
        except Exception as e:
            if self._looks_like_rate_limit(e): self._note_rate_limit(120)
            with self.data_lock:
                self.vix_timestamp = time.time() - max(0, VIX_TTL_S - VIX_RETRY_S)
            return self.vix_value

    def get_vix_tier(self, vix=None):
        v = self.get_vix() if vix is None else vix
        c = self.cfg
        if v > c['vix_critical']: return "CRITICAL"
        if v > c['vix_high']:     return "HIGH"
        if v > c['vix_elevated']: return "ELEVATED"
        if v > c['vix_moderate']: return "MODERATE"
        return "LOW"

    def get_dip_required(self, vix=None):
        v = self.get_vix() if vix is None else vix
        c = self.cfg
        if v > c['vix_critical']: return c['dip_critical']
        if v > c['vix_high']:     return c['dip_high']
        if v > c['vix_elevated']: return c['dip_elevated']
        if v > c['vix_moderate']: return c['dip_moderate']
        return c['dip_low']

    def get_tp_percent(self, vix=None):
        v = self.get_vix() if vix is None else vix
        c = self.cfg
        if v > c['vix_critical']: return c['tp_critical']
        if v > c['vix_high']:     return c['tp_high']
        if v > c['vix_elevated']: return c['tp_elevated']
        if v > c['vix_moderate']: return c['tp_moderate']
        return c['tp_low']

    def get_size_percent(self, vix=None):
        v = self.get_vix() if vix is None else vix
        c = self.cfg
        if v > c['vix_critical']: return c['size_critical']
        if v > c['vix_high']:     return c['size_high']
        if v > c['vix_elevated']: return c['size_elevated']
        if v > c['vix_moderate']: return c['size_moderate']
        return c['size_low']

    def update_params(self):
        vix = self.get_vix()
        self.cur_size = self.get_size_percent(vix)
        return self.get_tp_percent(vix)

    def available_cash(self):
        with self.state_lock: cash = self.cash
        return cash - cash * self.cfg['reserve']

    def net_worth(self, cached_prices=None):
        with self.state_lock:
            cash = self.cash
            snapshot = {sym: list(lots) for sym, lots in self.positions.items()}
        holdings_value = 0.0
        for sym, lots in snapshot.items():
            price = cached_prices.get(sym) if cached_prices is not None else None
            if price is None: price = self._last_price(sym, max_age=STATUS_PRICE_TTL)
            if price is None:
                shares = sum(l['shares'] for l in lots)
                if shares <= 0: continue
                price = sum(l['price'] * l['shares'] for l in lots) / shares
            holdings_value += sum(l['shares'] for l in lots) * price
        return cash + holdings_value

    def symbol_exposure_room(self, sym, price, net_worth_value=None):
        cap = (net_worth_value if net_worth_value is not None else self.net_worth()) * self.cfg['max_symbol_pct']
        with self.state_lock:
            lots = self.positions.get(sym) or []
            current = sum(l['shares'] for l in lots) * price
        return max(cap - current, 0.0)

    def _market_is_open(self):
        """True only during regular ET session (9:30–16:00 Mon–Fri)."""
        state, _, _ = _market_state_now()
        if state == 'unknown':
            if not self._market_state_warned:
                self.logger.warning("⚠ market state unknown (zoneinfo failed) — trading ungated")
                self._market_state_warned = True
            return True
        return state in ('first_hour', 'open')

    def _buy_cooldown_ok(self, sym):
        """True if enough time has passed since the last sell of `sym`."""
        h = self.cfg.get('min_hold_hours', 0) or 0
        if h <= 0: return True
        with self.state_lock:
            last = self.last_sell_time.get(sym, 0.0)
        return (time.time() - last) >= h * 3600.0

    def can_buy(self, sym, price, vix=None, sma200_grace_pct=0.0):
        with self.data_lock:
            data = self.price_data.get(sym, {})
            s20 = data.get('sma20')
            s200 = data.get('sma200')
            bb_lower = data.get('bb_lower')
            rsi = data.get('rsi', 50)
            vol_ratio = data.get('vol_ratio', 1.0)
        if not s20 or s200 is None or price <= s200 * (1 - sma200_grace_pct): return False
        dip_pct = ((s20 - price) / s20 * 100)
        if dip_pct < self.get_dip_required(vix): return False
        if vol_ratio < self.cfg['vol_ratio_min']: return False
        bb_ok = bb_lower is not None and price <= bb_lower * self.cfg['bb_lower_tolerance']
        rsi_ok = rsi <= self.cfg['rsi_max_buy']
        if not (bb_ok or rsi_ok): return False
        return True

    def can_sell(self, sym):
        with self.state_lock:
            lots = self.positions.get(sym, [])
            if not lots: return True
            buy_t = self.buy_time.get(sym, 0)
            last_add = 0.0
            for lot in lots:
                t = lot.get('add_time', 0) or 0
                if t > last_add: last_add = t
        last = max(last_add, buy_t)
        return (time.time() - last) / 3600 >= self.cfg['min_hold_hours']

    def _fifo_avg_cost(self, lots, n):
        sold, cost = 0, 0.0
        for lot in lots:
            if sold >= n: break
            take = min(lot['shares'], n - sold)
            cost += take * lot['price']
            sold += take
        return cost / sold if sold > 0 else 0.0

    def _tp_trigger(self, lots, qty, tier_pct):
        """Price at which selling `qty` shares (FIFO) truly meets `tier_pct`."""
        total = sum(l['shares'] for l in lots)
        if total <= 0 or qty <= 0: return None, 0.0
        pos_avg = sum(l['shares'] * l['price'] for l in lots) / total
        sold_avg = self._fifo_avg_cost(lots, min(qty, total))
        if sold_avg <= 0: return None, 0.0
        return max(pos_avg, sold_avg) * (1 + tier_pct / 100.0), sold_avg

    def _fifo_sell(self, lots, shares_to_sell):
        if shares_to_sell <= 0: return 0, 0.0, 0.0, lots
        sold_shares = 0
        total_cost = 0.0
        i = 0
        while i < len(lots) and sold_shares < shares_to_sell:
            lot = lots[i]
            available = lot['shares']
            if available <= 0: lots.pop(i); continue
            need = shares_to_sell - sold_shares
            to_take = min(available, need)
            cost = to_take * lot['price']
            lot['shares'] -= to_take
            sold_shares += to_take
            total_cost += cost
            if lot['shares'] <= 0: lots.pop(i)
            else: i += 1
        avg_cost = total_cost / sold_shares if sold_shares > 0 else 0.0
        return sold_shares, total_cost, avg_cost, lots

    def _record_sale(self, sym, sold, price, cost_sold, tag, tier_label=''):
        sale_amount = sold * price
        pnl = sale_amount - cost_sold
        avg_cost_sold = cost_sold / sold if sold > 0 else 0.0
        self.cash += sale_amount
        if pnl > 0: self.realized_win += pnl
        elif pnl < 0: self.realized_loss += pnl
        self.last_sell_time[sym] = time.time()
        entry = {
            'date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'symbol': sym, 'type': tag,
            'entry': round(avg_cost_sold, 2), 'exit': round(price, 2),
            'pnl': round(pnl, 2), 'amount': round(sale_amount, 2),
            'pnl_pct': round(pnl / cost_sold * 100.0, 2) if cost_sold > 0 else 0.0,
            'shares': round(sold, 2),
            'sale_amount_disp': f"${sale_amount:.2f}",
        }
        if tier_label: entry['tier'] = tier_label
        self.add_to_history(entry)
        self._state_dirty = True
        return sale_amount, pnl

    def check_exits(self):
        if not self._market_is_open(): return
        tp_pct = self.update_params()
        t1p, t1m = self.cfg['tp_tier1_pct'], self.cfg['tp_tier1_multiplier']
        t2p, t2m = self.cfg['tp_tier2_pct'], self.cfg['tp_tier2_multiplier']
        t3p, t3m = self.cfg['tp_tier3_pct'], self.cfg['tp_tier3_multiplier']
        min_sale = self.cfg['min_sale']
        t1 = tp_pct * t1m; t2 = tp_pct * t2m; t3 = tp_pct * t3m
        with self.state_lock: syms = list(self.positions.keys())
        for sym in syms: self.get_price(sym, max_age=TRADE_PRICE_MAX_AGE_S)
        to_remove = []
        stale_skipped = 0
        with self.state_lock:
            for sym in list(self.positions.keys()):
                lots = self.positions.get(sym)
                if not lots: continue
                price = self._cached_price(sym, max_age=TRADE_PRICE_MAX_AGE_S)
                if not price:
                    stale_skipped += 1
                    continue
                total_shares = sum(l['shares'] for l in lots)
                if total_shares <= 0: to_remove.append(sym); continue
                if not self.can_sell(sym): continue
                cur = self.tier_status.get(sym, 0)
                if cur < 1:
                    shares_to_sell = total_shares * t1p
                    if shares_to_sell * price < min_sale: continue
                    trig, _ = self._tp_trigger(lots, shares_to_sell, t1)
                    if trig is None or price < trig: continue
                    sold, cost, _, _ = self._fifo_sell(lots, shares_to_sell)
                    if sold > 0:
                        amt, pnl = self._record_sale(sym, sold, price, cost, 'TP1', tier_label=f'{int(t1p*100)}% @ {t1m:.2f}x')
                        self.tier_status[sym] = 1
                        self.logger.info(f"💰 TP1 {sym}: {sold:.2f} @ ${price:.2f} | +${pnl:.2f}")
                    if sum(l['shares'] for l in lots) <= 0: to_remove.append(sym); continue
                    cur = 1
                if cur < 2:
                    cs = sum(l['shares'] for l in lots)
                    if cs <= 0: continue
                    shares_to_sell = cs * t2p
                    if shares_to_sell * price < min_sale: continue
                    trig, _ = self._tp_trigger(lots, shares_to_sell, t2)
                    if trig is None or price < trig: continue
                    sold, cost, _, _ = self._fifo_sell(lots, shares_to_sell)
                    if sold > 0:
                        amt, pnl = self._record_sale(sym, sold, price, cost, 'TP2', tier_label=f'{int(t2p*100)}% @ {t2m:.2f}x')
                        self.tier_status[sym] = 2
                        self.logger.info(f"💰 TP2 {sym}: {sold:.2f} @ ${price:.2f} | +${pnl:.2f}")
                    if sum(l['shares'] for l in lots) <= 0: to_remove.append(sym); continue
                    cur = 2
                if cur < 3:
                    cs = sum(l['shares'] for l in lots)
                    if cs <= 0: continue
                    shares_to_sell = cs * t3p
                    if shares_to_sell * price < min_sale: continue
                    trig, _ = self._tp_trigger(lots, shares_to_sell, t3)
                    if trig is None or price < trig: continue
                    sold, cost, _, _ = self._fifo_sell(lots, shares_to_sell)
                    if sold > 0:
                        amt, pnl = self._record_sale(sym, sold, price, cost, 'TP3', tier_label=f'{int(t3p*100)}% @ {t3m:.2f}x')
                        self.logger.info(f"💰 TP3 {sym}: {sold:.2f} @ ${price:.2f} | +${pnl:.2f}")
                    rem = sum(l['shares'] for l in lots)
                    if rem <= 0 or t3p >= 1.0:
                        self.tier_status[sym] = 3
                        to_remove.append(sym)
                    else:
                        self.tier_status[sym] = 2
            for sym in to_remove:
                self.positions.pop(sym, None)
                self.buy_time.pop(sym, None)
                self.tier_status.pop(sym, None)
        if stale_skipped:
            self.logger.warning(f"⏭ check_exits skipped {stale_skipped} symbol(s) — stale quotes")
        if to_remove or self._state_dirty:
            self.save_state(force=True)

    def _collect_position_candidates(self, prices, vix=None):
        pyr, bld = [], []
        grace = (self.get_dip_required(vix) or 0) / 100.0 * self.cfg['sma200_grace_mult']
        for sym, lots in self.positions.items():
            price = prices.get(sym)
            if not price: continue
            shares = sum(l['shares'] for l in lots)
            if shares <= 0: continue
            avg = sum(l['shares'] * l['price'] for l in lots) / shares
            pnl_pct = (price - avg) / avg * 100
            p_cnt = sum(1 for l in lots if l.get('is_pyramid'))
            b_cnt = sum(1 for l in lots if l.get('is_build'))
            if pnl_pct >= self.cfg['pyramid_threshold'] and p_cnt < self.cfg['max_pyramids']:
                pyr.append((sym, price, pnl_pct))
            if pnl_pct <= -self.cfg['build_trigger_pct'] and b_cnt < self.cfg['max_builds']:
                if self.can_buy(sym, price, vix=vix, sma200_grace_pct=grace):
                    bld.append((sym, price, pnl_pct))
        pyr.sort(key=lambda c: c[2], reverse=True)
        bld.sort(key=lambda c: c[2])
        return pyr, bld

    def _execute_add(self, sym, price, avail, trade_val, *, factor, flag, kind, log_emoji, log_label, net_worth_value=None):
        if not self._buy_cooldown_ok(sym): return 0, 0.0
        room = self.symbol_exposure_room(sym, price, net_worth_value=net_worth_value)
        size = max(trade_val * factor, self.cfg['min_trade'])
        if size > avail: size = avail
        if size > room: size = room
        if size < self.cfg['min_trade']: return 0, 0.0
        shares_buy = size / price
        lot = {'shares': shares_buy, 'price': price, 'add_time': time.time()}
        lot[flag] = True
        self.positions.setdefault(sym, []).append(lot)
        self.cash -= size
        self.tier_status[sym] = 0
        self.add_to_history({'date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                             'symbol': sym, 'type': kind, 'entry': round(price, 2),
                             'shares': round(shares_buy, 2), 'position_size': round(size, 2),
                             'amount': round(size, 2)})
        self.logger.info(f"{log_emoji} {log_label} {sym} @ {price:.2f} (+${size:.2f})")
        return 1, size

    def check_entries(self):
        if not self._market_is_open(): return
        reserve = self.cfg['reserve']
        min_trade = self.cfg['min_trade']
        with self.state_lock:
            if len(self.positions) >= self.cfg['max_pos']: return
            avail = self.cash - self.cash * reserve
            if avail < min_trade: return
            trade_val = avail * self.cur_size
            if trade_val < min_trade: return
        with self.state_lock: held = list(self.positions.keys())
        with self.buylist_lock: dips = list(self.buy_list)
        warm = set(held) | {d['sym'] for d in dips[:self.cfg['max_buys'] * 2]}
        for sym in warm: self.get_price(sym, max_age=TRADE_PRICE_MAX_AGE_S)
        warm_prices = {}
        for sym in warm:
            p = self._last_price(sym, max_age=TRADE_PRICE_MAX_AGE_S)
            if p is not None: warm_prices[sym] = p
        nw = self.net_worth(cached_prices=warm_prices)
        vix = self.get_vix()
        bought = 0
        with self.state_lock:
            if self.cfg['build']:
                prices = {sym: (warm_prices.get(sym) or self._last_price(sym, max_age=TRADE_PRICE_MAX_AGE_S))
                          for sym in self.positions.keys()}
                pyr, bld = self._collect_position_candidates(prices, vix=vix)
                for sym, price, _ in pyr:
                    if bought >= self.cfg['max_buys'] or len(self.positions) >= self.cfg['max_pos']: break
                    avail = self.cash - self.cash * reserve
                    if avail < min_trade: break
                    cnt, _ = self._execute_add(sym, price, avail, avail * self.cur_size,
                        factor=self.cfg['pyramid_size'], flag='is_pyramid',
                        kind='PYRAMID', log_emoji='🔺', log_label='PYRAMID', net_worth_value=nw)
                    if cnt: bought += cnt
                for sym, price, _ in bld:
                    if bought >= self.cfg['max_buys'] or len(self.positions) >= self.cfg['max_pos']: break
                    avail = self.cash - self.cash * reserve
                    if avail < min_trade: break
                    cnt, _ = self._execute_add(sym, price, avail, avail * self.cur_size,
                        factor=self.cfg['build_factor'], flag='is_build',
                        kind='AVG_DOWN', log_emoji='📉', log_label='AVG DOWN', net_worth_value=nw)
                    if cnt: bought += cnt
            for dip_info in dips[:self.cfg['max_buys']]:
                if bought >= self.cfg['max_buys'] or len(self.positions) >= self.cfg['max_pos']: break
                sym = dip_info['sym']
                if sym in self.positions: continue
                if not self._buy_cooldown_ok(sym): continue
                price = warm_prices.get(sym) or self._last_price(sym, max_age=TRADE_PRICE_MAX_AGE_S)
                if not price: continue
                if not self.can_buy(sym, price, vix=vix): continue
                avail = self.cash - self.cash * reserve
                if avail < min_trade: break
                size = max(avail * self.cur_size, min_trade)
                if size > avail: size = avail
                room = self.symbol_exposure_room(sym, price, net_worth_value=nw)
                if size > room: size = room
                if size < min_trade: continue
                shares_buy = size / price
                s20 = self.get_sma20(sym)
                dip_pct = ((s20 - price) / s20 * 100) if s20 else 0
                self.positions[sym] = [{'shares': shares_buy, 'price': price, 'add_time': time.time()}]
                self.buy_time[sym] = time.time()
                self.tier_status[sym] = 0
                self.cash -= size
                bought += 1
                self.add_to_history({'date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                                     'symbol': sym, 'type': 'BUY', 'entry': round(price, 2),
                                     'shares': round(shares_buy, 2), 'dip': round(dip_pct, 1),
                                     'position_size': round(size, 2), 'amount': round(size, 2)})
                self.logger.info(f"🟢 BUY {sym} @ {price:.2f} (Dip {dip_pct:.1f}%, +${size:.2f})")
            if bought: self.save_state(force=True)

    def _build_dips(self, candidates, min_dip, vix=None):
        if vix is None:
            vix = self.get_vix()
        with self.state_lock:
            held = set(self.positions.keys())
            pos_snap = {s: [dict(l) for l in lots] for s, lots in self.positions.items()}
        dips = []
        for sym in candidates:
            with self.data_lock:
                d = self.price_data.get(sym)
                if not d: continue
                price = d.get('price')
                s20 = d.get('sma20')
                s200 = d.get('sma200')
                bb_lower = d.get('bb_lower')
                rsi_v = d.get('rsi', 50)
                if not (_finite(price) and s20 and s200): continue
                if price <= s200 or price >= s20: continue
                dip = round((s20 - price) / s20 * 100, 1)
                if dip < min_dip: continue
                th = s20 * (1 - min_dip / 100)
                if _finite(rsi_v) and rsi_v > self.cfg['rsi_max_buy'] and _finite(bb_lower):
                    bb_ceiling = bb_lower * self.cfg['bb_lower_tolerance']
                    if bb_ceiling < th:
                        th = bb_ceiling
                room = self.symbol_exposure_room(sym, price)
                room_ok = room >= self.cfg['min_trade']
                avg_cost = None
                if sym in held:
                    lots = pos_snap.get(sym, [])
                    ts = sum(l['shares'] for l in lots)
                    if ts > 0: avg_cost = sum(l['shares'] * l['price'] for l in lots) / ts
                entry = {
                    'sym': sym, 'price': round(price, 2), 'dip': dip,
                    'threshold_price': round(th, 2),
                    'sma200': round(s200, 2) if _finite(s200) else None,
                    'rsi': round(rsi_v, 1),
                    'vol': round(d.get('vol_ratio', 1.0), 2),
                    'vol_mode': d.get('vol_mode', 'unknown'),
                    'vol_today': d.get('vol_today'),
                    'vol_avg': d.get('vol_avg'),
                    'vol_pace': round(d.get('vol_pace'), 2) if d.get('vol_pace') else None,
                    'bb_lower': round(bb_lower, 2) if _finite(bb_lower) else None,
                    'held': sym in held,
                    'avg_cost': round(avg_cost, 2) if avg_cost is not None else None,
                    'room_ok': room_ok,
                }
            
            if not self._buy_cooldown_ok(sym):
                status = 'cooldown'
            elif len(self.positions) >= self.cfg['max_pos'] or not room_ok:
                status = 'full'
            elif not self.can_buy(sym, price, vix=vix):
                status = 'blocked'
            else:
                status = 'ready'
            
            entry['status'] = status
            dips.append(entry)
            
        dips.sort(key=lambda x: (x['status'] == 'ready', x['dip']), reverse=True)
        return dips[:self.cfg['dips_shown']]

    def scan(self):
        self.scan_num += 1
        min_dip = self.get_dip_required()
        vix = self.get_vix()
        with self.watchlist_lock: wl = list(self.watchlist)
        if not wl:
            with self.buylist_lock: self.buy_list = []
            return
        if self.scan_num == 1:
            candidates = wl.copy()
            self.logger.info(f"Full initial scan #{self.scan_num}: {len(candidates)} symbols")
        else:
            chunk = self.cfg['scan_size']
            start = self.scan_index
            end = start + chunk
            candidates = wl[start:] + wl[:end - len(wl)] if end >= len(wl) else wl[start:end]
            self.scan_index = (self.scan_index + chunk) % len(wl)
        self.fetch_prices_bulk(candidates)
        with self.buylist_lock:
            self.buy_list = self._build_dips(candidates, min_dip, vix=vix)
        self._last_dips_refresh = time.time()

    def _refresh_dips(self, min_dip=None, force=False):
        now = time.time()
        if not force and (now - self._last_dips_refresh) < 4.0:
            return
        self._last_dips_refresh = now
        if min_dip is None: min_dip = self.get_dip_required()
        vix = self.get_vix()
        with self.watchlist_lock: wl = list(self.watchlist)
        with self.buylist_lock:
            self.buy_list = self._build_dips(wl, min_dip, vix=vix)

    def manual_sell(self, symbol):
        if not self._market_is_open():
            return False, "Market closed — sells only during 9:30–16:00 ET"
        with self.state_lock:
            if symbol not in self.positions: return False, "Position not found"
        price = self.get_price(symbol, max_age=PRICE_CACHE_TTL)
        if not price: return False, "No fresh quote — try again"
        with self.state_lock:
            if symbol not in self.positions: return False, "Position not found"
            lots = self.positions[symbol]
            total = sum(l['shares'] for l in lots)
            if total <= 0: return False, "No shares to sell"
            sold, cost, _, _ = self._fifo_sell(lots, total)
            if sold <= 0: return False, "Nothing sold"
            amt, pnl = self._record_sale(symbol, sold, price, cost, 'MANUAL')
            self.positions.pop(symbol, None)
            self.buy_time.pop(symbol, None)
            self.tier_status.pop(symbol, None)
            self.save_state(force=True)
        self.logger.info(f"✋ Manual sell {symbol}: {sold:.2f} @ ${price:.2f} = ${amt:.2f} | +${pnl:.2f}")
        return True, f"Sold {symbol} at ${price:.2f}, PnL: ${pnl:.2f}"

    def _status_holding(self, sym, lots, dip_req, nw, tier_st=0, tp_base=None):
        shares = sum(l['shares'] for l in lots)
        if shares <= 0: return None, 0.0, 0.0
        with self.data_lock:
            pd = self.price_data.get(sym)
            last_t = pd.get('time', 0) if pd else 0
            raw = pd.get('price') if pd else None
            sma20 = pd.get('sma20') if pd else None
            sma200 = pd.get('sma200') if pd else None
            bb_lower = pd.get('bb_lower') if pd else None
            rsi_v = pd.get('rsi') if pd else None
        stale = False
        if not _finite(raw):
            stale = True
            price = None
        else:
            price = float(raw)
            if (time.time() - last_t) > STATUS_PRICE_TTL:
                stale = True
        total_cost = sum(l['shares'] * l['price'] for l in lots)
        avg = total_cost / shares
        if price is None: price = avg
        cur_val = shares * price
        pnl_d = cur_val - total_cost

        p_cnt = sum(1 for l in lots if l.get('is_pyramid'))
        b_cnt = sum(1 for l in lots if l.get('is_build'))
        cap = nw * self.cfg['max_symbol_pct']
        room = max(cap - cur_val, 0.0)
        has_room = room >= self.cfg['min_trade']

        if not has_room:
            trig_up = {'state': 'full', 'val': None}
        elif p_cnt >= self.cfg['max_pyramids']:
            trig_up = {'state': 'max', 'val': None}
        else:
            pyr_floor = avg * (1 + self.cfg['pyramid_threshold'] / 100)
            if price >= pyr_floor:
                trig_up = {'state': 'rdy', 'val': 0.0}
            else:
                trig_up = {'state': 'normal', 'val': round((pyr_floor - price) / price * 100, 1)}

        if not self.cfg['build']:
            trig_dn = {'state': 'off', 'val': None}
        elif not has_room:
            trig_dn = {'state': 'full', 'val': None}
        elif b_cnt >= self.cfg['max_builds']:
            trig_dn = {'state': 'max', 'val': None}
        else:
            cost_gate = avg * (1 - self.cfg['build_trigger_pct'] / 100)
            ceilings = [cost_gate]
            if sma20:
                ceilings.append(sma20 * (1 - dip_req / 100))
            if _finite(rsi_v) and rsi_v > self.cfg['rsi_max_buy'] and _finite(bb_lower):
                ceilings.append(bb_lower * self.cfg['bb_lower_tolerance'])
            build_ceiling = min(ceilings)
            move_dn = max(0.0, (price - build_ceiling) / price * 100) if price > build_ceiling else 0.0
            move_dn = round(move_dn, 1)
            grace = dip_req / 100.0 * self.cfg['sma200_grace_mult']
            if sma200 and _finite(sma200):
                grace_floor = sma200 * (1 - grace)
                if grace_floor >= build_ceiling:
                    trig_dn = {'state': 'blk', 'val': move_dn}
                elif price < grace_floor:
                    trig_dn = {'state': 'blk', 'val': move_dn}
                elif price <= build_ceiling:
                    trig_dn = {'state': 'rdy', 'val': 0.0}
                else:
                    trig_dn = {'state': 'normal', 'val': move_dn}
            else:
                if price <= build_ceiling:
                    trig_dn = {'state': 'rdy', 'val': 0.0}
                else:
                    trig_dn = {'state': 'normal', 'val': move_dn}

        if tp_base is None:
            tp_base = self.get_tp_percent()
        next_tp = None
        if tier_st < 3:
            tier_idx = tier_st
            t_mults = [self.cfg['tp_tier1_multiplier'], self.cfg['tp_tier2_multiplier'], self.cfg['tp_tier3_multiplier']]
            t_pcts = [self.cfg['tp_tier1_pct'], self.cfg['tp_tier2_pct'], self.cfg['tp_tier3_pct']]
            tier_pct = tp_base * t_mults[tier_idx]
            sell_qty = shares * t_pcts[tier_idx]
            
            target_price, fifo_cost = self._tp_trigger(lots, sell_qty, tier_pct)
            if target_price is not None:
                exec_price = max(price, target_price)
                profit_at_target = (exec_price - fifo_cost) * sell_qty
                roi_pct = ((exec_price - fifo_cost) / fifo_cost * 100.0) if fifo_cost > 0 else 0.0
                if price >= target_price:
                    dist = 0.0
                    rdy = True
                else:
                    dist = (target_price - price) / price * 100.0
                    rdy = False
                next_tp = {
                    'label': f'TP{tier_idx+1}',
                    'price': round(target_price, 2),
                    'dist': round(dist, 1),
                    'rdy': rdy,
                    'sell_qty': round(sell_qty, 2),
                    'sell_value': round(sell_qty * exec_price, 2),
                    'profit': round(profit_at_target, 2),
                    'roi_pct': round(roi_pct, 2),
                    'cost_basis': round(fifo_cost, 4)
                }

        lots_detail = []
        for idx, lot in enumerate(lots):
            if idx == 0: lt = "BASE"
            elif lot.get('is_pyramid'): lt = "PYRAMID"
            elif lot.get('is_build'): lt = "BUILD"
            else: lt = "ADD"
            add_t = lot.get('add_time', 0) or 0
            if add_t > 0:
                try: date_str = datetime.fromtimestamp(add_t).strftime('%Y-%m-%d')
                except Exception: date_str = '--'
            else:
                date_str = '--'
            lp = lot['price']
            lot_pct = ((price - lp) / lp * 100) if lp > 0 else 0.0
            lot_dol = (price - lp) * lot['shares']
            lots_detail.append({'type': lt, 'price': round(lot['price'], 2),
                                'shares': round(lot['shares'], 2),
                                'cost': round(lot['shares'] * lot['price'], 2),
                                'date': date_str,
                                'pnl_pct': round(lot_pct, 1),
                                'pnl_dollars': round(lot_dol, 2)})
        entry = {'sym': sym, 'entry': round(avg, 2), 'cur': round(price, 2),
                 'pnl': round((price - avg) / avg * 100, 1) if avg > 0 else 0,
                 'pnl_dollars': round(pnl_d, 2), 'val': round(cur_val, 2),
                 'cost_basis': round(total_cost, 2), 'shares': round(shares, 2),
                 'lots_detail': lots_detail, 'stale': stale,
                 'tier_status': tier_st,
                 'next_tp': next_tp,
                 'trig_up': trig_up, 'trig_dn': trig_dn}
        return entry, cur_val, pnl_d

    def get_status(self):
        with self.data_lock: vix = self.vix_value
        tp_pct = self.get_tp_percent(vix)
        dip_req = self.get_dip_required(vix)
        size_pct = self.get_size_percent(vix)
        self.cur_size = size_pct
        with self.state_lock:
            cash_snap = self.cash
            total_deposits = self.total_deposits
            session_id = self.session_id
            total_trades = len(self.trade_history)
            total_win = self.realized_win
            total_loss = self.realized_loss
            history_snap = [dict(h) for h in self.trade_history[-STATUS_HISTORY_TAIL:]]
            positions_snap = {sym: [dict(l) for l in lots] for sym, lots in self.positions.items()}
            tiers_snap = {sym: self.tier_status.get(sym, 0) for sym in self.positions.keys()}

        nw_prelim = cash_snap
        for sym, lots in positions_snap.items():
            shares = sum(l['shares'] for l in lots)
            if shares <= 0: continue
            with self.data_lock:
                pd = self.price_data.get(sym)
                raw_p = pd.get('price') if pd else None
            if _finite(raw_p):
                p = float(raw_p)
            else:
                p = sum(l['price'] * l['shares'] for l in lots) / shares
            nw_prelim += shares * p

        holdings_value = win_holdings = loss_holdings = 0.0
        holdings_list = []
        for sym, lots in positions_snap.items():
            tier_st = tiers_snap.get(sym, 0)
            try: entry, cur_val, pnl_d = self._status_holding(sym, lots, dip_req, nw_prelim, tier_st, tp_pct)
            except Exception as e:
                self.logger.warning(f"status: skipped {sym}: {e}")
                continue
            if entry is None: continue
            holdings_list.append(entry)
            holdings_value += cur_val
            if pnl_d > 0: win_holdings += pnl_d
            else: loss_holdings += abs(pnl_d)
        net = cash_snap + holdings_value
        total_invested = INITIAL_CASH + total_deposits
        unrealized_net = win_holdings - loss_holdings
        holdings_cost_basis = sum((h.get('cost_basis') or 0.0) for h in holdings_list)
        unrealized_pct = (unrealized_net / holdings_cost_basis * 100.0) if holdings_cost_basis > 0 else 0.0
        realized_net = total_win - abs(total_loss)
        realized_pct = (realized_net / total_invested * 100.0) if total_invested > 0 else 0.0
        pl = unrealized_net + realized_net
        pl_pct = (pl / total_invested * 100.0) if total_invested > 0 else 0.0

        avail_cash = max(cash_snap - cash_snap * self.cfg['reserve'], 0.0)
        true_pos_size = min(avail_cash * size_pct, nw_prelim * self.cfg['max_symbol_pct'], avail_cash)

        true_tp_pct = tp_pct * self.cfg['tp_tier1_multiplier']
        tp_vals = [h['next_tp']['roi_pct'] for h in holdings_list if h.get('next_tp')]
        avg_tp = sum(tp_vals) / len(tp_vals) if tp_vals else None

        true_dip = dip_req
        dip_vals = []
        with self.buylist_lock: bl_copy = self.buy_list.copy()
        for b in bl_copy:
            dip_vals.append(b['dip'])
        dip_min = min(dip_vals) if dip_vals else None
        dip_max = max(dip_vals) if dip_vals else None

        formatted_history = []
        for t in history_snap:
            entry = dict(t)
            if entry.get('sale_amount_disp'):
                pnl = entry.get('pnl', 0)
                pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
                entry['disp_val'] = f"{entry['sale_amount_disp']}  |  PnL: {pnl_str}"
            elif entry.get('amount') is not None:
                entry['disp_val'] = f"${entry['amount']:.2f}"
            else:
                entry['disp_val'] = "--"
            entry['shares_disp'] = f"{entry['shares']:.2f}sh" if entry.get('shares') is not None else ""
            entry.setdefault('entry', '--')
            entry.setdefault('exit', '--')
            formatted_history.append(entry)
        self._refresh_dips(dip_req)
        with self.watchlist_lock: wl_copy = self.watchlist.copy()
        market_state, _, _ = _market_state_now()
        return {
            'cash': round(cash_snap, 2), 'hold': round(holdings_value, 2),
            'net': round(net, 2), 'pl': round(pl, 2), 'pos': len(positions_snap),
            'vix': round(vix, 1), 'tp': round(tp_pct, 2), 'dip': dip_req,
            'size': round(size_pct * 100, 1), 'vix_tier': self.get_vix_tier(vix),
            'buys': bl_copy, 'holdings': holdings_list, 'trade_history': formatted_history,
            'session_id': session_id, 'total_trades': total_trades, 'scan': self.scan_num,
            'build': self.cfg['build'], 'watchlist': wl_copy,
            'server_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'drip_rate': self.cfg.get('drip_rate_per_minute', 0.01),
            'total_deposits': round(total_deposits, 2), 'total_win': round(total_win, 2),
            'total_loss': round(abs(total_loss), 2), 'holdings_win': round(win_holdings, 2),
            'holdings_loss': round(loss_holdings, 2),
            'true_tp_pct': round(true_tp_pct, 2),
            'avg_tp': round(avg_tp, 2) if avg_tp is not None else None,
            'true_dip': round(true_dip, 2),
            'dip_min': dip_min,
            'dip_max': dip_max,
            'true_pos_size': round(true_pos_size, 2),
            'vix_delta': round(self._vix_delta, 2),
            'market_state': market_state,
            'unrealized_pct': round(unrealized_pct, 2),
            'pl_pct': round(pl_pct, 2),
            'realized_pct': round(realized_pct, 2),
            'cfg': dict(self.cfg),
        }

    def trading_loop(self):
        self.fetch_prices_bulk(self.watchlist)
        self.scan()
        self.update_params()
        last_fetch = last_scan = last_log = time.monotonic()
        while self.running:
            try:
                now = time.monotonic()
                self._apply_drip()
                if now - last_fetch >= 180:
                    with self.watchlist_lock: wl = list(self.watchlist)
                    start = self.scan_index
                    end = start + 50
                    window = wl[start:end] if end <= len(wl) else wl[start:] + wl[:end - len(wl)]
                    with self.state_lock: held = list(self.positions.keys())
                    syms = list(set(held + window))
                    if syms: self.fetch_prices_bulk(syms)
                    last_fetch = now
                if now - last_scan >= 120:
                    self.scan()
                    last_scan = now
                self._refresh_dips()
                self.check_exits()
                self.check_entries()
                if now - last_log >= 300:
                    ws_state = "live" if (self.price_stream and self.price_stream.is_healthy()) else ("idle" if self.price_stream else "off")
                    self.logger.info(f"📊 VIX:{self.get_vix():.0f} | P:{len(self.positions)} | C:${self.cash:.0f} | NW:${self.net_worth():.0f} | WS:{ws_state}")
                    last_log = now
                time.sleep(30)
            except Exception as e:
                self.logger.error(f"Trading error: {e}")
                traceback.print_exc()
                time.sleep(60)

    def auto_save(self):
        while self.running:
            time.sleep(AUTO_SAVE_INTERVAL_S)
            if self.running:
                try: self.flush_state()
                except Exception as e: self.logger.error(f"Auto-save failed: {e}")

    def heartbeat(self):
        while self.running:
            time.sleep(self.cfg['heartbeat_interval'])
            if self.running:
                try:
                    with self.state_lock: held = list(self.positions.keys())
                    self.logger.info(f"❤️ Cash: ${self.cash:.0f} | Positions: {len(held)} | Net: ${self.net_worth():.0f}")
                except Exception as e: self.logger.error(f"Heartbeat error: {e}")

    def shutdown(self):
        self.logger.info("Shutting down...")
        try:
            if self.price_stream: self.price_stream.stop()
        except Exception as e: self.logger.error(f"PriceStream stop failed: {e}")
        try:
            self.save_state(force=True)
            self.save_config()
        except Exception as e: self.logger.error(f"Shutdown save failed: {e}")
        self.running = False


HTML = r"""<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,user-scalable=yes"><title>dip-bot</title>
<style>@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600;700&display=swap');
*{box-sizing:border-box;margin:0;padding:0}html{-webkit-text-size-adjust:100%;min-height:100%}
@keyframes spin {
  0% { transform: rotate(0deg) scale(1.5); }
  100% { transform: rotate(360deg) scale(1.5); }
}
@keyframes spinReverse {
  0% { transform: rotate(360deg) scale(1.8); }
  100% { transform: rotate(0deg) scale(1.8); }
}
body{font-family:'IBM Plex Mono',monospace;background:#05050a;overflow-y:auto;overflow-x:hidden;color:#e0eaf5;padding:0;margin:0;font-size:12px;line-height:1.4;min-height:100vh;box-sizing:border-box}
body::before {
  content: '';
  position: fixed;
  top: -50%; left: -50%; width: 200vw; height: 200vh;
  background: conic-gradient(from 0deg, 
    #4a1c72 0%, #4a1c72 5%,
    #0a192f 5%, #0a192f 11.67%,
    #4a1c72 11.67%, #4a1c72 16.67%,
    #991b1b 16.67%, #991b1b 26.67%,
    #c2410c 26.67%, #c2410c 31.67%,
    #ca8a04 31.67%, #ca8a04 36.67%,
    #064e3b 36.67%, #064e3b 46.67%,
    #0a192f 46.67%, #0a192f 53.33%,
    #4a1c72 53.33%, #4a1c72 58.33%,
    #0a192f 58.33%, #0a192f 65%,
    #064e3b 65%, #064e3b 75%,
    #ca8a04 75%, #ca8a04 80%,
    #c2410c 80%, #c2410c 85%,
    #991b1b 85%, #991b1b 95%,
    #4a1c72 95%, #4a1c72 100%
  );
  animation: spin 120s linear infinite;
  z-index: -2;
  filter: blur(80px);
  will-change: transform;
}
body::after {
  content: '';
  position: fixed;
  top: -50%; left: -50%; width: 200vw; height: 200vh;
  background: conic-gradient(from 180deg, 
    #0a192f 0%, #0a192f 25%,
    #991b1b 25%, #991b1b 50%,
    #4a1c72 50%, #4a1c72 75%,
    #064e3b 75%, #064e3b 100%
  );
  animation: spinReverse 90s linear infinite;
  z-index: -1;
  filter: blur(100px);
  opacity: 0.7;
  will-change: transform;
}
.glass{background:rgba(16,26,40,.75);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border:1px solid rgba(120,180,255,.10);box-shadow:0 8px 32px rgba(0,0,0,.5);border-radius:6px;transition:background .3s,box-shadow .3s}
.glass:hover{background:rgba(20,34,52,.85);box-shadow:0 12px 40px rgba(0,0,0,.7)}
.container{max-width:1400px;margin:0 auto;width:100%;padding:6px;box-sizing:border-box}
.btn{border:1px solid rgba(255,255,255,.15);padding:3px 10px;border-radius:40px;color:#e0eaf5;cursor:pointer;font-size:10px;font-weight:600;background:rgba(0,0,0,.3);transition:all .2s}
.btn:hover{border-color:rgba(255,255,255,.3);background:rgba(255,255,255,.08)}
.btn.danger{color:#ff7a8a;border-color:rgba(255,122,138,.3)}.btn.danger:hover{background:rgba(255,122,138,.15)}
.sec-head{display:flex;align-items:center;gap:6px;font-size:10px;font-weight:700;color:#8aa3b8;text-transform:uppercase;margin-bottom:6px;letter-spacing:0.5px}
.sec-badge{margin-left:auto;border:1px solid rgba(255,255,255,.08);border-radius:40px;padding:0 8px;font-size:9px;font-family:'IBM Plex Mono',monospace;color:#8aa3b8;background:rgba(0,0,0,.2)}
.stats-row{display:grid;gap:8px}
.card{background:linear-gradient(135deg,rgba(24,44,76,.75),rgba(12,22,42,.9));border:1px solid rgba(100,180,255,.18);border-radius:4px;padding:6px 8px;font-family:'IBM Plex Mono',monospace;font-size:9px;font-weight:600;color:#8aa3b8;display:flex;justify-content:space-between;align-items:center}
.card .label{color:#6a8fa8}.card .val{font-size:13px;font-weight:700;transition:color .2s}
.split-row{display:grid;grid-template-columns:1fr 1fr;gap:6px;width:100%;min-width:0}
.split-col .glass{padding:8px 10px;height:100%}
.scroll-list{max-height:160px;overflow-y:auto;overflow-x:auto;padding-right:2px}
.scroll-list::-webkit-scrollbar{width:3px;height:3px}.scroll-list::-webkit-scrollbar-thumb{background:rgba(255,255,255,.15);border-radius:10px}
.dip-row{display:flex;justify-content:space-between;align-items:center;padding:3px 0;border-bottom:1px solid rgba(255,255,255,.04);font-family:'IBM Plex Mono',monospace;font-size:10px}
.dip-row:last-child{border-bottom:none}.dip-sym{font-weight:700;color:#e0eaf5;min-width:40px}
.dip-pct{font-weight:700;border-radius:30px;padding:1px 6px;font-size:8px;background:rgba(0,0,0,.25)}
.dip-price{color:#8aa3b8;min-width:45px;text-align:right}
.dip-critical{color:#ff7a8a}.dip-high{color:#ffb347}.dip-elevated{color:#f2c563}.dip-moderate{color:#a0f060}.dip-low{color:#66d9a0}
.size-critical{color:#ff7a8a}.size-high{color:#ffb347}.size-elevated{color:#f2c563}.size-moderate{color:#a0f060}.size-low{color:#66d9a0}
.held-mark{color:#66d9a0;font-weight:700;font-size:13px;margin-left:2px;line-height:1}
.history-row{display:flex;justify-content:space-between;align-items:center;padding:3px 0;border-bottom:1px solid rgba(255,255,255,.04);font-size:9px;gap:4px}
.history-row:last-child{border-bottom:none}
.h-type{font-family:'IBM Plex Mono',monospace;font-size:7px;font-weight:700;padding:0 4px;border-radius:20px;white-space:nowrap;background:rgba(0,0,0,.25)}
.h-type.BUY{color:#66d9a0;border:1px solid rgba(102,217,160,.2)}.h-type.TP1{color:#66d9a0;border:1px solid rgba(102,217,160,.2)}
.h-type.TP2{color:#a0f060;border:1px solid rgba(160,240,96,.2)}.h-type.TP3{color:#f2c563;border:1px solid rgba(242,197,99,.2)}
.h-type.PYRAMID{color:#8aa3b8;border:1px solid rgba(138,163,184,.2)}.h-type.AVG_DOWN{color:#ffb347;border:1px solid rgba(255,179,71,.2)}
.h-type.MANUAL{color:#b18bff;border:1px solid rgba(177,139,255,.2)}
.h-info{flex:1;display:flex;gap:3px;align-items:center;flex-wrap:wrap;min-width:0}
.h-info strong{color:#e0eaf5;font-weight:700;font-size:9px}
.h-price{color:#8aa3b8;font-size:8px}.h-tier,.h-shares{color:#4d6a7a;font-size:7px}
.h-amounts{display:flex;flex-direction:column;align-items:flex-end;white-space:nowrap;font-family:'IBM Plex Mono',monospace}
.h-sale{font-size:10px;font-weight:700;color:#e0eaf5}.h-profit{font-size:8px;font-weight:600}
.table-wrap{overflow-x:auto;margin:0 -2px;padding:0 2px}
.holdings-table{width:100%;max-width:920px;margin:0 auto;border-collapse:collapse;font-size:9px;font-family:'IBM Plex Mono',monospace;min-width:560px}
.holdings-table th{padding:4px 3px;text-align:right;border-bottom:2px solid rgba(255,255,255,.08);color:#4d6a7a;font-size:7.5px;text-transform:uppercase;font-weight:600}
.holdings-table th:first-child,.holdings-table td:first-child{text-align:left}
.holdings-table td{padding:4px 3px;text-align:right;border-bottom:1px solid rgba(255,255,255,.04);font-size:9px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#8aa3b8}
.holdings-table td:first-child{font-weight:700;padding-left:4px}
.holdings-table tr.row-pos td:first-child{border-left:2px solid #66d9a0}.holdings-table tr.row-neg td:first-child{border-left:2px solid #ff7a8a}
.holdings-table tr.row-stale td{opacity:.55}
.holdings-table tr:hover td{background:rgba(255,255,255,.03)}
.holdings-table col.c-sym{width:12%}.holdings-table col.c-cp{width:22%}.holdings-table col.c-val{width:12%}.holdings-table col.c-pnl{width:16%}.holdings-table col.c-trig{width:26%}.holdings-table col.c-sh{width:12%}
.sym-pos{color:#66d9a0!important}.sym-neg{color:#ff7a8a!important}
.lot-detail{background:rgba(0,0,0,.25);padding:4px 8px;border-radius:6px;margin:2px 0}
.lot-row{display:flex;gap:8px;padding:2px 0;font-size:8px;color:#8aa3b8}
.lot-type{font-size:7px;padding:0 4px;border-radius:4px;background:rgba(255,255,255,.05);color:#4d6a7a}
.lot-date{margin-left:auto;color:#4d6a7a}
.lot-pnl{min-width:78px;text-align:right}
.lot-tp{font-family:'IBM Plex Mono',monospace;font-size:8px;color:#8cb4ff;padding-bottom:6px;margin-bottom:6px;border-bottom:1px solid rgba(255,255,255,.05);gap:8px}
.settings-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.collapsible-header{padding:4px 10px;cursor:pointer;border:1px solid rgba(255,255,255,.08);border-radius:4px;font-size:10px;font-weight:700;color:#8aa3b8;text-transform:uppercase;user-select:none;background:rgba(0,0,0,.15)}
.collapsible-header:hover{background:rgba(255,255,255,.05)}
.collapsible-body{display:none;padding:6px 2px 2px;font-size:10px}.collapsible-body.open{display:block}
.param-subgroup{margin-bottom:4px}
.param-subgroup-header{padding:4px 8px;cursor:pointer;user-select:none;border:1px solid rgba(255,255,255,.06);border-radius:4px;background:rgba(0,0,0,.2);font-size:10px;color:#8aa3b8;font-weight:700;display:flex;justify-content:space-between;align-items:center}
.param-subgroup-header:hover{background:rgba(255,255,255,.05);color:#e0eaf5}
.param-subgroup-header.open{border-color:rgba(120,180,255,.2);color:#e0eaf5}
.param-subgroup-header .arrow{transition:transform .15s;font-size:8px;display:inline-block}
.param-subgroup-header.open .arrow{transform:rotate(180deg)}
.param-subgroup-body{display:none;padding:4px 8px 6px;border-left:2px solid rgba(120,180,255,.15);margin-left:6px}
.param-subgroup-body.open{display:block}
.collapsible-body input[type=number],.collapsible-body input[type=text]{background:rgba(0,0,0,.3);border:1px solid rgba(255,255,255,.08);color:#e0eaf5;padding:2px 6px;border-radius:4px;font-size:10px;font-family:'IBM Plex Mono',monospace;width:60px;transition:border-color .2s}
.collapsible-body input[type=number]:focus,.collapsible-body input[type=text]:focus{outline:none;border-color:rgba(120,180,255,.4)}
.collapsible-body input[type=number]:invalid{border-color:rgba(255,122,138,.5)}
.collapsible-body label{color:#8aa3b8;font-size:10px;display:inline-block;min-width:120px}
.collapsible-body div{padding:2px 0}
.prow{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:3px 0}
.prow label{flex:1;min-width:0}
.pctrl{display:flex;align-items:center;gap:4px;flex-shrink:0}
.punit{color:#4d6a7a;font-size:9px;font-family:'IBM Plex Mono',monospace;min-width:26px}
.param-group{margin-bottom:6px;padding-bottom:6px;border-bottom:1px solid rgba(255,255,255,.05)}
.param-group strong{display:block;color:#4d6a7a;font-size:9px;text-transform:uppercase;margin-bottom:2px}
.param-group .tier-label{color:#8aa3b8;font-size:9px;font-weight:700}
.wl-sym{display:flex;align-items:center;justify-content:space-between;padding:2px 0;border-bottom:1px solid rgba(255,255,255,.04);font-family:'IBM Plex Mono',monospace;font-size:10px}
.wl-input-row{display:flex;gap:4px;margin-bottom:4px}
.wl-input-row input{flex:1;background:rgba(0,0,0,.3);border:1px solid rgba(255,255,255,.08);color:#e0eaf5;padding:3px 6px;border-radius:4px;font-size:11px;font-family:'IBM Plex Mono',monospace}
.wl-input-row input:focus{outline:none;border-color:rgba(102,217,160,.3)}
.top-summary{display:flex;flex-direction:column;gap:1px}
.summary-row{display:flex;justify-content:center;align-items:stretch;flex-wrap:wrap}
.summary-cell{flex:1 1 0;min-width:70px;text-align:center;padding:1px 6px;border-right:1px solid rgba(255,255,255,.04)}
.summary-cell:last-child{border-right:none}
.summary-row-primary .summary-cell{padding:2px 10px}
.summary-label{font-size:7px;letter-spacing:0.5px;margin-bottom:0;color:#6a8fa8;font-weight:600}
.summary-value{font-family:'IBM Plex Mono',monospace;font-size:12px;font-weight:700;line-height:1.15}
.summary-row-primary .summary-value{font-size:14px}
.summary-dollars{font-family:'IBM Plex Mono',monospace;font-size:9.5px;font-weight:700;line-height:1.15}
.summary-pct{font-family:'IBM Plex Mono',monospace;font-size:9px;font-weight:700;margin-top:0;line-height:1.15}
.summary-divider{height:1px;background:rgba(255,255,255,.05);margin:1px 16px}
.summary-pct-below{font-family:'IBM Plex Mono',monospace;font-size:9px;font-weight:700;line-height:1.15;margin-top:0}
.metric-inline{display:flex;align-items:baseline;justify-content:center;gap:3px;padding:1px 6px;white-space:nowrap;min-width:0}
.metric-inline .summary-label{margin-bottom:0;font-size:8px}
.metric-inline .summary-value{font-size:11px;line-height:1.15;font-weight:700}
.metric-inline .summary-pct{margin-top:0;margin-left:0;font-size:9px;line-height:1.15;font-weight:700}
@media (max-width:400px){.metric-inline{gap:2px;padding:0 3px}.metric-inline .summary-label{font-size:7px}.metric-inline .summary-value{font-size:10px}.metric-inline .summary-pct{font-size:8px}}

@media (max-width:500px){.summary-cell{flex:1 1 30%;min-width:55px;padding:1px 4px}.summary-row-primary .summary-value{font-size:13px}.summary-value{font-size:11px}.summary-dollars{font-size:9px}.summary-pct{font-size:8px}}
.footer-bar{font-size:9px;color:#4d6a7a;padding:8px 2px 2px;font-family:'IBM Plex Mono',monospace;display:flex;gap:12px;flex-wrap:wrap}
.error{color:#ff8888;padding:6px 10px;background:rgba(42,16,16,.6);margin:8px 0 0;border-radius:10px;font-size:10px;border:1px solid rgba(255,68,68,.15);display:none}
@media (max-width:800px){.settings-grid{grid-template-columns:1fr}.hero-strip{gap:6px!important}.hero-strip span[style*='font-size:9px']{font-size:8px!important}.hero-strip span[style*='font-size:14px']{font-size:12px!important}}
@media (max-width:500px){.stats-row{grid-template-columns:1fr}.card .val{font-size:11px}.holdings-table{font-size:8px;min-width:420px}}

* {
  font-family: 'IBM Plex Mono', monospace !important;
}

</style></head><body><div class="container">
<div class="glass" style="padding:8px 10px;margin-bottom:6px"><div class="top-summary">
<div class="summary-row summary-row-primary">
<div class="summary-cell"><div class="summary-label" style="color:#7fdbff">NET WORTH</div><div class="summary-value" id="heroNet" style="color:#7fdbff">$--</div></div>
<div class="summary-cell"><div class="summary-label" style="color:#66e0c0">CASH</div><div class="summary-value" id="heroCash" style="color:#66e0c0">$--</div></div>
<div class="summary-cell"><div class="summary-label" style="color:#a89bff">HOLDINGS</div><div class="summary-value" id="heroHold" style="color:#a89bff">$--</div></div>
</div>
<div class="summary-divider"></div>
<div class="summary-row summary-row-secondary" id="pnlRow"></div>
<div class="summary-divider"></div>
<div class="summary-row summary-row-tertiary" id="metricsRow"></div>
</div></div>

<div class="split-row" style="margin-bottom:6px">
<div class="split-col"><div class="glass"><div class="sec-head">Top Dips</div><div class="scroll-list" id="dips"></div></div></div>
<div class="split-col"><div class="glass"><div class="sec-head">Trade Log <span class="sec-badge" id="tradeBadge">0</span></div><div class="scroll-list" id="history"></div></div></div>
</div>
<div class="glass" style="padding:10px 12px;margin-bottom:6px">
<div class="sec-head">Holdings <span class="sec-badge" id="holdBadge">0</span></div>
<div class="table-wrap"><table class="holdings-table">
<colgroup><col class="c-sym"><col class="c-cp"><col class="c-val"><col class="c-pnl"><col class="c-trig"><col class="c-sh"></colgroup>
<thead><tr><th>SYM</th><th>COST/PRICE</th><th>VAL</th><th>P&L</th><th>TRIG</th><th>SHR/LOTS</th></tr></thead>
<tbody id="holdings"></tbody></table></div></div>
<div class="glass" style="padding:10px 12px"><div class="settings-grid">
<div class="collapsible"><div class="collapsible-header" id="paramToggle">⚙ Parameters ▼</div><div class="collapsible-body" id="paramBody"><div id="params"></div><button class="btn" id="resetParams" style="margin-top:6px">Reset to Defaults</button></div></div>
<div class="collapsible"><div class="collapsible-header" id="wlToggle">📋 Watchlist ▼</div><div class="collapsible-body" id="wlBody"><div class="wl-input-row"><input type="text" id="wlInput" placeholder="Symbol…"><button class="btn" id="wlAdd">ADD</button></div><div id="watchlist"></div><button class="btn" id="wlReset" style="margin-top:6px">RESET</button></div></div>
</div></div>
<div class="footer-bar"><span id="sid">--</span><span>Trades: <span id="trades">--</span></span></div>
<div style="text-align:center;padding:16px 0 8px"><button class="btn danger" id="resetBtn">RESET ALL</button></div>
<div id="errorMsg" class="error"></div>
<script>
const AUTH_TOKEN="__AUTH_TOKEN__";
function escapeHtml(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(url,body){const post=body!==undefined||!(url==='/api/status'||url==='/api/config');const headers={'X-Auth-Token':AUTH_TOKEN};if(post)headers['Content-Type']='application/json';const resp=await fetch(url,{method:post?'POST':'GET',headers,body:post?JSON.stringify(body||{}):undefined});if(!resp.ok){const text=await resp.text();throw new Error('HTTP '+resp.status+': '+text)}return await resp.json()}
function setCollapsibleState(id,isOpen){localStorage.setItem(id,isOpen?'open':'closed')}
function getCollapsibleState(id,defaultOpen=false){const state=localStorage.getItem(id);if(state==='open')return true;if(state==='closed')return false;return defaultOpen}
function makeCollapsible(headerId,bodyId,storageKey){const header=document.getElementById(headerId);const body=document.getElementById(bodyId);if(!header||!body)return;const isOpen=getCollapsibleState(storageKey,false);if(isOpen)body.classList.add('open');header.onclick=()=>{body.classList.toggle('open');setCollapsibleState(storageKey,body.classList.contains('open'))}}
document.getElementById('resetBtn').onclick=async()=>{if(!confirm('RESET ALL: erase all positions, trade history and drip deposits and start over with fresh cash. Your watchlist and parameters are kept. Sure?'))return;try{await api('/api/reset_all');location.reload()}catch(e){document.getElementById('errorMsg').innerText='Reset failed: '+e.message;document.getElementById('errorMsg').style.display='block'}};
makeCollapsible('paramToggle','paramBody','panel_params');makeCollapsible('wlToggle','wlBody','panel_watchlist');
let paramEditorRendered=false;
async function loadWatchlist(){const d=await api('/api/status');let html='';for(const sym of (d.watchlist||[])){const s=escapeHtml(sym);html+='<div class="wl-sym"><span>'+s+'</span><button class="btn" onclick="removeSym(\''+s+'\')" style="font-size:9px;padding:0 6px">✕</button></div>'}document.getElementById('watchlist').innerHTML=html}
window.removeSym=async(sym)=>{await api('/api/watchlist/remove',{symbol:sym});loadWatchlist()};
document.getElementById('wlAdd').onclick=async()=>{const inp=document.getElementById('wlInput');const sym=inp.value.trim().toUpperCase();if(!sym)return;const res=await api('/api/watchlist/add',{symbol:sym});if(res.status==='invalid_symbol'){alert('Invalid ticker');return}inp.value='';loadWatchlist()};
document.getElementById('wlReset').onclick=async()=>{if(confirm('Reset watchlist?')){await api('/api/watchlist/reset');loadWatchlist()}};
function pr(label, key, value, opts) {
  opts = opts || {};
  const scale = opts.scale || 1;
  const min = opts.min !== undefined ? ' min="'+(opts.min*scale)+'"' : '';
  const max = opts.max !== undefined ? ' max="'+(opts.max*scale)+'"' : '';
  const step = opts.step !== undefined ? ' step="'+(opts.step*scale)+'"' : '';
  const unit = opts.unit ? '<span class="punit">'+opts.unit+'</span>' : '<span class="punit"></span>';
  const shown = (value*scale);
  return '<div class="prow"><label>'+label+'</label><span class="pctrl"><input type="number" inputmode="decimal"'+min+max+step+' value="'+shown+'" data-key="'+key+'" data-scale="'+scale+'" data-min="'+(opts.min!==undefined?opts.min:'')+'" data-max="'+(opts.max!==undefined?opts.max:'')+'" onchange="updateParamSafe(this)" onwheel="this.blur()">'+unit+'</span></div>';
}
function grp(title,key,rows){
  const open=getCollapsibleState('grp_'+key,false);
  return '<div class="param-subgroup">'
    +'<div class="param-subgroup-header'+(open?' open':'')+'" data-grp="'+key+'">'+title+' <span class="arrow">▼</span></div>'
    +'<div class="param-subgroup-body'+(open?' open':'')+'" id="grp-body-'+key+'">'+rows.join('')+'</div></div>';
}
function wireGroups(){
  document.querySelectorAll('.param-subgroup-header').forEach(el=>{
    el.onclick=()=>{
      const k=el.dataset.grp;
      const body=document.getElementById('grp-body-'+k);
      body.classList.toggle('open'); el.classList.toggle('open');
      setCollapsibleState('grp_'+k, body.classList.contains('open'));
    };
  });
}
async function loadParams(){
  if(paramEditorRendered)return;
  const cfg=await api('/api/config'); if(!cfg||!Object.keys(cfg).length)return;
  const c=cfg;
  let html='';
  html+=grp('Trading','trading',[
    pr('max_positions','max_pos',c.max_pos,{min:1,max:1000,step:1,unit:'#'}),
    pr('max_buys','max_buys',c.max_buys,{min:1,max:1000,step:1,unit:'#'}),
    pr('scan_size','scan_size',c.scan_size,{min:1,max:1000,step:1,unit:'#'}),
    pr('min_hold_hours','min_hold_hours',c.min_hold_hours,{min:0,max:8760,step:0.5,unit:'h'}),
    pr('min_trade','min_trade',c.min_trade,{min:0.01,max:1e6,step:0.01,unit:'$'}),
    pr('min_sale','min_sale',c.min_sale,{min:0,max:1e6,step:0.01,unit:'$'}),
    pr('reserve','reserve',c.reserve,{min:0,max:0.9,step:0.01,scale:100,unit:'%'}),
    pr('max_symbol_pct','max_symbol_pct',c.max_symbol_pct,{min:0.01,max:1.0,step:0.01,scale:100,unit:'%'}),
    pr('Drip','drip_rate_per_minute',c.drip_rate_per_minute,{min:0,max:100,step:0.001,unit:'$/m'}),
    pr('Heartbeat','heartbeat_interval',c.heartbeat_interval,{min:5,max:3600,step:1,unit:'s'}),
  ]);
  html+=grp('VIX Levels','vix_lv',[
    pr('Critical >','vix_critical',c.vix_critical,{min:0.1,max:100,step:0.1,unit:'VIX'}),
    pr('High >','vix_high',c.vix_high,{min:0.1,max:100,step:0.1,unit:'VIX'}),
    pr('Elevated >','vix_elevated',c.vix_elevated,{min:0.1,max:100,step:0.1,unit:'VIX'}),
    pr('Moderate >','vix_moderate',c.vix_moderate,{min:0.1,max:100,step:0.1,unit:'VIX'}),
    pr('Default','vix_default',c.vix_default,{min:0,max:100,step:0.1,unit:'VIX'}),
  ]);
  html+=grp('Dip Requirements (%)','dip',[
    pr('CRITICAL','dip_critical',c.dip_critical,{min:0,max:100,step:0.1,unit:'%'}),
    pr('HIGH','dip_high',c.dip_high,{min:0,max:100,step:0.1,unit:'%'}),
    pr('ELEVATED','dip_elevated',c.dip_elevated,{min:0,max:100,step:0.1,unit:'%'}),
    pr('MODERATE','dip_moderate',c.dip_moderate,{min:0,max:100,step:0.1,unit:'%'}),
    pr('LOW','dip_low',c.dip_low,{min:0,max:100,step:0.1,unit:'%'}),
  ]);
  html+=grp('Take Profit (%)','tp',[
    pr('CRITICAL','tp_critical',c.tp_critical,{min:0,max:100,step:0.1,unit:'%'}),
    pr('HIGH','tp_high',c.tp_high,{min:0,max:100,step:0.1,unit:'%'}),
    pr('ELEVATED','tp_elevated',c.tp_elevated,{min:0,max:100,step:0.1,unit:'%'}),
    pr('MODERATE','tp_moderate',c.tp_moderate,{min:0,max:100,step:0.1,unit:'%'}),
    pr('LOW','tp_low',c.tp_low,{min:0,max:100,step:0.1,unit:'%'}),
  ]);
  html+=grp('Position Size (%)','size',[
    pr('CRITICAL','size_critical',c.size_critical,{min:0,max:1,step:0.001,scale:100,unit:'%'}),
    pr('HIGH','size_high',c.size_high,{min:0,max:1,step:0.001,scale:100,unit:'%'}),
    pr('ELEVATED','size_elevated',c.size_elevated,{min:0,max:1,step:0.001,scale:100,unit:'%'}),
    pr('MODERATE','size_moderate',c.size_moderate,{min:0,max:1,step:0.001,scale:100,unit:'%'}),
    pr('LOW','size_low',c.size_low,{min:0,max:1,step:0.001,scale:100,unit:'%'}),
  ]);
  html+=grp('TP Ladder','ladder',[
    pr('T1 Sell %','tp_tier1_pct',c.tp_tier1_pct,{min:0.01,max:1,step:0.01,unit:''}),
    pr('T1 Mult','tp_tier1_multiplier',c.tp_tier1_multiplier,{min:0.01,max:100,step:0.05,unit:'×'}),
    pr('T2 Sell %','tp_tier2_pct',c.tp_tier2_pct,{min:0.01,max:1,step:0.01,unit:''}),
    pr('T2 Mult','tp_tier2_multiplier',c.tp_tier2_multiplier,{min:0.01,max:100,step:0.05,unit:'×'}),
    pr('T3 Sell %','tp_tier3_pct',c.tp_tier3_pct,{min:0.01,max:1,step:0.01,unit:''}),
    pr('T3 Mult','tp_tier3_multiplier',c.tp_tier3_multiplier,{min:0.01,max:100,step:0.05,unit:'×'}),
  ]);
  html+=grp('Buy Gates','gates',[
    pr('Min Volume Ratio','vol_ratio_min',c.vol_ratio_min,{min:0,max:100,step:0.01,unit:'×'}),
    pr('Max RSI','rsi_max_buy',c.rsi_max_buy,{min:0,max:100,step:0.1,unit:''}),
    pr('BB Lower ×','bb_lower_tolerance',c.bb_lower_tolerance,{min:0.9,max:1.5,step:0.01,unit:''}),
    pr('SMA200 Grace ×','sma200_grace_mult',c.sma200_grace_mult,{min:0,max:10,step:0.1,unit:'×'}),
  ]);
  html+=grp('Pyramid','pyramid',[
    pr('Threshold','pyramid_threshold',c.pyramid_threshold,{min:0.1,max:100,step:0.1,unit:'%'}),
    pr('Size factor','pyramid_size',c.pyramid_size,{min:0.01,max:10,step:0.01,unit:''}),
    pr('Max count','max_pyramids',c.max_pyramids,{min:0,max:1000,step:1,unit:'#'}),
  ]);
  html+=grp('Avg Down','build',[
    '<div class="prow"><label>build enabled</label><span class="pctrl"><input type="checkbox" '+(c.build?'checked':'')+' onchange="updateParam(\'build\',this.checked)"><span class="punit"></span></span></div>',
    pr('Trigger','build_trigger_pct',c.build_trigger_pct,{min:0.1,max:100,step:0.1,unit:'%'}),
    pr('Size factor','build_factor',c.build_factor,{min:0.01,max:10,step:0.01,unit:''}),
    pr('Max count','max_builds',c.max_builds,{min:0,max:1000,step:1,unit:'#'}),
  ]);
  html+=grp('Display','display',[
    pr('Dips shown','dips_shown',c.dips_shown,{min:1,max:100,step:1,unit:'#'}),
  ]);
  document.getElementById('params').innerHTML=html;
  wireGroups();
  paramEditorRendered=true;
}
window.updateParamSafe = async function(el) {
  const key = el.dataset.key;
  const scale = parseFloat(el.dataset.scale) || 1;
  const raw = el.value.trim();
  let v = parseFloat(raw);
  if (raw === '' || isNaN(v)) { el.value = el.defaultValue; return; }
  const actual = v / scale;
  const mn = el.dataset.min !== '' ? parseFloat(el.dataset.min) : -Infinity;
  const mx = el.dataset.max !== '' ? parseFloat(el.dataset.max) : Infinity;
  if (actual < mn || actual > mx) { el.value = el.defaultValue; return; }
  try {
    await api('/api/config', {key: key, value: actual});
    el.defaultValue = el.value;
    el.style.borderColor = '#66d9a0';
    setTimeout(() => { el.style.borderColor = ''; }, 700);
  } catch(e) {
    el.value = el.defaultValue;
    el.style.borderColor = '#ff7a8a';
    setTimeout(() => { el.style.borderColor = ''; }, 1500);
    alert('Save failed: ' + e.message);
  }
};
window.updateParam=async(k,v)=>{try{await api('/api/config',{key:k,value:v})}catch(e){alert('Save failed: '+e.message)}};
document.getElementById('resetParams').onclick=async()=>{if(!confirm('Reset all parameters to defaults?'))return;await api('/api/reset_config');location.reload()};
window.manualSell=async(sym)=>{if(!confirm('Sell '+sym+'?'))return;try{const res=await api('/api/sell',{symbol:sym});if(res&&res.success===false){alert(res.message||'Sell failed')}update()}catch(e){alert('Failed to sell '+sym+': '+e.message)}};
function pnlColor(v){if(typeof v!=='number'||isNaN(v))return '#8aa3b8';if(v>0.001)return '#66d9a0';if(v<-0.001)return '#ff7a8a';return '#5cb8ff'}
function interpolateColor(c1, c2, f) {
  const r = Math.round(c1[0] + (c2[0] - c1[0]) * f);
  const g = Math.round(c1[1] + (c2[1] - c1[1]) * f);
  const b = Math.round(c1[2] + (c2[2] - c1[2]) * f);
  return 'rgb(' + r + ',' + g + ',' + b + ')';
}
function getPnlNetWorthColor(val, nw) {
  if (typeof val !== 'number' || isNaN(val) || !nw) return '#8aa3b8';
  const pct = val / nw;
  if (Math.abs(pct) < 0.0001) return '#fef08a';
  const y = [254, 240, 138];
  const g = [74, 222, 128];
  const r = [153, 27, 27];
  let t = 0;
  if (pct > 0) {
    t = Math.pow(Math.min(pct / 0.12, 1), 0.45);
    return interpolateColor(y, g, t);
  } else {
    t = Math.pow(Math.min(Math.abs(pct) / 0.25, 1), 0.45);
    return interpolateColor(y, r, t);
  }
}
function getPctColor(pct) {
  if (typeof pct !== 'number' || isNaN(pct)) return '#8aa3b8';
  if (Math.abs(pct) < 0.01) return '#fef08a';
  const y = [254, 240, 138];
  const g = [74, 222, 128];
  const r = [153, 27, 27];
  if (pct > 0) {
    const t = Math.pow(Math.min(pct / 15, 1), 0.45);
    return interpolateColor(y, g, t);
  } else {
    const t = Math.pow(Math.min(Math.abs(pct) / 30, 1), 0.45);
    return interpolateColor(y, r, t);
  }
}
function getAbsoluteDipColor(dip) {
  if (typeof dip !== 'number' || isNaN(dip)) return '#8aa3b8';
  if (dip <= 0.05) return '#fef08a';
  const y = [254, 240, 138];
  const r = [153, 27, 27];
  const t = Math.pow(Math.min(dip / 25.0, 1), 0.45);
  return interpolateColor(y, r, t);
}
function getColor(value, isPercent, dipReq, tpPct, softScale) {
  softScale = softScale || 1;
  if (typeof value !== 'number' || isNaN(value)) return '#8aa3b8';
  if (Math.abs(value) < 0.001) return '#fef08a';
  let maxMag;
  if (isPercent) {
    maxMag = (value > 0 ? (tpPct || 5) : (dipReq || 5)) * softScale;
  } else {
    maxMag = 30 * softScale;
  }
  const rawT = Math.abs(value) / maxMag;
  const t = Math.pow(Math.min(rawT, 1), 0.45);
  const y = [254, 240, 138];
  const g = [74, 222, 128];
  const r = [153, 27, 27];
  return interpolateColor(y, value > 0 ? g : r, t);
}
function getVixColor(vix){if(typeof vix!=='number')return '#8aa3b8';if(vix<=18){const t=Math.min((vix-10)/8,1);return 'hsl('+(120-t*60)+',100%,'+(50+t*20)+'%)'}const t=Math.min((vix-18)/12,1);return 'hsl('+(60-t*60)+',100%,'+(70-t*20)+'%)'}
function getSizeClass(s){if(s>=8)return 'size-critical';if(s>=6)return 'size-high';if(s>=4)return 'size-elevated';if(s>=2)return 'size-moderate';return 'size-low'}
function fmtVolShort(v){if(v==null)return '';if(v>=1e9)return (v/1e9).toFixed(1)+'B';if(v>=1e6)return (v/1e6).toFixed(1)+'M';if(v>=1e3)return (v/1e3).toFixed(0)+'K';return Math.round(v).toString()}
function renderTrig(arrow, t) {
  if (!t) return '';
  if (t.state === 'normal') return '<span style="color:#8aa3b8">'+arrow+(t.val||0).toFixed(1)+'</span>';
  if (t.state === 'rdy') return '<span style="color:#66d9a0">'+arrow+'RDY</span> <span style="color:#4d9a70">'+(t.val||0).toFixed(1)+'</span>';
  if (t.state === 'blk') return '<span style="color:#ff7a8a">'+arrow+'BLK</span> <span style="color:#a05060">'+(t.val||0).toFixed(1)+'</span>';
  if (t.state === 'max') return '<span style="color:#4d6a7a">'+arrow+'MAX</span>';
  if (t.state === 'full') return '<span style="color:#4d6a7a">'+arrow+'FULL</span>';
  if (t.state === 'off') return '<span style="color:#4d6a7a">'+arrow+'OFF</span>';
  return '';
}
async function update(){try{const d=await api('/api/status');if(!d||typeof d!=='object')return;const pl=d.pl||0;const dipReq=d.dip||5;const tpPct=d.tp||8;const vixColor=getVixColor(d.vix);
const cfg=d.cfg||{};
const volLimit=cfg.vol_ratio_min||1.2;
const rsiLimit=cfg.rsi_max_buy||40;
const bbTol=cfg.bb_lower_tolerance||1.01;

document.getElementById('heroNet').textContent = '$'+parseFloat(d.net).toFixed(2);
document.getElementById('heroCash').textContent = '$'+parseFloat(d.cash).toFixed(2);
document.getElementById('heroHold').textContent = '$'+parseFloat(d.hold).toFixed(2);

const vixArrow = d.vix_delta > 0.01 ? ' <span style="color:#ff7a8a;font-size:9px">▲</span>' : (d.vix_delta < -0.01 ? ' <span style="color:#66d9a0;font-size:9px">▼</span>' : '');
const avgTpStr = d.avg_tp != null ? d.avg_tp.toFixed(2) + '%' : '--';
let dipStr = '--';
let dipGrad = null;
if (d.dip_min != null && d.dip_max != null) {
  dipStr = d.dip_min === d.dip_max ? d.dip_min.toFixed(2)+'%' : d.dip_min.toFixed(2)+'% - '+d.dip_max.toFixed(2)+'%';
  if (d.dip_min !== d.dip_max) {
    dipGrad = 'linear-gradient(90deg,' + getAbsoluteDipColor(d.dip_min) + ',' + getAbsoluteDipColor(d.dip_max) + ')';
  }
}

document.getElementById('pnlRow').innerHTML =
  '<div class="summary-cell"><div class="summary-label">UNREALIZED</div>'
  +'<div class="summary-dollars"><span style="color:'+getPnlNetWorthColor(d.holdings_win, d.net)+'">+$'+d.holdings_win.toFixed(2)+'</span><span style="color:#4d6a7a"> | </span><span style="color:'+getPnlNetWorthColor(-d.holdings_loss, d.net)+'">-$'+d.holdings_loss.toFixed(2)+'</span></div><div class="summary-pct-below" style="color:'+getPctColor(d.unrealized_pct)+'">'+(d.unrealized_pct>=0?'+':'')+d.unrealized_pct.toFixed(2)+'%</div></div>'
  +'<div class="summary-cell"><div class="summary-label">P&L</div>'
  +'<div class="summary-dollars" style="color:'+getPnlNetWorthColor(pl, d.net)+'">'+(pl>=0?'+':'')+'$'+pl.toFixed(2)+'</div><div class="summary-pct-below" style="color:'+getPctColor(d.pl_pct)+'">'+(d.pl_pct>=0?'+':'')+d.pl_pct.toFixed(2)+'%</div></div>'
  +'<div class="summary-cell"><div class="summary-label">REALIZED</div>'
  +'<div class="summary-dollars"><span style="color:'+getPnlNetWorthColor(d.total_win, d.net)+'">+$'+d.total_win.toFixed(2)+'</span><span style="color:#4d6a7a"> | </span><span style="color:'+getPnlNetWorthColor(-d.total_loss, d.net)+'">-$'+d.total_loss.toFixed(2)+'</span></div>'
  +'<div class="summary-pct" style="color:'+getPctColor(d.realized_pct)+'">'+(d.realized_pct>=0?'+':'')+d.realized_pct.toFixed(2)+'%</div></div>';

document.getElementById('metricsRow').innerHTML =
  '<div class="summary-cell metric-inline"><span class="summary-label">VIX</span><span class="summary-value" style="color:'+getVixColor(d.vix)+'">'+d.vix+vixArrow+'</span></div>'
  +'<div class="summary-cell metric-inline"><span class="summary-label">TP</span><span class="summary-value" style="color:#5cb8ff">'+avgTpStr+'</span></div>'
  +'<div class="summary-cell metric-inline"><span class="summary-label">DIP</span><span class="summary-value" style="'+(dipGrad ? 'background:'+dipGrad+';-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:transparent' : 'color:'+getAbsoluteDipColor(d.dip_max))+'">'+dipStr+'</span></div>'
  +'<div class="summary-cell metric-inline"><span class="summary-label">SIZE</span><span class="summary-value" style="color:#a89bff">'+d.size+'%</span><span class="summary-pct" style="color:#66e0c0;margin-top:0">$'+d.true_pos_size.toFixed(2)+'</span></div>';

document.getElementById('trades').innerHTML=d.total_trades||0;
document.getElementById('sid').innerHTML=d.session_id||'--';
let dipsHtml='';
for(const b of (d.buys||[])){
    const modeLetter = b.vol_mode==='pace'?'P':(b.vol_mode==='yesterday'?'Y':(b.vol_mode==='close'?'C':'?'));
    const vRat = (b.vol||1).toFixed(2);
    const todayVolTxt = b.vol_today ? ' ('+fmtVolShort(b.vol_today)+')' : '';
    const heldMark = b.held ? '<span class="held-mark" title="Already held">✓</span>' : '';
    let costStr = '';
    if (b.held && b.avg_cost != null) {
        costStr = '<span style="font-size:7.5px;color:#6a8fa8;font-weight:500">@$'+b.avg_cost.toFixed(2)+'</span>';
    }
    const symRow = '<span style="display:flex;align-items:center;gap:2px">'+escapeHtml(b.sym)+heldMark+'</span>';
    
    let statusBadge = '';
    if (b.status === 'ready') statusBadge = '<span style="color:#66d9a0;font-weight:700">READY</span> ';
    else if (b.status === 'blocked') statusBadge = '<span style="color:#ff7a8a;font-weight:700">BLOCKED</span> ';
    else if (b.status === 'full') statusBadge = '<span style="color:#8cb4ff;font-weight:700">FULL</span> ';
    else if (b.status === 'cooldown') statusBadge = '<span style="color:#a89bff;font-weight:700">COOLDOWN</span> ';
    
    const volOk = (b.vol || 1) >= volLimit;
    const rsiOk = (b.rsi || 50) <= rsiLimit;
    const bbOk = b.bb_lower != null && b.price <= (b.bb_lower * bbTol);
    
    const volColor = volOk ? '#66d9a0' : '#ff7a8a';
    let rsiColor;
    if (rsiOk) rsiColor = '#66d9a0';
    else if (bbOk) rsiColor = '#ffb347';
    else rsiColor = '#ff7a8a';
    let bbColor;
    if (bbOk) bbColor = '#66d9a0';
    else if (rsiOk) bbColor = '#ffb347';
    else bbColor = '#ff7a8a';
    
    const s200Ok = b.sma200 != null && b.price > b.sma200;
    const pxColor = s200Ok ? '' : 'color:#ff7a8a;';
    const pxStr2 = (typeof b.price==='number') ? '<span style="'+pxColor+'">$'+b.price.toFixed(2)+'</span>' : '';
    const thStr2 = (typeof b.threshold_price==='number') ? ' TH:$'+b.threshold_price.toFixed(2) : '';
    
    const rsiStr = '<span style="color:'+rsiColor+'">RSI:'+(b.rsi||50)+'</span>';
    const volStr = '<span style="color:'+volColor+'">V:'+modeLetter+vRat+'x'+todayVolTxt+'</span>';
    const bbStr2 = b.bb_lower ? ' <span style="color:'+bbColor+'">BB:$'+b.bb_lower+'</span>' : '';
    
    const dipColor = getAbsoluteDipColor(b.dip);
    
    dipsHtml+='<div class="dip-row"><span class="dip-sym" style="display:flex;flex-direction:column;justify-content:center;line-height:1.2">'+symRow+costStr+'</span><span class="dip-pct" style="color:'+dipColor+'">▼'+b.dip+'%</span><span class="dip-price" style="font-size:9px;display:flex;flex-direction:column;align-items:flex-end;line-height:1.3"><span>'+statusBadge+pxStr2+thStr2+'</span><span>'+rsiStr+' '+bbStr2+'</span><span>'+volStr+'</span></span></div>';
}
document.getElementById('dips').innerHTML=dipsHtml||'<div style="padding:6px;color:#4d6a7a;font-size:12px">No buyable dips</div>';
let histHtml='';const SELL_TYPES=['TP1','TP2','TP3','MANUAL'];
for(const h of (d.trade_history||[]).slice().reverse()){const hType=escapeHtml(h.type||'');const hSym=escapeHtml(h.symbol||'');const tierInfo=h.tier?' <span class="h-tier">'+escapeHtml(h.tier)+'</span>':'';let priceInfo='';if(h.entry&&h.exit){priceInfo='<span class="h-price">@'+h.exit+'</span>'}else if(h.entry){priceInfo='<span class="h-price">@'+h.entry+'</span>'}let amountsHtml='';let typeColorStyle='';
if(SELL_TYPES.includes(h.type)&&typeof h.amount==='number'){const pnl=typeof h.pnl==='number'?h.pnl:0;const pnlColorV=getColor(pnl,false,dipReq,tpPct);let pnlPctV=typeof h.pnl_pct==='number'?h.pnl_pct:((h.entry>0&&h.exit)?(h.exit/h.entry-1)*100:null);const pnlStr=(pnl>=0?'+$':'-$')+Math.abs(pnl).toFixed(2)+(pnlPctV!==null?' ('+(pnlPctV>=0?'+':'')+pnlPctV.toFixed(1)+'%)':'');amountsHtml='<div class="h-amounts"><span class="h-sale">$'+h.amount.toFixed(2)+'</span><span class="h-profit" style="color:'+pnlColorV+'">'+pnlStr+'</span></div>';typeColorStyle='style="color:'+pnlColorV+';border-color:'+pnlColorV+'44"'}
else if(typeof h.amount==='number'){amountsHtml='<div class="h-amounts"><span class="h-sale">$'+h.amount.toFixed(2)+'</span></div>'}
else{amountsHtml='<div class="h-amounts"><span class="h-sale" style="color:#4d6a7a">--</span></div>'}
histHtml+='<div class="history-row"><div class="h-info"><span class="h-type '+hType+'" '+typeColorStyle+'>'+hType+'</span><strong>'+hSym+'</strong>'+priceInfo+tierInfo+'<span style="color:#4d6a7a;font-size:8px">'+escapeHtml((h.date||'').slice(5,16))+'</span></div>'+amountsHtml+'</div>'}
document.getElementById('tradeBadge').innerHTML=(d.trade_history||[]).length;
document.getElementById('history').innerHTML=histHtml||'<div style="padding:6px;color:#4d6a7a;font-size:12px">No trades yet</div>';
document.getElementById('holdBadge').innerHTML=d.pos||0;
let rows='';
for(const h of (d.holdings||[])){
    const sym=escapeHtml(h.sym);
    const pnlDollars=h.pnl_dollars||0;
    const pnlPct=h.pnl||0;
    const symClass=pnlPct>=0?'sym-pos':'sym-neg';
    const costColor=getColor(pnlPct,true,dipReq,tpPct,2);
    const valColor=getColor(pnlDollars,false,dipReq,tpPct,2);
    const pctColor=getColor(pnlPct,true,dipReq,tpPct);
    const dollarColor=getColor(pnlDollars,false,dipReq,tpPct);
    const pctDisp = (pnlPct>=0?'+':'')+pnlPct.toFixed(1)+'%';
    const dollarDisp = (pnlDollars>=0?'+$':'-$')+Math.abs(Math.round(pnlDollars));
    const trigHtml = renderTrig('↑', h.trig_up) + ' ' + renderTrig('↓', h.trig_dn);
    rows+='<tr class="'+(pnlPct>=0?'row-pos':'row-neg')+(h.stale?' row-stale':'')+'"><td class="'+symClass+'" style="cursor:pointer" onclick="toggleLots(\''+sym+'\')">'+sym+' <span style="color:#4d6a7a;font-size:8px">▼</span></td><td style="font-family:\'IBM Plex Mono\',monospace;white-space:nowrap"><span style="color:'+costColor+'">$'+h.entry+'</span><span style="color:#4d6a7a"> / </span><span style="color:'+valColor+'">$'+h.cur+'</span></td><td style="color:'+valColor+'">$'+h.val+'</td><td style="font-size:9px;font-family:\'IBM Plex Mono\',monospace;white-space:nowrap"><span style="color:'+pctColor+'">'+pctDisp+'</span><span style="color:#4d6a7a"> · </span><span style="color:'+dollarColor+'">'+dollarDisp+'</span></td><td style="font-size:9px;font-family:\'IBM Plex Mono\',monospace;white-space:nowrap">'+trigHtml+'</td><td style="color:#8aa3b8">'+h.shares+' <span style="color:#4d6a7a">/ </span>'+h.lots_detail.length+'</td></tr>';
    
    const tpFired = h.tier_status || 0;
    let tpDisp = tpFired >= 3 ? 'TP 3/3 ✓' : ('TP ' + tpFired + '/3');
    if (h.next_tp) {
        const nt = h.next_tp;
        const ntStr = nt.rdy ? '<span style="color:#66d9a0">RDY</span>' : '<span style="color:#8cb4ff">+'+nt.dist.toFixed(1)+'%</span>';
        const roiStr = '<span style="color:#a89bff">(' + nt.roi_pct.toFixed(1) + '%)</span>';
        const valStr = '<span style="color:#4d6a7a">($'+nt.sell_value.toFixed(2)+' / </span><span style="color:#66d9a0">+$'+nt.profit.toFixed(2)+'</span><span style="color:#4d6a7a">)</span>';
        tpDisp += ' · ' + nt.label + ' ' + ntStr + ' ' + roiStr + ' ' + valStr;
    }

    const pnlNow = h.pnl_dollars || 0;
    const pnlNowStr = (pnlNow >= 0 ? '+$' : '-$') + Math.abs(pnlNow).toFixed(2);
    const pnlNowColor = pnlColor(pnlNow);
    const sellNowHtml = '<span style="color:#8aa3b8;font-size:7.5px;margin-right:4px;white-space:nowrap">Now: <span style="color:'+pnlNowColor+';font-size:9px;font-weight:700">'+pnlNowStr+'</span></span>';
    const btnHtml = '<button class="btn danger" style="font-size:8px;padding:1px 8px" onclick="manualSell(\''+sym+'\')">SELL</button>';
    const rightSideHtml = '<div style="display:flex;align-items:center;gap:4px;flex-shrink:0">' + sellNowHtml + btnHtml + '</div>';

    rows+='<tr id="lots-'+sym+'" style="display:none"><td colspan="6"><div class="lot-detail"><div class="lot-tp" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:nowrap;gap:6px;overflow:hidden"><span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1">'+tpDisp+'</span>'+rightSideHtml+'</div>';
    
    for(const lot of h.lots_detail){
        let lotColor='#4d6a7a';
        if(lot.type==='PYRAMID'){lotColor=getColor(Math.min(lot.cost||10,30),false,dipReq,tpPct,2)}
        else if(lot.type==='BUILD'){lotColor=getColor(-Math.min(lot.cost||10,30),false,dipReq,tpPct,2)}
        else if(lot.type==='BASE'){lotColor=getColor(0,false,dipReq,tpPct,2)}
        
        const lotPctColor = getColor(lot.pnl_pct, true, dipReq, tpPct);
        const lotDolColor = getColor(lot.pnl_dollars, false, dipReq, tpPct);
        const lotPctStr = (lot.pnl_pct>=0?'+':'')+lot.pnl_pct.toFixed(1)+'%';
        const lotDolStr = (lot.pnl_dollars>=0?'+$':'-$')+Math.abs(Math.round(lot.pnl_dollars));
        
        rows+='<div class="lot-row"><span class="lot-type" style="color:'+lotColor+';border-color:'+lotColor+'44">'+escapeHtml(lot.type)+'</span><span>@$'+lot.price+'</span><span style="color:#4d6a7a">'+lot.shares+' sh</span><span style="color:'+lotColor+'">$'+lot.cost+'</span><span class="lot-date">'+escapeHtml(lot.date)+'</span><span class="lot-pnl"><span style="color:'+lotPctColor+'">'+lotPctStr+'</span><span style="color:#4d6a7a"> · </span><span style="color:'+lotDolColor+'">'+lotDolStr+'</span></span></div>';
    }
    rows+='</div></td></tr>';
}
document.getElementById('holdings').innerHTML=rows||'<tr><td colspan="6" style="padding:8px;color:#4d6a7a;text-align:center;font-size:12px">No open positions</td></tr>';
for(const h of (d.holdings||[])){const saved=localStorage.getItem('lot_open_'+h.sym);if(saved==='open'){const el=document.getElementById('lots-'+h.sym);if(el)el.style.display='table-row'}}
document.getElementById('errorMsg').style.display='none';
}catch(e){document.getElementById('errorMsg').innerText='Update error: '+e.message;document.getElementById('errorMsg').style.display='block'}}
window.toggleLots=function(sym){const el=document.getElementById('lots-'+sym);if(!el)return;const isOpen=el.style.display!=='none';if(isOpen){el.style.display='none';localStorage.setItem('lot_open_'+sym,'closed')}else{el.style.display='table-row';localStorage.setItem('lot_open_'+sym,'open')}};
loadWatchlist();loadParams();setInterval(update,5000);update();

</script>
</body></html>"""


class BotHTTPHandler(BaseHTTPRequestHandler):
    bot = None
    allow_local_bypass = True

    def _authorized(self):
        supplied = self.headers.get('X-Auth-Token', '')
        return secrets.compare_digest(supplied, self.bot.auth_token)

    def _client_is_local(self):
        if not self.allow_local_bypass: return False
        try: addr = self.client_address[0]
        except Exception: return False
        return addr in ('127.0.0.1', '::1', 'localhost')

    def _reject_unauthorized(self):
        self.send_response(401)
        self.send_header('Content-type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"error":"unauthorized"}')

    def _send_json(self, obj, status=200):
        self.send_response(status)
        self.send_header('Content-type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(json.dumps(_sanitize_json(obj), default=lambda o: float(o) if hasattr(o, '__float__') else str(o)).encode())

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == '/':
                params = parse_qs(parsed.query)
                supplied = params.get('token', [''])[0]
                authorized = (self._client_is_local() or self._authorized() or (supplied and secrets.compare_digest(supplied, self.bot.auth_token)))
                if not authorized:
                    self.send_response(401)
                    self.send_header('Content-type', 'text/plain')
                    self.end_headers()
                    self.wfile.write(b'Unauthorized. Append ?token=YOUR_TOKEN (see auth_token.txt).')
                    return
                self.send_response(200)
                self.send_header('Content-type', 'text/html')
                self.send_header('Cache-Control', 'no-store, no-cache')
                self.end_headers()
                self.wfile.write(HTML.replace('__AUTH_TOKEN__', self.bot.auth_token).encode())
            elif parsed.path == '/api/status':
                if not (self._client_is_local() or self._authorized()): return self._reject_unauthorized()
                self._send_json(self.bot.get_status())
            elif parsed.path == '/api/config':
                if not (self._client_is_local() or self._authorized()): return self._reject_unauthorized()
                with self.bot.cfg_lock: self._send_json(dict(self.bot.cfg))
            else:
                self.send_response(404); self.end_headers()
        except Exception as e:
            self.bot.logger.error(f"GET error: {e}\n{traceback.format_exc()}")
            try: self._send_json({'error': str(e)}, status=500)
            except Exception: pass

    def do_POST(self):
        try:
            if not (self._client_is_local() or self._authorized()): return self._reject_unauthorized()
            length = int(self.headers.get('Content-Length', 0) or 0)
            raw = self.rfile.read(length) if length > 0 else b''
            try: data = json.loads(raw) if raw else {}
            except json.JSONDecodeError: return self._send_json({'error': 'invalid json'}, status=400)
            path = self.path
            if path == '/api/reset_all':
                self.bot.reset_all(); self._send_json({'status': 'ok'})
            elif path == '/api/sell':
                sym = str(data.get('symbol', '')).upper().strip()
                if not sym: return self._send_json({'error': 'symbol required'}, status=400)
                success, msg = self.bot.manual_sell(sym)
                self._send_json({'success': success, 'message': msg})
            elif path == '/api/watchlist/add':
                sym = str(data.get('symbol', '')).upper().strip()
                ok = bool(sym) and self.bot.add_to_watchlist(sym)
                self._send_json({'status': 'ok' if ok else 'invalid_symbol'})
            elif path == '/api/watchlist/remove':
                sym = str(data.get('symbol', '')).upper().strip()
                if sym: self.bot.remove_from_watchlist(sym)
                self._send_json({'status': 'ok'})
            elif path == '/api/watchlist/reset':
                self.bot.reset_watchlist(); self._send_json({'status': 'ok'})
            elif path == '/api/config':
                key = data.get('key')
                if key not in self.bot.cfg:
                    return self._send_json({'error': 'unknown key'}, status=400)
                default = DEFAULT_CFG.get(key)
                val = data.get('value')
                if isinstance(default, bool):
                    if not isinstance(val, bool):
                        return self._send_json({'error': 'boolean required'}, status=400)
                    with self.bot.cfg_lock:
                        self.bot.cfg[key] = val
                    self.bot.save_config()
                    return self._send_json({'status': 'ok'})
                if key in CONFIG_CLAMPS:
                    kind, lo, hi = CONFIG_CLAMPS[key]
                    try:
                        if kind == 'i':
                            v = int(float(val))
                        else:
                            v = float(val)
                    except (TypeError, ValueError):
                        return self._send_json({'error': 'invalid value'}, status=400)
                    if not _finite(v):
                        return self._send_json({'error': 'non-finite value'}, status=400)
                    if v < lo or v > hi:
                        return self._send_json({'error': f'out of range [{lo}, {hi}]'}, status=400)
                    if key.startswith('vix_') and key != 'vix_default':
                        proposed = dict(self.bot.cfg); proposed[key] = v
                        b = [proposed['vix_critical'], proposed['vix_high'],
                             proposed['vix_elevated'], proposed['vix_moderate']]
                        if not (b[0] > b[1] > b[2] > b[3] > 0):
                            return self._send_json({'error': 'vix_* must satisfy critical > high > elevated > moderate > 0'}, status=400)
                    with self.bot.cfg_lock:
                        self.bot.cfg[key] = v
                    self.bot.save_config()
                    return self._send_json({'status': 'ok'})
                try:
                    if isinstance(default, int):
                        val = int(val)
                    elif isinstance(default, float):
                        val = float(val)
                    elif isinstance(default, str):
                        val = str(val)
                except (TypeError, ValueError):
                    return self._send_json({'error': 'invalid value'}, status=400)
                with self.bot.cfg_lock:
                    self.bot.cfg[key] = val
                self.bot.save_config()
                self._send_json({'status': 'ok'})
            elif path == '/api/reset_config':
                with self.bot.cfg_lock:
                    self.bot.cfg.clear()
                    self.bot.cfg.update(DEFAULT_CFG)
                self.bot.save_config(); self._send_json({'status': 'ok'})
            else:
                self.send_response(404); self.end_headers()
        except Exception as e:
            self.bot.logger.error(f"POST error: {e}\n{traceback.format_exc()}")
            try: self._send_json({'error': str(e)}, status=500)
            except Exception: pass

    def log_message(self, format, *args):
        pass


def main():
    bot = DipBot()
    BotHTTPHandler.bot = bot
    threading.Thread(target=bot.trading_loop, daemon=True).start()
    threading.Thread(target=bot.auto_save, daemon=True).start()
    threading.Thread(target=bot.heartbeat, daemon=True).start()
    host = os.environ.get('DIPBOT_HOST', '127.0.0.1')
    port = int(os.environ.get('DIPBOT_PORT', '8888'))
    BotHTTPHandler.allow_local_bypass = host in ('127.0.0.1', 'localhost', '::1')
    server = ThreadingHTTPServer((host, port), BotHTTPHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    open_host = host if host != "0.0.0.0" else "localhost"
    dashboard_url = f'http://{open_host}:{port}/'
    dashboard_url_with_token = f'http://{open_host}:{port}/?token={bot.auth_token}'
    bot.logger.info("=" * 50)
    bot.logger.info("   dip-bot - ROBUST MEAN REVERSION")
    if BotHTTPHandler.allow_local_bypass:
        bot.logger.info(f"   Dashboard: {dashboard_url}  (no token needed)")
    else:
        bot.logger.info(f"   Dashboard: {dashboard_url_with_token}")
    bot.logger.info(f"   Auth token: {bot.auth_token}")
    bot.logger.info(f"   Cash drip: ${bot.cfg.get('drip_rate_per_minute', 0.01):.3f}/min")
    if bot.price_stream:
        bot.logger.info(f"   WebSocket: ON ({len(bot.price_stream.symbols)} symbols)")
    else:
        bot.logger.info("   WebSocket: OFF (yfinance only)")
    bot.logger.info("=" * 50)
    url_to_open = dashboard_url if BotHTTPHandler.allow_local_bypass else dashboard_url_with_token
    _opened = False
    for _cmd in ('xdg-open', 'open', 'sensible-browser'):
        if shutil.which(_cmd):
            try:
                subprocess.Popen([_cmd, url_to_open], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
                _opened = True
                break
            except Exception: pass
    if not _opened:
        try: webbrowser.open(url_to_open)
        except Exception: pass
    def shutdown(signum, frame):
        bot.shutdown()
        try: server.shutdown()
        except Exception: pass
        sys.exit(0)
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    while bot.running: time.sleep(1)


if __name__ == '__main__':
    main()
