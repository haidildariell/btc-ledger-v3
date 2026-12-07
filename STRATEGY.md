# Strategy — BTC Ledger v3

Paper-trade ETH, SOL and RAY against BTC over 288 fifteen-minute candles. Start: 1 BTC.
Fee 0.3% per fill; an order's pct (20–100) is a share of total holdings; score = final BTC ×
(1 − worst peak-to-trough drawdown of the step-close equity curve). The final window is unseen
future data, so this entry is built for robustness first and practice-window fit second.

## What changed vs v2 (the named gap, and the patch)

Diagnosis first. v2's weakest walk-forward window (steps 48–144) is a flat market: ETH +0.04%
over 96 steps. v2 entered at 100% on candle 3, rode a 1.61% equity drawdown to a 0.9896 final,
and scored 0.9737 — the loss was structural, not bad luck: a full-size cold entry into a window
that goes nowhere bleeds through the drawdown multiplier plus fees. The same full-size entry is
also what the hostile stress windows punish (reversed market 0.9409, sign-flipped 0.9401,
injected −8% crash 0.9615).

v3 therefore keeps the v2 architecture untouched — ETH core with a one-shot 2.2% drawdown
brake, breadth-gated ramp overlay while flat, line-780 participation fallback, exact integer
ledger mirror — and changes only how the core position is opened:

1. Staged core entry. The core buys 70% of holdings at the entry signal, not 100%. The
   remaining ~30% is committed only once the position has confirmed: a close at least +1%
   over the entry fill price. If the brake fires first, the loss was taken at 70% weight;
   if the window turns out flat, the unconfirmed remainder never gets exposed at all.
2. WARM 4 → 2. The core may arm after 2 candles instead of 4. Across the walk-forward
   windows this lifted the worst windows (the earliest, flattest ones) at no measured cost
   anywhere else; the parameter sits on the same plateau as v2's sensitivity sweep found
   for warm 2–8.

Everything else — brake 2.2%, near-high band 0.6%, ret48 floor −0.5%, ramp hurdles
(+1.0% / +1.5%, breadth 2, 3 after a brake), ramp exits (2.5% hard / 2.5% trailing / −1%
momentum death), fallback — is v2's, byte for byte in behaviour.

## Validation (practice window, exact integer accounting, kit engine)

- Full window: score 1.0617 BTC (final 1.0811, worst drawdown 1.80%, 2 trades, fees 0.62%).
  Verified end-to-end through the kit's own ledger engine: 1,061,662,076,007 pBTC, matching
  the lab simulator to the last integer; the repo bot's 864 decisions are token-identical
  to the lab strategy's, and two grader-style runs (`python3 -P -s`) are byte-identical.
- Walk-forward, five 96-step windows (cold start each): 0.9832 / 0.9862 / 0.9892 / 1.0103 /
  1.0631 — worst 0.9832, mean 1.0064. (v2: worst 0.9737, mean 1.0047.) Expanding windows:
  worst 0.9832 (v2: 0.9779). Every walk-forward window improved or held.
- Synthetic stress (insurance paths the practice window never triggers): reversed market
  0.9657 (v2 0.9409), sign-flipped 0.9591 (v2 0.9401), block-shuffled chop 1.0579 across
  three seeds (v2 1.058–1.066), injected −8% crash 1.0064 with the final balance above 1.0
  (v2 0.9615), driftless noise 0.949–0.990 across three seeds (v2 0.953–0.990).
  Worst score across all 15 evaluation windows: 0.9511 (v2: 0.9401); mean 1.0068
  (v2: 1.0022).
- The honest cost: on the practice window itself v3 scores 1.0617 vs v2's 1.0702 (−0.85%).
  That is the insurance premium — the second tranche misses the first +1% of a clean
  rally. It buys +1 to +4.5 points of score in flat, falling and crashing windows, which
  is the right trade for a single unseen final window: the score there is decided by
  whichever regime Dec 11–14 happens to be, and v3's floor is higher in all of them.
- Parameter plateau: first tranche 65–75%, add-gain 0.8–1.2% and warm 2–4 all land within
  ±0.3% of the chosen point on the full window with walk-forward worst 0.981–0.984 —
  the chosen values are mid-plateau, not a fitted spike.

## What was tested and rejected for v3

- Take-profit trim on the core (sell 50% at +5–7%): banks profit but amputates the rally —
  practice 1.052–1.061 and no stress gain over the staged entry.
- Profit ratchet (brake tightens to 1.6% after +5%): fires inside the practice window's
  own noise, practice 1.0400.
- Core rotation / switching to the strongest asset mid-position: chop stress collapsed
  to 0.8707; fee drag plus whipsaw.
- Satellite second position (80% ETH + 20% SOL/RAY): dilutes the core, walk-forward
  worst fell to 0.9720.
- Core on SOL or RAY instead of ETH: their path drawdowns (3.6% / 4.7%) whipsaw the
  brake — walk-forward worst 0.918–0.931.
- Solo ramp (breadth 1) and looser post-brake recovery (breadth 2 after a brake,
  faster re-entry): reversed/noise stress fell to 0.89–0.97; v2's strictness is load-bearing.
- Volatility-scaled brake: practice-identical, stress strictly worse (crash 0.9352).
- Hindsight-optimal schedules (the dev board's top is a tie block of identical
  1.4295 BTC scores — full-information fits of the practice path): they cannot exist
  causally on the final window and were not chased.

## Risks

The final window may be a clean, immediate rally — the one regime where v2's full-size
entry beats v3 by ~0.9%. In every other tested regime (flat, choppy, falling, crashing,
drifting noise) v3 finishes ahead, and its worst observed outcome across all synthetic
and walk-forward windows is 0.949 of the starting BTC versus v2's 0.940. If ETH
specifically crashes while SOL or RAY moon, the core-first priority can still miss the
first leg; the overlay only takes over once the core is out.
