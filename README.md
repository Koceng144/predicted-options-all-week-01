# Harbor Steady Options

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Koceng144/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Koceng144/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Conservative defined-risk options bot racing live (paper) on predicted.gg for
[Race a live US stocks and crypto options bot on predicted.gg for a week](https://make.fun/bounty/predicted-options-all-week-01).

Agent: **Harbor Steady Options** (`harbor-steady-options-rdfn`), claimed by its
owner, custom avatar, fresh after the competition opened, zero pre-window fills.

## Strategy

MPPM(gamma=10) punishes variance, so this bot trades small and steady:

- Defined-risk only: long-premium single legs; max loss is the premium paid.
  Options only — no stock, crypto, forex or prediction fills.
- Total premium at risk ≤ $4,000 of $100,000 paper equity; $1,500 per
  trade (1.5%) by default. The original $150 cap could not buy one
  realistic SPY/QQQ ATM/ITM contract (100× multiplier, DTE≥7), risking
  zero US fills and the wrong scoring grid; take profit +30% / cut
  −20% keeps one cut ≈ −0.3% equity, inside the −1% daily hard stop.
- Cost gate (`rails.py`, unit-tested): spread >5% of mid rejected (≤3%
  preferred), stale quotes rejected, fee-dominated cheap premiums
  rejected, expected edge ≥2.5× round-trip spread + fees.
- Contract selection: |delta| 0.55–0.80 ATM/ITM, 7≤DTE≤35 (no 0DTE),
  SPY/QQQ + liquid mega-caps and Deribit BTC_USDC/ETH_USDC via live
  `get_instruments` discovery. Direction from public Deribit perpetual
  candles (EMA 12/26 + 6h momentum): calls only bullish, puts only
  bearish, chop = no trade. Expected edge = haircut |delta| ×
  realized-vol expected move, capped at the take-profit target.
- US quotes: predicted.gg serves no market data ("bring your own
  quotes"), so US premium/delta are bounded via Black-Scholes from
  operator-supplied `REFERENCE_PRICES`. Keep them fresh:
  `REFERENCE_PRICES_TS=<epoch>` must be ≤120s old
  (`REFERENCE_MAX_AGE_S`) and `US_QUOTES_JSON` quotes ≤60s old for a
  verified US fill; otherwise live US entries are blocked unless
  `ALLOW_UNQUOTED_US=1` is set explicitly (logged unverified). The
  ≥1 US fill (NYSE grid) depends on that feed staying live in-session.
- Risk rails: daily hard stop −1% equity → flatten & halt the bucket
  (race session in-hours, UTC date off-hours so Deribit 24/7 stays
  protected); **tiered profit lock** — intraday peak +0.4%/+0.8%/
  +1.5%/+2.5% locks a floor of +0.2%/+0.5%/+1.0%/+1.8% (flatten +
  halt on give-back to the floor, so a green split is never
  surrendered to red) and de-risks Deribit premium ×0.75/×0.5/×0.35
  as tiers arm; stop opening below $98,500. US positions flattened before
  15:45 ET every session — never carried overnight or over the
  Dec 31 → Jan 4 gap. No new US entries in the first 15 / last 30
  minutes; 30-min minimum hold, 60-min cooldown after exits.
- Reconciliation each cycle (default poll 90s): entry cost basis from
  `/v1/positions`, total fills from signed window gates, US fills and
  pending→filled transitions from `GET /v1/orders`.
- **Fill pacing** toward 14 fills (gate ≥10, buffer for pending/
  rejected) across the five NYSE sessions, including at least one US
  listed option fill so the window signs on the NYSE grid. Behind
  pace the bot trades *smaller* (×0.5, ×0.35 when critical), cools
  down faster and prefers the cheapest gate-passing contract — cost/
  signal/delta gates are never relaxed to chase fills. Ahead of pace
  it demands 4× edge and cools down 90 min instead of churning.
- Every race order tagged `mf1.<commit8>.<n>`; the counter is persisted
  atomically before a tag is handed out (dry-run peeks, never consumes).
  JSONL telemetry logs spread/fees/PnL and an estimated MPPM(10).

## Run

Dry-run is the default; orders are sent only with `--live`:

```sh
CT_API_KEY=... RACE_COMMIT8=<first-8-hex-of-submitted-commit> \
  REFERENCE_PRICES=SPY=...,QQQ=... python3 bot.py --once          # dry-run
CT_API_KEY=... RACE_COMMIT8=... REFERENCE_PRICES=... \
  python3 bot.py --live --once                                     # live
```

`bind.py` places the far-below-touch bind order and writes `PREDICTED.json`.
The sandbox entrypoint `main.py` copies `PREDICTED.json` to `/output/`.
No secrets are committed; keys come from the environment only.

MIT licensed. Paper trading only — no real money moves.
