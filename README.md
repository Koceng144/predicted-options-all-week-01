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
- Total premium at risk ≤ $500 of $100,000 paper equity; $150 per trade
  by default (configurable, with a warning above the conservative caps —
  3–8% of equity per trade would breach the daily hard stop on one cut).
- Cost gate (`rails.py`, unit-tested): spread >5% of mid rejected (≤3%
  preferred), stale quotes rejected, fee-dominated cheap premiums
  rejected, expected edge ≥2.5× round-trip spread + fees.
- Contract selection: |delta| 0.55–0.80 ATM/ITM, expiry ≥7 days (no
  0DTE), SPY/QQQ + liquid mega-caps and Deribit BTC_USDC/ETH_USDC.
  US premium/delta bounded via Black-Scholes (venue serves no quotes);
  live US entries need a real quote or explicit `ALLOW_UNQUOTED_US=1`.
- Risk rails: daily hard stop −1% equity → flatten & halt the session;
  trailing profit lock (peak +2% → flatten if back to +1%); take profit
  +40%, cut loss −40%, stop opening below $99,700, flatten before the
  Jan 4 close. No new US entries in the first 15 / last 30 minutes of a
  session; 30-min minimum hold, 60-min cooldown after exits.
- Target ~12 fills spread over the five NYSE sessions, including at
  least one US listed option fill so the window signs on the NYSE grid.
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
