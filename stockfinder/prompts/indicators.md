Only some metrics may be present. Thresholds are conventions, not guarantees; read each metric with the others.

Price and trend (price units unless stated)
- close: latest price (during market hours the last daily bar is still forming).
- sma20, sma50: average close of the last 20 / 50 days (short / medium trend). Close above = uptrend side, below = downtrend side. sma20 above sma50 is bullish structure, below is bearish.
- sma20_prev, sma50_prev: the same averages one day earlier. sma20 moving from below to above sma50 = golden cross (bullish); the reverse = death cross (bearish).
- ret1d, ret5d, ret20d: percent price change over 1 / 5 / 20 trading days (-3.9 means down 3.9%).
- adx: trend STRENGTH only, never direction, 0 to 100. Below 20 weak or ranging, 20-25 emerging, above 25 trending, above 40 very strong.
- plus_di, minus_di: upward and downward directional pressure, 0 to 100. plus_di above minus_di = buyers lead; the reverse = sellers lead. A wider gap means clearer direction.
- ker10: efficiency of the last 10 days, 0 to 1. Near 1 = straight, clean move in either direction; near 0 = choppy noise. Above 0.5 is clean.

Momentum and stretch
- rsi: 14-day Relative Strength Index, 0 to 100, speed of recent gains against losses. Above 70 overbought, below 30 oversold, 50 neutral, above 50 leans bullish and below 50 bearish. In a strong trend it can stay extreme for a long time, so an extreme alone does not signal a reversal.
- macd: 12-day EMA minus 26-day EMA, in price units. Above 0 = short-term average above the longer one (bullish momentum), below 0 bearish. Its size depends on the stock's price.
- macd_signal: 9-day EMA of macd.
- macd_hist: macd minus macd_signal. Above 0 = momentum improving, below 0 = momentum weakening; near 0 = about to cross.
- zscore20: distance of close from sma20 in standard deviations. 0 = at the average; beyond +2 stretched high, beyond -2 stretched low (may revert toward the average).

Volatility and participation
- atr: average true daily range of the last 14 days, in price units.
- atr_pct: atr as percent of price, the typical daily swing. Under 2 calm, 2-5 moderate, above 5 very volatile.
- vol20: standard deviation of daily percent returns over 20 days. Same reading: higher = wider normal swings.
- volume_ratio: latest volume divided by the prior 20-day average. 1 = normal, above 1.5 heavy participation (confirms the move), below 0.7 thin (weak conviction; also low while the day is still in progress).
- dollar_volume20: prior 20-day average volume times the latest close, in dollars. Liquidity: under about $5M a day spreads and slippage eat small edges.
- obv_slope20: direction of volume flow over 20 days, -1 to 1. Positive = volume mostly on up days (accumulation), negative = on down days (distribution). Beyond 0.1 either way is meaningful.

Fundamentals
- pe: trailing price / earnings. About 15-25 is typical; higher implies high growth expectations or rich valuation; compare within the sector. Negative or absent = no profit.
- eps_growth, revenue_growth: year-over-year growth as a fraction (0.25 = +25%, 1.0 = +100%, negative = shrinking).
- net_margin: net profit divided by revenue, as a fraction (0.25 = 25%). Negative = losing money.
- beta: sensitivity to the overall market. 1 = moves with it, above 1 amplifies it, below 1 dampens it.
- 52w_high, 52w_low: highest and lowest price of the last year; shows where close sits in its yearly range.
