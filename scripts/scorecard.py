"""Shared scoring logic for the Fidelity Fund Scorecard.

The signal is a transparent, rules-based screen. It ranks each fund against
its peers on 1, 3 and 5 year returns, with a small penalty for volatility.
It is a screen, not a recommendation.
"""

GROUPS = {
    "Large Cap": ["LARGE CAP GROWTH", "LARGE CAP BLEND", "LARGE CAP VALUE"],
    "Mid Cap": ["MID-CAP GROWTH", "MID-CAP BLEND", "MID-CAP VALUE"],
    "Small Cap": ["SMALL CAP GROWTH", "SMALL CAP BLEND", "SMALL CAP VALUE"],
    "International": ["INTERNATIONAL"],
    "Sectors": ["SELECT PORTFOLIOS", "SECTOR ETFs", "SPECIALTY", "REAL ESTATE"],
    "Allocation": ["ASSET ALLOCATION"],
    "Bonds": ["TAXABLE BOND", "HIGH-YIELD BOND", "MUNICIPAL BOND"],
}
CAT_TO_GROUP = {c: g for g, cats in GROUPS.items() for c in cats}

WEIGHTS = {"y1": 0.30, "y3": 0.40, "y5": 0.30}
VOL_PENALTY = 0.15          # share of the score given to lower volatility
MIN_PEERS = 5               # smaller categories rank against their whole group
TIERS = [(75, "Leader"), (50, "Strong"), (25, "Fair"), (0, "Lagging")]


def _pct_ranks(values):
    """Map {ticker: value} to {ticker: 0..1 percentile}, higher value = higher rank."""
    items = [(t, v) for t, v in values.items() if v is not None]
    n = len(items)
    if n < 2:
        return {t: 0.5 for t, _ in items}
    items.sort(key=lambda x: x[1])
    out, i = {}, 0
    while i < n:                       # average rank for ties
        j = i
        while j + 1 < n and items[j + 1][1] == items[i][1]:
            j += 1
        r = ((i + j) / 2) / (n - 1)
        for k in range(i, j + 1):
            out[items[k][0]] = r
        i = j + 1
    return out


def score_funds(funds):
    """Add 'score' (0-100) and 'signal' to each fund dict in place."""
    by_cat = {}
    for f in funds:
        by_cat.setdefault(f["cat"], []).append(f)
    by_grp = {}
    for f in funds:
        by_grp.setdefault(f["grp"], []).append(f)

    for f in funds:
        peers = by_cat[f["cat"]]
        if len(peers) < MIN_PEERS:
            peers = by_grp[f["grp"]]
        f["_peers"] = peers

    cache = {}
    for f in funds:
        key = f["cat"] if len(by_cat[f["cat"]]) >= MIN_PEERS else "group:" + f["grp"]
        if key not in cache:
            peers = f["_peers"]
            ranks = {p: _pct_ranks({x["t"]: x["ret"].get(p) for x in peers}) for p in WEIGHTS}
            vol = _pct_ranks({x["t"]: (-x["relvol"] if x.get("relvol") is not None else None) for x in peers})
            cache[key] = (ranks, vol)
        ranks, vol = cache[key]
        num = den = 0.0
        for p, w in WEIGHTS.items():
            if f["t"] in ranks[p]:
                num += w * ranks[p][f["t"]]
                den += w
        if den < 0.3:                       # needs at least a 1 or 3 year record
            f["score"], f["signal"] = None, None
        else:
            s = num / den
            if f["t"] in vol:
                s = (1 - VOL_PENALTY) * s + VOL_PENALTY * vol[f["t"]]
            f["score"] = round(100 * s, 1)
            f["signal"] = next(name for cut, name in TIERS if f["score"] >= cut)
    for f in funds:
        f.pop("_peers", None)
    return funds
