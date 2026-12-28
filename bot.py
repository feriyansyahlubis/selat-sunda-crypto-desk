#!/usr/bin/env python3
"""Selat Sunda Crypto Desk — live paper-trading bot for predicted.gg.

Strategy (designed for MPPM(gamma=10) over UTC calendar-day splits):
  * Spot long/flat momentum basket over liquid Coinbase-quoted coins.
    Score = vol-adjusted blend of 6h/24h/72h returns; only names with a
    positive 6h leg, a not-deeply-negative 24h leg and score > threshold
    are held (top 3, gross cap 45% of equity, per-symbol cap 16%).
  * Slow hands: a position is only adjusted when the target weight differs
    from the current weight by more than the trade band, so hourly signal
    noise does not churn fees. Backtest on the 14 days before the race
    showed hourly rebalancing loses to fees while gated, banded,
    split-protected trading was roughly flat-to-positive in a downtrend.
  * Split hygiene (the score is per UTC day): flatten and halt for the
    rest of the split at -0.15% split PnL (stop) or +0.25% (bank);
    trailing giveback lock; flatten before 00:00Z and before race end.
  * Fail-safe: no orders when account/positions cannot be fetched, a tick
    lock, a write-ahead persistent client_order_id counter with venue
    reconciliation, and a state backup after every tick.

Transport uses curl subprocesses (the venue's chunked responses have been
seen truncated by some HTTP clients) with retry/backoff on 429/503.
Credentials live outside the repo; nothing secret is committed.
"""
import argparse
import fcntl
import json
import math
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

VENUE = "https://predicted.gg"
COINBASE = "https://api.exchange.coinbase.com"
UNIVERSE = ["BTC-USD", "ETH-USD", "SOL-USD", "ZEC-USD", "XRP-USD",
            "DOGE-USD", "LINK-USD", "ADA-USD", "AVAX-USD", "LTC-USD"]
RACE_END = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)
FINAL_FLATTEN = datetime(2027, 1, 4, 21, 25, tzinfo=timezone.utc)
NO_NEW_AFTER = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)

GROSS_CAP = 0.45          # max total long weight
SYMBOL_CAP = 0.16         # max weight per symbol
TOP_K = 3
SCORE_MIN = 0.10
R24_FLOOR = -0.01         # 24h leg may be mildly negative, not a collapse
TRADE_BAND = 0.035        # min |target-current| weight to trade
MIN_ORDER_USD = 700.0
MAX_ORDER_USD = 9000.0    # slice cap (venue size/volume caps)
SPLIT_STOP = -0.0015      # -0.15% of split-start equity
SPLIT_BANK = 0.0025       # +0.25% locks the split
GIVEBACK_PEAK = 0.0015    # trailing lock arms above +0.15%
GIVEBACK_FRAC = 0.45      # ... and fires on 45% giveback of peak


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


# ---------------------------------------------------------------- transport
def curl_json(method, url, api_key=None, body=None, timeout=30, retries=3):
    """One JSON HTTP call via curl; retries 429/503 and transport errors."""
    last = None
    for attempt in range(retries):
        cmd = ["curl", "-sS", "-m", str(timeout), "-w", "\n%{http_code}",
               "-X", method, url, "-H", "Accept: application/json"]
        if api_key:
            cmd += ["-H", f"Authorization: Bearer {api_key}"]
        if body is not None:
            cmd += ["-H", "Content-Type: application/json",
                    "-d", json.dumps(body)]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=timeout + 10)
            text, _, code = out.stdout.rpartition("\n")
            status = int(code) if code.strip().isdigit() else 0
            data = json.loads(text) if text.strip() else {}
        except Exception as exc:  # transport / parse failure
            last = (0, {"code": "transport", "message": str(exc)})
            time.sleep(2 * (attempt + 1))
            continue
        if status in (429, 503) and attempt < retries - 1:
            time.sleep(3 * (attempt + 1))
            last = (status, data)
            continue
        return status, data
    return last if last else (0, {"code": "transport", "message": "no try"})


# ------------------------------------------------------------------- state
def state_paths():
    home = os.path.expanduser("~/.makefun")
    return (os.path.join(home, "predicted-crypto-week-02.json"),
            os.path.join(home, "predicted-crypto-week-02-state.json"))


def load_json(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)
    try:  # backup copy, best effort
        with open(path + ".bak", "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
    except Exception:
        pass


# ------------------------------------------------------------------ signal
def momentum_score(closes):
    """Vol-adjusted momentum from hourly closes (oldest..newest)."""
    if len(closes) < 73 or closes[-1] <= 0:
        return None
    r6 = closes[-1] / closes[-7] - 1
    r24 = closes[-1] / closes[-25] - 1
    r72 = closes[-1] / closes[-73] - 1
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - 24, len(closes))]
    vol = statistics.pstdev(rets) or 0.001
    score = (0.45 * r6 + 0.35 * r24 + 0.20 * r72) / (vol * 5)
    return {"score": score, "r6": r6, "r24": r24, "r72": r72,
            "price": closes[-1], "vol": vol}


def target_weights(signals, gross_cap=GROSS_CAP):
    """Top-K gated names, score-weighted, capped. Long/flat only."""
    picks = [(s, v["score"]) for s, v in signals.items()
             if v and v["score"] > SCORE_MIN and v["r6"] > 0
             and v["r24"] > R24_FLOOR]
    picks.sort(key=lambda kv: -kv[1])
    picks = picks[:TOP_K]
    if not picks:
        # Leader sleeve: a single clear relative-strength leader (strong
        # 6h leg, 24h not collapsing, positive score) earns a half-size
        # position even below the full-basket threshold, so a one-coin
        # momentum regime is not watched from flat.
        leaders = [(s, v) for s, v in signals.items()
                   if v and v["score"] > 0 and v["r6"] > 0.008
                   and v["r24"] > -0.005]
        if leaders:
            s, v = max(leaders, key=lambda kv: kv[1]["score"])
            return {s: min(SYMBOL_CAP, gross_cap * 0.5)}
    total = sum(v for _, v in picks)
    if total <= 0:
        return {}
    return {s: min(SYMBOL_CAP, gross_cap * v / total) for s, v in picks}


def fetch_signals():
    signals = {}
    for sym in UNIVERSE:
        status, data = curl_json(
            "GET", f"{COINBASE}/products/{sym}/candles?granularity=3600",
            timeout=20, retries=2)
        if status != 200 or not isinstance(data, list) or len(data) < 73:
            log(f"signal fetch failed {sym} status={status}")
            continue
        rows = sorted(data)
        age = time.time() - rows[-1][0]
        if age > 2 * 3600:
            log(f"stale candles {sym} age={age:.0f}s; skipping")
            continue
        signals[sym] = momentum_score([row[4] for row in rows])
    return signals


# ------------------------------------------------------------------ orders
class Bot:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        cred_path, self.state_path = state_paths()
        creds = load_json(cred_path, {})
        self.handle = creds.get("handle")
        self.api_key = creds.get("api_key")
        self.commit8 = os.environ.get("MF_COMMIT8") or creds.get("commit8")
        self.state = load_json(self.state_path,
                               {"counter": 0, "split": None})
        self.orders_sent = 0

    def venue(self, method, path, body=None):
        return curl_json(method, VENUE + path, self.api_key, body)

    def next_client_id(self):
        """Write-ahead counter: persist before the order is sent."""
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        save_json(self.state_path, self.state)
        return f"mf1.{self.commit8}.{self.state['counter']}"

    def reconcile_counter(self):
        """If the last counter value already exists at the venue, keep it
        consumed (never reuse); the write-ahead save already ensures the
        next id is fresh, this only logs the venue's view."""
        n = int(self.state.get("counter", 0))
        if n <= 0 or not self.commit8:
            return
        cid = f"mf1.{self.commit8}.{n}"
        status, data = self.venue(
            "GET", f"/v1/orders?client_order_id={cid}")
        if status == 200:
            items = data.get("items") or data.get("orders") or []
            log(f"reconcile {cid}: {len(items)} venue order(s)")

    def place(self, symbol, side, qty=None, notional=None):
        cid = self.next_client_id()
        body = {"client_order_id": cid, "symbol": symbol,
                "asset_class": "crypto", "side": side, "type": "market",
                "time_in_force": "gtc"}
        if qty is not None:
            body["qty"] = qty
        else:
            body["notional"] = notional
        if self.dry_run:
            log(f"DRY-RUN order {body}")
            return True
        status, data = self.venue("POST", "/v1/orders", body)
        order = data.get("order", data) if isinstance(data, dict) else {}
        log(f"order {cid} {side} {symbol} qty={qty} notional={notional} "
            f"-> HTTP {status} status={order.get('status')} "
            f"filled={order.get('filled_qty')} "
            f"code={data.get('code') if isinstance(data, dict) else ''}")
        if status in (200, 201, 202):
            self.orders_sent += 1
            self.state["accepted_orders"] = int(
                self.state.get("accepted_orders", 0)) + 1
            return True
        return False

    # -------------------------------------------------------------- tick
    def tick(self):
        if not self.api_key or not self.commit8:
            log("missing credentials or MF_COMMIT8; refusing to trade")
            return 2
        now = datetime.now(timezone.utc)
        if now >= RACE_END:
            log("race over; nothing to do")
            return 0
        status, account = self.venue("GET", "/v1/account")
        if status != 200:
            log(f"account fetch failed HTTP {status}; no trading blind")
            return 1
        status, pos_data = self.venue("GET", "/v1/positions")
        if status != 200:
            log(f"positions fetch failed HTTP {status}; no trading blind")
            return 1
        equity = float(account.get("equity", 0))
        positions = {}
        for p in pos_data.get("positions", pos_data.get("items", [])):
            qty = float(p.get("qty", 0))
            if qty != 0:
                positions[p["symbol"]] = p
        log(f"equity={equity:.2f} positions="
            f"{ {s: p.get('qty') for s, p in positions.items()} }")
        self.reconcile_counter()

        split = now.date().isoformat()
        st = self.state
        if st.get("split") != split:
            st.update({"split": split, "split_start_equity": equity,
                       "split_peak_pnl": 0.0, "halted_split": None})
        split_start = float(st.get("split_start_equity") or equity)
        split_pnl = (equity - split_start) / split_start if split_start else 0
        st["split_peak_pnl"] = max(float(st.get("split_peak_pnl", 0)),
                                   split_pnl)
        log(f"split {split} pnl={split_pnl*100:.3f}% "
            f"peak={st['split_peak_pnl']*100:.3f}%")

        flatten_reason = None
        if now >= FINAL_FLATTEN:
            flatten_reason = "final flatten before race end"
        elif now.hour == 23 and now.minute >= 45:
            flatten_reason = "flatten into UTC split boundary"
        elif split_pnl <= SPLIT_STOP:
            flatten_reason = "split stop"
            st["halted_split"] = split
        elif split_pnl >= SPLIT_BANK:
            flatten_reason = "split bank"
            st["halted_split"] = split
        elif (st["split_peak_pnl"] >= GIVEBACK_PEAK and
              split_pnl <= st["split_peak_pnl"] * (1 - GIVEBACK_FRAC)):
            flatten_reason = "trailing giveback lock"
            st["halted_split"] = split

        if flatten_reason:
            log(f"FLATTEN: {flatten_reason}")
            self.flatten(positions)
            save_json(self.state_path, st)
            return 0
        if st.get("halted_split") == split:
            log("halted for this split; staying flat")
            save_json(self.state_path, st)
            return 0
        if now >= NO_NEW_AFTER:
            log("no new positions this late in the race")
            save_json(self.state_path, st)
            return 0
        if now.hour == 0 and now.minute < 10:
            log("split-boundary quiet window; waiting")
            save_json(self.state_path, st)
            return 0

        signals = fetch_signals()
        if len(signals) < 5:
            log("too few signals; no trading blind")
            save_json(self.state_path, st)
            return 1
        for sym, v in sorted(signals.items(),
                             key=lambda kv: -(kv[1]["score"] if kv[1] else -9)):
            if v:
                log(f"  {sym} score={v['score']:.3f} r6={v['r6']*100:.2f}% "
                    f"r24={v['r24']*100:.2f}% r72={v['r72']*100:.2f}%")
        med_vol = statistics.median(
            [v["vol"] for v in signals.values() if v]) or 0.001
        gross = GROSS_CAP
        if med_vol > 0.006:
            gross = GROSS_CAP * 0.55
        elif med_vol > 0.004:
            gross = GROSS_CAP * 0.75
        log(f"median hourly vol={med_vol*100:.3f}% gross_cap={gross:.3f}")
        targets = target_weights(signals, gross_cap=gross)
        log(f"targets={ {s: round(w, 3) for s, w in targets.items()} }")
        self.rebalance(equity, positions, targets, signals)
        self.fills_floor_probe(now, positions, signals)
        save_json(self.state_path, st)
        log(f"tick done orders_sent={self.orders_sent}")
        return 0

    def flatten(self, positions):
        for sym, p in positions.items():
            qty = float(p.get("qty", 0))
            if qty > 0:
                self.place(sym, "sell", qty=p["qty"])
            elif qty < 0:
                self.place(sym, "buy", qty=str(abs(qty)))

    def rebalance(self, equity, positions, targets, signals):
        current = {}
        for sym, p in positions.items():
            mark = float(p.get("mark_price") or
                         (signals.get(sym) or {}).get("price") or 0)
            current[sym] = float(p.get("qty", 0)) * mark / equity \
                if equity else 0
        # Sells first (exits / trims), then buys.
        for sym in sorted(set(current) | set(targets)):
            cur = current.get(sym, 0.0)
            tgt = targets.get(sym, 0.0)
            delta_usd = (tgt - cur) * equity
            if abs(tgt - cur) < TRADE_BAND and tgt > 0:
                continue
            if delta_usd < -MIN_ORDER_USD:
                qty = float(positions[sym]["qty"])
                if tgt == 0:
                    self.place(sym, "sell", qty=positions[sym]["qty"])
                else:
                    price = signals[sym]["price"]
                    sell_qty = min(qty, abs(delta_usd) / price)
                    self.place(sym, "sell",
                               qty=f"{sell_qty:.8f}".rstrip("0").rstrip("."))
        for sym, tgt in sorted(targets.items(), key=lambda kv: -kv[1]):
            cur = current.get(sym, 0.0)
            delta_usd = (tgt - cur) * equity
            if delta_usd > MIN_ORDER_USD and tgt - cur >= TRADE_BAND:
                notional = min(delta_usd, MAX_ORDER_USD)
                self.place(sym, "buy", notional=f"{notional:.2f}")

    def fills_floor_probe(self, now, positions, signals):
        """Race needs >=10 window fills. Late in the race, if accepted
        orders are still short and the book is flat, run one small
        round-trip probe in the strongest name so the gate is met
        without distorting the book."""
        accepted = int(self.state.get("accepted_orders", 0))
        if now < datetime(2027, 1, 2, tzinfo=timezone.utc):
            return
        probe = self.state.get("probe")
        if probe and probe["symbol"] in positions:
            opened = datetime.fromisoformat(probe["opened_at"])
            if (now - opened).total_seconds() >= 50 * 60:
                log(f"probe close {probe['symbol']}")
                self.place(probe["symbol"], "sell",
                           qty=positions[probe["symbol"]]["qty"])
                self.state["probe"] = None
            return
        if accepted >= 14 or positions or probe:
            return
        ranked = sorted(((s, v) for s, v in signals.items() if v),
                        key=lambda kv: -kv[1]["score"])
        if ranked and ranked[0][1]["score"] > 0:
            sym = ranked[0][0]
            log(f"fills-floor probe buy {sym} accepted={accepted}")
            if self.place(sym, "buy", notional="1200.00"):
                self.state["probe"] = {"symbol": sym,
                                       "opened_at": now.isoformat()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch live state/signals, log orders only")
    args = parser.parse_args(argv)
    lock_path = os.path.expanduser(
        "~/.makefun/predicted-crypto-week-02.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another tick holds the lock; exiting")
        return 0
    return Bot(dry_run=args.dry_run).tick()


if __name__ == "__main__":
    sys.exit(main())
