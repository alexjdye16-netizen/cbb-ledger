from statistics import NormalDist
N = NormalDist()
MIN_EV, UNIT, START, DAILY_CAP, PER_GAME, PER_MARKET_DAY, VERSION = 0.05, 2.5, 100.0, 5.0, 1, 4, 4
MAX_PLAY_ODDS = 449   # nothing longer than this becomes a play (+450 and longer lost heavily in the backtest)
SD_FORM, FORM_MIN_EDGE, FORM_DAILY_CAP = 7.0, 0.03, 3.0   # strategy B: 1H team totals priced from DraftKings' own full-game team totals
SHOP_MIN_EDGE = 0.03   # best price must beat the other books' no-vig fair price by this much
MIN_ODDS, MAX_EV = -250, 0.20   # any edge above 20% is treated as a data glitch, not a play
TOL = {"total": 4.0, "h1total": 2.5, "ttA": 3.0, "ttH": 3.0, "h1ttA": 2.0, "h1ttH": 2.0}   # max disagreement between reference books (points)
def min_ev(o): return 0.05 if o <= 300 else (0.10 if o <= 1000 else 0.15)
SD0 = {"total": 13.0, "h1total": 8.8, "ttA": 9.2, "ttH": 9.2, "h1ttA": 6.5, "h1ttH": 6.5}

def dec(o): return 1 + o / 100 if o > 0 else 1 + 100 / -o

def pw(mu, sd, side, pt):
    """(P win, P lose) for a bet at line pt; whole-number lines can push."""
    if pt == int(pt):
        po, lo = 1 - N.cdf((pt + .5 - mu) / sd), N.cdf((pt - .5 - mu) / sd)
    else:
        po = 1 - N.cdf((pt - mu) / sd); lo = 1 - po
    return (po, lo) if side == "O" else (lo, po)

def ev(pwin, plose, d): return pwin * (d - 1) - plose

def units(e, d, bank):
    if e < MIN_EV: return 0
    u = 0.25 * (e / (d - 1)) * bank / UNIT          # quarter Kelly, in units
    return min(2.0, max(0.5, round(u * 2) / 2))

def actual(f, m):
    return {"total": f["a"] + f["h"], "h1total": f["a1"] + f["h1"], "ttA": f["a"],
            "ttH": f["h"], "h1ttA": f["a1"], "h1ttH": f["h1"]}[m]

def settle(p, f):
    a = actual(f, p["m"]); p["act"] = a
    if a == p["line"]: p["res"], p["pl"] = "P", 0.0
    elif (a > p["line"]) == (p["side"] == "O"): p["res"], p["pl"] = "W", round(p["u"] * (dec(p["odds"]) - 1), 3)
    else: p["res"], p["pl"] = "L", -p["u"]

def calib(games):
    r = {m: [] for m in SD0}
    for g in games:
        if g.get("final"):
            for m, p in g["proj"].items(): r[m].append(actual(g["final"], m) - p["mu"])
    out = {}
    for m, x in r.items():
        n = len(x); b = sum(x) / n if n else 0.0
        s = (sum((v - b) ** 2 for v in x) / (n - 1)) ** .5 if n > 1 else SD0[m]
        w = n / (n + 40); wm = n / (n + 100) if n >= 40 else 0.0   # no bias correction until 40+ games
        out[m] = {"n": n, "bias": b, "sd_res": s, "mu_shift": b * wm, "sd": SD0[m] * (1 - w) + s * w}
    return out

def bank_of(games):
    return START + UNIT * sum(p.get("pl", 0) for g in games for p in g["plays"])
