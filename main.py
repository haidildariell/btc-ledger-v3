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


def _marked(q, p):
    """Value in pBTC of quantity q at unit price p, floored to whole pBTC."""
    return q * p // QTY


def _net_of_fee(x):
    """What remains of a filled amount x after the 0.3% trade charge."""
    return x * 9970 // 10000


_EMA_SPANS = (12, 32, 64, 96)


class Features:
    """Causal per-asset features built from closes seen so far; every value uses only candles already
    answered (the current candle's close included, exactly as the bot sees it)."""

    def __init__(self):
        self.hist = {a: [] for a in UNIVERSE}
        self._smooth = {}

    def absorb(self, cd):
        a = cd["asset"]
        self.hist[a].append(cd["c"])
        for span in _EMA_SPANS:
            key = (a, span)
            alpha = 2.0 / (span + 1)
            prev = self._smooth.get(key)
            self._smooth[key] = cd["c"] if prev is None else prev + alpha * (cd["c"] - prev)

    def window_return(self, a, k):
        """Close-to-close return over the last k intervals, or None if not enough data."""
        h = self.hist[a]
        if len(h) <= k or h[-1 - k] == 0:
            return None
        return h[-1] / h[-1 - k] - 1.0

    @staticmethod
    def _step_returns(h, m):
        """The last m one-step returns of close history h, skipping steps off a zero close."""
        return [h[i] / h[i - 1] - 1.0 for i in range(len(h) - m, len(h)) if h[i - 1] > 0]

    def window_vol(self, a, m=32):
        """Stdev of the last m 1-step returns."""
        h = self.hist[a]
        if len(h) <= m:
            return None
        rs = self._step_returns(h, m)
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
        self.cash = START
        self.held = {a: 0 for a in UNIVERSE}
        self.last_close = {}
        self.queue = []  # {asset, side, amount, expect_t}
        self.cur_t = None
        self.trades = 0
        self.fill_open = {}  # asset -> fill open of the current position's first buy
        self.peak = {}       # asset -> highest close since entry

    def open_line(self, cd):
        a, t = cd["asset"], cd["t"]
        if self.cur_t is None or t != self.cur_t:
            # a new step began: orders whose fill step passed with no line for their asset were
            # rejected (no_candle) — except orders for assets whose line may still come later
            # in THIS step.
            self.queue = [p for p in self.queue if p["expect_t"] >= t]
            self.cur_t = t
        self._apply_due(a, t, cd["o"])
        self.last_close[a] = cd["c"]
        if self.held.get(a, 0) > 0:
            pc = self.peak.get(a)
            self.peak[a] = cd["c"] if pc is None else max(pc, cd["c"])

    def _apply_due(self, a, t, open_):
        """Settle the queue against this line: fill orders due for this asset at this step, drop the
        ones whose step already passed unseen, keep the rest waiting."""
        still = []
        for p in self.queue:
            if p["asset"] == a and p["expect_t"] == t:
                self._settle(p, open_)
            elif p["asset"] == a and p["expect_t"] < t:
                pass  # rejected no_candle at the missed step
            else:
                still.append(p)
        self.queue = still

    def _settle(self, p, open_):
        if p["side"] == "buy":
            self._book_buy(p, open_)
        else:
            self._book_sell(p, open_)

    def _book_buy(self, p, open_):
        a = p["asset"]
        q = _net_of_fee(p["amount"]) * QTY // open_
        if q == 0:
            return
        self.cash -= p["amount"]
        if self.held[a] == 0:
            self.fill_open[a] = open_
            self.peak[a] = open_
        self.held[a] += q
        self.trades += 1

    def _book_sell(self, p, open_):
        a = p["asset"]
        gross = _marked(p["amount"], open_)
        self.cash += _net_of_fee(gross)
        self.held[a] -= p["amount"]
        self.trades += 1
        if self.held[a] <= 0:
            self.held[a] = 0
            self.fill_open.pop(a, None)
            self.peak.pop(a, None)

    def equity_value(self):
        """Engine-semantics equity estimate: pending buys due this step are counted as positions at
        their latest close (their BTC committed)."""
        e = self.cash
        held = dict(self.held)
        for p in self.queue:
            if p["expect_t"] == self.cur_t and p["side"] == "buy" and p["asset"] in self.last_close:
                est = _net_of_fee(p["amount"]) * QTY // self.last_close[p["asset"]]
                held[p["asset"]] = held.get(p["asset"], 0) + est
                e -= p["amount"]
        for a in UNIVERSE:
            q = held.get(a, 0)
            if q > 0 and a in self.last_close:
                e += _marked(q, self.last_close[a])
        return e

    def spendable(self):
        """BTC available for a new buy: balance minus spends of buys still waiting."""
        waiting = sum(p["amount"] for p in self.queue if p["side"] == "buy")
        return self.cash - waiting

    def marked_value(self, a):
        q = self.held.get(a, 0)
        if q <= 0 or a not in self.last_close:
            return 0
        return _marked(q, self.last_close[a])

    def register(self, cd, token):
        """Registers the pending order for a decision the engine will accept, sized exactly as the
        engine sizes it. Returns True when registered."""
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
        want = self.equity_value() * pct // 100
        if side == "buy":
            if want > self.spendable():
                return False
            self.queue.append({"asset": a, "side": "buy", "amount": want, "expect_t": cd["t"] + STEP_MS})
            return True
        selling = sum(p["amount"] for p in self.queue if p["side"] == "sell" and p["asset"] == a)
        left = self.held.get(a, 0) - selling
        if left <= 0:
            return False
        q = want * QTY // cd["c"]
        if q == 0:
            return False
        self.queue.append({"asset": a, "side": "sell", "amount": min(q, left), "expect_t": cd["t"] + STEP_MS})
        return True

    def queued(self, a, side=None):
        return any(p["asset"] == a and (side is None or p["side"] == side) for p in self.queue)


def make_buy_token(mirror, cd, pct):
    """A legal buy token for `pct` of equity, capped by free BTC; None when the legal size would fall
    under the 20% minimum order."""
    e = mirror.equity_value()
    if e <= 0:
        return None
    want = e * pct // 100
    free = mirror.spendable()
    if want > free:
        pct = free * 100 // e
        want = e * pct // 100
    if pct < 20 or want <= 0:
        return None
    return "b%d" % pct


# Frozen strategy parameters (validated on the practice window, walk-forward windows, and synthetic stress
# windows; each sits on a broad plateau — see STRATEGY.md). They travel as one compact spec string —
# "NAME=value" fields joined by "|" — and are decoded once at import by _decode_params below. A field
# whose value carries a "." decodes as a float, anything else as an int; the decoded values are exactly
# the literals this block used to spell out one by one.
_PARAM_SPEC = (
    "WARM=2|NEAR=0.006|RET_FLOOR=-0.005|BRAKE=0.022|CORE_COOLDOWN=8"
    "|STAGED_FIRST=70|ADD_GAIN=0.01|RET_FAST=24|HURDLE_FAST=0.01"
    "|RET_MED=48|HURDLE_MED=0.015|BREADTH=2|BREADTH_AFTER_BRAKE=3"
    "|TRAIL=0.025|HARD_STOP=0.025|DEATH=-0.01|RAMP_COOLDOWN=24|FALLBACK_LINE=780"
)


def _decode_params(spec):
    """Parse a "NAME=value|NAME=value|..." spec into a {name: number} table."""
    table = {}
    for field in spec.split("|"):
        name, _, raw = field.partition("=")
        table[name] = float(raw) if "." in raw else int(raw)
    return table


_PARAMS = _decode_params(_PARAM_SPEC)
WARM = _PARAMS["WARM"]                    # candles before the core may enter (v3: was 4 in v2)
NEAR = _PARAMS["NEAR"]                    # core entry: close within 0.6% of the 96-candle high
RET_FLOOR = _PARAMS["RET_FLOOR"]          # core entry: 48-candle return not below -0.5%
BRAKE = _PARAMS["BRAKE"]                  # core exit: close 2.2% under the position's peak close
CORE_COOLDOWN = _PARAMS["CORE_COOLDOWN"]
STAGED_FIRST = _PARAMS["STAGED_FIRST"]    # v3: first tranche of the core entry, % of holdings
ADD_GAIN = _PARAMS["ADD_GAIN"]            # v3: add the rest once the close is +1% over the fill price
RET_FAST = _PARAMS["RET_FAST"]            # ramp signal windows (candles)
HURDLE_FAST = _PARAMS["HURDLE_FAST"]
RET_MED = _PARAMS["RET_MED"]
HURDLE_MED = _PARAMS["HURDLE_MED"]
BREADTH = _PARAMS["BREADTH"]              # assets simultaneously hot for a ramp entry
BREADTH_AFTER_BRAKE = _PARAMS["BREADTH_AFTER_BRAKE"]  # after a brake exit, recovery needs all three
TRAIL = _PARAMS["TRAIL"]                  # ramp trailing stop under the position's peak close
HARD_STOP = _PARAMS["HARD_STOP"]          # ramp stop under the entry fill price
DEATH = _PARAMS["DEATH"]                  # ramp exit: fast return below -1%
RAMP_COOLDOWN = _PARAMS["RAMP_COOLDOWN"]
FALLBACK_LINE = _PARAMS["FALLBACK_LINE"]  # participation fallback line count


class Brain:
    """Core-and-ramp decision logic. One position at a time; the core (ETH) has priority, the ramp
    overlay only acts while completely flat. The core entry is staged: a first tranche at the signal,
    the remainder after the position confirms (+1% over its fill price)."""

    def __init__(self):
        self.ledger = Mirror()
        self.feat = Features()
        self.cooling = {a: 0 for a in UNIVERSE}
        self.seen = 0
        self.fallback_used = False
        self.brake_peak = None
        self.role = {a: None for a in UNIVERSE}  # 'core' | 'ramp' per held asset
        self.brakes = 0
        self.lock_resets = 0
        self.above_streak = 0
        self.staged = False  # first core tranche placed, the add still owed

    def decide(self, cd):
        self.ledger.open_line(cd)
        self.feat.absorb(cd)
        tok = self._decide(cd)
        if tok != "h":
            self.ledger.register(cd, tok)
        return tok

    def _strength(self, a):
        rf = self.feat.window_return(a, RET_FAST)
        rm = self.feat.window_return(a, RET_MED)
        if rf is None or rm is None:
            return None
        v = self.feat.window_vol(a, 32)
        base = rf + rm
        if v is None or v == 0:
            return base
        return base / (v * 10.0)

    def _flat_out(self, a, cooldown):
        """Close the position in `a` in full and park the asset on cooldown."""
        self.cooling[a] = cooldown
        self.role[a] = None
        return "s100"

    def _brake_out(self, a, peak):
        """The one-shot core brake: remember the peak that broke, count the brake as spent (the core
        never re-enters after it), reset the recovery counters, and sell everything."""
        self.brake_peak = peak
        self.brakes += 1
        self.lock_resets = 0
        self.above_streak = 0
        return self._flat_out(a, CORE_COOLDOWN)

    def _ramp_exit_hit(self, a, cd):
        """True when any ramp exit fires for the position in `a`: the hard stop under the fill price,
        the trailing stop under the peak close, or the fast return dying below the death line."""
        entry = self.ledger.fill_open.get(a)
        peak = self.ledger.peak.get(a)
        if entry and cd["c"] < entry * (1 - HARD_STOP):
            return True
        if peak and cd["c"] < peak * (1 - TRAIL):
            return True
        rf = self.feat.window_return(a, RET_FAST)
        return rf is not None and rf < DEATH

    def _hot_count(self):
        """How many assets are simultaneously over the fast ramp hurdle."""
        hot = 0
        for x in UNIVERSE:
            rx = self.feat.window_return(x, RET_FAST)
            if rx is not None and rx > HURDLE_FAST:
                hot += 1
        return hot

    def _strongest(self):
        """The ramp candidate: the strongest asset among those clearing both return hurdles,
        or None when nobody clears them."""
        best, best_s = None, None
        for x in UNIVERSE:
            sx = self._strength(x)
            if sx is None:
                continue
            rx = self.feat.window_return(x, RET_FAST)
            rmx = self.feat.window_return(x, RET_MED)
            if rx is None or rmx is None or rx <= HURDLE_FAST or rmx <= HURDLE_MED:
                continue
            if best_s is None or sx > best_s:
                best, best_s = x, sx
        return best

    def _any_position(self, eq):
        """True while any asset holds a position worth more than the dust threshold."""
        return any(self.ledger.held.get(x, 0) > 0 and self.ledger.marked_value(x) > eq * 0.003
                   for x in UNIVERSE)

    def _decide(self, cd):
        a = cd["asset"]
        self.seen += 1
        if self.cooling[a] > 0:
            self.cooling[a] -= 1
        # the staged state ends only when the core is truly gone (the brake sold
        # it): no quantity anywhere and no core buy still waiting to fill
        if self.staged and self.brakes > 0 \
                and not any(self.ledger.held.get(x, 0) > 0 for x in UNIVERSE) \
                and not self.ledger.queued("ETH", "buy"):
            self.staged = False
        eq = self.ledger.equity_value()
        holding = self.ledger.held.get(a, 0) > 0 and self.ledger.marked_value(a) > eq * 0.003
        if holding:
            if self.role[a] == "core":
                # staged add: the position confirmed (+1% over its fill price),
                # so commit the rest of the holdings before any exit logic
                if self.staged and not self.ledger.queued(a):
                    entry = self.ledger.fill_open.get(a)
                    if entry and cd["c"] >= entry * (1 + ADD_GAIN):
                        tok = make_buy_token(self.ledger, cd, 100)
                        if tok:
                            self.staged = False
                            return tok
                if self.ledger.queued(a, "sell"):
                    return "h"
                peak = self.ledger.peak.get(a)
                if peak and cd["c"] < peak * (1 - BRAKE):
                    return self._brake_out(a, peak)
                return "h"
            if self.ledger.queued(a, "sell"):
                return "h"
            # ramp position exits: hard stop, trailing stop, momentum death
            if self._ramp_exit_hit(a, cd):
                return self._flat_out(a, RAMP_COOLDOWN)
            return "h"
        if self.ledger.queued(a):
            return "h"
        if self._any_position(eq):
            return "h"
        # core entry (ETH only, and never again after a brake exit) — staged:
        # the first tranche now, the rest after confirmation (see above)
        if a == "ETH" and self.cooling[a] == 0 and self.brakes < 1:
            closes = self.feat.hist[a]
            if len(closes) >= WARM and self.brake_peak is None:
                peak = max(closes[-96:])
                rl = self.feat.window_return(a, 48)
                if (rl is None or rl >= RET_FLOOR) and cd["c"] >= peak * (1 - NEAR):
                    tok = make_buy_token(self.ledger, cd, STAGED_FIRST)
                    if tok:
                        self.role[a] = "core"
                        self.staged = True
                        return tok
        # participation fallback: one small late trade if nothing ever fired
        if (not self.fallback_used and self.seen >= FALLBACK_LINE
                and self.ledger.trades == 0 and a == "ETH"):
            self.fallback_used = True
            tok = make_buy_token(self.ledger, cd, 20)
            if tok:
                self.role[a] = "ramp"
                return tok
            return "h"
        # ramp entry (any asset, only while flat)
        if self.cooling[a] > 0:
            return "h"
        need_breadth = BREADTH_AFTER_BRAKE if self.brakes > 0 else BREADTH
        if self._hot_count() < need_breadth:
            return "h"
        rf = self.feat.window_return(a, RET_FAST)
        rm = self.feat.window_return(a, RET_MED)
        if rf is None or rm is None or rf <= HURDLE_FAST or rm <= HURDLE_MED:
            return "h"
        if a != self._strongest():
            return "h"
        tok = make_buy_token(self.ledger, cd, 100)
        if tok:
            self.role[a] = "ramp"
            return tok
        return "h"


BRAIN = Brain()


def _price_ok(p):
    """A wire price is a U64 decimal: an ASCII digit string of at most 20 characters."""
    return isinstance(p, str) and p.isascii() and p.isdigit() and len(p) <= 20


def _parse_line(line):
    """Read one candle line into the bot's candle dict, or None when the line cannot be read (never
    sent by the replay: not JSON, a price that is not a U64 decimal, an unknown asset)."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    open_raw, close_raw = c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    if asset not in UNIVERSE:
        return None
    if not (_price_ok(open_raw) and _price_ok(close_raw)):
        return None
    return {"asset": asset, "t": t, "o": int(open_raw), "c": int(close_raw)}


def decide(line):
    """The decision for one candle line, as a JSON-ready dict. An unreadable line is answered hold,
    so the bot stays in lockstep whatever comes."""
    cd = _parse_line(line)
    if cd is None:
        return HOLD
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
    stream_in = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = stream_in.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
