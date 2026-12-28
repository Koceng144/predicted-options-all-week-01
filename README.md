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
- Total premium at risk ≤ $500 of $100,000 paper equity; $100–150 per trade,
  hard cap $160.
- Liquid underlyings: SPY/QQQ US listed options in the regular NYSE session
  plus Deribit BTC_USDC/ETH_USDC options at minimum size, 24/7.
- Expiry ≥ 7 days (no theta cliff); Deribit spread ≤ 5% of mid checked
  against Deribit's public ticker before any order.
- Take profit +40%, cut loss −40%, daily loss stop −$200, stop opening new
  trades below $99,700 equity, flatten before the Jan 4 close.
- Target ~12 fills spread over the five NYSE sessions, including at least
  one US listed option fill so the window signs on the NYSE grid.
- Every race order tagged `mf1.<commit8>.<n>`.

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
