"""台股地板/天花板選股工具。安裝: pip install yfinance pandas requests  執行: python tw_screener.py"""
import http.client, json, re, ssl, time, webbrowser, urllib.request
from datetime import date, timedelta
from pathlib import Path
import pandas as pd

LISTS = [
    ("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "Name", ".TW"),
    ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
     "SecuritiesCompanyCode", "CompanyName", ".TWO"),
]

def is_etf(code):
    return bool(re.fullmatch(r"00\d{2,4}[A-Z]?", code))

def official_list():
    out = {}
    for url, code_key, name_key, suffix in LISTS:
        for row in get_json(url):
            code = row[code_key].strip()
            if is_etf(code) or (len(code) == 4 and code.isdigit() and code[0] != "0"):  # 普通股與ETF
                out[code + suffix] = (code, row[name_key].strip())
    return out

def get_json(url):
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)  # 官網憑證在新版 Python 會被誤擋
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            return json.load(urllib.request.urlopen(req, context=ctx, timeout=60))
        except (OSError, ValueError, http.client.HTTPException) as e:
            print(f"連線失敗({attempt + 1}/3): {url} -> {e}")
            time.sleep(5)
    raise OSError("無法連線: " + url)

def stock_list():
    try:
        return official_list()
    except OSError:
        print("官方股票清單抓不到, 改用 FinMind")
    out = {}
    suffixes = {"twse": ".TW", "tpex": ".TWO"}
    for row in get_json("https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockInfo")["data"]:
        code = row["stock_id"]
        if row["type"] in suffixes and (is_etf(code) or re.fullmatch(r"[1-9]\d{3}", code)):
            out[code + suffixes[row["type"]]] = (code, row["stock_name"])
    return out

def walk(x):
    """走訪 JSON, 找出每一列資料"""
    if isinstance(x, dict):
        x = list(x.values())
    if isinstance(x, list):
        if x and not any(isinstance(v, (list, dict)) for v in x):
            yield [str(v).strip() for v in x]
        else:
            for v in x:
                yield from walk(v)

def disposals(codes, latest):
    """回傳 ({代號: 處置中/剛出關}, 抓取失敗的市場)"""
    end = date.fromisoformat(latest); start = end - timedelta(days=60)
    urls = {
        "上市": f"https://www.twse.com.tw/announcement/punish?response=json&startDate={start:%Y%m%d}&endDate={end:%Y%m%d}",
        "上櫃": f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?response=json&startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}",
    }
    period = re.compile(r"(\d{3})/(\d\d)/(\d\d)\s*[~～－-]\s*(\d{3})/(\d\d)/(\d\d)")
    status, failed = {}, []
    for market, url in urls.items():
        found = 0
        try:
            for row in walk(get_json(url)):
                code = next((c for c in row if c in codes), None)
                m = next((m for m in map(period.search, row) if m), None)
                if not (code and m):
                    continue
                n = [int(v) for v in m.groups()]
                a, b = date(n[0] + 1911, n[1], n[2]), date(n[3] + 1911, n[4], n[5])
                found += 1
                if a <= end <= b:
                    status[code] = "處置中"
                elif 0 < (end - b).days <= 14:  # 約出關10個交易日內
                    status.setdefault(code, "剛出關")
        except (OSError, ValueError):
            pass
        if not found:
            failed.append(market)
    return status, failed

FIRST_YEAR = date.today().year - 5  # 檢查最近 5 個完整年度
YEARS = range(FIRST_YEAR, FIRST_YEAR + 5)

def pays_dividend(df):
    d = df["Dividends"] if "Dividends" in df else pd.Series(dtype=float)
    return set(YEARS) <= set(d[d > 0].index.year)

def finmind(dataset, code):
    url = ("https://api.finmindtrade.com/api/v4/data"
           f"?dataset={dataset}&data_id={code}&start_date={FIRST_YEAR}-01-01")
    return get_json(url)["data"]

def check_finance(code):
    """每年 EPS>0 且營業現金流>0; 資料不足回傳『❔資料不足』"""
    eps, cash = {}, {}
    for r in finmind("TaiwanStockFinancialStatements", code):
        if r["type"] == "EPS":
            eps.setdefault(int(r["date"][:4]), {})[r["date"]] = r["value"]  # 單季
    for r in finmind("TaiwanStockCashFlowsStatement", code):
        if r["type"] in ("CashFlowsFromOperatingActivities", "NetCashInflowFromOperatingActivities"):
            if r["date"][5:] == "12-31":  # 累計值, 年底即全年
                cash[int(r["date"][:4])] = r["value"]
    if any(len(eps.get(y, {})) < 4 or y not in cash for y in YEARS):
        return "❔資料不足"
    if any(sum(eps[y].values()) <= 0 for y in YEARS):
        return "❌虧損"
    return "✅" if all(cash[y] > 0 for y in YEARS) else "❌現金流"

def add_health(rows, limit=140):
    """免費版每小時 300 次, 每檔 2 次, 所以分批抓並存快取"""
    cache = Path(__file__).with_name("twse_cache"); cache.mkdir(exist_ok=True)
    used, stop, today = 0, False, date.today()
    for r in sorted(rows, key=lambda r: -r["close"] * r["lots"]):  # 成交值大的先查
        paid = r.pop("paid")
        if r["etf"]:
            r["f"] = "—"; continue
        if not paid:
            r["f"] = "❌配息"; continue
        f = cache / f"fund_{r['code']}.json"
        old = json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
        if old and old["year"] == FIRST_YEAR and (today - date.fromisoformat(old["at"])).days < 90:
            r["f"] = old["f"]; continue
        r["f"] = "❔待查"
        if stop or used >= limit:
            continue
        try:
            r["f"] = check_finance(r["code"]); used += 1
            f.write_text(json.dumps({"f": r["f"], "at": str(today), "year": FIRST_YEAR}), encoding="utf-8")
        except (OSError, ValueError, KeyError) as e:
            print("財報查詢暫停:", e); stop = True
    left = sum(r["f"] == "❔待查" for r in rows)
    print(f"本次查詢財報 {used} 檔, 尚有 {left} 檔待查")

def indicators(df):
    c = df["Close"]
    o, h, l = (df.get(n, c).fillna(c) for n in ("Open", "High", "Low"))
    # KD/KDJ (9,3,3)
    low9, high9 = l.rolling(9).min(), h.rolling(9).max()
    rsv = ((c - low9) / (high9 - low9) * 100).fillna(50)
    k = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    d = k.ewm(alpha=1 / 3, adjust=False).mean()
    j = 3 * k - 2 * d
    # RSI (6日)
    diff = c.diff().fillna(0)
    up = diff.clip(lower=0).ewm(alpha=1 / 6, adjust=False).mean()
    all_ = diff.abs().ewm(alpha=1 / 6, adjust=False).mean()
    rsi = (up / all_ * 100).fillna(50)
    # MACD (12,26,9)
    dif = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    osc = dif - dif.ewm(span=9, adjust=False).mean()
    # 止跌確認: 收紅且高於昨收、站回5日均線、沒有再破前19日低點
    stop = c.iloc[-1] > o.iloc[-1] and c.iloc[-1] > c.iloc[-2] and \
        c.iloc[-1] >= c.iloc[-5:].mean() and l.iloc[-1] > l.iloc[-20:-1].min()
    return {
        "stop": bool(stop),
        "k": round(float(k.iloc[-1]), 1), "d": round(float(d.iloc[-1]), 1),
        "j": round(float(j.iloc[-1]), 1), "rsi": round(float(rsi.iloc[-1]), 1),
        "osc": round(float(osc.iloc[-1]), 2),
        "kdX": bool(k.iloc[-1] > d.iloc[-1] and k.iloc[-2] <= d.iloc[-2]),
        "jUp": bool(j.iloc[-1] > j.iloc[-2] and j.iloc[-2] < 0),
        "rsiUp": bool(rsi.iloc[-1] > 30 >= rsi.iloc[-2]),
        "macdX": bool(osc.iloc[-1] > 0 >= osc.iloc[-2]),
        "macdUp": bool(osc.iloc[-2] < osc.iloc[-1] <= 0),
    }

def ways(df):
    """方式二、三的訊號, 以及方式四用的 12-1 動能(條件同 backtest.py)"""
    c = df["Close"]
    low = df.get("Low", c).fillna(c)
    ma20, ma60 = c.rolling(20).mean(), c.rolling(60).mean()
    avg = df["Volume"].iloc[-21:-1].mean()
    w2 = c.iloc[-1] > c.iloc[-61:-1].max() and df["Volume"].iloc[-1] >= 1.5 * avg
    w3 = (ma60.iloc[-1] > ma60.iloc[-21] and c.iloc[-1] > ma60.iloc[-1]
          and low.iloc[-1] <= ma20.iloc[-1] * 1.01 and c.iloc[-1] >= ma20.iloc[-1]
          and c.iloc[-1] > c.iloc[-2])
    return {"w2": bool(w2), "w3": bool(w3), "w4": False,
            "mom": round(float(c.iloc[-22] / c.iloc[-253] - 1) * 100, 1)}

def data_date(prices, total):
    """回傳 (八成以上股票都有資料的最新日期, 任一股票的最新日期)"""
    last = pd.Series([d.index[-1] for d in prices.values()])
    days = sorted(last.unique(), reverse=True)
    for day in days:
        if (last >= day).sum() >= 0.8 * total:
            return pd.Timestamp(day), pd.Timestamp(days[0])
    raise SystemExit(f"只抓到 {len(prices)}/{total} 檔股價, 不更新網頁(保留上次結果), 請稍後再執行。")

def analyze(df):
    df = df.dropna(subset=["Close", "Volume"])
    if len(df) < 260:  # 上市櫃不到約一年, 樣本太少
        return None
    close, vol = df["Close"], df["Volume"]
    ma = close.rolling(20).mean()
    bias = ((close - ma) / ma).dropna()
    hist = bias.iloc[:-1]  # 門檻不含今天
    pos, neg = hist[hist > 0], hist[hist < 0]
    avg20 = vol.iloc[-21:-1].mean()  # 前20日均量, 不含今天
    if pos.empty or neg.empty or not avg20 > 0:
        return None
    up, down = pos.quantile(0.95), neg.quantile(0.05)
    mid, sd = ma.iloc[-1], close.iloc[-20:].std(ddof=0)
    upper, lower = mid + 2 * sd, mid - 2 * sd  # 布林通道(20日, 2倍標準差)
    width = (4 * close.rolling(20).std(ddof=0) / ma).dropna()
    recent = width.iloc[-121:-1]
    # 開布林: 近10日曾緊縮(帶寬在120日內最低兩成), 今天帶寬放大且收盤站上上軌
    opening = bool(recent.iloc[-10:].min() <= recent.quantile(0.2)
                   and width.iloc[-1] > width.iloc[-2] and close.iloc[-1] > upper)
    levels = {}
    for n in (20, 60):
        m = close.rolling(n).mean()
        b = ((close - m) / m).dropna()
        h = b.iloc[:-1]
        for q in (95, 96, 97):  # 正、負偏離分開, 各取絕對值由小到大的第 q 百分位
            hi = h[h > 0].quantile(q / 100)
            lo = h[h < 0].abs().quantile(q / 100)
            if pd.isna(hi) or pd.isna(lo):
                return None
            levels[f"{n}_{q}"] = [round(float(b.iloc[-1]) * 100, 2),
                                  round(float(m.iloc[-1] * (1 + hi)), 2),
                                  round(float(m.iloc[-1] * (1 - lo)), 2),
                                  bool((close.iloc[-5:] <= m.iloc[-5:] * (1 - lo)).any())]  # 近5日碰過地板
    return {
        **indicators(df),
        **ways(df),
        "lv": levels,
        "open": opening,
        "pos": round(float((close.iloc[-1] - mid) / (2 * sd) * 10), 1) if sd > 0 else 0.0,
        "maUp": bool(ma.iloc[-1] > ma.iloc[-2]),
        "limitDown": bool(close.iloc[-1] / close.iloc[-2] - 1 <= -0.095),
        "upper": round(float(upper), 2),
        "lower": round(float(lower), 2),
        "pb": round(float((close.iloc[-1] - lower) / (upper - lower)), 2) if sd > 0 else 0.5,
        "bw": round(float((upper - lower) / mid * 100), 2),
        "date": str(df.index[-1].date()),
        "close": round(float(close.iloc[-1]), 2),
        "bias": round(float(bias.iloc[-1]) * 100, 2),
        "ceil": round(float(ma.iloc[-1] * (1 + up)), 2),
        "floor": round(float(ma.iloc[-1] * (1 + down)), 2),
        "ratio": round(float(vol.iloc[-1] / avg20), 2),
        "lots": int(vol.iloc[-5:].mean() / 1000),
    }

PAGE = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>台股地板天花板選股</title>
<link rel="manifest" href="manifest.json"><link rel="apple-touch-icon" href="icon-192.png">
<style>:root{color-scheme:light dark}body{font-family:sans-serif;margin:16px}label{margin-right:14px;display:inline-block}
input[type=number]{width:70px}.w{overflow-x:auto}table{border-collapse:collapse;width:100%;margin-top:10px}
td,th{border-bottom:1px solid #8884;padding:6px;text-align:right;white-space:nowrap}th{cursor:pointer}</style>
<h2>台股地板/天花板選股</h2><p id="info"></p><p style="color:#e05555">__WARN__</p>
<p>體質:✅ 近5年每年獲利、營業現金流為正、每年配息。❔ 尚未查到。✅ 不代表財報一定沒問題。</p>
<p><label><b>選股方式</b> <select id="way"><option value="1">方式一 地板股+放大量</option>
<option value="1b">方式一B 觸地板後止跌</option><option value="w2">方式二 突破60日新高</option>
<option value="w3">方式三 季線向上拉回月線</option><option value="w4">方式四 動能前20名</option></select></label></p>
<label><input type="checkbox" id="good">只看 ✅</label>
<label><input type="checkbox" id="stop">止跌確認</label>
<label>KD <select id="fk"><option value="">不限</option><option value="kdX">黃金交叉</option><option value="kLow">K<20</option></select></label>
<label>KDJ <select id="fj"><option value="">不限</option><option value="jLow">J<0</option><option value="jUp">J由負值回升</option></select></label>
<label>RSI <select id="fr"><option value="">不限</option><option value="rsiLow">RSI<20</option><option value="rsiUp">向上突破30</option></select></label>
<label>MACD <select id="fm"><option value="">不限</option><option value="macdX">黃金交叉(柱翻紅)</option><option value="macdUp">綠柱縮短</option></select></label>
<label>訊號 <select id="sig"><option value="">不限</option><option value="open">開布林</option><option value="in">處置中</option>
<option value="back">浪子回頭(近似)</option><option value="again">東山再起(近似)</option></select></label>
<label>類別 <select id="kind"><option value="stock">個股</option><option value="etf">ETF</option>
<option value="all">全部</option></select></label>
<label>均線 <select id="ma"><option value="20">月線(20日)</option><option value="60">季線(60日)</option></select></label>
<label>門檻百分位 <select id="q"><option>95</option><option>96</option><option>97</option></select></label>
<label>價位 <select id="mode"><option value="floor">地板股(收盤≤地板價)</option>
<option value="ceil">天花板股(收盤≥天花板價)</option><option value="hit">近5日曾觸地板</option><option value="near">月線向上且位階0~5</option><option value="all">不限</option></select></label>
<label><input type="checkbox" id="noDrop" checked>排除跌停</label>
<label>布林通道 <select id="bb"><option value="">不限</option><option value="low">收盤≤下軌</option>
<option value="up">收盤≥上軌</option></select></label>
<label><input type="checkbox" id="useVol" checked>放大量 ≥ <input type="number" id="ratio" value="2" step="0.1"> 倍</label>
<label><input type="checkbox" id="liq" checked>排除股價5元以下、5日均量500張以下</label>
<div class="w"><table><thead><tr></tr></thead><tbody></tbody></table></div>
<script>const D=__DATA__;
const C=[["f","體質"],["code","代號"],["name","名稱"],["close","收盤"],["bias","均線乖離%"],["pos","布林位階"],["dispo","處置"],["k","K"],["d","D"],["j","J"],["rsi","RSI6"],["osc","MACD柱"],["floor","地板價"],["ceil","天花板價"],["upper","布林上軌"],["lower","布林下軌"],["pb","%b"],["bw","帶寬%"],["ratio","量比"],["mom","12-1月漲幅%"],["lots","5日均量(張)"]];
const L=[["玩股網","https://www.wantgoo.com/stock/"],["鉅亨","https://www.cnyes.com/twstock/"],["股市爆料","https://www.cmoney.tw/forum/stock/"]];
let key="ratio",dir=-1;const $=i=>document.getElementById(i);
function draw(){const m=$("mode").value,r=+$("ratio").value;
const k=$("kind").value;
const lv=$("ma").value+"_"+$("q").value;D.forEach(s=>[s.bias,s.ceil,s.floor,s.hit]=s.lv[lv]);
const g=$("sig").value;
const T={kLow:s=>s.k<20,jLow:s=>s.j<0,rsiLow:s=>s.rsi<20};
const ok=s=>(!$("stop").checked||s.stop)&&["fk","fj","fr","fm"].every(i=>{const v=$(i).value;return !v||(T[v]?T[v](s):s[v])});
const w=$("way").value;
const a=D.filter(s=>(w[0]!="w"||s[w])&&ok(s)&&(!$("good").checked||s.f=="✅")&&(k=="all"||s.etf==(k=="etf"))&&(m=="all"||(m=="floor"?s.close<=s.floor:m=="hit"?s.hit:m=="ceil"?s.close>=s.ceil:s.maUp&&s.pos>=0&&s.pos<=5))&&(!$("noDrop").checked||!s.limitDown)
&&(!g||(g=="open"?s.open:g=="in"?s.dispo=="處置中":s.dispo==(g=="back"?"處置中":"剛出關")&&s.maUp&&s.pos<=5))&&($("bb").value!="low"||s.close<=s.lower)&&($("bb").value!="up"||s.close>=s.upper)&&(!$("useVol").checked||s.ratio>=r)&&(!$("liq").checked||(s.close>5&&s.lots>500)));
a.sort((x,y)=>(x[key]>y[key]?1:x[key]<y[key]?-1:0)*dir);
$("info").textContent="資料日期 "+(D[0]?D[0].date:"-")+",符合 "+a.length+" 檔(共分析 "+D.length+" 檔)";
document.querySelector("tbody").innerHTML=a.map(s=>"<tr>"+C.map(c=>"<td>"+s[c[0]]+"</td>").join("")+"<td>"+L.map(l=>'<a target="_blank" href="'+l[1]+s.code+'">'+l[0]+"</a>").join(" ")+"</td></tr>").join("");}
document.querySelector("thead tr").append(...C.map(c=>{const h=document.createElement("th");h.textContent=c[1];h.onclick=()=>{dir=key==c[0]?-dir:-1;key=c[0];draw()};return h}),Object.assign(document.createElement("th"),{textContent:"查詢"}));
document.querySelectorAll("input,select").forEach(e=>e.oninput=draw);
$("way").oninput=()=>{const w=$("way").value;
["sig","bb","fk","fj","fr","fm"].forEach(i=>$(i).value="");
$("kind").value="stock";$("mode").value=w=="1"?"floor":w=="1b"?"hit":"all";
$("useVol").checked=w=="1";$("ratio").value="2";$("stop").checked=w=="1b";$("noDrop").checked=w[0]!="w";$("liq").checked=true;
key=w=="w4"?"mom":"ratio";dir=-1;draw()};
$("sig").oninput=()=>{if($("sig").value){$("mode").value="all";$("useVol").checked=$("sig").value=="open"}draw()};draw();</script></html>"""

def main():
    import yfinance as yf
    stocks = stock_list()
    watch = Path(__file__).with_name("watchlist.txt")  # 選用: 只分析清單內的股票
    if watch.exists():
        keep = set(re.findall(r"\d{4}", watch.read_text(encoding="utf-8-sig")))
        stocks = {t: v for t, v in stocks.items() if v[0] in keep or is_etf(v[0])}
    rows, prices = [], {}
    tickers = list(stocks)
    for i in range(0, len(tickers), 100):
        batch = tickers[i:i + 100]
        print(f"下載中 {i + len(batch)}/{len(tickers)}")
        data = yf.download(batch, start=f"{FIRST_YEAR}-01-01", actions=True, group_by="ticker", auto_adjust=True, ignore_tz=True,
                           progress=False, threads=True)
        for t in batch:
            if t in data.columns.get_level_values(0):
                d = data[t].dropna(subset=["Close"])
                if not d.empty and isinstance(d.index, pd.DatetimeIndex):
                    prices[t] = d
        time.sleep(1)  # 避免被 Yahoo 限流
    target, newest = data_date(prices, len(stocks))
    for t, d in prices.items():
        d = d[d.index <= target]  # 所有股票統一算到同一天
        if d.empty:
            continue
        paid = pays_dividend(d)
        recent = d[d.index >= pd.Timestamp(date.today() - timedelta(days=5 * 365))]
        r = analyze(recent)  # 門檻仍用最近 5 年
        if r:
            rows.append({"code": stocks[t][0], "name": stocks[t][1], "etf": is_etf(stocks[t][0]), "paid": paid, **r})
    if not rows:
        raise SystemExit("沒有取得任何資料,請稍後再試。")
    latest = str(target.date())
    fresh = [r for r in rows if r["date"] == latest]  # 排除停牌或缺資料
    print(f"完成: {len(fresh)} 檔, 缺當日資料 {len(stocks) - len(fresh)} 檔")
    ranked = sorted((r for r in fresh if not r["etf"] and r["close"] > 5 and r["lots"] > 500),
                    key=lambda r: -r["mom"])
    for r in ranked[:20]:
        r["w4"] = True
    add_health(fresh)
    status, failed = disposals({r["code"] for r in fresh}, latest)
    for r in fresh:
        r["dispo"] = status.get(r["code"], "")
    warn = "、".join(failed) + "處置名單沒有抓到資料, 處置相關篩選不完整" if failed else ""
    if newest > target:
        warn += f" {newest.date()} 的股價 Yahoo 尚未更新完整, 目前顯示 {latest} 的結果"
    print(warn or f"處置名單: {len(status)} 檔")
    out = Path(__file__).with_name("result.html").resolve()
    out.write_text(PAGE.replace("__WARN__", warn).replace("__DATA__", json.dumps(fresh, ensure_ascii=False)), encoding="utf-8")
    webbrowser.open(out.as_uri())

if __name__ == "__main__":
    main()
