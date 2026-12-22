# Setup H: adjusted dip-buying (short-term residual reversal)

**Status: an untested experiment on paper.** The project owner chose on 2026-12-22 to skip the backtest and
paper-trade it directly, in its own paper account. This is an exception to the earlier rule that no new
setup is paper-traded before its results have been seen. It says nothing about whether the setup works.

These rules were written before any result was seen, and shouldn't be tuned on live results.

## The idea and its evidence

Large stocks that fall for no reason the market, company size or value/growth can explain tend to bounce.
Blitz, Huij, Lansdorp and Verbeek (2013, "Short-term residual reversal") report 0.67% a month after costs in
the 500 largest US stocks and 0.81% in the 100 largest (1990-2008).

**What the study does not cover, and this setup changes:**

| | Study | Setup H |
|---|---|---|
| Period | ends in 2008 | from 2026 |
| Direction | long losers, short winners | long only |
| Holdings | a fifth of the universe | up to 5 stocks |
| Speed | monthly | weekly |
| Factors | Fama-French market, size, value; 36 months | ETF stand-ins; 252 daily returns |
| Stops | none | 2 x ATR (the project's risk rules need a stop) |
| Earnings | held through | never held through a report |

I found no solid study of the residual version after 2010. Amateur tests of *plain* reversal in large
stocks since 2010 lose money after costs.

## Rules

1. **Universe:** the 100 S&P 500 stocks with the highest median daily dollar volume over 60 sessions, price
   at least $10.
2. **Signal**, at the close of the first session of each week: regress each stock's last 252 daily returns
   (before the signal window) on SPY, IWM minus SPY (size) and IWD minus IWF (value minus growth). Score =
   the sum of the unexplained returns over the last 5 sessions, divided by their normal 5-day volatility.
   Candidates are the lowest 20 scores.
3. **Entry**, at the open of the week's second session: buy from the lowest score up until 5 positions are
   held. Limit order 2% above the last close, so a normal open fills and a big jump doesn't. If the second
   session is missed (late GitHub runs), or last week's stocks were still being sold then, the third is
   used; after that the week is skipped.
4. **Stop:** 2 x ATR(14) below the signal-day close, held at the broker from the moment the entry fills. No
   profit target.
5. **Exit:** at the open of the first session of the next week. Selling a day before buying keeps the
   account within 5 positions and never needs borrowed money.
6. **Earnings:** skip a stock whose next report comes before its planned exit, and sell early if a report
   date moves up.
7. **Risk limits, as for Setup A:** 0.75% of equity at risk per trade (measured from the limit price), 15% per
   position, 5 positions, 2 per sector, no new entries after a 2% daily loss, no leverage, kill switch,
   paper endpoint only.

Up to about 250 trades a year, fewer when stops, sector limits or earnings get in the way.

## How it will be judged

Each closed trade is compared with the average return of the 100 stocks over the same holding period. That
separates stock picking from the market simply rising.

- **Review after 100 closed trades.** If the average trade hasn't beaten the 100-stock average by then, stop it.
- Beating it isn't proof: 100 trades leave a lot of room for luck, and trades opened in the same week move
  together. The next step would then be the backtest that was skipped, not real money.
