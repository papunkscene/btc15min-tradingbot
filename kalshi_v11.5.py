#!/usr/bin/env python3
"""
═══════════════════════════════════════════════════════════════
KALSHI BOT v11.4 — RSA SIGNATURE + ORDER FIXES
═══════════════════════════════════════════════════════════════

v11.4 CRITICAL FIXES (April 9, 2026):
✅ FIXED: RSA signature now includes request body (was root cause of all 400s)
✅ FIXED: POST uses data=json.dumps() not json= (prevents header conflicts)
✅ FIXED: client_order_id uses uuid4 (eliminates duplicate ID collisions)
✅ FIXED: Full 400 error body now logged for future debugging

v11.3 CRITICAL FIXES (April 8, 2026):
✅ Fixed 404 errors - refresh ticker before each order
✅ Fixed get_prices() fallback - no longer uses wrong market
✅ Validates market is still open before placing orders

v11.2 Features (still included):
✅ Fixed order spam bug (18 orders in 18 seconds)
✅ Added 5-second rate limiting between order attempts
✅ Position guard - can't enter if already holding
✅ Interactive Telegram buttons at 85¢ profit
✅ Telegram callback polling (background thread)
✅ Position ID system for per-trade button tracking

v11.0 Features:
1. HIGH WATER MARK STOP LOSS
   - Tracks portfolio peak
   - Stops trading at 20% drawdown from peak
   - Locks in gains as you profit

2. DYNAMIC PER-TRADE STOP LOSS
   - Minutes 0-5: Stop at -20% from entry (avoid noise)
   - Minutes 5+: Stop at -15% OR 50¢ barrier (tighter)
   - Cuts losses at $1-2 instead of $7+ losses

3. WIDER TAKE PROFIT
   - TP at 90¢ instead of 85¢
   - Captures $6-7 wins instead of $3-4

4. IMPROVED RISK/REWARD
   - v8.1: Risk $7 to make $4 (1.75:1 against you)
   - v11.0: Risk $1.50 to make $6 (1:4 in your favor)
   - Only need 20% win rate to break even (vs 64%)

5. 24/7 TRADING ENABLED
   - Proper stops allow safe continuous trading
   - Still respects volatility-based filters
   - High water mark protects from catastrophic loss

═══════════════════════════════════════════════════════════════
"""

import os
import sys
import time
import json
import uuid
import logging
import sqlite3
import argparse
import requests
import threading
import base64
from datetime import datetime, timezone
from collections import deque
from typing import Optional

# Crypto imports (optional)
HAS_CRYPTO = False
try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding as apad
    from cryptography.hazmat.backends import default_backend
    HAS_CRYPTO = True
except ImportError:
    pass

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
log = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════
#  CONFIG
# ══════════════════════════════════════════════════════════════

DEFAULT_CONFIG = {
    # Entry filters
    "use_early_momentum":   True,   # v7 style early entries
    "early_min_move":       30,     # $30+ BTC move for early entry
    "use_distance":         True,   # v8 style distance entries
    "min_distance_usd":     75,     # $75+ distance from target
    "min_entry_token":      0.35,   # skip if token < 35c (too risky)
    "max_entry_token":      0.65,   # skip if token > 65c (too expensive)
    "entry_start_min":      5,      # distance entry window starts
    "entry_stop_min":       12,     # no new entries after min 12

    # Conviction lock (v8.1 feature — keep it)
    "use_conviction_lock":  True,   # lock position if high conviction
    "conviction_bias":      0.60,   # 60%+ token price = lock
    "conviction_min":       3.0,    # check conviction at minute 3+
    "conviction_hold_to":   14.5,   # hold conviction trades to min 14.5

    # v11.0: Dynamic stop loss
    "use_dynamic_stop":     True,   # enable per-trade stop loss
    "early_stop_pct":       0.20,   # -20% stop in first 5 minutes
    "late_stop_pct":        0.15,   # -15% stop after minute 5
    "stop_floor_price":     0.50,   # never let stop go below 50¢

    # Take profit / exits
    "alert_token_price":    0.85,   # v11.3: send Telegram decision at 85¢
    "tp_token_price":       0.90,   # TP at 90¢ (was 85¢)
    "reentry_pullback":     0.08,   # re-enter if token drops 8c from TP
    "hard_cut_min":         12,     # hard cut at minute 12 (T-3min)
    "force_close_min":      14,     # force close at minute 14

    # Order execution
    "use_limit_orders":     True,   # maker orders ($0 fee)
    "limit_buy_offset":     0,      # bid offset in cents
    "fill_timeout_sec":     25,     # wait 25s for fill, then cancel
    "sell_at_ask":          True,   # sell at ask (maker)

    # Bet sizing
    "bet_usd":              5.00,   # fallback if dynamic fails
    "risk_pct":             0.05,   # 5% of balance per trade
    "min_bet_usd":          1.00,   # smallest allowed bet
    "max_bet_usd":          50.00,  # hard cap per trade
    "use_dynamic_sizing":   True,   # scale bets with balance
    "max_trades_per_window": 4,     # max round trips

    # v11.0: High water mark protection
    "use_high_water_mark":  True,   # enable portfolio peak tracking
    "drawdown_stop_pct":    0.20,   # stop at 20% from peak

    # Trading hours: 24/7 with proper stops
    "trade_24_7":           True,   # enable continuous trading

    # Timing
    "window_delay_sec":     30,     # wait 30s after boundary
}


def load_config() -> dict:
    cfg = DEFAULT_CONFIG.copy()
    if os.path.exists("config_v11.json"):
        with open("config_v11.json") as f:
            cfg.update(json.load(f))
        log.info("[CONFIG] Loaded config_v11.json")
    elif os.path.exists("config_v11.3.json"):
        with open("config_v11.3.json") as f:
            cfg.update(json.load(f))
        log.info("[CONFIG] Loaded config_v11.3.json (legacy)")
    return cfg


# ══════════════════════════════════════════════════════════════
#  HIGH WATER MARK TRACKER
# ══════════════════════════════════════════════════════════════

class HighWaterMark:
    """Track portfolio peak and enforce drawdown stop."""

    def __init__(self, initial_balance: float, enabled: bool = True,
                 drawdown_pct: float = 0.20):
        self.enabled = enabled
        self.drawdown_pct = drawdown_pct
        self.file = "high_water_mark_v11.3.txt"

        if os.path.exists(self.file):
            try:
                self.peak = float(open(self.file).read().strip())
                log.info(f"[HWM] Loaded previous peak: ${self.peak:.2f}")
            except Exception:
                self.peak = initial_balance
        else:
            self.peak = initial_balance
            self._save()

        self.stop_threshold = self.peak * (1 - drawdown_pct)
        log.info(f"[HWM] Peak: ${self.peak:.2f} | "
                 f"Stop: ${self.stop_threshold:.2f} "
                 f"({drawdown_pct*100:.0f}% drawdown)")

    def update(self, current_balance: float) -> bool:
        """Update HWM if new peak. Returns True if drawdown stop hit."""
        if not self.enabled:
            return False

        if current_balance > self.peak:
            old_peak = self.peak
            self.peak = current_balance
            self.stop_threshold = self.peak * (1 - self.drawdown_pct)
            self._save()
            log.info(f"[HWM] NEW PEAK! ${old_peak:.2f} -> ${self.peak:.2f} | "
                     f"New stop: ${self.stop_threshold:.2f}")
            return False

        if current_balance <= self.stop_threshold:
            drawdown = (self.peak - current_balance) / self.peak * 100
            log.error(f"[HWM] DRAWDOWN STOP HIT!")
            log.error(f"  Peak: ${self.peak:.2f}")
            log.error(f"  Current: ${current_balance:.2f}")
            log.error(f"  Drawdown: {drawdown:.1f}%")
            log.error(f"  BOT STOPPED — Manual restart required")
            return True

        drawdown = (self.peak - current_balance) / self.peak * 100
        if drawdown > 5:
            log.info(f"[HWM] Down {drawdown:.1f}% from peak "
                     f"(${current_balance:.2f} vs ${self.peak:.2f})")
        return False

    def _save(self):
        with open(self.file, 'w') as f:
            f.write(f"{self.peak:.2f}")

    def reset(self, new_balance: float):
        self.peak = new_balance
        self.stop_threshold = self.peak * (1 - self.drawdown_pct)
        self._save()
        log.info(f"[HWM] RESET to ${self.peak:.2f}")


# ══════════════════════════════════════════════════════════════
#  DYNAMIC POSITION SIZING
# ══════════════════════════════════════════════════════════════

def get_dynamic_bet(kalshi_client, cfg: dict) -> float:
    """Scale bet size with current portfolio balance."""
    if not cfg.get("use_dynamic_sizing", True):
        return cfg["bet_usd"]

    balance = kalshi_client.get_balance()
    if balance <= 0:
        return cfg["min_bet_usd"]

    raw_bet = balance * cfg["risk_pct"]
    bet = round(max(cfg["min_bet_usd"], min(raw_bet, cfg["max_bet_usd"])), 2)
    log.info(f"[SIZING] Balance: ${balance:.2f} | "
             f"{cfg['risk_pct']*100:.0f}% = ${raw_bet:.2f} | "
             f"Bet: ${bet:.2f}")
    return bet


# ══════════════════════════════════════════════════════════════
#  PRICE ENGINE
# ══════════════════════════════════════════════════════════════

class PriceEngine:
    SOURCES = [
        {"name": "Coinbase",
         "url": "https://api.coinbase.com/v2/prices/BTC-USD/spot",
         "parse": lambda d: float(d["data"]["amount"])},
        {"name": "Kraken",
         "url": "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
         "parse": lambda d: float(d["result"]["XXBTZUSD"]["c"][0])},
    ]

    def __init__(self):
        self.price = None
        self.source = "none"
        self.history = deque(maxlen=3000)
        self._lock = threading.Lock()

    def start(self) -> bool:
        threading.Thread(target=self._poll, daemon=True).start()
        for _ in range(100):
            if self.price:
                log.info(f"[PRICE] {self.source} — BTC ${self.price:,.2f}")
                return True
            time.sleep(0.1)
        log.error("[PRICE] No source available")
        return False

    def _poll(self):
        while True:
            for src in self.SOURCES:
                try:
                    r = requests.get(src["url"], timeout=5,
                                     headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code == 200:
                        p = src["parse"](r.json())
                        with self._lock:
                            self.price = p
                            self.source = src["name"]
                            self.history.append({"t": time.time(), "p": p})
                        break
                except Exception:
                    continue
            time.sleep(2)

    def get(self) -> Optional[float]:
        return self.price

    def get_volatility(self, minutes: int = 15) -> float:
        cutoff = time.time() - (minutes * 60)
        with self._lock:
            prices = [x["p"] for x in self.history if x["t"] >= cutoff]
        if len(prices) < 2:
            return 0
        return max(prices) - min(prices)


# ══════════════════════════════════════════════════════════════
#  KALSHI CLIENT
# ══════════════════════════════════════════════════════════════

class KalshiClient:
    BASE = "https://api.elections.kalshi.com/trade-api/v2"

    def __init__(self, simulate: bool = True):
        self.simulate = simulate
        self.api_key = os.getenv("KALSHI_API_KEY", "")
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.private_key = self._load_key()
        self.use_rsa = self.private_key is not None

        # v11.3: Rate limiting — prevent order spam
        self.last_order_time = 0
        self.min_order_gap = 5.0  # seconds

        if self.use_rsa:
            log.info("[AUTH] RSA key loaded")
        elif self.api_key:
            log.info("[AUTH] API key only (no RSA)")
        else:
            log.warning("[AUTH] No credentials found")

    def _load_key(self):
        if not HAS_CRYPTO:
            return None
        key_file = os.getenv("KALSHI_KEY_FILE", "kalshi_key.pem")
        if os.path.exists(key_file):
            try:
                with open(key_file, "rb") as f:
                    key = serialization.load_pem_private_key(
                        f.read(), password=None, backend=default_backend())
                return key
            except Exception as e:
                log.warning(f"[AUTH] Key load failed: {e}")
        return None

    def _sign(self, method: str, path: str, body: str = "") -> dict:
        """
        v11.4 FIX: Sign includes body for POST requests.
        Kalshi requires: timestamp + METHOD + path + body
        Previous versions only signed: timestamp + METHOD + path (missing body!)
        This was the root cause of all 400 errors on order placement.
        """
        ts = str(int(time.time() * 1000))
        sign_path = path if path.startswith("/trade-api/v2") else f"/trade-api/v2{path}"
        # Include body in signature string (empty string for GET/DELETE)
        msg = (ts + method.upper() + sign_path + body).encode()
        sig = self.private_key.sign(
            msg,
            apad.PSS(mgf=apad.MGF1(hashes.SHA256()),
                     salt_length=apad.PSS.MAX_LENGTH),
            hashes.SHA256()
        )
        return {
            "KALSHI-ACCESS-KEY": self.api_key,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _get(self, path, params=None):
        url = self.BASE + path
        try:
            hdrs = self._sign("GET", path, "") if self.use_rsa else {}
            return self.session.get(url, headers=hdrs, params=params, timeout=10)
        except Exception as e:
            log.debug(f"GET {path}: {e}")
            return None

    def _post(self, path, body):
        """
        v11.4 FIX: Use data=json.dumps(body) not json=body.
        - Controls exact bytes sent (no surprises from requests library)
        - Body string passed to _sign() so signature covers the body
        - Avoids duplicate Content-Type header conflicts
        """
        url = self.BASE + path
        try:
            body_str = json.dumps(body, separators=(',', ':'))
            hdrs = self._sign("POST", path, body_str) if self.use_rsa else {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            r = self.session.post(url, headers=hdrs, data=body_str, timeout=10)
            log.info(f"[API POST] {path} -> {r.status_code}")
            if r.status_code not in (200, 201):
                log.error(f"[API POST FAIL] Full response: {r.text[:500]}")
            return r
        except Exception as e:
            log.error(f"POST {path}: {e}")
            return None

    def _delete(self, path):
        url = self.BASE + path
        try:
            hdrs = self._sign("DELETE", path, "") if self.use_rsa else {}
            return self.session.delete(url, headers=hdrs, timeout=10)
        except Exception as e:
            log.debug(f"DELETE {path}: {e}")
            return None

    def discover(self) -> bool:
        log.info("[KALSHI] Discovering...")
        r = self._get("/markets", {
            "series_ticker": "KXBTC15M",
            "status": "open",
            "limit": 5,
        })
        if r and r.status_code == 200:
            mkts = r.json().get("markets", [])
            if mkts:
                log.info(f"[OK] Found {len(mkts)} KXBTC15M markets")
                return True
        log.warning("[FAIL] No KXBTC15M markets found")
        return False

    def get_market(self) -> Optional[dict]:
        r = self._get("/markets", {
            "series_ticker": "KXBTC15M",
            "status": "open",
            "limit": 5,
        })
        if not r or r.status_code != 200:
            return None
        mkts = r.json().get("markets", [])
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        future = [m for m in mkts
                  if m.get("status") in ("open", "active")
                  and m.get("close_time", "2000")[:19] > now_str]
        if future:
            return future[0]
        if mkts:
            return mkts[0]
        return None

    def get_prices(self, ticker: str) -> dict:
        """Get token prices for a specific ticker."""
        r = self._get("/markets", {
            "series_ticker": "KXBTC15M",
            "status": "open",
            "limit": 5,
        })
        if r and r.status_code == 200:
            mkts = r.json().get("markets", [])
            d = None
            for m in mkts:
                if m.get("ticker") == ticker:
                    d = m
                    break
            
            # v11.3 FIX: Don't use fallback - return default if ticker not found
            # Using wrong market causes incorrect pricing and order failures
            if d:
                ya = float(d.get("yes_ask_dollars") or 0.50)
                yb = float(d.get("yes_bid_dollars") or 0.50)
                na = float(d.get("no_ask_dollars") or 0.50)
                nb = float(d.get("no_bid_dollars") or 0.50)
                return {
                    "yes_ask": ya, "yes_bid": yb,
                    "no_ask": na, "no_bid": nb,
                    "yes_mid": (ya + yb) / 2,
                    "no_mid": (na + nb) / 2,
                }
        
        # Return neutral prices if ticker not found
        return {"yes_ask": 0.5, "yes_bid": 0.5, "no_ask": 0.5,
                "no_bid": 0.5, "yes_mid": 0.5, "no_mid": 0.5}

    def get_target(self, market: dict) -> Optional[float]:
        for field in ["floor_strike", "cap_strike"]:
            val = market.get(field)
            if val and isinstance(val, (int, float)):
                return float(val)
        for field in ["yes_sub_title", "no_sub_title", "subtitle"]:
            val = market.get(field, "")
            if val and isinstance(val, str):
                import re
                nums = re.findall(r"[\d,]+\.?\d*", val.replace(",", ""))
                for n in nums:
                    try:
                        v = float(n)
                        if v > 10000:
                            return v
                    except ValueError:
                        continue
        return None

    def buy(self, ticker: str, side: str, usd: float, price_cents: int,
            fill_timeout: int = 25) -> bool:
        if self.simulate:
            log.info(f"[SIM] BUY {side.upper()} ${usd:.2f} @ {price_cents}c")
            return True

        # v11.3: Enforce rate limit before every order
        time_since_last = time.time() - self.last_order_time
        if time_since_last < self.min_order_gap:
            wait_time = self.min_order_gap - time_since_last
            log.warning(f"[RATE LIMIT] Waiting {wait_time:.1f}s before next order")
            time.sleep(wait_time)

        self.last_order_time = time.time()

        count = max(1, round(usd / (price_cents / 100)))
        order_id = f"v11.4_{uuid.uuid4().hex[:16]}"
        body = {
            "ticker": ticker,
            "client_order_id": order_id,
            "action": "buy",
            "side": side,
            "count": count,
            "type": "limit",
        }
        if side == "yes":
            body["yes_price"] = price_cents
        else:
            body["no_price"] = price_cents

        log.info(f"[ORDER] BUY {side.upper()} x{count} @ {price_cents}c [MAKER]")
        r = self._post("/portfolio/orders", body)
        if not r or r.status_code not in (200, 201):
            if r:
                log.error(f"[ORDER FAIL] {r.status_code}: {r.text[:200]}")
            return False

        server_id = r.json().get("order", {}).get("order_id", "")
        log.info(f"[ORDER OK] id={server_id} | waiting {fill_timeout}s...")

        deadline = time.time() + fill_timeout
        while time.time() < deadline:
            time.sleep(3)
            status_r = self._get(f"/portfolio/orders/{server_id}")
            if status_r and status_r.status_code == 200:
                ord_data = status_r.json().get("order", {})
                remaining = ord_data.get("remaining_count", count)
                status = ord_data.get("status", "")
                if status in ("filled", "executed") or int(remaining) == 0:
                    log.info(f"[FILLED] {side.upper()} x{count} @ {price_cents}c")
                    return True
                if status in ("cancelled", "canceled", "rejected", "expired"):
                    log.warning(f"[ORDER DEAD] {status}")
                    return False

        log.warning(f"[TIMEOUT] Unfilled after {fill_timeout}s — cancelling")
        self._delete(f"/portfolio/orders/{server_id}")
        return False

    def sell(self, ticker: str, side: str, count: int, price_cents: int,
             sell_at_ask: bool = True) -> bool:
        if self.simulate:
            log.info(f"[SIM] SELL {side.upper()} x{count} @ {price_cents}c")
            return True

        body = {
            "ticker": ticker,
            "client_order_id": f"v11.4_sell_{uuid.uuid4().hex[:16]}",
            "action": "sell",
            "side": side,
            "count": count,
            "type": "limit",
        }
        if side == "yes":
            body["yes_price"] = price_cents
        else:
            body["no_price"] = price_cents

        log.info(f"[ORDER] SELL {side.upper()} x{count} @ {price_cents}c [MAKER]")
        r = self._post("/portfolio/orders", body)
        if r and r.status_code in (200, 201):
            log.info("[ORDER OK] Sell placed")
            return True
        if r:
            log.error(f"[SELL FAIL] {r.status_code}: {r.text[:200]}")
        return False

    def get_balance(self) -> float:
        r = self._get("/portfolio/balance")
        if r and r.status_code == 200:
            return r.json().get("balance", 0) / 100
        return 0


# ══════════════════════════════════════════════════════════════
#  TELEGRAM
# ══════════════════════════════════════════════════════════════

class Telegram:
    """
    Telegram notifications + interactive inline buttons.

    v11.3: Polls getUpdates in a background thread so the bot loop
    can call check_exit_request(position_id) without blocking.
    """

    def __init__(self):
        self.token = os.getenv("TELEGRAM_TOKEN", "")
        self.chat = os.getenv("TELEGRAM_CHAT_ID", "")
        self.on = bool(self.token and self.chat)

        # position_id -> "exit" | "hold" | None
        self._decisions: dict = {}
        self._lock = threading.Lock()
        self._poll_offset = 0

        if self.on:
            log.info("[OK] Telegram connected")
            threading.Thread(target=self._poll_updates, daemon=True).start()
        else:
            log.info("[INFO] Telegram not configured — skipping notifications")

    # ── Sending ──────────────────────────────────────────────

    def send(self, msg: str):
        if not self.on:
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat, "text": msg,
                      "parse_mode": "HTML"},
                timeout=5,
            )
        except Exception:
            pass

    def send_decision(self, position_id: str, side: str,
                      current_price: float, current_pnl: float,
                      target_price: float, target_pnl: float):
        """
        v11.3: Send Exit/Hold inline buttons when position reaches alert_token_price.
        Registers the position_id so _poll_updates can record the answer.
        """
        if not self.on:
            return

        with self._lock:
            if position_id not in self._decisions:
                self._decisions[position_id] = None

        msg = (
            f"<b>Position at {current_price:.0%}</b>\n"
            f"Side: {side.upper()}\n"
            f"Current P&amp;L: <code>+${current_pnl:.2f}</code>\n"
            f"Target ({target_price:.0%}): <code>+${target_pnl:.2f}</code>\n\n"
            f"Exit now or hold for target?"
        )
        keyboard = {
            "inline_keyboard": [[
                {"text": f"Exit Now (+${current_pnl:.2f})",
                 "callback_data": f"exit_{position_id}"},
                {"text": f"Hold ({target_price:.0%} = +${target_pnl:.2f})",
                 "callback_data": f"hold_{position_id}"},
            ]]
        }
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={
                    "chat_id": self.chat,
                    "text": msg,
                    "parse_mode": "HTML",
                    "reply_markup": keyboard,
                },
                timeout=5,
            )
        except Exception as e:
            log.warning(f"[TELEGRAM] Button send failed: {e}")

    # ── Callback polling ─────────────────────────────────────

    def _poll_updates(self):
        """Background thread: long-poll getUpdates and handle callbacks."""
        while True:
            try:
                r = requests.get(
                    f"https://api.telegram.org/bot{self.token}/getUpdates",
                    params={"offset": self._poll_offset, "timeout": 20,
                            "allowed_updates": ["callback_query"]},
                    timeout=25,
                )
                if r.status_code != 200:
                    time.sleep(5)
                    continue

                for update in r.json().get("result", []):
                    self._poll_offset = update["update_id"] + 1
                    cb = update.get("callback_query")
                    if not cb:
                        continue

                    # Acknowledge the button tap to remove Telegram's spinner
                    try:
                        requests.post(
                            f"https://api.telegram.org/bot{self.token}"
                            f"/answerCallbackQuery",
                            json={"callback_query_id": cb["id"]},
                            timeout=5,
                        )
                    except Exception:
                        pass

                    # Parse "exit_<position_id>" or "hold_<position_id>"
                    data_str = cb.get("data", "")
                    if "_" in data_str:
                        action, pos_id = data_str.split("_", 1)
                        if action in ("exit", "hold"):
                            with self._lock:
                                self._decisions[pos_id] = action
                            log.info(f"[TELEGRAM] Decision: {action.upper()} "
                                     f"for position {pos_id}")

            except Exception as e:
                log.debug(f"[TELEGRAM] Poll error: {e}")
                time.sleep(5)

    def check_exit_request(self, position_id: str) -> bool:
        """Return True if user tapped 'Exit Now' for this position."""
        with self._lock:
            return self._decisions.get(position_id) == "exit"

    def clear_decision(self, position_id: str):
        with self._lock:
            self._decisions.pop(position_id, None)


# ══════════════════════════════════════════════════════════════
#  DATABASE
# ══════════════════════════════════════════════════════════════

class Database:
    def __init__(self):
        self.conn = sqlite3.connect("kalshi_v11.3.db", check_same_thread=False)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT, ticker TEXT, side TEXT,
                entry_tok REAL, exit_tok REAL,
                shares REAL, bet_usd REAL, pnl REAL,
                exit_reason TEXT, btc_entry REAL, btc_exit REAL,
                distance REAL, min_entered INTEGER, simulated INTEGER
            )
        """)
        self.conn.commit()

    def log_trade(self, t: dict):
        self.conn.execute(
            "INSERT INTO trades VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t.get("time"), t.get("ticker"), t.get("side"),
             t.get("entry_tok"), t.get("exit_tok"),
             t.get("shares"), t.get("bet_usd"), t.get("pnl"),
             t.get("exit_reason"), t.get("btc_entry"), t.get("btc_exit"),
             t.get("distance"), t.get("min_entered"), t.get("simulated")))
        self.conn.commit()

    def stats(self) -> dict:
        r = self.conn.execute("""
            SELECT COUNT(*), SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),
                   SUM(pnl), AVG(pnl), MAX(pnl), MIN(pnl)
            FROM trades
        """).fetchone()
        if not r or not r[0]:
            return {"total": 0}
        return {
            "total": r[0], "wins": r[1] or 0,
            "losses": r[0] - (r[1] or 0),
            "win_rate": round((r[1] or 0) / r[0] * 100, 1),
            "total_pnl": round(r[2] or 0, 2),
            "avg_pnl": round(r[3] or 0, 4),
            "best": round(r[4] or 0, 2),
            "worst": round(r[5] or 0, 2),
        }


# ══════════════════════════════════════════════════════════════
#  MAIN BOT v11.3
# ══════════════════════════════════════════════════════════════

class BotV11:
    def __init__(self, price: PriceEngine, kalshi: KalshiClient,
                 db: Database, tg: Telegram, cfg: dict, simulate: bool):
        self.price = price
        self.kalshi = kalshi
        self.db = db
        self.tg = tg
        self.cfg = cfg
        self.simulate = simulate

        initial_bal = kalshi.get_balance() if not simulate else 100.0
        self.hwm = HighWaterMark(
            initial_balance=initial_bal,
            enabled=cfg.get("use_high_water_mark", True),
            drawdown_pct=cfg.get("drawdown_stop_pct", 0.20),
        )

    def run(self):
        mode = "SIMULATE" if self.simulate else "LIVE"
        log.info("=" * 60)
        log.info(f"KALSHI BOT v11.4 — ASYMMETRIC RISK/REWARD — {mode}")
        log.info("=" * 60)
        log.info("v11.4 FIXES:")
        log.info("  RSA signature now includes request body (fixes 400 errors)")
        log.info("  UUID order IDs (no collision risk)")
        log.info("  Full error body logged on failures")
        log.info("=" * 60)
        log.info(f"Entry: {self.cfg['min_entry_token']:.0%}-"
                 f"{self.cfg['max_entry_token']:.0%} token price")
        log.info(f"Alert: {self.cfg['alert_token_price']:.0%} | "
                 f"TP: {self.cfg['tp_token_price']:.0%} | Stop: Dynamic")
        log.info(f"Sizing: {self.cfg['risk_pct']:.0%} of balance")
        log.info("=" * 60)

        self.tg.send(
            f"<b>Kalshi Bot v11.3 STARTED</b>\n"
            f"Mode: {mode}\n"
            f"HWM: ${self.hwm.peak:.2f} | Stop: ${self.hwm.stop_threshold:.2f}\n"
            f"Alert: {self.cfg['alert_token_price']:.0%} | "
            f"TP: {self.cfg['tp_token_price']:.0%} | Stop: Dynamic\n"
            f"24/7: {'ON' if self.cfg.get('trade_24_7') else 'OFF'}"
        )

        if not self.kalshi.discover():
            log.error("Cannot find markets. Will retry each window.")

        while True:
            try:
                self._window_cycle()
            except KeyboardInterrupt:
                log.info("Stopped by user")
                self.tg.send("Bot stopped by user")
                break
            except Exception as e:
                log.error(f"Cycle error: {e}", exc_info=True)
                time.sleep(5)

    def _window_cycle(self):
        """One 15-minute window."""
        self._wait_for_window()

        balance = self.kalshi.get_balance() if not self.simulate else 100.0
        if self.hwm.update(balance):
            self.tg.send(
                f"<b>DRAWDOWN STOP HIT</b>\n"
                f"Peak: ${self.hwm.peak:.2f}\n"
                f"Current: ${balance:.2f}\n"
                f"Drawdown: "
                f"{((self.hwm.peak - balance) / self.hwm.peak * 100):.1f}%\n"
                f"BOT STOPPED — Manual restart required"
            )
            log.error("[HALT] Drawdown stop hit — exiting")
            sys.exit(1)

        time.sleep(self.cfg["window_delay_sec"])

        btc = self.price.get()
        if not btc:
            log.warning("[SKIP] No price")
            time.sleep(860)
            return

        market = self.kalshi.get_market()
        if not market:
            log.info("[SKIP] No active market")
            time.sleep(860)
            return

        ticker = market.get("ticker", "")
        target = self.kalshi.get_target(market)
        if not target:
            log.info("[SKIP] No target price found")
            time.sleep(860)
            return

        prices = self.kalshi.get_prices(ticker)
        distance = btc - target

        log.info(f"[WINDOW] {ticker}")
        log.info(f"  BTC: ${btc:,.2f} | Target: ${target:,.2f} | "
                 f"Distance: ${distance:+,.0f}")
        log.info(f"  YES: {prices['yes_mid']:.2f} | NO: {prices['no_mid']:.2f}")
        log.info(f"  Balance: ${balance:.2f} | HWM: ${self.hwm.peak:.2f}")

        # ── Window state ──────────────────────────────────────
        window_start = time.time()
        window_open_btc = btc
        trade_count = 0
        holding = False
        hold_side = None
        hold_entry = 0.0
        hold_shares = 0.0
        hold_btc_entry = 0.0
        hold_entry_minute = 0.0
        hold_position_id = ""      # v11.3: unique ID per position
        alert_sent = False         # v11.3: 85¢ alert fired for this position
        conviction_locked = False
        self.price_ticks = [btc]

        while True:
            elapsed = time.time() - window_start
            minute = elapsed / 60
            remaining_min = 15 - minute

            if remaining_min < 0.5:
                if holding:
                    self._force_exit(ticker, hold_side, hold_shares,
                                     hold_entry, hold_btc_entry,
                                     "window_end", target)
                    self.tg.clear_decision(hold_position_id)
                    holding = False
                break

            btc_now = self.price.get()
            if not btc_now:
                time.sleep(1)
                continue

            self.price_ticks.append(btc_now)
            dist_now = btc_now - target
            tok_prices = self.kalshi.get_prices(ticker)

            # ── HOLDING: Monitor position ─────────────────────
            if holding:
                tok_now = tok_prices.get(
                    f"{hold_side}_bid",
                    tok_prices.get(f"{hold_side}_mid", 0.50))
                tok_ask = tok_prices.get(f"{hold_side}_ask", tok_now + 0.02)
                pnl = (tok_now - hold_entry) * hold_shares

                # ── v11.3: Check Telegram exit request ────────
                if self.tg.check_exit_request(hold_position_id):
                    sell_cents = max(1, int(tok_now * 100))
                    self.kalshi.sell(ticker, hold_side,
                                     max(1, int(hold_shares)), sell_cents)
                    self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                    hold_shares, pnl, "telegram_exit",
                                    hold_btc_entry, btc_now, dist_now,
                                    int(minute))
                    new_balance = (self.kalshi.get_balance() if not self.simulate
                                   else balance + pnl)
                    self.hwm.update(new_balance)
                    self.tg.send(
                        f"<b>TELEGRAM EXIT</b>\n"
                        f"P&amp;L: <code>${pnl:+.2f}</code> | "
                        f"Balance: <code>${new_balance:.2f}</code>"
                    )
                    self.tg.clear_decision(hold_position_id)
                    holding = False
                    alert_sent = False
                    continue

                # ── v11.0: Dynamic stop loss ───────────────────
                if self.cfg.get("use_dynamic_stop", True) and not conviction_locked:
                    time_in_trade = minute - hold_entry_minute
                    if time_in_trade < 5:
                        stop_pct = self.cfg.get("early_stop_pct", 0.20)
                        stop_price = hold_entry * (1 - stop_pct)
                    else:
                        stop_pct = self.cfg.get("late_stop_pct", 0.15)
                        stop_price = hold_entry * (1 - stop_pct)
                        stop_price = max(stop_price,
                                         self.cfg.get("stop_floor_price", 0.50))

                    if tok_now <= stop_price:
                        stop_loss = (tok_now - hold_entry) * hold_shares
                        log.info(f"  [STOP LOSS] {hold_side.upper()} "
                                 f"${tok_now:.3f} <= ${stop_price:.3f} | "
                                 f"Loss: ${stop_loss:+.2f}")
                        sell_cents = max(1, int(tok_now * 100))
                        self.kalshi.sell(ticker, hold_side,
                                         max(1, int(hold_shares)), sell_cents)
                        self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                        hold_shares, stop_loss, "stop_loss",
                                        hold_btc_entry, btc_now, dist_now,
                                        int(minute))
                        new_balance = (self.kalshi.get_balance() if not self.simulate
                                       else balance + stop_loss)
                        if self.hwm.update(new_balance):
                            self.tg.send("DRAWDOWN STOP HIT")
                            sys.exit(1)
                        self.tg.send(
                            f"<b>STOP LOSS</b>\n"
                            f"Side: {hold_side.upper()} | "
                            f"Exit: <code>${tok_now:.3f}</code>\n"
                            f"Stop: <code>${stop_price:.3f}</code>\n"
                            f"P&amp;L: <code>${stop_loss:+.2f}</code>\n"
                            f"Balance: <code>${new_balance:.2f}</code> | "
                            f"Min {minute:.1f}"
                        )
                        self.tg.clear_decision(hold_position_id)
                        holding = False
                        alert_sent = False
                        continue

                # ── Conviction lock check ─────────────────────
                if (self.cfg.get("use_conviction_lock", True)
                        and not conviction_locked
                        and minute >= self.cfg.get("conviction_min", 3.0)):
                    if tok_now >= self.cfg.get("conviction_bias", 0.60):
                        conviction_locked = True
                        log.info(f"  [CONVICTION LOCK] {hold_side.upper()} "
                                 f"bias={tok_now:.2f} @ min {minute:.1f}")
                        self.tg.send(
                            f"<b>CONVICTION LOCK</b>\n"
                            f"Side: {hold_side.upper()} | "
                            f"Bias: <code>{tok_now*100:.0f}%</code>\n"
                            f"Min {minute:.1f} — riding to end"
                        )

                # ── Conviction hold ───────────────────────────
                if conviction_locked:
                    if minute >= self.cfg.get("conviction_hold_to", 14.5):
                        sell_cents = (int(tok_ask * 100)
                                      if self.cfg.get("sell_at_ask")
                                      else max(1, int(tok_now * 100)))
                        self.kalshi.sell(ticker, hold_side,
                                         max(1, int(hold_shares)), sell_cents,
                                         sell_at_ask=self.cfg.get("sell_at_ask", True))
                        self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                        hold_shares, pnl, "conviction_exit",
                                        hold_btc_entry, btc_now, dist_now,
                                        int(minute))
                        new_balance = (self.kalshi.get_balance() if not self.simulate
                                       else balance + pnl)
                        self.hwm.update(new_balance)
                        self.tg.send(
                            f"<b>CONVICTION EXIT</b>\n"
                            f"P&amp;L: <code>${pnl:+.2f}</code> | "
                            f"Balance: <code>${new_balance:.2f}</code>\n"
                            f"HWM: <code>${self.hwm.peak:.2f}</code>"
                        )
                        self.tg.clear_decision(hold_position_id)
                        holding = False
                        conviction_locked = False
                        alert_sent = False
                        break
                    time.sleep(1)
                    continue

                # ── v11.3: Alert at 85¢ — send Exit/Hold decision ─
                alert_price = self.cfg.get("alert_token_price", 0.85)
                if not alert_sent and tok_now >= alert_price:
                    tp_price = self.cfg["tp_token_price"]
                    tp_pnl = (tp_price - hold_entry) * hold_shares
                    self.tg.send_decision(
                        position_id=hold_position_id,
                        side=hold_side,
                        current_price=tok_now,
                        current_pnl=pnl,
                        target_price=tp_price,
                        target_pnl=tp_pnl,
                    )
                    alert_sent = True
                    log.info(f"  [ALERT] Sent {alert_price:.0%} decision "
                             f"for {hold_position_id}")

                # ── Take profit ───────────────────────────────
                if tok_now >= self.cfg["tp_token_price"]:
                    sell_cents = (int(tok_ask * 100)
                                  if self.cfg.get("sell_at_ask")
                                  else int(tok_now * 100))
                    self.kalshi.sell(ticker, hold_side,
                                     max(1, int(hold_shares)), sell_cents,
                                     sell_at_ask=self.cfg.get("sell_at_ask", True))
                    self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                    hold_shares, pnl, "tp",
                                    hold_btc_entry, btc_now, dist_now,
                                    int(minute))
                    new_balance = (self.kalshi.get_balance() if not self.simulate
                                   else balance + pnl)
                    self.hwm.update(new_balance)
                    self.tg.send(
                        f"<b>TAKE PROFIT</b>\n"
                        f"Side: {hold_side.upper()} | "
                        f"Exit: <code>${tok_now:.3f}</code>\n"
                        f"P&amp;L: <code>${pnl:+.2f}</code> | "
                        f"Balance: <code>${new_balance:.2f}</code>\n"
                        f"HWM: <code>${self.hwm.peak:.2f}</code>"
                    )
                    self.tg.clear_decision(hold_position_id)
                    holding = False
                    alert_sent = False
                    continue

                # ── Hard cut ──────────────────────────────────
                if minute >= self.cfg["hard_cut_min"] and pnl < 0:
                    sell_cents = max(1, int(tok_now * 100))
                    self.kalshi.sell(ticker, hold_side,
                                     max(1, int(hold_shares)), sell_cents)
                    self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                    hold_shares, pnl, "hard_cut",
                                    hold_btc_entry, btc_now, dist_now,
                                    int(minute))
                    self.tg.send(f"<b>HARD CUT</b>\n"
                                 f"P&amp;L: <code>${pnl:+.2f}</code>")
                    self.tg.clear_decision(hold_position_id)
                    holding = False
                    alert_sent = False
                    break

                # ── Force exit ────────────────────────────────
                if minute >= self.cfg["force_close_min"]:
                    sell_cents = max(1, int(tok_now * 100))
                    self.kalshi.sell(ticker, hold_side,
                                     max(1, int(hold_shares)), sell_cents)
                    self._log_trade(ticker, hold_side, hold_entry, tok_now,
                                    hold_shares, pnl, "force_close",
                                    hold_btc_entry, btc_now, dist_now,
                                    int(minute))
                    self.tg.clear_decision(hold_position_id)
                    holding = False
                    alert_sent = False
                    break

                if int(elapsed) % 30 == 0 and int(elapsed) > 0:
                    log.info(f"  [HOLD] {hold_side.upper()} ${tok_now:.3f} | "
                             f"P&L:${pnl:+.2f} | Min {minute:.1f}")

            # ── NOT HOLDING: Look for entry ───────────────────
            else:
                # v11.3: Explicit position guard
                if holding:
                    time.sleep(1)
                    continue

                if trade_count >= self.cfg["max_trades_per_window"]:
                    time.sleep(2)
                    continue

                if minute >= self.cfg["entry_stop_min"]:
                    time.sleep(2)
                    continue

                strategy_used = None
                side = None
                tok = None

                # ── Strategy 1: Early Momentum ────────────────
                if (self.cfg.get("use_early_momentum", True)
                        and 1 <= minute < self.cfg["entry_start_min"]):
                    move_from_open = btc_now - window_open_btc
                    abs_move = abs(move_from_open)

                    if abs_move >= self.cfg.get("early_min_move", 30):
                        recent = (self.price_ticks[-8:]
                                  if len(self.price_ticks) >= 8
                                  else self.price_ticks)
                        if len(recent) >= 4:
                            ups = sum(1 for i in range(1, len(recent))
                                      if recent[i] > recent[i - 1])
                            downs = len(recent) - 1 - ups
                            total = ups + downs

                            dir_ok = False
                            if (move_from_open > 0 and total > 0
                                    and ups / total >= 0.60):
                                side = "yes"
                                tok = tok_prices["yes_ask"]
                                dir_ok = True
                            elif (move_from_open < 0 and total > 0
                                  and downs / total >= 0.60):
                                side = "no"
                                tok = tok_prices["no_ask"]
                                dir_ok = True

                            if (dir_ok and tok
                                    and self.cfg["min_entry_token"] <= tok
                                    <= self.cfg["max_entry_token"]):
                                strategy_used = "early_momentum"

                # ── Strategy 2: Distance ──────────────────────
                if not strategy_used and minute >= self.cfg["entry_start_min"]:
                    abs_dist = abs(dist_now)
                    if abs_dist >= self.cfg["min_distance_usd"]:
                        if dist_now > 0:
                            side = "yes"
                            tok = tok_prices["yes_ask"]
                        else:
                            side = "no"
                            tok = tok_prices["no_ask"]

                        if (self.cfg["min_entry_token"] <= tok
                                <= self.cfg["max_entry_token"]):
                            strategy_used = "distance"

                if not strategy_used:
                    time.sleep(2)
                    continue

                # ── Enter trade ───────────────────────────────
                bet = get_dynamic_bet(self.kalshi, self.cfg)

                if self.cfg.get("use_limit_orders", True):
                    bid_key = f"{side}_bid"
                    tok_bid = tok_prices.get(bid_key, tok)
                    offset = self.cfg.get("limit_buy_offset", 0)
                    price_cents = max(1, int(tok_bid * 100) - offset)
                else:
                    price_cents = int(tok * 100)

                shares = round(bet / (price_cents / 100), 2)
                fill_timeout = self.cfg.get("fill_timeout_sec", 25)

                # v11.3 FIX: Refresh ticker before order to avoid 404
                # Markets can expire mid-window, causing stale ticker issues
                fresh_market = self.kalshi.get_market()
                if not fresh_market:
                    log.warning("[SKIP] No active market - may have expired")
                    time.sleep(10)
                    continue
                ticker = fresh_market.get("ticker", "")
                log.debug(f"[TICKER] Using fresh: {ticker}")

                if self.kalshi.buy(ticker, side, bet, price_cents, fill_timeout):
                    holding = True
                    hold_side = side
                    hold_entry = price_cents / 100
                    hold_shares = shares
                    hold_btc_entry = btc_now
                    hold_entry_minute = minute
                    hold_position_id = f"{ticker}_{int(time.time())}"
                    alert_sent = False
                    trade_count += 1
                    conviction_locked = False

                    strat_label = ("EARLY MOM"
                                   if strategy_used == "early_momentum"
                                   else "DISTANCE")
                    self.tg.send(
                        f"<b>ENTRY [{strat_label}] #{trade_count}</b>\n"
                        f"{side.upper()} @ <code>${hold_entry:.3f}</code>\n"
                        f"Bet: <code>${bet:.2f}</code> | "
                        f"Dist: <code>${dist_now:+,.0f}</code>\n"
                        f"Alert: <code>{self.cfg['alert_token_price']:.2f}</code> | "
                        f"TP: <code>{self.cfg['tp_token_price']:.2f}</code> | "
                        f"Stop: <code>Dynamic</code>\n"
                        f"Min {minute:.1f}"
                    )
                    log.info(f"  [ENTRY #{trade_count} {strat_label}] "
                             f"{side.upper()} @ ${hold_entry:.3f} "
                             f"id={hold_position_id}")
                else:
                    # v11.3: Order failed — cooldown, then try next signal
                    log.warning("  [SKIP] Order failed — waiting for next signal")
                    time.sleep(10)

            time.sleep(1)

    def _force_exit(self, ticker, side, shares, entry, btc_entry, reason, target):
        tok_p = self.kalshi.get_prices(ticker)
        tok_now = tok_p.get(f"{side}_bid", 0.50)
        tok_ask = tok_p.get(f"{side}_ask", tok_now + 0.02)
        pnl = (tok_now - entry) * shares
        sell_cents = max(1, int(tok_ask * 100)
                         if self.cfg.get("sell_at_ask") else int(tok_now * 100))
        self.kalshi.sell(ticker, side, max(1, int(shares)), sell_cents,
                         sell_at_ask=self.cfg.get("sell_at_ask", True))
        btc_now = self.price.get() or 0
        self._log_trade(ticker, side, entry, tok_now, shares, pnl,
                        reason, btc_entry, btc_now, btc_now - target, 14)

    def _log_trade(self, ticker, side, entry, exit_tok, shares,
                   pnl, reason, btc_entry, btc_exit, distance, minute):
        self.db.log_trade({
            "time": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker, "side": side,
            "entry_tok": entry, "exit_tok": exit_tok,
            "shares": shares, "bet_usd": self.cfg["bet_usd"],
            "pnl": round(pnl, 4), "exit_reason": reason,
            "btc_entry": btc_entry, "btc_exit": btc_exit,
            "distance": distance, "min_entered": minute,
            "simulated": self.simulate,
        })

    def _wait_for_window(self):
        while True:
            now = datetime.now(timezone.utc)
            secs_in = (now.minute % 15) * 60 + now.second
            remaining = (15 * 60) - secs_in
            if remaining <= 1:
                log.info(f"\n{'=' * 55}")
                log.info(f"WINDOW {now.strftime('%H:%M:%S')} UTC")
                return
            time.sleep(0.1 if remaining <= 5 else min(remaining - 3, 30))


# ══════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════

def main():
    env_file = os.path.join(os.path.dirname(__file__) or '.', '.env')
    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    os.environ[key] = value

    parser = argparse.ArgumentParser(description="Kalshi Bot v11.4")
    parser.add_argument("--live", action="store_true",
                        help="Run in live trading mode (default: simulate)")
    parser.add_argument("--report", action="store_true",
                        help="Show performance stats and exit")
    parser.add_argument("--reset-hwm", action="store_true",
                        help="Reset high water mark to current balance")
    args = parser.parse_args()
    simulate = not args.live
    cfg = load_config()

    db = Database()

    if args.report:
        s = db.stats()
        print(f"\n{'=' * 50}")
        print(f"  KALSHI BOT v11.4 -- PERFORMANCE")
        print(f"{'=' * 50}")
        if s["total"] == 0:
            print("  No trades yet")
        else:
            print(f"  Trades:   {s['total']}")
            print(f"  Win Rate: {s['win_rate']}%")
            print(f"  Net P&L:  ${s['total_pnl']:+.2f}")
            print(f"  Avg P&L:  ${s['avg_pnl']:+.4f}")
            print(f"  Best:     ${s['best']:+.2f}")
            print(f"  Worst:    ${s['worst']:+.2f}")
        print(f"{'=' * 50}\n")
        return

    price = PriceEngine()
    kalshi = KalshiClient(simulate=simulate)
    tg = Telegram()

    if args.reset_hwm:
        balance = kalshi.get_balance() if not simulate else 100.0
        hwm = HighWaterMark(balance, enabled=True)
        hwm.reset(balance)
        print(f"High water mark reset to ${balance:.2f}")
        return

    log.info("Connecting to price feed...")
    if not price.start():
        log.error("No price feed")
        return

    bot = BotV11(price, kalshi, db, tg, cfg, simulate)
    bot.run()


if __name__ == "__main__":
    main()
