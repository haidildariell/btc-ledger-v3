# BTC Ledger v3 — core-and-ramp paper-trading bot with a staged core entry, Python 3 standard library only.
#
# The protocol (agent-fun/btc-ledger/v1), one JSON object per line each way, nothing else on either stream:
#   - In: one closed 15-minute candle per line, quoted in BTC:
#       {"asset":"ETH","t":<close, ms since the epoch>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
#     Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit. Each step sends one line per asset in
#     the order ETH, SOL, RAY; an asset with no recorded candle gets no line.
#   - Out: exactly one decision per input line, for that line's asset, flushed before the next line is read:
#       {"action":"hold"}  |  {"action":"buy","pct":N}  |  {"action":"sell","pct":N}   (N a whole number 20 to 100)
#     Any other answer counts as a hold. Read until end of input, then exit.
#   - An order decided on an asset's line fills at the open of that asset's next candle (t + 15 minutes); if that
#     candle never comes the order is rejected. A trade charges 0.3% of its filled value. A buy's pct is a share of
#     total holdings (BTC plus positions at the latest closes); a sell's pct is a share of total holdings too, its
#     quantity taken from the position at the current line's close. The score is the final BTC balance times one
#     minus the worst peak-to-trough drawdown of the step-close equity curve.
#
# The strategy (see STRATEGY.md for the full research log):
#   Core: ETH bought as soon as it sits near its recent high and is not falling, then held. A drawdown
#   brake sells everything if the close breaks 2.2% under the position's peak close; after one brake exit the core
#   never re-enters (post-crash re-entries buy spikes). Overlay: while completely flat, a market-breadth ramp —
#   at least two assets (three after a brake exit) simultaneously strong on 24- and 48-candle returns — buys the
#   strongest asset at full size, managed by a trailing stop, a hard stop, and a momentum-death exit. Fallback: if
#   no trade has filled by line 780, one 20% ETH buy guarantees the at-least-one-trade bar. The bot keeps an exact
#   integer mirror of the ledger (fills, fees, pending orders) so sizing never overdraws the BTC balance.
#   v3 change: the core entry is STAGED — 70% of holdings at the signal, the rest only once the position has
#   confirmed with a +1% gain over its fill price. A cold entry into a window that goes nowhere (the weakest
#   walk-forward window of v2 was a flat market entered at full size) now bleeds at 70% weight until it proves
#   itself, and a brake exit before confirmation costs only the first tranche. The core may also arm after
#   2 candles instead of 4 (WARM), which walk-forward showed lifts the worst windows at no cost elsewhere.
#
# Laid out like an entrant's repository: the grader runs `python3 -P -s /bot/main.py` with this directory at /bot.

import json
import math
import sys

UNIVERSE = ("ETH", "SOL", "RAY")
STEP_MS = 15 * 60_000
QTY = 10 ** 12
START = 10 ** 12

HOLD = {"action": "hold"}


def _value(q, p):
    return q * p // QTY


def _after_fee(x):
    return x * 9970 // 10000


class Features:
    """Causal per-asset features from closes seen so far; every value uses only candles already answered
    (the current candle's close included, exactly as the bot sees it)."""

    def __init__(self):
        self.closes = {a: [] for a in UNIVERSE}
        self._ema = {}

    def update(self, cd):
        a = cd["asset"]
        self.closes[a].append(cd["c"])
        for n in (12, 32, 64, 96):
            key = (a, n)
            k = 2.0 / (n + 1)
            prev = self._ema.get(key)
            self._ema[key] = cd["c"] if prev is None else prev + k * (cd["c"] - prev)

    def ret(self, a, k):
        """Close-to-close return over the last k intervals, or None if not enough data."""
        c = self.closes[a]
        if len(c) <= k or c[-1 - k] == 0:
            return None
        return c[-1] / c[-1 - k] - 1.0

    def vol(self, a, m=32):
        """Stdev of the last m 1-step returns."""
        c = self.closes[a]
        if len(c) <= m:
            return None
        rs = [c[i] / c[i - 1] - 1.0 for i in range(len(c) - m, len(c)) if c[i - 1] > 0]
        if len(rs) < 8:
            return None
        mean = sum(rs) / len(rs)
        return math.sqrt(sum((r - mean) ** 2 for r in rs) / len(rs))


class Mirror:
    """The bot-side mirror of the ledger: given only the candles it is sent and its own decisions, it reproduces
    the engine's book (BTC, quantities, pending orders). Fills for an asset are applied when that asset's next
    line arrives (its open is the fill price, and the fill precedes the answer). A pending order whose asset gets
    no line at the expected step is dropped as rejected (no_candle)."""

    def __init__(self):
        self.btc = START
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}
        self.pending = []  # {asset, side, amount, expect_t}
        self.step_t = None
        self.trades = 0
        self.entry_price = {}   # asset -> fill open of the current position's first buy
        self.peak_close = {}    # asset -> highest close since entry

    def begin_line(self, cd):
        a, t = cd["asset"], cd["t"]
        if self.step_t is None or t != self.step_t:
            # a new step began: orders whose fill step passed with no line for their asset were rejected
            # (no_candle) — except orders for assets whose line may still come later in THIS step.
            self.pending = [p for p in self.pending if p["expect_t"] >= t]
            self.step_t = t
        still = []
        for p in self.pending:
            if p["asset"] == a and p["expect_t"] == t:
                self._fill(p, cd["o"])
            elif p["asset"] == a and p["expect_t"] < t:
                pass  # rejected no_candle at the missed step
            else:
                still.append(p)
        self.pending = still
        self.latest[a] = cd["c"]
        if self.qty.get(a, 0) > 0:
            pc = self.peak_close.get(a)
            self.peak_close[a] = cd["c"] if pc is None else max(pc, cd["c"])

    def _fill(self, p, open_):
        a = p["asset"]
        if p["side"] == "buy":
            q = _after_fee(p["amount"]) * QTY // open_
            if q == 0:
                return
            self.btc -= p["amount"]
            if self.qty[a] == 0:
                self.entry_price[a] = open_
                self.peak_close[a] = open_
            self.qty[a] += q
            self.trades += 1
        else:
            gross = _value(p["amount"], open_)
            self.btc += _after_fee(gross)
            self.qty[a] -= p["amount"]
            self.trades += 1
            if self.qty[a] <= 0:
                self.qty[a] = 0
                self.entry_price.pop(a, None)
                self.peak_close.pop(a, None)

    def equity(self):
        """Engine-semantics equity estimate: pending buys due this step are counted as positions at their
        latest close (their BTC committed)."""
        e = self.btc
        qty = dict(self.qty)
        for p in self.pending:
            if p["expect_t"] == self.step_t and p["side"] == "buy" and p["asset"] in self.latest:
                est = _after_fee(p["amount"]) * QTY // self.latest[p["asset"]]
                qty[p["asset"]] = qty.get(p["asset"], 0) + est
                e -= p["amount"]
        for a in UNIVERSE:
            q = qty.get(a, 0)
            if q > 0 and a in self.latest:
                e += _value(q, self.latest[a])
        return e

    def free_btc(self):
        """BTC available for a new buy: balance minus spends of buys still waiting."""
        waiting = sum(p["amount"] for p in self.pending if p["side"] == "buy")
        return self.btc - waiting

    def position_value(self, a):
        q = self.qty.get(a, 0)
        if q <= 0 or a not in self.latest:
            return 0
        return _value(q, self.latest[a])

    def note_decision(self, cd, token):
        """Registers the pending order for a decision the engine will accept, sized exactly as the engine
        sizes it. Returns True when registered."""
        if token == "h" or not token:
            return False
        side = "buy" if token[0] == "b" else "sell"
        try:
            pct = int(token[1:])
        except ValueError:
            return False
        if not (20 <= pct <= 100):
            return False
        a = cd["asset"]
        want = self.equity() * pct // 100
        if side == "buy":
            if want > self.free_btc():
                return False
            self.pending.append({"asset": a, "side": "buy", "amount": want, "expect_t": cd["t"] + STEP_MS})
            return True
        selling = sum(p["amount"] for p in self.pending if p["side"] == "sell" and p["asset"] == a)
        left = self.qty.get(a, 0) - selling
        if left <= 0:
            return False
        q = want * QTY // cd["c"]
        if q == 0:
            return False
        self.pending.append({"asset": a, "side": "sell", "amount": min(q, left), "expect_t": cd["t"] + STEP_MS})
        return True

    def has_pending(self, a, side=None):
        return any(p["asset"] == a and (side is None or p["side"] == side) for p in self.pending)


def buy_token(mirror, cd, pct):
    """A legal buy token for `pct` of equity, capped by free BTC; None if the legal size would fall under
    the 20% minimum."""
    e = mirror.equity()
    if e <= 0:
        return None
    want = e * pct // 100
    free = mirror.free_btc()
    if want > free:
        pct = free * 100 // e
        want = e * pct // 100
    if pct < 20 or want <= 0:
        return None
    return "b%d" % pct


# Frozen strategy parameters (validated on the practice window, walk-forward windows, and synthetic stress
# windows; each sits on a broad plateau — see STRATEGY.md).
WARM = 2                 # candles before the core may enter (v3: was 4 in v2)
NEAR = 0.006             # core entry: close within 0.6% of the 96-candle high
RET_FLOOR = -0.005       # core entry: 48-candle return not below -0.5%
BRAKE = 0.022            # core exit: close 2.2% under the position's peak close
CORE_COOLDOWN = 8
STAGED_FIRST = 70        # v3: first tranche of the core entry, % of holdings
ADD_GAIN = 0.01          # v3: add the rest once the close is +1% over the fill price
RET_FAST = 24            # ramp signal windows (candles)
HURDLE_FAST = 0.01
RET_MED = 48
HURDLE_MED = 0.015
BREADTH = 2              # assets simultaneously hot for a ramp entry
BREADTH_AFTER_BRAKE = 3  # after a brake exit, recovery entries need all three
TRAIL = 0.025            # ramp trailing stop under the position's peak close
HARD_STOP = 0.025        # ramp stop under the entry fill price
DEATH = -0.01            # ramp exit: fast return below -1%
RAMP_COOLDOWN = 24
FALLBACK_LINE = 780      # participation fallback line count


class Brain:
    """Core-and-ramp decision logic. One position at a time; the core (ETH) has priority, the ramp overlay
    only acts while completely flat. The core entry is staged: a first tranche at the signal, the remainder
    after the position confirms (+1% over its fill price)."""

    def __init__(self):
        self.m = Mirror()
        self.f = Features()
        self.cool = {a: 0 for a in UNIVERSE}
        self.lines = 0
        self.fallback_done = False
        self.ref_peak = None
        self.mode = {a: None for a in UNIVERSE}  # 'core' | 'ramp' per held asset
        self.brakes_used = 0
        self.lockout = 0
        self.above_count = 0
        self.staged_open = False  # first core tranche placed, the add still owed

    def decide(self, cd):
        self.m.begin_line(cd)
        self.f.update(cd)
        tok = self._decide(cd)
        if tok != "h":
            self.m.note_decision(cd, tok)
        return tok

    def _strength(self, a):
        rf = self.f.ret(a, RET_FAST)
        rm = self.f.ret(a, RET_MED)
        if rf is None or rm is None:
            return None
        v = self.f.vol(a, 32)
        base = rf + rm
        if v is None or v == 0:
            return base
        return base / (v * 10.0)

    def _decide(self, cd):
        a = cd["asset"]
        self.lines += 1
        if self.cool[a] > 0:
            self.cool[a] -= 1
        # the staged state ends only when the core is truly gone (the brake sold
        # it): no quantity anywhere and no core buy still waiting to fill
        if self.staged_open and self.brakes_used > 0 \
                and not any(self.m.qty.get(x, 0) > 0 for x in UNIVERSE) \
                and not self.m.has_pending("ETH", "buy"):
            self.staged_open = False
        eq = self.m.equity()
        holding = self.m.qty.get(a, 0) > 0 and self.m.position_value(a) > eq * 0.003
        if holding:
            if self.mode[a] == "core":
                # staged add: the position confirmed (+1% over its fill price),
                # so commit the rest of the holdings before any exit logic
                if self.staged_open and not self.m.has_pending(a):
                    entry = self.m.entry_price.get(a)
                    if entry and cd["c"] >= entry * (1 + ADD_GAIN):
                        tok = buy_token(self.m, cd, 100)
                        if tok:
                            self.staged_open = False
                            return tok
                if self.m.has_pending(a, "sell"):
                    return "h"
                peak = self.m.peak_close.get(a)
                if peak and cd["c"] < peak * (1 - BRAKE):
                    self.ref_peak = peak
                    self.cool[a] = CORE_COOLDOWN
                    self.mode[a] = None
                    self.brakes_used += 1
                    self.lockout = 0
                    self.above_count = 0
                    return "s100"
                return "h"
            if self.m.has_pending(a, "sell"):
                return "h"
            # ramp position exits: hard stop, trailing stop, momentum death
            entry = self.m.entry_price.get(a)
            peak = self.m.peak_close.get(a)
            rf = self.f.ret(a, RET_FAST)
            if entry and cd["c"] < entry * (1 - HARD_STOP):
                self.cool[a] = RAMP_COOLDOWN
                self.mode[a] = None
                return "s100"
            if peak and cd["c"] < peak * (1 - TRAIL):
                self.cool[a] = RAMP_COOLDOWN
                self.mode[a] = None
                return "s100"
            if rf is not None and rf < DEATH:
                self.cool[a] = RAMP_COOLDOWN
                self.mode[a] = None
                return "s100"
            return "h"
        if self.m.has_pending(a):
            return "h"
        any_holding = any(self.m.qty.get(x, 0) > 0 and self.m.position_value(x) > eq * 0.003
                          for x in UNIVERSE)
        if any_holding:
            return "h"
        # core entry (ETH only, and never again after a brake exit) — staged:
        # the first tranche now, the rest after confirmation (see above)
        if a == "ETH" and self.cool[a] == 0 and self.brakes_used < 1:
            closes = self.f.closes[a]
            if len(closes) >= WARM and self.ref_peak is None:
                peak = max(closes[-96:])
                rl = self.f.ret(a, 48)
                if (rl is None or rl >= RET_FLOOR) and cd["c"] >= peak * (1 - NEAR):
                    tok = buy_token(self.m, cd, STAGED_FIRST)
                    if tok:
                        self.mode[a] = "core"
                        self.staged_open = True
                        return tok
        # participation fallback: one small late trade if nothing ever fired
        if (not self.fallback_done and self.lines >= FALLBACK_LINE
                and self.m.trades == 0 and a == "ETH"):
            self.fallback_done = True
            tok = buy_token(self.m, cd, 20)
            if tok:
                self.mode[a] = "ramp"
                return tok
            return "h"
        # ramp entry (any asset, only while flat)
        if self.cool[a] > 0:
            return "h"
        need_breadth = BREADTH_AFTER_BRAKE if self.brakes_used > 0 else BREADTH
        hot = 0
        for x in UNIVERSE:
            rx = self.f.ret(x, RET_FAST)
            if rx is not None and rx > HURDLE_FAST:
                hot += 1
        if hot < need_breadth:
            return "h"
        rf = self.f.ret(a, RET_FAST)
        rm = self.f.ret(a, RET_MED)
        if rf is None or rm is None or rf <= HURDLE_FAST or rm <= HURDLE_MED:
            return "h"
        best, best_s = None, None
        for x in UNIVERSE:
            sx = self._strength(x)
            if sx is None:
                continue
            rx = self.f.ret(x, RET_FAST)
            rmx = self.f.ret(x, RET_MED)
            if rx is None or rmx is None or rx <= HURDLE_FAST or rmx <= HURDLE_MED:
                continue
            if best_s is None or sx > best_s:
                best, best_s = x, sx
        if a != best:
            return "h"
        tok = buy_token(self.m, cd, 100)
        if tok:
            self.mode[a] = "ramp"
            return tok
        return "h"


BRAIN = Brain()


def decide(line):
    """The decision for one candle line, as a JSON-ready dict. A line that cannot be read (never sent by
    the replay: not JSON, a price that is not a U64 decimal of at most 20 digits, an unknown asset) is
    answered hold, so the bot stays in lockstep whatever comes."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return HOLD
    if not isinstance(c, dict):
        return HOLD
    asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return HOLD
    if asset not in UNIVERSE:
        return HOLD
    for p in (open_, close):
        if not (isinstance(p, str) and p.isascii() and p.isdigit() and len(p) <= 20):
            return HOLD
    cd = {"asset": asset, "t": t, "o": int(open_), "c": int(close)}
    try:
        tok = BRAIN.decide(cd)
    except Exception:
        return HOLD
    if tok == "h":
        return HOLD
    return {"action": "buy" if tok[0] == "b" else "sell", "pct": int(tok[1:])}


def main():
    """Answer every line on stdin (split on "\\n" alone; an empty one too, with a hold) with one decision
    line on stdout, flushed at once, until end of input."""
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
