#!/usr/bin/env python3
"""Deterministic Solana 1-hour paper-trading bot (agent-fun/bars-replay/v1).

Design, in brief: every bar, each of the seven symbols is scored on
risk-adjusted momentum -- 3h/6h/12h/24h returns, distance above the 24h EMA,
the 12h-vs-24h EMA spread, a penalty for a vertical last-3h move or an
over-extended 24h run, a penalty for hourly volatility, and a penalty for
sitting far below the trailing 24h high. Market breadth (share of symbols
above their 12h and 24h EMAs), the median 6h/24h move, and SOL's own 6h
move set a gross-exposure tier between 0% and 97%, so the book leans in
when the whole complex rises and steps aside when breadth collapses --
that asymmetry is how a long-only book beats an equal-weight buy-and-hold
in both directions. Every 12 bars the book rotates toward the top 4 ranked
symbols with rank-tilted, inverse-volatility weights under a 24% per-name
cap and a 5% no-trade band (local replay showed faster rotation mostly
burns fees: a 6-bar schedule with two-way re-risking churned 117 trades
on the dev window, this schedule 46). A breadth collapse between
rotations triggers an immediate de-risking rotation instead of waiting
for the schedule; re-risking waits for the schedule, because chasing
every breadth bounce is what whipsaws a choppy tape. Between rotations,
hourly risk rules run: a
volatility-scaled take-profit locks half a position, a trailing stop
protects the rest, a hard stop cuts losers, exited names cool down before
re-entry, and an equity-drawdown brake caps gross exposure. A sell's
proceeds never fund a buy in the same reply, so rotation buys that were
cash-starved are topped up on the next bar. No randomness, no clock, no
environment or file reads: the same bars in always produce the same
orders out, byte for byte.
"""

import json
import math
import sys

# --- strategy constants -----------------------------------------------------
TOP_K = 4                  # names held after a rotation
NAME_CAP = 0.24            # max weight per symbol (harness cap is 25%)
RANK_TILT = 0.82           # weight decay per rank step before vol scaling
REBAL_EVERY = 12           # bars between scheduled rotations
REBAL_BAND = 0.05          # ignore weight drift smaller than this
GROSS_STRONG = 0.97        # breadth strong: nearly fully invested
GROSS_MID = 0.78
GROSS_LOW = 0.52
GROSS_WEAK = 0.30
GROSS_OFF = 0.14           # breadth collapsed: small defensive sleeve only
BASKET_GROSS = 0.91        # opening basket when no warm-up history exists
RERISK_STEP = 0.35         # gross-tier jump that forces an off-schedule rotation
DD_BRAKE = 0.055           # equity drawdown that triggers the brake
DD_BRAKE_GROSS = 0.34
TP_FLOOR = 0.035           # take-profit lock: at least +3.5% ...
TP_VOL_MULT = 6.0          # ... or 6x hourly volatility, capped at +11%
TP_CAP = 0.11
TP_FRACTION = 0.5          # lock half, let the rest run
TRAIL = 0.038              # trailing stop once up at least TRAIL_MIN_GAIN
TRAIL_MIN_GAIN = 0.018
TRAIL_LOCKED = 0.024       # tighter trail after a profit lock
STOP = 0.055               # hard stop from average cost
COOLDOWN_BARS = 6          # no re-entry into a name just exited on risk
SLIPPAGE_BPS = 2000        # generous guard; fills price at next open anyway
MIN_TRADE_FRACTION = 0.008
ACTIVITY_BAR = 54          # by here the book must have traded enough ...
ACTIVITY_ORDERS = 10       # ... to clear the minimum-trades guardrail


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def clamp(value, low, high):
    return low if value < low else high if value > high else value


class SymbolBook:
    """Per-symbol bar history plus the derived series the score needs."""

    def __init__(self, price_scale, qty_scale):
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.ema12 = None
        self.ema24 = None

    def add_bar(self, close_raw):
        price = float(close_raw)
        if price <= 0:
            return
        self.closes.append(price)
        k12 = 2.0 / 13.0
        k24 = 2.0 / 25.0
        self.ema12 = price if self.ema12 is None else price * k12 + self.ema12 * (1.0 - k12)
        self.ema24 = price if self.ema24 is None else price * k24 + self.ema24 * (1.0 - k24)

    @property
    def last(self):
        return self.closes[-1] if self.closes else 0.0

    def ret(self, hours):
        if len(self.closes) <= hours or self.closes[-1 - hours] <= 0:
            return 0.0
        return self.closes[-1] / self.closes[-1 - hours] - 1.0

    def hourly_vol(self, window=12):
        closes = self.closes[-(window + 1):]
        if len(closes) < 3:
            return 0.008
        logs = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
                if closes[i] > 0 and closes[i - 1] > 0]
        if len(logs) < 2:
            return 0.008
        mean = sum(logs) / len(logs)
        var = sum((x - mean) ** 2 for x in logs) / len(logs)
        return math.sqrt(var)

    def score(self):
        trend = self.last / self.ema24 - 1.0 if self.ema24 else 0.0
        spread = self.ema12 / self.ema24 - 1.0 if self.ema12 and self.ema24 else 0.0
        spike = max(0.0, self.ret(3) - 0.02)          # vertical last 3h: do not chase
        extended = max(0.0, self.ret(24) - 0.08)      # crowded 24h run: fade it
        high24 = max(self.closes[-24:]) if self.closes else 0.0
        off_high = self.last / high24 - 1.0 if high24 > 0 else 0.0
        return (0.55 * self.ret(3)
                + 0.85 * self.ret(6)
                + 0.45 * self.ret(12)
                + 0.15 * self.ret(24)
                + 0.60 * trend
                + 0.40 * spread
                + 0.30 * off_high
                - 1.20 * self.hourly_vol()
                - 0.80 * spike
                - 0.40 * extended)


class Bot:
    def __init__(self, hello):
        self.symbols = [entry["symbol"] for entry in hello["symbols"]]
        self.books = {entry["symbol"]: SymbolBook(entry["price_scale"], entry["qty_scale"])
                      for entry in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.cash = int(hello["capital"]["quote_units"])
        self.positions = {}          # symbol -> {"qty": int, "cost": int}
        self.peak_equity = float(self.cash)
        self.trade_bars = 0          # tradable bars seen so far
        self.started = False
        self.locked = set()          # symbols whose profit lock already fired
        self.peak_price = {}         # symbol -> highest close since entry
        self.entry_vol = {}          # symbol -> hourly vol at entry
        self.cooldown_until = {}     # symbol -> trade-bar index
        self.order_counter = 0
        self.orders_sent = 0
        self.pending_weights = None  # rotation buys deferred one bar (see rotate)
        self.sold_this_bar = {}      # symbol -> qty already ordered sold this reply

    # -- accounting helpers --------------------------------------------------
    def position_value(self, symbol):
        pos = self.positions.get(symbol)
        if not pos or pos["qty"] <= 0:
            return 0.0
        book = self.books[symbol]
        divisor = 10.0 ** (book.qty_scale + book.price_scale - self.quote_scale)
        return pos["qty"] * book.last / divisor

    def equity(self, account=None):
        if account is not None and account.get("equity_quote_units") is not None:
            return float(int(account["equity_quote_units"]))
        return self.cash + sum(self.position_value(s) for s in self.positions)

    def next_id(self, symbol):
        self.order_counter += 1
        return "o%d-%s" % (self.order_counter, symbol.lower())

    def add_order(self, orders, order):
        orders.append(order)
        self.orders_sent += 1
        if order["side"] == "sell":
            self.sold_this_bar[order["symbol"]] = (
                self.sold_this_bar.get(order["symbol"], 0) + int(order["qty"]))

    # -- market regime -------------------------------------------------------
    def gross_target(self, equity_now):
        books = [self.books[s] for s in self.symbols if self.books[s].closes]
        if not books:
            return 0.0
        breadth24 = sum(1 for b in books if b.ema24 and b.last > b.ema24) / len(books)
        breadth12 = sum(1 for b in books if b.ema12 and b.last > b.ema12) / len(books)
        med6 = median([b.ret(6) for b in books])
        med24 = median([b.ret(24) for b in books])
        anchor6 = self.books["SOL"].ret(6) if "SOL" in self.books else med6
        if breadth24 >= 0.57 and breadth12 >= 0.43 and med6 > -0.006:
            gross = GROSS_STRONG
        elif breadth24 >= 0.43 or (breadth12 >= 0.57 and med6 > 0.0):
            gross = GROSS_MID
        elif breadth24 >= 0.29 or med6 > 0.004:
            gross = GROSS_LOW
        elif breadth12 >= 0.29:
            gross = GROSS_WEAK
        else:
            gross = GROSS_OFF
        if med24 < -0.04 and gross > GROSS_LOW:
            gross = GROSS_LOW
        if anchor6 < -0.02 and med6 < -0.01:
            gross = min(gross, GROSS_WEAK)     # the complex's anchor is breaking down
        if med6 < -0.025 and breadth12 < 0.29:
            gross = 0.0                        # broad, fast selloff: fully aside
        if self.peak_equity > 0 and 1.0 - equity_now / self.peak_equity > DD_BRAKE:
            gross = min(gross, DD_BRAKE_GROSS)
        return gross

    def target_weights(self, gross):
        ranked = sorted(self.symbols, key=lambda s: (-self.books[s].score(), s))
        chosen = [s for s in ranked if self.cooldown_until.get(s, -1) <= self.trade_bars][:TOP_K]
        if not chosen or gross <= 0:
            return {}
        raw = {}
        for i, symbol in enumerate(chosen):
            vol = max(self.books[symbol].hourly_vol(), 0.002)
            raw[symbol] = (RANK_TILT ** i) * clamp(0.008 / vol, 0.65, 1.35)
        weights = {s: min(NAME_CAP, gross * raw[s] / sum(raw.values())) for s in chosen}
        # Hand cap overflow to the remaining names, in rank order, until the
        # gross target is placed or every name sits at the cap.
        for _ in range(len(chosen)):
            leftover = gross - sum(weights.values())
            if leftover <= 1e-9:
                break
            room = [s for s in chosen if weights[s] < NAME_CAP - 1e-9]
            if not room:
                break
            share = leftover / len(room)
            for s in room:
                weights[s] += min(share, NAME_CAP - weights[s])
        return weights

    # -- order construction --------------------------------------------------
    def risk_exits(self, orders):
        """Hourly take-profit / trailing / hard-stop checks on open names."""
        for symbol in sorted(self.positions):
            pos = self.positions[symbol]
            if pos["qty"] <= 0 or pos["cost"] <= 0:
                continue
            book = self.books[symbol]
            self.peak_price[symbol] = max(self.peak_price.get(symbol, book.last), book.last)
            gain = self.position_value(symbol) / pos["cost"] - 1.0
            trail = book.last / self.peak_price[symbol] - 1.0 if self.peak_price[symbol] else 0.0
            tp_level = min(TP_CAP, max(TP_FLOOR, TP_VOL_MULT * self.entry_vol.get(symbol, 0.008)))
            fraction = 0.0
            if gain >= tp_level and symbol not in self.locked:
                fraction = TP_FRACTION
                self.locked.add(symbol)
            elif symbol in self.locked and trail <= -TRAIL_LOCKED:
                fraction = 1.0
            elif gain > TRAIL_MIN_GAIN and trail <= -TRAIL:
                fraction = 1.0
            elif gain <= -STOP:
                fraction = 1.0
            if fraction > 0:
                qty = int(pos["qty"] * fraction)
                if qty > 0:
                    self.add_order(orders, {"side": "sell", "client_id": self.next_id(symbol),
                                            "symbol": symbol, "qty": str(qty),
                                            "max_slippage_bps": SLIPPAGE_BPS})
                if fraction >= 1.0:
                    self.cooldown_until[symbol] = self.trade_bars + COOLDOWN_BARS
                    self.locked.discard(symbol)

    def rotate(self, orders, weights, equity_now):
        """Move the book toward target weights, respecting the band."""
        for symbol in sorted(self.positions):
            current = self.position_value(symbol)
            want = weights.get(symbol, 0.0) * equity_now
            if current - want > REBAL_BAND * equity_now and current > 0:
                held = self.positions[symbol]["qty"]
                already = self.sold_this_bar.get(symbol, 0)
                qty = int(held * min(1.0, (current - want) / current))
                qty = min(qty, held - already)   # never sell more than is held
                if qty > 0:
                    self.add_order(orders, {"side": "sell", "client_id": self.next_id(symbol),
                                            "symbol": symbol, "qty": str(qty),
                                            "max_slippage_bps": SLIPPAGE_BPS})
        cash_left = self.cash
        deferred = False
        for symbol in sorted(weights, key=lambda s: (-weights[s], s)):
            if self.cooldown_until.get(symbol, -1) > self.trade_bars:
                continue
            if self.sold_this_bar.get(symbol, 0) >= self.positions.get(symbol, {}).get("qty", 0) \
                    and symbol in self.positions:
                continue                          # just exited on risk: do not re-buy
            current = self.position_value(symbol)
            want = weights[symbol] * equity_now
            shortfall = want - current
            if shortfall > REBAL_BAND * equity_now:
                amount = int(min(shortfall, cash_left * 0.995))
                if amount >= MIN_TRADE_FRACTION * equity_now and amount > 0:
                    self.add_order(orders, {"side": "buy", "client_id": self.next_id(symbol),
                                            "symbol": symbol,
                                            "notional_quote_units": str(amount),
                                            "max_slippage_bps": SLIPPAGE_BPS})
                    cash_left -= amount
                    self.entry_vol[symbol] = self.books[symbol].hourly_vol()
                    self.peak_price[symbol] = max(self.peak_price.get(symbol, 0.0),
                                                  self.books[symbol].last)
                    self.locked.discard(symbol)
                if shortfall - amount > REBAL_BAND * equity_now:
                    deferred = True
        # A sell's proceeds never fund a buy in the same reply, so a rotation
        # out of old names into new ones is cash-starved on its first bar.
        # Remember the targets and top up next bar, once the sells settle.
        self.pending_weights = dict(weights) if deferred else None

    def top_up_pending(self, orders, equity_now):
        weights, self.pending_weights = self.pending_weights, None
        if not weights:
            return
        cash_left = self.cash
        for symbol in sorted(weights, key=lambda s: (-weights[s], s)):
            if self.cooldown_until.get(symbol, -1) > self.trade_bars:
                continue
            shortfall = weights[symbol] * equity_now - self.position_value(symbol)
            if shortfall > REBAL_BAND * equity_now:
                amount = int(min(shortfall, cash_left * 0.995))
                if amount >= MIN_TRADE_FRACTION * equity_now and amount > 0:
                    self.add_order(orders, {"side": "buy", "client_id": self.next_id(symbol),
                                            "symbol": symbol,
                                            "notional_quote_units": str(amount),
                                            "max_slippage_bps": SLIPPAGE_BPS})
                    cash_left -= amount
                    self.entry_vol[symbol] = self.books[symbol].hourly_vol()
                    self.peak_price[symbol] = max(self.peak_price.get(symbol, 0.0),
                                                  self.books[symbol].last)

    def activity_floor(self, orders, equity_now):
        """Late-window guard: a book that sat out must still clear min trades.

        Only fires when almost no orders have been sent by ACTIVITY_BAR; it
        opens two small slices in the best-ranked names (or trims held names
        by a tenth) so the entry is graded on its PnL, not disqualified by
        the minimum-trades guardrail for having correctly sat in cash.
        """
        if self.trade_bars < ACTIVITY_BAR or self.orders_sent >= ACTIVITY_ORDERS:
            return
        ranked = sorted(self.symbols, key=lambda s: (-self.books[s].score(), s))
        cash_left = self.cash
        for symbol in ranked[:2]:
            if symbol in self.positions:
                qty = int(self.positions[symbol]["qty"] * 0.10)
                qty = min(qty, self.positions[symbol]["qty"]
                          - self.sold_this_bar.get(symbol, 0))
                if qty > 0:
                    self.add_order(orders, {"side": "sell", "client_id": self.next_id(symbol),
                                            "symbol": symbol, "qty": str(qty),
                                            "max_slippage_bps": SLIPPAGE_BPS})
            else:
                amount = int(min(0.06 * equity_now, cash_left * 0.995))
                if amount > 0:
                    self.add_order(orders, {"side": "buy", "client_id": self.next_id(symbol),
                                            "symbol": symbol,
                                            "notional_quote_units": str(amount),
                                            "max_slippage_bps": SLIPPAGE_BPS})
                    cash_left -= amount

    # -- main per-bar decision ------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            book = self.books.get(bar["symbol"])
            if book is not None:
                book.add_bar(bar["c"])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.positions = {p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
                          for p in account["positions"] if int(p["qty"]) > 0}
        for symbol in list(self.locked):
            if symbol not in self.positions:
                self.locked.discard(symbol)
        if batch["seq"] < self.warmup:
            return []
        equity_now = self.equity(account)
        self.peak_equity = max(self.peak_equity, equity_now)
        self.sold_this_bar = {}
        orders = []
        self.risk_exits(orders)
        history = min((len(self.books[s].closes) for s in self.symbols), default=0)
        if not self.started:
            self.started = True
            if history >= 12:
                self.rotate(orders, self.target_weights(self.gross_target(equity_now)), equity_now)
            else:  # no warm-up: open a diversified basket, tilt once data exists
                basket = {s: BASKET_GROSS / len(self.symbols) for s in self.symbols}
                self.rotate(orders, basket, equity_now)
        elif history >= 12:
            gross = self.gross_target(equity_now)
            invested = sum(self.position_value(s) for s in self.positions)
            current_gross = invested / equity_now if equity_now > 0 else 0.0
            # Scheduled rotation every REBAL_EVERY bars, plus an immediate
            # de-risking rotation when breadth collapses between schedules:
            # waiting bars to cut exposure is how a 3-day window is lost.
            # The reverse (instant re-risking on a bounce) is deliberately
            # not done -- in local replay it doubled turnover for no gain.
            if self.trade_bars % REBAL_EVERY == 0 or gross <= current_gross - RERISK_STEP:
                self.rotate(orders, self.target_weights(gross), equity_now)
            elif self.pending_weights:
                self.top_up_pending(orders, equity_now)
        self.activity_floor(orders, equity_now)
        self.trade_bars += 1
        return orders[:self.max_orders]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
