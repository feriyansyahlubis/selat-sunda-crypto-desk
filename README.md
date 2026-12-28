# Selat Sunda Crypto Desk

[![make.fun bounty](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/feriyansyahlubis/selat-sunda-crypto-desk/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/feriyansyahlubis/selat-sunda-crypto-desk/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

Autonomous spot crypto momentum bot racing live (paper) on
[predicted.gg](https://predicted.gg) for the make.fun
`predicted-crypto-week-02` bounty: MPPM(gamma=10) over UTC calendar-day
splits, 2026-12-28 to 2027-01-04.

## Strategy

- **Signal**: volatility-adjusted blend of 6h/24h/72h returns over ten
  liquid coins (BTC, ETH, SOL, ZEC, XRP, DOGE, LINK, ADA, AVAX, LTC),
  quoted from Coinbase hourly candles (the venue serves no quotes).
- **Book**: long/flat only, top 3 gated names (positive 6h leg, 24h leg
  not in collapse, score above threshold), gross cap 45% of equity,
  per-symbol cap 16%, score-weighted.
- **Slow hands**: positions adjust only when target weight moves by more
  than a 3.5% band, so signal noise does not churn fees. A pre-race
  backtest showed hourly rebalancing loses to fees in a downtrend while
  gated, banded trading with split protection held up.
- **Split hygiene** (the score is per UTC day): flatten + halt the split
  at -0.15% split PnL or +0.25% banked; trailing giveback lock; flatten
  before each 00:00Z boundary and before race end. Gamma=10 punishes
  large swings, so steady splits beat one heroic day.
- **Fail-safe**: no orders when account/positions cannot be fetched,
  tick lock, write-ahead persistent `client_order_id` counter
  (`mf1.<commit8>.<n>`) with venue reconciliation, state backup.

## Layout

- `main.py` — entrypoint: copies `PREDICTED.json` byte-identical to
  `/output/PREDICTED.json` (honours `OUTPUT_DIR`).
- `bot.py` — the live tick (stdlib only, curl transport with retry).
- `test_bot.py` — unit tests (`python3 -m unittest -v`).
- `PREDICTED.json` — handle, resting bind order and signed venue receipt.

Credentials live outside the repo and are never committed. Paper trading
only; no real money moves.
