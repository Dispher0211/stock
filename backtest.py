"""回測多種選股方式。不會改動 tw_screener.py 的結果。執行: python backtest.py"""
import os, time
import numpy as np, pandas as pd
import tw_screener as ts

START, COST, STOP, TOP = "2018-01-01", 0.00585, 0.07, 20
HOLDS = (20, 60)  # 持有交易日數
NAMES = ["方式一 地板股+放大量", "方式一B 觸地板後止跌", "方式二 突破60日新高", "方式三 季線向上拉回月線", "方式四 動能前20名"]

def signals(d):
    c, o, l, v = d["Close"], d["Open"], d["Low"], d["Volume"]
    ma5, ma20, ma60 = (c.rolling(n).mean() for n in (5, 20, 60))
    bias = (c - ma20) / ma20
    # 門檻只用「當天以前」的資料, 避免偷看未來
    lo = (-bias).where(bias < 0).rolling(1250, min_periods=120).quantile(0.95).shift(1)
    floor = ma20 * (1 - lo)
    ratio = v / v.rolling(20).mean().shift(1)
    liquid = (c > 5) & (v.rolling(5).mean() > 500_000)
    stop = (c > o) & (c > c.shift(1)) & (c >= ma5) & (l > l.shift(1).rolling(19).min())
    s1 = (c <= floor) & (ratio >= 2) & (c / c.shift(1) - 1 > -0.095)
    s1b = (c <= floor).astype(float).rolling(5).max().eq(1) & stop
    s2 = (c > c.shift(1).rolling(60).max()) & (ratio >= 1.5)
    s3 = (ma60 > ma60.shift(20)) & (c > ma60) & (l <= ma20 * 1.01) & (c >= ma20) & (c > c.shift(1))
    momentum = (c.shift(21) / c.shift(252) - 1).where(liquid)
    return [s & liquid for s in (s1, s1b, s2, s3)], momentum

def trade(d, i, hold, use_stop):
    """訊號隔天開盤買, 持有 hold 天; 回傳 (扣費報酬, 買進日, 賣出日, 賣出位置)"""
    if i + hold >= len(d):
        return None
    entry = d["Open"].iat[i + 1]
    if not entry > 0:
        return None
    end = i + hold
    if use_stop:  # 收盤跌破停損價, 隔天開盤賣
        below = np.flatnonzero(d["Close"].values[i + 1:end] <= entry * (1 - STOP))
        if below.size:
            end = i + 2 + below[0]
            exit_price = d["Open"].iat[end]
            return exit_price / entry - 1 - COST, d.index[i + 1], d.index[end], end
    return d["Close"].iat[end] / entry - 1 - COST, d.index[i + 1], d.index[end], end

def backtest(data, bench):
    trades, mom = [], {}
    def add(k, code, i, hold, use_stop):
        t = trade(data[code], i, hold, use_stop)
        if t:
            base = bench["Close"].asof(t[2]) / bench["Open"].asof(t[1]) - 1 - COST
            trades.append((NAMES[k], hold, use_stop, t[1], t[0], t[0] - base))
        return t
    for code, d in data.items():
        sigs, momentum = signals(d)
        mom[code] = momentum
        for k, s in enumerate(sigs):
            for hold in HOLDS:
                for use_stop in (False, True):
                    busy = -1
                    for i in np.flatnonzero(s.values):
                        if i > busy:  # 持有中不重複買
                            t = add(k, code, i, hold, use_stop)
                            busy = t[3] if t else len(d)
    table = pd.DataFrame(mom).sort_index()
    for day in table.groupby(table.index.to_period("M")).tail(1).index:  # 每月最後交易日
        for code in table.loc[day].dropna().nlargest(TOP).index:
            if day in data[code].index:
                i = data[code].index.get_loc(day)
                for hold in HOLDS:
                    for use_stop in (False, True):
                        add(4, code, i, hold, use_stop)
    return pd.DataFrame(trades, columns=["方式", "持有", "停損", "日期", "r", "ex"])

def report(t):
    pct = lambda x: f"{x * 100:+.1f}%"
    out = ["## 回測結果(每筆交易, 已扣費用 0.585%)",
           "| 方式 | 持有 | 停損7% | 筆數 | 勝率 | 平均 | 中位數 | 比0050 | 最差 |", "|---|" + "--:|" * 8]
    for (n, h, s), g in t.groupby(["方式", "持有", "停損"], sort=True):
        out.append(f"| {n} | {h}天 | {'有' if s else '無'} | {len(g)} | {(g.r > 0).mean():.0%} | {pct(g.r.mean())} "
                   f"| {pct(g.r.median())} | {pct(g.ex.mean())} | {pct(g.r.min())} |")
    out += ["", "## 各年「比0050」平均(持有20天, 無停損)"]
    y = t[(t["持有"] == 20) & ~t["停損"]]
    p = y.pivot_table(index="方式", columns=y["日期"].dt.year, values="ex", aggfunc="mean")
    out += ["| 方式 | " + " | ".join(map(str, p.columns)) + " |", "|---|" + "--:|" * len(p.columns)]
    out += ["| " + n + " | " + " | ".join("-" if pd.isna(x) else pct(x) for x in row) + " |" for n, row in p.iterrows()]
    out += ["", "注意: 只含目前仍上市櫃的股票, 結果會偏樂觀。過去績效不代表未來。"]
    return "\n".join(out)

def main():
    import yfinance as yf
    codes = [t for t, (c, _) in ts.stock_list().items() if not ts.is_etf(c)]
    data, bench = {}, None
    tickers = ["0050.TW"] + codes
    for i in range(0, len(tickers), 100):
        batch = tickers[i:i + 100]
        print(f"下載中 {i + len(batch)}/{len(tickers)}")
        raw = yf.download(batch, start=START, group_by="ticker", auto_adjust=True, ignore_tz=True, progress=False)
        for t in batch:
            if t in raw.columns.get_level_values(0):
                d = raw[t].dropna(subset=["Open", "Low", "Close", "Volume"])
                if len(d) > 260 and isinstance(d.index, pd.DatetimeIndex):
                    data[t] = d
        time.sleep(1)
    if "0050.TW" not in data:
        raise SystemExit("抓不到 0050, 請稍後再試")
    bench = data.pop("0050.TW")
    print(f"回測 {len(data)} 檔")
    text = report(backtest(data, bench))
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write(text)

if __name__ == "__main__":
    main()
