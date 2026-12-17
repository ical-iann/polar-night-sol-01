#!/usr/bin/env python3
"""Polar Night SOL: a defensive hourly rotation bot.

Self-contained agent-fun/bars-replay/v1 speaker (JSON lines on stdin/stdout).
Idea: start diversified but not fully invested, then let breadth decide how
much cash to keep. Relative strength picks the names, a washout bonus lets a
stabilising dip back in, and hard/trailing stops cut losers. Rebalances are
spaced out and thresholded so fees stay a rounding error. No clock, no
network, no randomness: the same bars always produce the same orders.
"""
import json
import math
import sys

MAX_SLIP_BUY = 300
MAX_SLIP_SELL = 900
MIN_TRADE_USD = 25.0
REBALANCE_EVERY = 12
WEIGHT_BAND = 0.06
MAX_NAME_WEIGHT = 0.22


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.unit = 10 ** self.quote_scale  # quote units per 1 USDC
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.closes = {s: [] for s in self.symbols}
        self.peaks = {}       # symbol -> highest close since position seen
        self.counter = 0
        self.fills_seen = 0
        self.last_exposure = None
        self.last_rebalance = -99

    # ---------- market maths ----------
    def ret(self, sym, bars):
        """Return in bps over the last `bars` closes (shorter if young)."""
        h = self.closes[sym]
        if len(h) < 2:
            return 0.0
        k = min(bars, len(h) - 1)
        if h[-1 - k] <= 0:
            return 0.0
        return (h[-1] / h[-1 - k] - 1.0) * 10000.0

    def vol_bps(self, sym):
        h = self.closes[sym][-13:]
        if len(h) < 4:
            return 60.0
        rs = [math.log(h[i] / h[i - 1]) for i in range(1, len(h)) if h[i - 1] > 0]
        if len(rs) < 3:
            return 60.0
        m = sum(rs) / len(rs)
        var = sum((r - m) ** 2 for r in rs) / len(rs)
        return math.sqrt(var) * 10000.0

    def ema_gap_bps(self, sym, span=18):
        h = self.closes[sym]
        if len(h) < 3:
            return 0.0
        alpha = 2.0 / (span + 1.0)
        e = h[0]
        for p in h[1:]:
            e += alpha * (p - e)
        return (h[-1] / e - 1.0) * 10000.0 if e > 0 else 0.0

    def score(self, sym):
        """Relative-strength score in bps-ish units; higher is better."""
        r1 = self.ret(sym, 1)
        r3 = self.ret(sym, 3)
        r6 = self.ret(sym, 6)
        r12 = self.ret(sym, 12)
        r24 = self.ret(sym, 24)
        s = 0.08 * r3 + 0.22 * r6 + 0.40 * r12 + 0.30 * r24
        s += 0.08 * clamp(self.ema_gap_bps(sym), -400.0, 400.0)
        s -= 0.30 * max(0.0, self.vol_bps(sym) - 60.0)
        # Washout: a deep short drop that has stopped falling earns a bonus,
        # but a still-falling knife does not.
        if r6 < -320.0 and r1 > 30.0 and r3 > -60.0:
            s += 80.0
        elif r12 < -550.0 and r3 > 90.0:
            s += 60.0
        if r1 < -220.0:
            s -= 90.0  # fresh leg down: stand aside this bar
        return s

    def regime(self):
        """(exposure 0..1, breadth) from the whole universe."""
        if len(self.closes[self.symbols[0]]) < 3:
            # Cold start: per-name targets sit below the weight band, so
            # the first twelve bars are an observation window. Twelve
            # hours of breadth are worth more than a blind first fill.
            return 0.34, 0.5
        r6 = sorted(self.ret(s, 6) for s in self.symbols)
        r12 = sorted(self.ret(s, 12) for s in self.symbols)
        med6 = r6[len(r6) // 2]
        med12 = r12[len(r12) // 2]
        breadth = sum(1 for s in self.symbols if self.ret(s, 6) > 0) / len(self.symbols)
        breadth12 = sum(1 for s in self.symbols if self.ret(s, 12) > 0) / len(self.symbols)
        # Cash brake: exposure follows the median coin, not the best coin.
        # The switch is deliberately sharp: near-full in a confirmed rise
        # (that is what beating buy-and-hold takes), mostly cash in a fall.
        if med12 < -220.0 or breadth12 <= 0.15:
            exposure = 0.10
        elif med12 < -80.0 or breadth12 < 0.35:
            exposure = 0.24
        elif med12 < 40.0:
            exposure = 0.44 if breadth >= 0.4 else 0.34
        elif med12 < 170.0:
            exposure = 0.70 if breadth >= 0.5 else 0.56
        else:
            exposure = 0.90 if breadth >= 0.57 else 0.74
        if med6 < -320.0:
            exposure = min(exposure, 0.18)
        elif med6 > 260.0 and med12 > 40.0:
            exposure = max(exposure, 0.82)
        return clamp(exposure, 0.05, 0.92), breadth

    # ---------- account helpers ----------
    def value_usd(self, sym, qty):
        meta = self.meta[sym]
        h = self.closes[sym]
        if not h or qty <= 0:
            return 0.0
        raw = qty * h[-1] * self.unit // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return raw / self.unit

    def avg_cost_price(self, sym, qty, cost_units):
        meta = self.meta[sym]
        if qty <= 0:
            return None
        return cost_units * 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])) / (qty * self.unit)

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy_order(self, sym, usd):
        return {"side": "buy", "client_id": self.next_id(), "symbol": sym,
                "notional_quote_units": str(int(usd * self.unit)),
                "max_slippage_bps": MAX_SLIP_BUY}

    def sell_order(self, sym, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": sym,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIP_SELL}

    # ---------- decision ----------
    def decide(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(float(int(bar["c"])))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1
        if seq < self.warmup:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"]) / self.unit
        equity = int(account["equity_quote_units"]) / self.unit
        if equity <= 0:
            return []
        held = {}
        for pos in account.get("positions", []):
            held[pos["symbol"]] = (int(pos["qty"]), int(pos["cost_quote_units"]))
        for sym in list(self.peaks):
            if sym not in held:
                del self.peaks[sym]
        for sym in held:
            if self.closes[sym]:
                self.peaks[sym] = max(self.peaks.get(sym, 0.0), self.closes[sym][-1])

        orders = []
        sold = set()

        # 1) Stops first: they run every bar, rebalance or not.
        for sym in sorted(held):
            qty, cost = held[sym]
            h = self.closes[sym]
            if not h:
                continue
            avg = self.avg_cost_price(sym, qty, cost)
            pnl_bps = (h[-1] / avg - 1.0) * 10000.0 if avg else 0.0
            peak = self.peaks.get(sym, h[-1])
            from_peak = (h[-1] / peak - 1.0) * 10000.0 if peak > 0 else 0.0
            peak_gain = (peak / avg - 1.0) * 10000.0 if avg else 0.0
            # Disaster stops only: hourly noise must not shake the book out.
            reason = (
                pnl_bps <= -680.0
                or (peak_gain >= 520.0 and from_peak <= -320.0)
                or (pnl_bps <= -360.0 and self.ret(sym, 6) < -520.0)
            )
            if reason and self.value_usd(sym, qty) >= MIN_TRADE_USD:
                orders.append(self.sell_order(sym, qty))
                sold.add(sym)

        exposure, breadth = self.regime()
        bar_no = seq - self.warmup
        invested = 1.0 - cash / equity if equity else 0.0
        # Emergency brake: de-risk only, at most once per rebalance cycle,
        # when the tape has clearly broken and we are still heavily in.
        emergency = (
            bar_no >= 6
            and bar_no - self.last_rebalance >= REBALANCE_EVERY
            and exposure <= 0.24
            and invested >= 0.42
        )
        # No mid-cycle scale-up: in this tape a six-hour bounce is as often
        # a trap as a trend, so buys wait for the scheduled pass.
        scale_up = False
        due = bar_no == 0 or bar_no % REBALANCE_EVERY == 0 or emergency
        if not due:
            # Trade-count insurance, independent of the rebalance clock:
            # rotate a slice (or open a small probe) if fills are scarce.
            if bar_no in (30, 42, 54) and self.fills_seen < 11:
                if held:
                    weakest = min((s for s in held if s not in sold),
                                  key=lambda s: self.score(s), default=None)
                    if weakest is not None:
                        slice_qty = int(held[weakest][0] * 0.3)
                        if slice_qty > 0 and self.value_usd(weakest, slice_qty) >= MIN_TRADE_USD:
                            orders.append(self.sell_order(weakest, slice_qty))
                    strongest = max((s for s in self.symbols if s != weakest),
                                    key=lambda s: self.score(s), default=None)
                    if strongest is not None:
                        usd = min(0.05 * equity, cash * 0.5)
                        if usd >= MIN_TRADE_USD:
                            orders.append(self.buy_order(strongest, usd))
                elif cash > 0.2 * equity:
                    ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
                    for sym in ranked[:2]:
                        usd = 0.06 * equity
                        if usd >= MIN_TRADE_USD:
                            orders.append(self.buy_order(sym, usd))
            self.last_exposure = exposure
            return orders[:16]
        self.last_exposure = exposure
        self.last_rebalance = bar_no

        # 3) Target book: top names by score, sized by rank and regime.
        ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
        if bar_no == 0:
            targets = {s: exposure / len(self.symbols) for s in self.symbols}
        else:
            if exposure < 0.20:
                keep = 3
            elif exposure < 0.42:
                keep = 4
            else:
                keep = 6
            chosen = []
            for sym in ranked:
                if len(chosen) >= keep:
                    break
                # In a weak tape a name must earn its place; in a strong
                # tape relative strength alone is enough.
                if exposure < 0.42 and self.score(sym) < -30.0 and sym not in held:
                    continue
                chosen.append(sym)
            # Hysteresis: a held name just outside the cut keeps a half
            # target instead of being sold in full on one noisy ranking.
            shares = [0.23, 0.20, 0.18, 0.15, 0.13, 0.11][:len(chosen)]
            total = sum(shares) or 1.0
            targets = {sym: min(MAX_NAME_WEIGHT, exposure * sh / total)
                       for sym, sh in zip(chosen, shares)}
            for sym in held:
                if sym not in targets and self.score(sym) > -360.0 and exposure >= 0.24:
                    qty = held[sym][0]
                    weight = self.value_usd(sym, qty) / equity if equity else 0.0
                    targets[sym] = weight * 0.5

        # 4) Trim / exit overweight and dropped names (not on a scale-up).
        for sym in sorted(held) if not scale_up else []:
            if sym in sold:
                continue
            qty, _cost = held[sym]
            value = self.value_usd(sym, qty)
            weight = value / equity if equity else 0.0
            target = targets.get(sym, 0.0)
            if weight - target > WEIGHT_BAND and value >= MIN_TRADE_USD:
                frac = clamp((weight - target) / weight, 0.0, 1.0) if weight > 0 else 1.0
                sell_qty = qty if frac > 0.92 else int(qty * frac)
                if sell_qty > 0 and self.value_usd(sym, sell_qty) >= MIN_TRADE_USD:
                    orders.append(self.sell_order(sym, sell_qty))
                    sold.add(sym)

        # 5) Buy underweight targets with the cash actually on hand
        #    (same-bar sell proceeds do not fund buys).
        spendable = cash * 0.985
        for sym in ranked:
            if sym not in targets or sym in sold:
                continue
            qty = held.get(sym, (0, 0))[0]
            weight = self.value_usd(sym, qty) / equity if equity else 0.0
            gap = targets[sym] - weight
            if gap <= WEIGHT_BAND:
                continue
            usd = min(gap * equity, spendable)
            if usd >= MIN_TRADE_USD:
                orders.append(self.buy_order(sym, usd))
                spendable -= usd

        return orders[:16]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
