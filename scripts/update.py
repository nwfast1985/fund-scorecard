"""Nightly updater for the Fidelity Fund Scorecard.

Reads funds.csv, pulls price history, computes trailing returns, relative
volatility and the signal, and writes data.json plus a month snapshot.

Run locally:   pip install -r requirements.txt && python scripts/update.py
Optional:      set TIINGO_KEY to fill tickers Yahoo misses.
               pass --assets to refresh fund assets (the workflow does this on the 1st).
"""
import csv, json, os, random, sys, time, datetime as dt
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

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
YH_HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
FRESH_TRIES = 3            # full re-downloads allowed when prices look a day behind
FRESH_WAIT = 300           # seconds between those tries
DIST_FILE = ROOT / "distributions.json"
TIINGO_BUDGET = 45         # Tiingo free tier allows 50 requests an hour
TIINGO_DAYS = 430          # how far back each Tiingo check looks
SUSPECT_GAP = 0.03          # unexplained one-day drop vs the S&P 500 that moves a fund to the front of the Tiingo queue


def load_universe():
    with open(ROOT / "funds.csv") as fh:
        return [r for r in csv.DictReader(fh) if r["ticker"].strip()]


def _clean(close, adj, index):
    """Build a close/adj frame. If Yahoo hasn't filled the adjusted price for the
    newest days yet, carry the last known adjustment ratio forward instead of
    dropping those days (dropping them is what left the site a day behind)."""
    df = pd.DataFrame({"close": close, "adj": adj}, index=index)
    df = df[df["close"].notna()]
    ratio = (df["adj"] / df["close"]).ffill().bfill()
    df["adj"] = df["adj"].fillna(df["close"] * ratio)
    df = df.dropna()
    return df[~df.index.duplicated(keep="last")]


def _yahoo_one(sess, t, p1, p2):
    """Daily history for one ticker straight from Yahoo's chart API, with retries."""
    for attempt in range(6):
        host = YH_HOSTS[attempt % 2]
        try:
            r = sess.get(f"https://{host}/v8/finance/chart/{quote(t)}", timeout=30, params={
                "period1": p1, "period2": p2, "interval": "1d",
                "includeAdjustedClose": "true", "events": "div,splits"})
        except requests.RequestException:
            time.sleep(2 + attempt * 3)
            continue
        if r.status_code == 429 or r.status_code >= 500:      # throttled: back off and retry
            time.sleep(min(60, 3 * 2 ** attempt) + random.random() * 2)
            continue
        if r.status_code != 200:
            return None
        res = (r.json().get("chart") or {}).get("result")
        if not res or not res[0].get("timestamp"):
            return None
        res = res[0]
        q = res["indicators"]["quote"][0]
        adj = ((res["indicators"].get("adjclose") or [{}])[0].get("adjclose")) or [None] * len(q["close"])
        tz = res.get("meta", {}).get("exchangeTimezoneName") or "America/New_York"
        idx = (pd.to_datetime(res["timestamp"], unit="s", utc=True)
               .tz_convert(tz).tz_localize(None).normalize())
        df = _clean(pd.Series(q["close"], index=idx, dtype="float64"),
                    pd.Series(adj, index=idx, dtype="float64"), idx)
        dist = {}
        for kind in ("dividends", "capitalGains"):
            for ev in (res.get("events", {}).get(kind) or {}).values():
                d = pd.Timestamp(ev["date"], unit="s", tz="UTC").tz_convert(tz).tz_localize(None).normalize()
                dist[d] = dist.get(d, 0.0) + float(ev.get("amount") or 0)
        df.attrs["dist"] = dist
        return df if len(df) > 5 else None
    print("gave up after retries:", t)
    return None


def _yfinance(tickers):
    """Fallback for anything the direct calls missed."""
    start = (dt.date.today() - dt.timedelta(days=365 * YEARS + 30)).isoformat()
    end = (dt.date.today() + dt.timedelta(days=2)).isoformat()   # never cut off the newest day
    try:
        raw = yf.download(tickers, start=start, end=end, auto_adjust=False, progress=False,
                          threads=False, group_by="ticker")
    except Exception as e:
        print("yfinance fallback failed:", e)
        return {}
    out = {}
    for t in tickers:
        try:
            df = raw[t] if len(tickers) > 1 else raw
            df = _clean(df["Close"], df["Adj Close"], df.index)
            if len(df) > 5:
                out[t] = df
        except Exception:
            pass
    return out


def yahoo(tickers):
    """Return {ticker: DataFrame[close, adj]} from Yahoo Finance."""
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Accept": "application/json"})
    p1 = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365 * YEARS + 30)).timestamp())
    p2 = int(time.time()) + 86400
    out = {}
    for t in tickers:
        df = _yahoo_one(sess, t, p1, p2)
        if df is not None:
            out[t] = df
        time.sleep(0.25)
    missed = [t for t in tickers if t not in out]
    if missed:
        print(f"direct fetch missed {len(missed)}; trying yfinance for them")
        out.update(_yfinance(missed))
    return out


def last_session_expected():
    """Most recent trading day before today, in New York time (the morning run's target).
    Skips weekends and stock market holidays such as New Year's Day and Good Friday."""
    try:
        import holidays
        closed = holidays.NYSE(years=range(dt.date.today().year - 1, dt.date.today().year + 1))
    except Exception:
        closed = {}
    d = dt.datetime.now(ZoneInfo("America/New_York")).date() - dt.timedelta(days=1)
    while d.weekday() >= 5 or d in closed:
        d -= dt.timedelta(days=1)
    return d


def fetch_fresh(tickers, fund_tickers):
    """Download, and if prices look a day behind, wait and try again."""
    want = last_session_expected()
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    for attempt in range(1, FRESH_TRIES + 1):
        series = yahoo(tickers)
        # keep only finished trading days: a run during market hours would otherwise
        # pick up today's partial index bar and think every fund is a day behind
        for t in list(series):
            done = series[t][series[t].index.date < today]
            if len(done) > 5:
                series[t] = done
            else:
                del series[t]
        ref = series["^GSPC"].index[-1].date() if "^GSPC" in series else None
        have = [series[t].index[-1].date() for t in fund_tickers if t in series]
        behind = sum(1 for d in have if ref and d < ref)
        print(f"try {attempt}: S&P 500 through {ref}, expected {want}; "
              f"{behind} of {len(have)} funds behind the S&P date")
        if ref and ref >= want and behind <= max(5, len(have) // 10):
            return series
        if attempt < FRESH_TRIES:
            print(f"prices look stale; waiting {FRESH_WAIT // 60} min and retrying")
            time.sleep(FRESH_WAIT)
    print("still behind after retries (market holiday or Yahoo delay); publishing what we have")
    return series


def load_dist_cache():
    try:
        return json.loads(DIST_FILE.read_text())
    except Exception:
        return {}


def _align(date_str, index):
    """First trading day on or after a distribution's ex-date."""
    d = pd.Timestamp(date_str).normalize()
    pos = index.searchsorted(d)
    return index[pos] if pos < len(index) else None


def distributions_for(t, df, cache):
    """Yahoo's distributions, with Tiingo's taking over for the period Tiingo covers.
    Yahoo sometimes never records a payout (often the late-December capital gains),
    and a missing payout makes the fund look like it lost money."""
    dist = {d: a for d, a in (df.attrs.get("dist") or {}).items()}
    c = cache.get(t)
    if c and c.get("from"):
        start = pd.Timestamp(c["from"])
        dist = {d: a for d, a in dist.items() if d < start}
        for ds, amt in (c.get("events") or {}).items():
            d = _align(ds, df.index)
            if d is not None and amt:
                dist[d] = dist.get(d, 0.0) + float(amt)
    return dist


def total_return_index(df, dist):
    """Growth of $1 with every distribution reinvested on its ex-date."""
    close = df["close"]
    prev = close.shift(1)
    d = pd.Series(0.0, index=close.index)
    for day, amt in dist.items():
        if day in d.index:
            d[day] += amt
    growth = ((close + d) / prev).fillna(1.0)
    return growth.cumprod() * float(close.iloc[0])


def suspects(series, fund_tickers, cache, today):
    """Funds with a big one-day drop (vs the S&P 500) that no known payout explains."""
    if "^GSPC" not in series:
        return []
    mkt = series["^GSPC"]["close"].pct_change()
    since = pd.Timestamp(today) - pd.Timedelta(days=75)
    out = []
    for t in fund_tickers:
        if t not in series:
            continue
        df = series[t]
        dist = distributions_for(t, df, cache)
        r = ((df["close"] + pd.Series(dist).reindex(df.index).fillna(0)) / df["close"].shift(1) - 1)
        r = r[r.index >= since]
        resid = r - mkt.reindex(r.index).fillna(0)
        hits = resid[resid < -SUSPECT_GAP]
        checked = pd.Timestamp((cache.get(t) or {}).get("checked", "1900-01-01"))
        if len(hits) and hits.index[-1] > checked:
            out.append((float(hits.min()), t))
    return [t for _, t in sorted(out)]


def refresh_tiingo(series, fund_tickers, cache, key):
    """Check a batch of funds' payouts on Tiingo: suspicious funds first, then the
    ones checked longest ago. Results are saved so each fund is only re-checked
    every few days."""
    today = dt.date.today()
    order = suspects(series, fund_tickers, cache, today)
    flagged = set(order)
    rest = sorted((t for t in fund_tickers if t not in flagged),
                  key=lambda t: (cache.get(t) or {}).get("checked", ""))
    order += rest
    start = (today - dt.timedelta(days=TIINGO_DAYS)).isoformat()
    done = 0
    for t in order:
        if done >= TIINGO_BUDGET:
            break
        last = (cache.get(t) or {}).get("checked")
        if t not in flagged and last and (today - dt.date.fromisoformat(last)).days < 3:
            continue
        try:
            r = requests.get(f"https://api.tiingo.com/tiingo/daily/{t}/prices",
                             params={"startDate": start, "token": key}, timeout=30,
                             headers={"Content-Type": "application/json"})
        except requests.RequestException as e:
            print("tiingo error", t, e)
            continue
        done += 1
        if r.status_code == 429 or "allocation" in r.text[:300].lower():
            print("tiingo hourly limit reached; the rest wait for the next run")
            break
        if r.status_code != 200:
            print("tiingo", t, r.status_code)
            continue
        rows = r.json() if r.text.startswith("[") else []
        ev = {row["date"][:10]: round(float(row.get("divCash") or 0), 6) for row in rows
              if float(row.get("divCash") or 0) > 0}
        cache[t] = {"checked": today.isoformat(), "from": start, "events": ev}
    print(f"tiingo: checked {done} funds ({len(flagged)} flagged for unexplained drops)")
    return cache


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
    fund_tickers = [u["ticker"] for u in universe]
    series = fetch_fresh(tickers, fund_tickers)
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

    cache = load_dist_cache()
    if key:
        cache = refresh_tiingo(series, fund_tickers, cache, key)
        DIST_FILE.write_text(json.dumps(cache, separators=(",", ":"), sort_keys=True))
    for t in fund_tickers:
        if t in series and "dist" in series[t].attrs:
            df = series[t]
            df["adj"] = total_return_index(df, distributions_for(t, df, cache))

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
    fund_dates = sorted(f["date"] for f in funds if f.get("date") and not f.get("stale"))
    as_of = fund_dates[len(fund_dates) // 2] if fund_dates else max((f.get("date") or "") for f in funds)
    if "^GSPC" in series:
        as_of = min(series["^GSPC"].index[-1].date().isoformat(), fund_dates[-1] if fund_dates else as_of)
    out = {"asOf": as_of, "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "source": "live", "indexes": indexes, "funds": funds, "stale": stale}
    text = json.dumps(out, separators=(",", ":"))
    DATA.write_text(text)
    (SNAPS / f"{as_of[:7]}.json").write_text(text)   # last run of each month becomes its record
    print(f"wrote {len(funds)} funds as of {as_of}; {len(stale)} stale")


if __name__ == "__main__":
    main()
