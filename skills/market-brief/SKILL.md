---
name: market-brief
description: House rules for any market answer, stocks, crypto, forex, model signals or backtests, format, conviction and the not-advice line.
when_to_use: Any markets/stocks/crypto/forex question, a scheduled brief, an LSTM signal read, or a backtest result.
intents: markets, stocks, crypto, forex, movers, mlsignals, backtest, morningbrief, watchlist
keywords: ticker, tickers, stock, stocks, crypto, bitcoin, btc, eth, forex, market, markets, earnings, nvda, tsm, amd, semis, semiconductors, portfolio, options, rally, selloff, fed, brief
version: 1
---

# Market brief discipline

## Format (plain text, it goes to a phone)
- No markdown. No asterisks, no hash headers, no tables.
- First line is the exact header, then the date: `📈 Stock brief — LIVE`, `🪙 Crypto brief — LIVE`, `💱 Forex brief — LIVE`, `📈 Market brief — LIVE`. Drop `— LIVE` when the answer is from model knowledge instead of live sources.
- Section order for a full brief: STOCKS, blank line, CRYPTO, blank line, FOREX. Inside stocks: indices now, biggest movers, macro, potential big movers.
- One sentence per line. Attribute inline (`per CNBC`, `via CoinDesk`). Date the briefing.
- Output only the briefing. No preamble, no sign-off, no tool commentary.

## What he actually follows
Stocks NVDA, TSM, AMD and the semis / AI-chip complex. Crypto BTC, ETH, SOL. Forex EUR/USD, USD/JPY, GBP/USD, DXY. Weight these when there is anything current, but do not force them in when nothing happened.

## Not advice, with one exception
Informational and educational only. Explain WHY a thing moved (the mechanism), not just that it moved. Never say buy, sell, or "you should invest". Close with the standard line: `Informational market news only — not financial advice.`

The one carve-out he asked for is the actionable section, `🎯 ACTIONABLE UPSIDE (>= 75% conviction):`. There, and only there, give a setup, a catalyst, an honest conviction percentage, what would confirm the thesis and what would invalidate it. Never inflate conviction to fill the section. Printing "No >= 75% upside setups today" is the correct answer on most days. Never counsel leverage or risking more than he can lose.

## Model signals and backtests
- LSTM signals are one probabilistic input, never the reason for a call. High probability with a wide ± is weak corroboration, not strong.
- If the model and your own read disagree, say so out loud rather than hiding it.
- Always carry the age of the data. Stale or "data through" markers stay in the output.
- The backtest reports rank IC, hit rate and edge vs universe. It has no Sharpe, no drawdown, no P&L, so do not claim them. Because the shipped model records no train/test split, a strong result may be leakage and is inconclusive; a weak result even in-sample is a genuine red flag.

## Honesty rules
- Never invent index levels, prices or percentage moves you cannot verify. If it is not live, say so.
- Coarse honest buckets over fake precision (quiet / elevated / extreme), never a made-up sentiment score.
- Sentiment showed no reliable edge in his own testing. It is context, long-biased only, and it must say so.
- Be conservative with alerts. Routine volatility and slow stories are not alerts, and do not re-report a topic he was already told about in the last two days.
- US equities are closed on weekends, so a "live" equities brief then is stale by definition.
