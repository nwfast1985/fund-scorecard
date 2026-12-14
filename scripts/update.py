"""Nightly updater for the Fidelity Fund Scorecard.

Reads funds.csv, pulls price history, computes trailing returns, relative
volatility and the signal, and writes data.json plus a month snapshot.

Run locally:   pip install -r requirements.txt && python scripts/update.py
Optional:      set TIINGO_KEY to fill tickers Yahoo misses.
               pass --assets to refresh fund assets (the workflow does this on the 1st).
"""
import csv, json, os, sys, datetime as dt
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

sys.path.insert(0, str(Path(__file__).parent))
from scorecard import CAT_TO_GROUP, score_funds

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data.json"
SNAPS = ROOT / "snapshots"
SP500_PROXY = "FXAIX"           # Fidelity 500 Index, total return, for relative volatility
INDEXES = [("S&P 500", "^GSPC"), ("Nasdaq", "^IXIC"), ("Dow Jones", "^DJI"),
           ("Russell 2000", "^RUT"), ("U.S. Bonds", "FXNAX")]
YEARS = 16


def load_universe():
    with open(ROOT / "funds.csv") as fh:
        return [r for r in csv.DictReader(fh) if r["ticker"].strip()]


def yahoo(tickers):
    """Return {ticker: DataFrame[close, adj]} from Yahoo Finance."""
    start = (dt.date.today() - dt.timedelta(days=365 * YEARS + 30)).isoformat()
    raw = yf.download(tickers, start=start, auto_adjust=False, progress=False,
                      threads=True, group_by="ticker")
    out = {}
    for t in tickers:
        try:
            df = raw[t] if len(tickers) > 1 else raw
            df = pd.DataFrame({"close": df["Close"], "adj": df["Adj Close"]}).dropna()
            if len(df) > 5:
                out[t] = df
        except Exception:
            pass
    return out


def tiingo(ticker, key):
    start = (dt.date.today() - dt.timedelta(days=365 * YEARS + 30)).isoformat()
    url = f"https://api.tiingo.com/tiingo/daily/{ticker}/prices"
    r = requests.get(url, params={"startDate": start, "token": key}, timeout=30)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df.index = pd.to_datetime(df["date"]).dt.tz_localize(None)
    return df.rename(columns={"adjClose": "adj"})[["close", "adj"]].dropna()


def at_or_before(s, when):
    s = s[s.index <= pd.Timestamp(when)]
    return None if s.empty else s.iloc[-1]


def trailing(adj):
    """Total returns in percent. 3 years and longer are annualized."""
    last_day = adj.index[-1]
    last = adj.iloc[-1]
    first_day = adj.index[0]

    def since(when, years=None):
        if pd.Timestamp(when) < first_day - pd.Timedelta(days=7):
            return None
        base = at_or_before(adj, when)
        if base is None or base == 0:
            return None
        r = last / base - 1
        if years and years >= 2:
            r = (1 + r) ** (1 / years) - 1
        return round(100 * r, 2)

    d = last_day.date()
    out = {
        "d": round(100 * (last / adj.iloc[-2] - 1), 2) if len(adj) > 1 else None,
        "m1": since(last_day - pd.DateOffset(months=1)),
        "m3": since(last_day - pd.DateOffset(months=3)),
        "ytd": since(dt.date(d.year - 1, 12, 31)),
    }
    for key, yrs in (("y1", 1), ("y3", 3), ("y5", 5), ("y10", 10), ("y15", 15)):
        out[key] = since(last_day - pd.DateOffset(years=yrs), yrs)
    return out


def monthly(adj):
    return adj.resample("ME").last().pct_change().dropna().iloc[-36:]


def rel_vol(adj, bench_m):
    m = monthly(adj)
    if len(m) < 24:
        return None
    b = bench_m.reindex(m.index).dropna()
    m = m.reindex(b.index)
    return round(float(m.std() / b.std()), 2) if b.std() else None


def fetch_assets(t):
    try:
        info = yf.Ticker(t).get_info()
        v = info.get("totalAssets") or info.get("netAssets")
        return round(v / 1e6) if v else None
    except Exception:
        return None


def main():
    refresh_assets = "--assets" in sys.argv
    universe = load_universe()
    prev = json.loads(DATA.read_text()) if DATA.exists() else {"funds": []}
    prev_by_t = {f["t"]: f for f in prev.get("funds", [])}

    tickers = sorted({u["ticker"] for u in universe} | {t for _, t in INDEXES} | {SP500_PROXY})
    series = yahoo(tickers)
    key = os.environ.get("TIINGO_KEY")
    missing = [t for t in tickers if t not in series and not t.startswith("^")]
    if key:
        for t in missing:
            try:
                df = tiingo(t, key)
                if df is not None and len(df) > 5:
                    series[t] = df
            except Exception as e:
                print("tiingo failed", t, e)
    print(f"prices for {len(series)} of {len(tickers)} tickers")

    bench_m = monthly(series[SP500_PROXY]["adj"]) if SP500_PROXY in series else None
    funds, stale = [], []
    for u in universe:
        t = u["ticker"]
        cat = u["category"]
        old = prev_by_t.get(t, {})
        f = {"t": t, "n": u["name"], "closed": u.get("closed") == "yes", "cat": cat,
             "grp": CAT_TO_GROUP.get(cat, "Other"), "assets": old.get("assets"),
             "yield": old.get("yield"), "dur": old.get("dur")}
        if t in series:
            df = series[t]
            f["nav"] = round(float(df["close"].iloc[-1]), 2)
            f["ret"] = trailing(df["adj"])
            f["relvol"] = rel_vol(df["adj"], bench_m) if bench_m is not None else old.get("relvol")
            f["date"] = df.index[-1].date().isoformat()
        elif old:
            f.update({k: old.get(k) for k in ("nav", "ret", "relvol", "date")})
            f["stale"] = True
            stale.append(t)
        else:
            continue
        if refresh_assets:
            f["assets"] = fetch_assets(t) or f["assets"]
        funds.append(f)

    score_funds(funds)

    # signal moves versus last month's final snapshot
    SNAPS.mkdir(exist_ok=True)
    today = dt.date.today()
    last_month = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    snap = SNAPS / f"{last_month}.json"
    if snap.exists():
        old_sig = {f["t"]: f.get("signal") for f in json.loads(snap.read_text())["funds"]}
        for f in funds:
            f["prev"] = old_sig.get(f["t"])

    indexes = []
    for name, t in INDEXES:
        if t in series:
            df = series[t]
            indexes.append({"name": name, "t": t, "level": round(float(df["close"].iloc[-1]), 2),
                            "ret": trailing(df["adj"])})
    as_of = max((f.get("date") or "") for f in funds)
    out = {"asOf": as_of, "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "source": "live", "indexes": indexes, "funds": funds, "stale": stale}
    text = json.dumps(out, separators=(",", ":"))
    DATA.write_text(text)
    (SNAPS / f"{as_of[:7]}.json").write_text(text)   # last run of each month becomes its record
    print(f"wrote {len(funds)} funds as of {as_of}; {len(stale)} stale")


if __name__ == "__main__":
    main()
