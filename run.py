import os, json, gzip, glob, time, difflib, datetime as dt, urllib.request, urllib.parse, urllib.error
from statistics import median
from zoneinfo import ZoneInfo
import model as M

ET = ZoneInfo("America/New_York")
KEY_SRC = "SGO_API_KEY" if os.environ.get("SGO_API_KEY") else "ODDS_API_KEY"
KEY = (os.environ.get(KEY_SRC) or "").strip()
BOOKS = os.environ.get("BOOKS", "draftkings,fanduel,betmgm,caesars,espnbet,bovada,unibet,pointsbet,williamhill")
BOOKS_SAFE = "draftkings,fanduel,betmgm,caesars,espnbet,unibet"   # used if the feed rejects the long list
TARGET = os.environ.get("TARGET_BOOKS", "draftkings,fanduel,betmgm").split(",")
REF = os.environ.get("REF_BOOKS", BOOKS).split(",")
API = "https://api.sportsgameodds.com/v2/events"
MODE = os.environ.get("MODE", "daily")           # "closing" = late re-price of games that already have plays
CLOSE_WINDOW_MIN = int(os.environ.get("CLOSE_WINDOW_MIN", "60"))   # re-price a pick's game when it is this close to tip-off
MAX_GAMES = int(os.environ.get("MAX_GAMES", "55"))   # each game returned costs 1 of your 2,500 monthly objects
MK = {"points-all-game-ou": "total", "points-all-1h-ou": "h1total", "points-away-game-ou": "ttA",
      "points-home-game-ou": "ttH", "points-away-1h-ou": "h1ttA", "points-home-1h-ou": "h1ttH"}
ODDIDS = ",".join(f"{b}-{s}" for b in MK for s in ("over", "under"))
HIST = "data/history.json"
STOP_CODES = (401, 403, 429)

def get(**q):
    url = API + "?" + urllib.parse.urlencode(q)
    try:
        req = urllib.request.Request(url + "&apiKey=" + urllib.parse.quote(KEY), headers={"User-Agent": "cbb-ledger"})
        with urllib.request.urlopen(req, timeout=90) as r: return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code != 401: raise
        req = urllib.request.Request(url, headers={"User-Agent": "cbb-ledger", "X-Api-Key": KEY})   # retry: key as a header
        with urllib.request.urlopen(req, timeout=90) as r: return json.load(r)

def iso(t): return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")
def pt_utc(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
def norm(s):
    s = s.lower().replace("&", "and").replace("saint ", "st ").replace("state", "st").replace("college of ", "").replace("university of ", "")
    return "".join(c for c in s if c.isalnum())
def same(a, b): return a == b or a.startswith(b) or b.startswith(a)
def sim(a, b):
    a, b = norm(a), norm(b)
    return 1.0 if same(a, b) else difflib.SequenceMatcher(None, a, b).ratio()

# ---------- fetching ----------
def get_variants(**q):
    """Try all books + oddID filter first; if the feed answers 400, relax one thing at a time."""
    last = None
    for books in (BOOKS, BOOKS_SAFE):
        for odd in (ODDIDS, None):
            qq = dict(q, bookmakerID=books)
            if odd: qq["oddID"] = odd
            try: return get(**qq)
            except urllib.error.HTTPError as e:
                if e.code == 400: last = e; continue
                raise
    raise last

def fetch_events(start, end):
    out, cur = [], None
    while len(out) < MAX_GAMES:
        n = min(25, MAX_GAMES - len(out))
        q = dict(leagueID="NCAAB", started="false", oddsAvailable="true", includeAltLines="true",
                 startsAfter=iso(start), startsBefore=iso(end), limit=n)
        if cur: q["cursor"] = cur
        d = get_variants(**q)
        page = d.get("data", []); out += page; cur = d.get("nextCursor")
        if len(page) < n or not cur: break
        time.sleep(7)                                   # free plan: 10 requests/minute
    return out

def parse(ev):
    """-> {book: {market: {line: {"O": price, "U": price}}}} using each book's main line plus its alt lines."""
    L = {}
    for oid, o in ev.get("odds", {}).items():
        base, _, side = oid.rpartition("-")
        m = MK.get(base)
        if not m or side not in ("over", "under"): continue
        s = "O" if side == "over" else "U"
        for b, bv in (o.get("byBookmaker") or {}).items():
            for r in [bv] + list(bv.get("altLines") or []):
                if r.get("available") is False or r.get("overUnder") is None or r.get("odds") is None: continue
                try: pt = float(r["overUnder"]); pr = int(str(r["odds"]).replace("+", ""))
                except Exception: continue
                L.setdefault(b, {}).setdefault(m, {}).setdefault(pt, {})[s] = pr
    return L

# ---------- grading ----------
def espn(date):
    u = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={date}&groups=50&limit=400"
    with urllib.request.urlopen(u, timeout=60) as r: return json.load(r)["events"]

def sgo_final(ev):
    st, r = ev.get("status", {}), ev.get("results", {})
    if not (st.get("finalized") or st.get("completed") or st.get("ended")): return None
    try: return {"a": int(r["game"]["away"]["points"]), "h": int(r["game"]["home"]["points"]),
                 "a1": int(r["1h"]["away"]["points"]), "h1": int(r["1h"]["home"]["points"])}
    except Exception: return None

def settle_game(g, f):
    g["final"] = f
    for p in g["plays"]: M.settle(p, f)

def grade(h, now):
    cache, missed = {}, []
    for g in h["games"].values():
        tip = pt_utc(g["commence"])
        if g.get("final") or now < tip + dt.timedelta(hours=4): continue
        d = tip.astimezone(ET).strftime("%Y%m%d")
        if d not in cache:
            try: cache[d] = espn(d)
            except Exception as e: print("espn fail", d, e); cache[d] = []
        best, near = None, (0, "", False, "")
        for e in cache[d]:
            c = e["competitions"][0]
            t = {x["homeAway"]: x for x in c["competitors"]}
            eh, ea = t["home"]["team"]["displayName"], t["away"]["team"]["displayName"]
            s1, s2 = sim(eh, g["home"]), sim(ea, g["away"])      # same orientation as the odds feed
            w1, w2 = sim(eh, g["away"]), sim(ea, g["home"])      # sources disagree on who was home
            sw = (w1 + w2) > (s1 + s2)
            sc, mn = ((w1 + w2), min(w1, w2)) if sw else ((s1 + s2), min(s1, s2))
            done = c["status"]["type"].get("completed")
            if sc > near[0]: near = (sc, ea + " @ " + eh, done, e.get("date", ""))
            try: gap = abs(pt_utc(e["date"]) - tip)
            except Exception: gap = None
            if not done or (gap is not None and gap > dt.timedelta(hours=6)): continue
            if mn < .65 and not (sc >= 1.45 and gap is not None and gap <= dt.timedelta(hours=3)): continue   # one team exact, other loose, same start time
            if best is None or sc > best[0]: best = (sc, t, sw)
        if best:
            t, sw = best[1], best[2]
            ta, th = (t["home"], t["away"]) if sw else (t["away"], t["home"])   # ta = the odds feed's away team
            try:
                settle_game(g, {"a": int(ta["score"]), "h": int(th["score"]),
                                "a1": int(ta["linescores"][0]["value"]), "h1": int(th["linescores"][0]["value"])})
                if sw: print("matched with home/away reversed:", g["away"], "@", g["home"])
                continue
            except Exception: print("no half scores:", g["away"], "@", g["home"])
        print("no ESPN match:", g["away"], "@", g["home"], "| closest:", near[1], "| sim", round(near[0], 2), "| completed", near[2])
        if g["plays"] and len(g["id"]) == 20: missed.append(g)   # only games with plays; falls back to the odds feed's own results
    for i in range(0, min(len(missed), 20), 10):
        chunk = missed[i:i + 10]
        try: data = get(eventIDs=",".join(g["id"] for g in chunk), oddID="points-all-game-ou-over").get("data", [])
        except Exception as e: print("results fallback failed:", e); return
        by = {e["eventID"]: e for e in data}
        for g in chunk:
            f = sgo_final(by.get(g["id"], {}))
            if f: settle_game(g, f); print("graded from odds feed:", g["away"], "@", g["home"])

# ---------- pricing ----------
def devig(s):
    io, iu = 1 / M.dec(s["O"]), 1 / M.dec(s["U"]); return io / (io + iu)

def implied_mu(lad, sd):
    best = None
    for pt, s in lad.items():
        if "O" in s and "U" in s:
            p = devig(s)
            if .02 < p < .98 and (best is None or abs(p - .5) < abs(best[1] - .5)): best = (pt, p)
    return None if not best else best[0] - sd * M.N.inv_cdf(1 - best[1])

def nvside(pair, side):
    p = devig(pair); return p if side == "O" else 1 - p

def imean_lad(lad):
    """Score at which a book's no-vig P(over) crosses 50%, interpolated across its paired rungs."""
    pts = sorted((ln, devig(s)) for ln, s in lad.items() if "O" in s and "U" in s)
    for (l0, p0), (l1, p1) in zip(pts, pts[1:]):
        if p0 >= .5 >= p1 and p0 > p1: return l0 + (p0 - .5) / (p0 - p1) * (l1 - l0)
    return None

FORM_PRIOR = (-4.2, 0.53)     # (a, k): 1H team points ~ a + k * full-game team mean; used until enough games are graded

def fit_formula(h):
    """Refit the 1H-vs-full-game relationship from saved DraftKings ladders and final scores (pooled over both teams)."""
    pairs = []
    for f in sorted(glob.glob("data/snapshots/*.json.gz")):
        try: snaps = json.load(gzip.open(f, "rt"))
        except Exception: continue
        for e in snaps:
            g = h["games"].get(e["id"])
            if not g or not g.get("final"): continue
            dk = e["b"].get("draftkings", {})
            for full, key in (("ttA", "a1"), ("ttH", "h1")):
                rows = dk.get(full)
                if not rows: continue
                mu = imean_lad({ln: {"O": o, "U": u} for ln, o, u in rows if o is not None and u is not None})
                if mu is not None: pairs.append((mu, g["final"][key]))
    n = len(pairs)
    if n < 200: return FORM_PRIOR + (n,)
    mx, my = sum(x for x, _ in pairs) / n, sum(y for _, y in pairs) / n
    k = sum((x - mx) * (y - my) for x, y in pairs) / sum((x - mx) ** 2 for x, _ in pairs)
    return (my - k * mx, k, n)

def formula_cands(L, coefs):
    """Strategy B. Only DraftKings posts 1H team totals, so there is nothing to shop. Price its rungs from a formula of its own
    full-game team total instead, and play the rung when the formula disagrees with DraftKings' price by enough."""
    a, k, _ = coefs; cands, near, glitch = [], [], 0
    dk = L.get("draftkings", {})
    for h1, full in (("h1ttA", "ttA"), ("h1ttH", "ttH")):
        lad, fl = dk.get(h1), dk.get(full)
        if not lad or not fl: continue
        muF = imean_lad(fl)
        if muF is None: continue
        f = a + k * muF; mu1 = imean_lad(lad)
        for ln, s in lad.items():
            if ln == int(ln): continue
            for side in "OU":
                if side not in s or s[side] < M.MIN_ODDS: continue
                po = 1 - M.N.cdf((ln - f) / M.SD_FORM); p = po if side == "O" else 1 - po
                d = M.dec(s[side]); e = p * d - 1
                if e > M.MAX_EV: glitch += 1; continue
                rec = {"m": h1, "side": side, "line": ln, "odds": s[side], "book": "draftkings", "p": round(p, 4), "ev": round(e, 4),
                       "ref_p": None, "form": 1, "mu_form": round(f, 2), "mu_dk": None if mu1 is None else round(mu1, 2),
                       "nv0": round(nvside(s, side), 4) if "O" in s and "U" in s else None}
                near.append(rec)
                if e >= M.FORM_MIN_EDGE and s[side] <= M.MAX_PLAY_ODDS: cands.append(dict(rec, d=d, solo=False))
    best, nb = {}, {}
    for c in cands:
        if c["m"] not in best or c["ev"] > best[c["m"]]["ev"]: best[c["m"]] = c
    for c in near:
        if c["m"] not in nb or c["ev"] > nb[c["m"]]["ev"]: nb[c["m"]] = c
    return sorted(best.values(), key=lambda c: -c["ev"]), list(nb.values()), glitch

def price_game(ev, cal=None, coefs=None):
    """Shopping model: for every rung and side, take the best price among all books and compare it with the
    median no-vig probability of the OTHER books that price both sides of that rung."""
    L = parse(ev)
    if not L: return None
    proj, cands, nearc, glitch = {}, [], [], 0
    markets = sorted({m for b in L for m in L[b]})
    for m in markets:
        lines = sorted({ln for b in L for ln in L[b].get(m, {})})
        mus = [x for x in (imean_lad(L[b][m]) for b in L if m in L[b]) if x is not None]
        if not mus:
            mus = [x for x in (implied_mu(L[b][m], M.SD0[m]) for b in L if m in L[b]) if x is not None]
        if mus: proj[m] = {"mu": round(median(mus), 2), "ref": len(mus) >= 2}
        for ln in lines:
            if ln == int(ln): continue                                    # whole-number lines can push; skip them
            rows = {b: L[b][m][ln] for b in L if ln in L[b].get(m, {})}
            paired = {b: s for b, s in rows.items() if "O" in s and "U" in s}
            for side in "OU":
                px = {b: s[side] for b, s in rows.items() if side in s}
                if not px: continue
                bb = max(px, key=lambda b: M.dec(px[b]))
                others = [nvside(paired[b], side) for b in paired if b != bb]
                if not others: continue
                pc = median(others); d = M.dec(px[bb]); e = pc * d - 1
                if px[bb] < M.MIN_ODDS: continue
                rec = {"m": m, "side": side, "line": ln, "odds": px[bb], "book": bb, "p": round(pc, 4), "ev": round(e, 4),
                       "ref_p": round(pc, 4), "n_others": len(others), "shop": 1,
                       "nv0": round(nvside(paired[bb], side), 4) if bb in paired else None}
                if e > M.MAX_EV: glitch += 1; continue
                nearc.append(rec)
                if e >= M.SHOP_MIN_EDGE and px[bb] <= M.MAX_PLAY_ODDS: cands.append(dict(rec, d=d, solo=False))
    best = {}
    for c in cands:
        if c["m"] not in best or c["ev"] > best[c["m"]]["ev"]: best[c["m"]] = c
    nb = {}
    for c in nearc:
        if c["m"] not in nb or c["ev"] > nb[c["m"]]["ev"]: nb[c["m"]] = c
    rungs = sum(len(v) for mk in L.values() for v in mk.values())
    longest = max((pr for mk in L.values() for v in mk.values() for s in v.values() for pr in s.values()), default=0)
    fc, fn, fg = formula_cands(L, coefs) if coefs else ([], [], 0)
    nb_all = sorted(list(nb.values()) + fn, key=lambda c: -c["ev"])
    return {"L": L, "book": "shop", "books": sorted(L), "fcands": fc, "fglitch": fg, "proj": proj, "rungs": rungs, "glitch": glitch, "flagged": [],
            "near": nb_all, "longest": longest,
            "span": {m: [min(ln for b in L for ln in L[b].get(m, {})), max(ln for b in L for ln in L[b].get(m, {}))] for m in markets},
            "cands": sorted(best.values(), key=lambda c: -c["ev"])}

def save_snapshots(day, entries):
    """Keep every rung from every book (compact, gzipped) so ideas can be back-tested on all of them later."""
    if not entries: return
    os.makedirs("data/snapshots", exist_ok=True)
    path = f"data/snapshots/{day}.json.gz"
    old = []
    if os.path.exists(path):
        try: old = json.load(gzip.open(path, "rt"))
        except Exception: old = []
    have = {e["id"] for e in old}
    with gzip.open(path, "wt") as fh: json.dump(old + [e for e in entries if e["id"] not in have], fh, separators=(",", ":"))

def closing(h, now):
    """Late price check: runs every 30 minutes, but only calls the odds feed for games with plays that tip within the next hour.
    Each run overwrites the last reading, so the final value is the latest price before tip-off."""
    soon = now + dt.timedelta(minutes=CLOSE_WINDOW_MIN)
    todo = [g for g in h["games"].values() if g["plays"] and not g.get("final") and now < pt_utc(g["commence"]) <= soon and len(g["id"]) == 20][:20]
    if not todo: print("closing check: no picks tipping in the next", CLOSE_WINDOW_MIN, "minutes"); return
    data = []
    for i in range(0, len(todo), 10):
        data += get_variants(eventIDs=",".join(g["id"] for g in todo[i:i + 10]), includeAltLines="true").get("data", [])
    n = 0
    for e in data:
        g = h["games"].get(e["eventID"])
        if not g or pt_utc(g["commence"]) <= now: continue
        L = parse(e); g["close_mu"] = {}
        for m in {m for b in L for m in L[b]}:
            mus = [x for x in (imean_lad(L[b][m]) for b in L if m in L[b]) if x is not None]
            if mus: g["close_mu"][m] = round(median(mus), 2)
        for p in g["plays"]:
            bk = p.get("book") if p.get("book") in L else g["book"]
            row = L.get(bk, {}).get(p["m"], {}).get(p["line"]); c = {"t": iso(now)}
            if row and p["side"] in row:
                c["odds"] = row[p["side"]]
                c["clvp"] = round(M.dec(p["odds"]) / M.dec(c["odds"]) - 1, 4)           # >0: we got a better price than the late price
            if p.get("shop"):                                                           # shopping plays: did the other books' fair price move our way?
                oth = [nvside(s, p["side"]) for b, ms in L.items() if b != bk for s in [ms.get(p["m"], {}).get(p["line"])] if s and "O" in s and "U" in s]
                if oth:
                    c["pc"] = round(median(oth), 4)
                    if p.get("p") is not None: c["clv"] = round(c["pc"] - p["p"], 4)
            elif row and p["side"] in row and "O" in row and "U" in row:
                nv = devig(row) if p["side"] == "O" else 1 - devig(row); c["nv"] = round(nv, 4)
                if p.get("nv0") is not None: c["clv"] = round(nv - p["nv0"], 4)
            m0, m1 = g["proj"].get(p["m"], {}).get("mu"), g["close_mu"].get(p["m"])
            if m0 is not None and m1 is not None: c["mu_move"] = round((m1 - m0) * (1 if p["side"] == "O" else -1), 2)   # >0: the market's expected score moved our way (works even if the rung is gone)
            p["close"] = c; n += 1
    print(f"closing check: updated {n} plays across {len(data)} games")

def settle_near(h):
    """Quietly grade every saved close call at a flat 1 unit (not shown on the site). Also back-fills games graded before this existed."""
    for g in h["games"].values():
        f = g.get("final")
        if f:
            for n in g.get("near", []):
                if "res" not in n: n["u"] = 1.0; M.settle(n, f)

def near_summary(h):
    grp = {"became_plays": [], "just_missed": [], "below_break_even": []}
    for g in h["games"].values():
        for n in g.get("near", []):
            if "res" in n: grp["became_plays" if n.get("play") else ("just_missed" if n["ev"] >= 0 else "below_break_even")].append(n)
    out = {}
    for k, L in grp.items():
        w, l = sum(n["res"] == "W" for n in L), sum(n["res"] == "L" for n in L); pl = sum(n["pl"] for n in L)
        out[k] = {"n": len(L), "W": w, "L": l, "P": len(L) - w - l, "units_flat_1u": round(pl, 2), "roi": round(pl / (w + l), 3) if w + l else None}
    json.dump(out, open("data/near_summary.json", "w"), indent=1)
    print("close calls, flat 1u (kept off the site):", {k: f'{v["W"]}-{v["L"]} {v["units_flat_1u"]:+}u' for k, v in out.items()})

def build(h, now):
    G = list(h["games"].values()); cal = M.calib(G); bank = M.bank_of(G)
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    rec, eq, run = {}, [], M.START
    for g in sorted(G, key=lambda g: g["commence"]):
        for p in g["plays"]:
            if "res" not in p: continue
            r = rec.setdefault(p["m"], {"W": 0, "L": 0, "P": 0, "pl": 0.0, "st": 0.0})
            r[p["res"]] += 1; r["pl"] += p["pl"]; r["st"] += 0 if p["res"] == "P" else p["u"]
            run += p["pl"] * M.UNIT; eq.append(round(run, 2))
    recent = [dict(p, game=f'{g["away"]} @ {g["home"]}', date=g["date"]) for g in sorted(G, key=lambda g: g["commence"], reverse=True)
              for p in g["plays"] if "res" in p][:60]
    cl = [p["close"]["clv"] for g in G for p in g["plays"] if p.get("close", {}).get("clv") is not None]
    out = {"clv": {"n": len(cl), "avg": round(sum(cl) / len(cl), 4) if cl else None, "pos": sum(1 for x in cl if x > 0)}, "updated": now.isoformat(), "scanned": sum(1 for g in G if g["date"] == today), "bankroll": round(bank, 2), "unit": M.UNIT, "record": rec, "equity": eq,
           "calibration": cal, "recent": recent, "today": [g for g in G if g["date"] == today and g["plays"]],
           "ungraded": sum(1 for g in G if not g.get("final") and g["plays"] and pt_utc(g["commence"]) < now - dt.timedelta(hours=8))}
    json.dump(out, open("docs/data.json", "w"), indent=1)
    arch = [dict(p, game=f'{g["away"]} @ {g["home"]}', date=g["date"], tip=g["commence"], book=p.get("book", g["book"]))
            for g in sorted(G, key=lambda g: g["commence"], reverse=True) for p in g["plays"]]
    json.dump(arch, open("docs/archive.json", "w"))
    near = sorted([dict(n, game=f'{g["away"]} @ {g["home"]}', tip=g["commence"]) for g in G if g["date"] == today for n in g.get("near", [])],
                  key=lambda n: -n["ev"])[:15]
    json.dump(near, open("docs/near.json", "w"))

def main(now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    os.makedirs("data", exist_ok=True); os.makedirs("docs", exist_ok=True)
    h = json.load(open(HIST)) if os.path.exists(HIST) else {"games": {}}
    meta = h.setdefault("meta", {})
    if MODE == "closing":
        try: closing(h, now)
        except Exception as ex: print("closing check failed:", ex)
        json.dump(h, open(HIST, "w"), indent=1); build(h, now); return
    grade(h, now)
    settle_near(h); near_summary(h)
    G = list(h["games"].values()); cal = M.calib(G); bank = M.bank_of(G)
    coefs = fit_formula(h); meta["formula"] = {"a": round(coefs[0], 3), "k": round(coefs[1], 4), "n": coefs[2]}
    print(f"formula for 1H team totals: 1H points = {coefs[0]:+.2f} + {coefs[1]:.3f} x full-game mean  (fit on {coefs[2]} game-sides{', using the starting values' if coefs[2] < 200 else ''})")
    start = max(now, pt_utc(meta["fetched_until"])) if meta.get("fetched_until") else now
    end = now + dt.timedelta(hours=20)
    evs, stopped = [], False
    try: evs = fetch_events(start, end) if start < end else []
    except urllib.error.HTTPError as ex:
        stopped = True
        print(f"STOP: odds feed refused the request (HTTP {ex.code}). Key came from secret {KEY_SRC}, length {len(KEY)}. Check the key / monthly allowance." if ex.code in STOP_CODES else f"odds fetch failed: {ex}")
    except Exception as ex: stopped = True; print("odds fetch failed:", ex)
    pool, new_ids, snaps = [], [], []
    for e in evs:
        eid = e["eventID"]
        if eid in h["games"]: continue
        r = price_game(e, cal, coefs)
        if not r: continue
        home, away = e["teams"]["home"]["names"]["long"], e["teams"]["away"]["names"]["long"]
        best = max((c["ev"] for c in r["near"]), default=None)
        print(away, "@", home, "| books:", len(r["books"]), r["books"], "| markets:", len(r["proj"]), "| rungs:", r["rungs"], "| suspicious skipped:", r["glitch"],
              "| longest price:", r["longest"], "| best edge:", "n/a" if best is None else f"{best*100:+.1f}%", "| qualifying:", len(r["cands"]), "shop +", len(r["fcands"]), "formula")
        tip = e["status"]["startsAt"]
        h["games"][eid] = {"id": eid, "commence": tip, "away": away, "home": home, "date": pt_utc(tip).astimezone(ET).strftime("%Y-%m-%d"),
                           "book": r["book"], "proj": r["proj"], "near": r["near"], "plays": [], "final": None}
        pool += [(eid, c) for c in r["cands"] + r["fcands"]]; new_ids.append(eid)
        snaps.append({"id": eid, "tip": tip, "away": away, "home": home, "t": iso(now),
                      "b": {b: {m: [[pt, s.get("O"), s.get("U")] for pt, s in sorted(lad.items())] for m, lad in mk.items()} for b, mk in r["L"].items()}})
    if not stopped:
        capped = len(evs) >= MAX_GAMES
        meta["fetched_until"] = max((e["status"]["startsAt"] for e in evs), default=iso(end)) if capped else iso(end)
    st_ = lambda p: "form" if p.get("form") else "shop"
    cap = {"shop": M.DAILY_CAP, "form": M.FORM_DAILY_CAP}
    tot, per, mk, new_u = {}, {}, {}, 0.0
    for g in h["games"].values():
        for p in g["plays"]:
            s_ = st_(p); tot[(s_, g["date"])] = tot.get((s_, g["date"]), 0) + p["u"]; mk[(s_, g["date"], p["m"])] = mk.get((s_, g["date"], p["m"]), 0) + 1
    for gid, c in sorted(pool, key=lambda x: -x[1]["ev"]):
        g = h["games"][gid]; d = g["date"]; s_ = st_(c)
        u = M.units(c["ev"], c["d"], bank)
        if c.get("solo") or s_ == "form": u = min(u, 0.5)      # unproven strategy: flat half-unit
        if not u or tot.get((s_, d), 0) + u > cap[s_] or per.get((s_, gid), 0) >= M.PER_GAME or mk.get((s_, d, c["m"]), 0) >= M.PER_MARKET_DAY: continue
        c = {k: v for k, v in c.items() if k != "d"}; c["u"] = u; c["v"] = M.VERSION
        g["plays"].append(c); tot[(s_, d)] = tot.get((s_, d), 0) + u; mk[(s_, d, c["m"])] = mk.get((s_, d, c["m"]), 0) + 1
        per[(s_, gid)] = per.get((s_, gid), 0) + 1; new_u += u
    for gid in new_ids:
        g = h["games"][gid]
        for n in g.get("near", []): n["play"] = any(p["m"] == n["m"] and p["side"] == n["side"] and p["line"] == n["line"] for p in g["plays"])
    save_snapshots(now.astimezone(ET).strftime("%Y-%m-%d"), snaps)
    json.dump(h, open(HIST, "w"), indent=1)
    build(h, now)
    print(f"events {len(evs)}, new games priced {len(new_ids)}, new plays {sum(per.values())} ({sum(v for (s_, _), v in per.items() if s_ == 'shop')} shopping, {sum(v for (s_, _), v in per.items() if s_ == 'form')} formula), new units {new_u}")

if __name__ == "__main__": main()
