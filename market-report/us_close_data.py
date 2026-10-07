#!/usr/bin/env python3
"""미국 장 마감 보고서용 시장 데이터 수집기.

네이버 증권, Yahoo Finance, CNN 공포탐욕지수, 한국경제 RSS에서 숫자를 모아
JSON 하나로 출력한다. 표준 라이브러리만 사용한다.

    python3 market-report/us_close_data.py > /tmp/us_close.json
"""
import json
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

NAVER_INDICES = {".DJI": "다우", ".IXIC": "나스닥", ".INX": "S&P500",
                 ".SOX": "필라델피아 반도체", ".VIX": "VIX"}
MAG7 = {"AAPL.O": "애플", "MSFT.O": "마이크로소프트", "NVDA.O": "엔비디아",
        "AMZN.O": "아마존", "GOOGL.O": "알파벳", "META.O": "메타", "TSLA.O": "테슬라"}
SEMIS = {"AVGO.O": "브로드컴", "AMD.O": "AMD", "TSM": "TSMC ADR", "MU.O": "마이크론",
         "INTC.O": "인텔", "QCOM.O": "퀄컴", "ASML.O": "ASML", "ARM.O": "ARM"}
NAVER_MARKET = {("bond", "US2YT=RR"): "미 국채 2년", ("bond", "US10YT=RR"): "미 국채 10년",
                ("exchange", "FX_USDKRW"): "원/달러(하나은행 고시)"}
YAHOO = {"^RUT": "러셀2000", "^IRX": "미 국채 3개월", "^FVX": "미 국채 5년",
         "^TNX": "미 국채 10년", "^TYX": "미 국채 30년", "DX-Y.NYB": "달러인덱스",
         "CL=F": "WTI", "BZ=F": "브렌트", "GC=F": "금", "BTC-USD": "비트코인",
         "KRW=X": "원/달러(역외 기준)", "JPY=X": "엔/달러", "EURUSD=X": "유로/달러"}
SECTORS = {"XLK": "기술", "XLC": "커뮤니케이션", "XLY": "경기소비재", "XLP": "필수소비재",
           "XLE": "에너지", "XLF": "금융", "XLV": "헬스케어", "XLI": "산업재",
           "XLB": "소재", "XLRE": "부동산", "XLU": "유틸리티"}


def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def safe(fn, *args):
    # 일시적인 연결 끊김에 대비해 3번까지 시도하고, 그래도 실패하면 오류만 기록
    for attempt in range(3):
        try:
            return fn(*args)
        except Exception as e:  # 한 항목이 실패해도 나머지는 계속 수집
            err = e
            time.sleep(1 + attempt)
    return {"error": f"{type(err).__name__}: {err}"}


def naver_index(code):
    d = json.loads(get(f"https://api.stock.naver.com/index/{code}/basic"))
    return {"name": NAVER_INDICES[code], "close": d["closePrice"],
            "change": d["compareToPreviousClosePrice"], "pct": d["fluctuationsRatio"],
            "traded_at": d["localTradedAt"]}


def naver_stock(code, names):
    d = json.loads(get(f"https://api.stock.naver.com/stock/{code}/basic"))
    return {"name": names[code], "ticker": code, "close": d["closePrice"],
            "change": d.get("compareToPreviousClosePrice"), "pct": d["fluctuationsRatio"],
            "traded_at": d["localTradedAt"]}


def naver_market(key):
    category, code = key
    q = urllib.parse.urlencode({"category": category, "reutersCode": code})
    r = json.loads(get(f"https://m.stock.naver.com/front-api/marketIndex/productDetail?{q}"))["result"]
    return {"name": NAVER_MARKET[key], "value": r["closePrice"], "change": r["fluctuations"],
            "pct": r["fluctuationsRatio"], "traded_at": r["localTradedAt"],
            "status": r.get("marketStatus")}


def yahoo(symbol, names, target_date):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?range=10d&interval=1d")
    res = json.loads(get(url))["chart"]["result"][0]
    pts = [(datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d"), c)
           for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"])
           if c is not None]
    # 대상 거래일 이전(포함) 종가 2개로 등락 계산
    pts = [p for p in pts if p[0] <= target_date] or pts
    (d0, prev), (d1, last) = pts[-2], pts[-1]
    out = {"name": names[symbol], "symbol": symbol, "date": d1, "close": round(last, 4),
           "prev_close": round(prev, 4), "change": round(last - prev, 4),
           "pct": round((last / prev - 1) * 100, 2)}
    if symbol in ("^IRX", "^FVX", "^TNX", "^TYX"):
        out["change_bp"] = round((last - prev) * 100, 1)
    return out


def yahoo_movers(scr_id):
    url = ("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?"
           f"scrIds={scr_id}&count=10")
    quotes = json.loads(get(url))["finance"]["result"][0]["quotes"]
    return [{"ticker": q.get("symbol"), "name": q.get("shortName"),
             "price": q.get("regularMarketPrice"),
             "pct": round(q.get("regularMarketChangePercent", 0), 2),
             "market_cap_bn": round((q.get("marketCap") or 0) / 1e9, 1)} for q in quotes]


def fear_greed():
    d = json.loads(get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
                       {"Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"}))
    fg = d["fear_and_greed"]
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in fg.items()}


def hankyung_rss(section):
    # 한경은 브라우저 전체 UA를 차단하므로 짧은 UA 사용
    root = ET.fromstring(get(f"https://www.hankyung.com/feed/{section}", {"User-Agent": "Mozilla/5.0"}))
    return [{"title": i.findtext("title"), "link": i.findtext("link"),
             "date": i.findtext("pubDate")} for i in root.iter("item")][:15]


def main():
    sp = safe(naver_index, ".INX")
    target = sp.get("traded_at", "")[:10] or datetime.now().strftime("%Y-%m-%d")
    with ThreadPoolExecutor(max_workers=16) as ex:
        idx = {c: ex.submit(safe, naver_index, c) for c in NAVER_INDICES}
        mag7 = {c: ex.submit(safe, naver_stock, c, MAG7) for c in MAG7}
        semis = {c: ex.submit(safe, naver_stock, c, SEMIS) for c in SEMIS}
        nmk = {k: ex.submit(safe, naver_market, k) for k in NAVER_MARKET}
        yh = {s: ex.submit(safe, yahoo, s, YAHOO, target) for s in YAHOO}
        sec = {s: ex.submit(safe, yahoo, s, SECTORS, target) for s in SECTORS}
        gainers = ex.submit(safe, yahoo_movers, "day_gainers")
        losers = ex.submit(safe, yahoo_movers, "day_losers")
        fg = ex.submit(safe, fear_greed)
        news_intl = ex.submit(safe, hankyung_rss, "international")
        news_fin = ex.submit(safe, hankyung_rss, "finance")

    sectors = sorted((f.result() for f in sec.values()),
                     key=lambda x: x.get("pct", -999), reverse=True)
    out = {
        "target_trading_date_et": target,
        "collected_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "indices": [f.result() for f in idx.values()] + [yh.pop("^RUT").result()],
        "mag7": [f.result() for f in mag7.values()],
        "semis": [f.result() for f in semis.values()],
        "sectors_ranked": sectors,
        "naver_market": [f.result() for f in nmk.values()],
        "yahoo_macro": [f.result() for f in yh.values()],
        "top_gainers_us": gainers.result(),
        "top_losers_us": losers.result(),
        "cnn_fear_greed": fg.result(),
        "hankyung_international": news_intl.result(),
        "hankyung_finance": news_fin.result(),
    }
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
