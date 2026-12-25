"""Hourly momentum rotation bot for the agent-fun/bars-replay/v1 protocol.

Reads one JSON line at a time from stdin: a hello message describing the
universe, capital and caps, then one batch per hourly bar carrying the bars,
the fills of earlier orders and the account.  Answers every batch with
exactly one reply line holding the orders decided on that bar.

Strategy, in one paragraph: rank every symbol by a volatility-adjusted blend
of its 6h, 12h and 24h momentum plus its distance above an 18-bar EMA, hold
at most the two strongest symbols that clear a score floor, and scale the
total exposure by market breadth (the share of symbols rising over 12h and
trading above their EMA), from a roughly 2% probe to about 14% at full
breadth.  Below 45% breadth no full position opens; the bot keeps only the
small probe in the single strongest symbol and rotates it after a minimum
hold when another symbol leads by a clear margin, so it stays active without
committing capital to a falling market.  Each position carries a hard stop
against its average cost, a take-profit that harvests hourly bounces, and a
trailing stop against its peak close since entry; a stopped symbol is banned
from re-entry for a few bars.  Rebalancing runs every four bars with a
minimum hold and hysteresis, while stops are checked on every bar.
Everything is deterministic: no clock, no network, no randomness, only the
bars the harness sends.
"""

import json
import math
import sys

# --- strategy parameters (one per line, tuned on the dev window) ---
TOP_N = 2
W_MOM_6 = 0.30
W_MOM_12 = 0.35
W_MOM_24 = 0.35
EMA_SPAN = 18
EXPOSURE_FLOOR = 0.02
EXPOSURE_SPAN = 0.12
BREADTH_POWER = 1.5
PER_SYMBOL_CAP = 0.10
STOP_LOSS = -0.014
TRAILING_STOP = 0.010
TAKE_PROFIT = 0.012
REGIME_BREADTH = 0.45
STOP_COOLDOWN_BARS = 6
TAKE_COOLDOWN_BARS = 4
MIN_HOLD_BARS = 10
REBALANCE_BAND = 0.012
REBALANCE_EVERY = 4
SCORE_FLOOR = 0.30
PROBE_MIN_HOLD = 10
EXIT_SCORE = -0.01
MAX_SLIPPAGE_BPS = 50
CASH_BUFFER = 0.98


def ema(values, span):
    """Exponential moving average of a close series, seeded with its mean."""
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    seed = values[:span] if len(values) >= span else values
    level = sum(seed) / len(seed)
    for value in values[len(seed):]:
        level += k * (value - level)
    return level


def pct_change(values, lookback):
    """Fractional change over the last `lookback` bars, or None if short."""
    if len(values) <= lookback:
        return None
    base = values[-1 - lookback]
    if base <= 0:
        return None
    return values[-1] / base - 1.0


def realised_vol(values, lookback):
    """Standard deviation of hourly log returns over the lookback window."""
    window = values[-(lookback + 1):]
    if len(window) < 3:
        return 0.01
    returns = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / len(returns)
    return math.sqrt(variance)


class Bot:
    """Stateful strategy: price history, position ages, peaks and bans."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.caps = hello.get("caps", {}) or {}
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.history = {name: [] for name in self.symbols}
        self.latest_close = {}
        self.entry_seq = {}
        self.peak_close = {}
        self.banned_until = {}
        self.seq = -1
        self.cash = 0
        self.equity = 0
        self.positions = {}

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol):
        """Current value of a held position in quote units (0 when flat)."""
        holding = self.positions.get(symbol)
        close = self.latest_close.get(symbol)
        meta = self.symbols.get(symbol)
        if not holding or close is None or meta is None:
            return 0
        scale = 10 ** self.quote_scale
        denom = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return holding["qty"] * close * scale // denom

    def min_notional(self):
        fees = self.hello.get("fees", {}) or {}
        for source in (fees, self.caps):
            for key in ("min_notional_quote_units", "min_notional", "min_order_quote_units"):
                if key in source:
                    return int(source[key])
        return 0

    # -- signal ----------------------------------------------------------
    def score(self, symbol):
        """Volatility-adjusted momentum score, or None without history."""
        closes = self.history.get(symbol, [])
        if len(closes) < 13:
            return None
        mom6 = pct_change(closes, 6) or 0.0
        mom12 = pct_change(closes, 12) or 0.0
        mom24 = pct_change(closes, 24)
        if mom24 is None:
            mom24 = mom12
        trend_level = ema(closes, EMA_SPAN)
        trend = closes[-1] / trend_level - 1.0 if trend_level else 0.0
        blend = W_MOM_6 * mom6 + W_MOM_12 * mom12 + W_MOM_24 * mom24 + 0.5 * trend
        vol = realised_vol(closes, 12)
        return blend / (vol + 0.002)

    def breadth(self):
        """Share of symbols rising over 12h and above their EMA."""
        counted = 0
        rising = 0
        for symbol, closes in self.history.items():
            if len(closes) < 13:
                continue
            counted += 1
            mom12 = pct_change(closes, 12) or 0.0
            level = ema(closes, EMA_SPAN)
            if mom12 > 0 and level and closes[-1] > level:
                rising += 1
        if counted == 0:
            return 0.0
        return rising / counted

    def target_weights(self, scores):
        """Desired portfolio weights from the ranking and the breadth cap."""
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        breadth_value = self.breadth()
        exposure = EXPOSURE_FLOOR + EXPOSURE_SPAN * (breadth_value ** BREADTH_POWER)
        if breadth_value < REGIME_BREADTH:
            # Weak regime: no full positions, only the rotating probe.  A
            # held probe is kept for its minimum hold, then rotated only
            # when another symbol leads it by a clear score margin.
            held = [(name, value) for name, value in ranked if name in self.positions]
            if held:
                name, value = held[0]
                age = self.seq - self.entry_seq.get(name, self.seq)
                leader, leader_score = ranked[0]
                if age >= PROBE_MIN_HOLD and leader != name and leader_score - value > 0.3:
                    if self.seq >= self.banned_until.get(leader, -1):
                        return {leader: EXPOSURE_FLOOR}
                return {name: EXPOSURE_FLOOR}
            for symbol, value in ranked:
                if self.seq < self.banned_until.get(symbol, -1):
                    continue
                return {symbol: EXPOSURE_FLOOR}
            return {}
        max_weight = int(self.caps.get("max_weight_bps", 10000)) / 10000.0
        per_symbol = min(PER_SYMBOL_CAP, max_weight * 0.97)
        max_positions = int(self.caps.get("max_open_positions", TOP_N) or TOP_N)
        chosen = []
        slots = min(TOP_N, max_positions)
        # Hysteresis first: a held symbol that still clears the score floor
        # keeps its slot, so a mere rank swap never forces a round trip.
        for symbol, value in ranked:
            if len(chosen) >= slots:
                break
            if symbol in self.positions and value > SCORE_FLOOR:
                chosen.append((symbol, value))
        for symbol, value in ranked:
            if len(chosen) >= slots:
                break
            if value <= SCORE_FLOOR:
                continue
            if symbol in dict(chosen):
                continue
            if self.seq < self.banned_until.get(symbol, -1):
                continue
            chosen.append((symbol, value))
        if not chosen:
            # Probe rotation: stay lightly invested in the strongest symbol
            # even when nothing clears the floor, but keep an existing probe
            # for a minimum hold instead of chasing every rank change.
            held = [name for name, _ in ranked if name in self.positions]
            for symbol in held:
                age = self.seq - self.entry_seq.get(symbol, self.seq)
                banned = self.seq < self.banned_until.get(symbol, -1)
                if age < PROBE_MIN_HOLD and not banned:
                    return {symbol: min(EXPOSURE_FLOOR, per_symbol)}
            for symbol, value in ranked:
                if self.seq < self.banned_until.get(symbol, -1):
                    continue
                return {symbol: min(EXPOSURE_FLOOR, per_symbol)}
            return {}
        weights = {}
        total_score = sum(value + 0.25 for _, value in chosen)
        for symbol, value in chosen:
            share = (value + 0.25) / total_score
            weights[symbol] = min(per_symbol, exposure * share)
        return weights

    # -- order construction ----------------------------------------------
    def decide(self):
        if self.seq < self.warmup_bars or self.equity <= 0:
            return []
        scores = {}
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                scores[symbol] = value
        if not scores:
            return []
        targets = self.target_weights(scores)
        rebalance_bar = (self.seq - self.warmup_bars) % REBALANCE_EVERY == 0
        orders = []
        # Exits and trims first: stops, trailing stops, dropped symbols and
        # overweight positions all sell before any buy is sized.
        for symbol in sorted(self.positions):
            holding = self.positions[symbol]
            value = self.position_value(symbol)
            if value <= 0 or holding["qty"] <= 0:
                continue
            closes = self.history.get(symbol, [])
            close = closes[-1] if closes else None
            if close is not None:
                peak = self.peak_close.get(symbol, close)
                self.peak_close[symbol] = max(peak, close)
            pnl = value / holding["cost"] - 1.0 if holding["cost"] > 0 else 0.0
            peak = self.peak_close.get(symbol)
            drawdown = close / peak - 1.0 if close and peak else 0.0
            age = self.seq - self.entry_seq.get(symbol, self.seq)
            target_value = targets.get(symbol, 0.0) * self.equity
            reason = None
            if pnl <= STOP_LOSS:
                reason = "stop"
            elif pnl >= TAKE_PROFIT:
                reason = "take"
            elif drawdown <= -TRAILING_STOP and pnl > 0:
                reason = "trail"
            elif rebalance_bar and symbol not in targets and (age >= MIN_HOLD_BARS or scores.get(symbol, 0.0) < EXIT_SCORE):
                reason = "rotate"
            elif rebalance_bar and value - target_value > REBALANCE_BAND * self.equity:
                reason = "trim"
            if reason is None:
                continue
            if reason in ("stop", "trail", "take"):
                sell_value = value
                cooldown = TAKE_COOLDOWN_BARS if reason == "take" else STOP_COOLDOWN_BARS
                self.banned_until[symbol] = self.seq + cooldown
                self.peak_close.pop(symbol, None)
            elif reason == "rotate":
                sell_value = value
            else:
                sell_value = value - target_value
            qty = int(holding["qty"] * sell_value / value)
            qty = max(0, min(holding["qty"], qty))
            if qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
        # Buys: only with cash already on hand, since sell proceeds from
        # this same reply never fund a buy in this protocol.
        spendable = int(self.cash * CASH_BUFFER) if rebalance_bar else 0
        floor = self.min_notional()
        for symbol in sorted(targets, key=lambda name: -targets[name]):
            if spendable <= 0:
                break
            target_value = targets[symbol] * self.equity
            held_value = self.position_value(symbol)
            gap = target_value - held_value
            if gap <= REBALANCE_BAND * self.equity:
                continue
            amount = int(min(gap, spendable))
            if amount <= 0 or amount < floor:
                continue
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spendable -= amount
        max_orders = int(self.caps.get("max_orders_per_bar", 20) or 20)
        # Sells keep priority when the per-bar order cap binds.
        sells = [order for order in orders if order["side"] == "sell"]
        buys = [order for order in orders if order["side"] == "buy"]
        trimmed = (sells + buys)[:max_orders]
        for index, order in enumerate(trimmed):
            order["client_id"] = "o%d-%d" % (self.seq, index)
        # Stable wire order: sells first, then buys, each as built above.
        return trimmed

    # -- protocol ---------------------------------------------------------
    def apply_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[symbol] = close
            series = self.history.setdefault(symbol, [])
            series.append(float(close))
            if len(series) > 96:
                del series[:-96]
        account = batch.get("account", {}) or {}
        self.cash = int(account.get("cash_quote_units", 0))
        self.equity = int(account.get("equity_quote_units", self.cash))
        seen = {}
        for entry in account.get("positions", []):
            seen[entry["symbol"]] = {
                "qty": int(entry["qty"]),
                "cost": int(entry.get("cost_quote_units", 0)),
            }
        for symbol in seen:
            if symbol not in self.positions:
                self.entry_seq[symbol] = self.seq
                closes = self.history.get(symbol, [])
                if closes:
                    self.peak_close[symbol] = closes[-1]
        for symbol in list(self.entry_seq):
            if symbol not in seen:
                self.entry_seq.pop(symbol, None)
                self.peak_close.pop(symbol, None)
        self.positions = seen


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(message)
            reply = {"type": "reply", "seq": int(message["seq"]), "orders": bot.decide()}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
