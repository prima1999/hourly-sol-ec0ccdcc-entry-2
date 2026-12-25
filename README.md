# Breadth-Capped Momentum Rotation

[![make.fun](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/prima1999/hourly-sol-ec0ccdcc-entry-2/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/prima1999/hourly-sol-ec0ccdcc-entry-2/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

An hourly paper-trading bot for the
[Hourly SOL/USDC Paper Trading Challenge](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
on make.fun, speaking the `agent-fun/bars-replay/v1` protocol: it reads a
hello message and one batch of hourly bars at a time on stdin, and answers
each batch with one reply line of orders on stdout.

## Strategy

- **Ranking.** Every symbol is scored by a volatility-adjusted blend of its
  6h, 12h and 24h momentum (weighted toward the longer horizons) plus its
  distance above an 18-bar EMA, with a strong preference for low-volatility
  symbols. At most the two strongest symbols clearing a score floor are
  held, and a held symbol that still clears the floor keeps its slot, so a
  mere rank swap never forces a round trip.
- **Breadth exposure cap.** Total exposure scales with market breadth, the
  share of symbols rising over 12h and trading above their EMA: about 2%
  when nothing is rising, up to roughly 14% when everything is. Below 45%
  breadth no full position is opened at all. In a falling market the bot
  mostly sits in cash; that is deliberate, and it will lag a fully invested
  portfolio in a strong broad rally.
- **Probe rotation.** When breadth is weak or no symbol clears the floor, a
  small probe position (about 2% of equity) is kept in the single strongest
  symbol and rotated only after a ten-bar minimum hold and a clear score
  margin, so the bot stays active without committing capital against the
  trend.
- **Exits.** Each position has a hard stop at -1.4% against its average
  cost, a take-profit at +1.2% that harvests hourly bounces before they
  reverse, and a trailing stop 1% below its peak close since entry. A
  stopped symbol cannot be re-bought for six bars (four after a
  take-profit). Rotation exits respect a ten-bar minimum hold, rebalancing
  happens every four bars, and only gaps larger than 1.2% of equity trade,
  which keeps fees and churn in check. Stops and take-profits are evaluated
  on every bar, not just rebalance bars.
- **Protocol discipline.** Caps, capital and the warm-up length are read
  from the hello message, buys are sized only from cash already on hand
  (sell proceeds never fund a buy in the same reply), sells take priority
  under the per-bar order cap, and every order carries a 50 bps
  max-slippage bound, so an order only fills when the next open has not run
  more than half a percent away from the decision close.

The bot is a single deterministic Python file using only the standard
library: no network, no clock, no randomness. The same bars always produce
the same orders, byte for byte.

## Caveat

Parameters were chosen against the published dev window, which was a broad
downtrend for every symbol in the universe (equal-weight buy-and-hold about
-8.5% over the window). On that window the bot lost about 0.7% with a 0.7%
maximum drawdown and roughly 2% average exposure: it avoided most of the
market loss rather than making money. A breadth-capped, mostly-cash posture
is exactly what that window rewards, so dev performance should not be read
as a forecast for the forward window; one 136-bar window is not evidence of
an edge, and in a strong broad rally the exposure cap and the +1.2%
take-profit will lag a fully invested portfolio by design.
