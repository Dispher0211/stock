"""台股地板/天花板選股工具。安裝: pip install yfinance pandas requests  執行: python tw_screener.py"""
import json, re, ssl, time, webbrowser, urllib.request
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

def twse_history():
    """上市股票改抓證交所每日收盤行情; 每天存一個快取檔, 中斷後重跑會接著抓。"""
    cache = Path(__file__).with_name("twse_cache"); cache.mkdir(exist_ok=True)
    today = date.today()
    records = []
    for day in pd.bdate_range(today - timedelta(days=5 * 365), today):
        key = day.strftime("%Y%m%d"); f = cache / (key + ".json")
        if f.exists():
            rows = json.loads(f.read_text(encoding="utf-8"))
        else:
            print("抓取證交所", key)
            url = ("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
                   f"?date={key}&type=ALLBUT0999&response=json")
            js = get_json(url)
            time.sleep(4)  # 抓太快會被證交所暫時封鎖
            if js.get("stat") == "OK":
                t = next(t for t in js["tables"] if "證券代號" in t.get("fields", []) and "收盤價" in t["fields"])
                c, v, p = (t["fields"].index(n) for n in ("證券代號", "成交股數", "收盤價"))
                rows = [[r[c].strip(), num(r[p]), num(r[v])] for r in t["data"]]
            elif "沒有符合" in js.get("stat", ""):
                rows = []  # 休市
                if day.date() >= today:
                    continue  # 今天資料可能還沒公布, 不快取
            else:
                raise SystemExit(f"證交所回應異常: {js.get('stat')}。請過一陣子再執行。")
            f.write_text(json.dumps(rows), encoding="utf-8")
        records += [(day, code, close, vol) for code, close, vol in rows]
    df = pd.DataFrame(records, columns=["Date", "code", "Close", "Volume"])
    return {code: g.set_index("Date") for code, g in df.groupby("code")}

def num(x):
    try:
        return float(x.replace(",", ""))
    except ValueError:
        return None  # "--" 代表當天沒成交

def get_json(url):
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)  # 官網憑證在新版 Python 會被誤擋
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            return json.load(urllib.request.urlopen(req, context=ctx, timeout=60))
        except (OSError, ValueError) as e:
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
    return {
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
<h2>台股地板/天花板選股</h2><p id="info"></p>
<label>類別 <select id="kind"><option value="stock">個股</option><option value="etf">ETF</option>
<option value="all">全部</option></select></label>
<label>價位 <select id="mode"><option value="floor">地板股(收盤≤地板價)</option>
<option value="ceil">天花板股(收盤≥天花板價)</option><option value="all">不限</option></select></label>
<label>布林通道 <select id="bb"><option value="">不限</option><option value="low">收盤≤下軌</option>
<option value="up">收盤≥上軌</option></select></label>
<label><input type="checkbox" id="useVol" checked>放大量 ≥ <input type="number" id="ratio" value="2" step="0.1"> 倍</label>
<label><input type="checkbox" id="liq" checked>排除股價5元以下、5日均量500張以下</label>
<div class="w"><table><thead><tr></tr></thead><tbody></tbody></table></div>
<script>const D=__DATA__;
const C=[["code","代號"],["name","名稱"],["close","收盤"],["bias","月線乖離%"],["floor","地板價"],["ceil","天花板價"],["upper","布林上軌"],["lower","布林下軌"],["pb","%b"],["bw","帶寬%"],["ratio","量比"],["lots","5日均量(張)"]];
const L=[["玩股網","https://www.wantgoo.com/stock/"],["鉅亨","https://www.cnyes.com/twstock/"],["股市爆料","https://www.cmoney.tw/forum/stock/"]];
let key="ratio",dir=-1;const $=i=>document.getElementById(i);
function draw(){const m=$("mode").value,r=+$("ratio").value;
const k=$("kind").value;
const a=D.filter(s=>(k=="all"||s.etf==(k=="etf"))&&(m=="all"||(m=="floor"?s.close<=s.floor:s.close>=s.ceil))&&($("bb").value!="low"||s.close<=s.lower)&&($("bb").value!="up"||s.close>=s.upper)&&(!$("useVol").checked||s.ratio>=r)&&(!$("liq").checked||(s.close>5&&s.lots>500)));
a.sort((x,y)=>(x[key]>y[key]?1:x[key]<y[key]?-1:0)*dir);
$("info").textContent="資料日期 "+(D[0]?D[0].date:"-")+",符合 "+a.length+" 檔(共分析 "+D.length+" 檔)";
document.querySelector("tbody").innerHTML=a.map(s=>"<tr>"+C.map(c=>"<td>"+s[c[0]]+"</td>").join("")+"<td>"+L.map(l=>'<a target="_blank" href="'+l[1]+s.code+'">'+l[0]+"</a>").join(" ")+"</td></tr>").join("");}
document.querySelector("thead tr").append(...C.map(c=>{const h=document.createElement("th");h.textContent=c[1];h.onclick=()=>{dir=key==c[0]?-dir:-1;key=c[0];draw()};return h}),Object.assign(document.createElement("th"),{textContent:"查詢"}));
document.querySelectorAll("input,select").forEach(e=>e.oninput=draw);draw();</script></html>"""

def main():
    import yfinance as yf
    stocks = stock_list()
    watch = Path(__file__).with_name("watchlist.txt")  # 選用: 只分析清單內的股票
    if watch.exists():
        keep = set(re.findall(r"\d{4}", watch.read_text(encoding="utf-8-sig")))
        stocks = {t: v for t, v in stocks.items() if v[0] in keep or is_etf(v[0])}
    rows = []
    try:
        listed = twse_history()
    except (OSError, SystemExit) as e:
        print("證交所歷史資料抓不到, 上市股票改用 Yahoo:", e)
        listed = {}
    for t, (code, name) in stocks.items():
        if t.endswith(".TW") and not is_etf(code) and code in listed:
            r = analyze(listed[code])
            if r:
                rows.append({"code": code, "name": name, "etf": False, **r})
    tickers = [t for t in stocks  # 上櫃、ETF, 以及證交所抓不到時的上市股票
               if t.endswith(".TWO") or is_etf(stocks[t][0]) or not listed]
    for i in range(0, len(tickers), 100):
        batch = tickers[i:i + 100]
        print(f"下載中 {i + len(batch)}/{len(tickers)}")
        data = yf.download(batch, period="5y", group_by="ticker", auto_adjust=True,
                           progress=False, threads=True)
        for t in batch:
            if t in data.columns.get_level_values(0):
                r = analyze(data[t])
                if r:
                    rows.append({"code": stocks[t][0], "name": stocks[t][1], "etf": is_etf(stocks[t][0]), **r})
        time.sleep(1)  # 避免被 Yahoo 限流
    if not rows:
        raise SystemExit("沒有取得任何資料,請稍後再試。")
    latest = max(r["date"] for r in rows)
    fresh = [r for r in rows if r["date"] == latest]  # 排除停牌或缺資料
    print(f"完成: {len(fresh)} 檔, 缺當日資料 {len(stocks) - len(fresh)} 檔")
    out = Path(__file__).with_name("result.html").resolve()
    out.write_text(PAGE.replace("__DATA__", json.dumps(fresh, ensure_ascii=False)), encoding="utf-8")
    webbrowser.open(out.as_uri())

if __name__ == "__main__":
    main()
