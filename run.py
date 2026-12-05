import os, json, difflib, datetime as dt, urllib.request, urllib.parse, urllib.error
from statistics import median
from zoneinfo import ZoneInfo
import model as M

ET = ZoneInfo("America/New_York")
TARGET = os.environ.get("TARGET_BOOKS", "bet365,draftkings,fanduel").split(",")
REF = os.environ.get("REF_BOOKS", "draftkings,fanduel,betmgm,caesars").split(",")
API = "https://api.the-odds-api.com/v4/sports/basketball_ncaab"
MKTS = {"totals": "total", "alternate_totals": "total", "totals_h1": "h1total", "alternate_totals_h1": "h1total",
        "team_totals": "tt", "alternate_team_totals": "tt", "team_totals_h1": "h1tt", "alternate_team_totals_h1": "h1tt"}
HIST = "data/history.json"

LAST = {}
MAX_GAMES = int(os.environ.get("MAX_GAMES", "50"))   # max new games priced per run (8 credits each)

def get(url, **q):
    q["apiKey"] = os.environ["ODDS_API_KEY"]
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(q), timeout=60) as r:
        LAST["remaining"] = r.headers.get("x-requests-remaining")
        return json.load(r)

def norm(s): return "".join(c for c in s.lower() if c.isalnum())
def same(a, b): return a == b or a.startswith(b) or b.startswith(a)

def espn(date):
    u = f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={date}&groups=50&limit=400"
    with urllib.request.urlopen(u, timeout=60) as r: return json.load(r)["events"]

def sim(a, b):
    a, b = norm(a), norm(b)
    return 1.0 if same(a, b) else difflib.SequenceMatcher(None, a, b).ratio()

def grade(h, now):
    cache = {}
    for g in h["games"].values():
        tip = dt.datetime.fromisoformat(g["commence"].replace("Z", "+00:00"))
        if g.get("final") or now < tip + dt.timedelta(hours=4): continue
        d = tip.astimezone(ET).strftime("%Y%m%d")
        if d not in cache:
            try: cache[d] = espn(d)
            except Exception as e: print("espn fail", d, e); cache[d] = []
        best, near = None, (0, "", False, "")
        for e in cache[d]:
            c = e["competitions"][0]
            t = {x["homeAway"]: x for x in c["competitors"]}
            s1, s2 = sim(t["home"]["team"]["displayName"], g["home"]), sim(t["away"]["team"]["displayName"], g["away"])
            done = c["status"]["type"].get("completed")
            if s1 + s2 > near[0]: near = (s1 + s2, t["away"]["team"]["displayName"] + " @ " + t["home"]["team"]["displayName"], done, e.get("date", ""))
            if not done or min(s1, s2) < .65: continue
            try:
                if abs(dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")) - tip) > dt.timedelta(hours=6): continue
            except Exception: pass
            if best is None or s1 + s2 > best[0]: best = (s1 + s2, t)
        if not best:
            print("no score match:", g["away"], "@", g["home"], "| closest ESPN:", near[1], "| sim", round(near[0], 2), "| completed", near[2], "|", near[3]); continue
        t = best[1]
        try:
            f = {"a": int(t["away"]["score"]), "h": int(t["home"]["score"]),
                 "a1": int(t["away"]["linescores"][0]["value"]), "h1": int(t["home"]["linescores"][0]["value"])}
        except Exception: print("no half scores:", g["away"], "@", g["home"]); continue
        g["final"] = f
        for p in g["plays"]: M.settle(p, f)

def parse(ev):
    L = {}
    for b in ev.get("bookmakers", []):
        for mk in b["markets"]:
            k = MKTS.get(mk["key"])
            if not k: continue
            for o in mk["outcomes"]:
                m = k
                if k in ("tt", "h1tt"):
                    team = norm(o.get("description", ""))
                    pre = "h1" if k == "h1tt" else ""
                    if same(team, norm(ev["home_team"])): m = pre + "ttH"
                    elif same(team, norm(ev["away_team"])): m = pre + "ttA"
                    else: continue
                if "point" not in o: continue
                s = "O" if o["name"] == "Over" else "U"
                L.setdefault(b["key"], {}).setdefault(m, {}).setdefault(o["point"], {})[s] = o["price"]
    return L

def devig(s):
    io, iu = 1 / M.dec(s["O"]), 1 / M.dec(s["U"]); return io / (io + iu)

def implied_mu(lad, sd):
    best = None
    for pt, s in lad.items():
        if "O" in s and "U" in s:
            p = devig(s)
            if .02 < p < .98 and (best is None or abs(p - .5) < abs(best[1] - .5)): best = (pt, p)
    return None if not best else best[0] - sd * M.N.inv_cdf(1 - best[1])

def price_game(od, cal, bank):
    L = parse(od)
    book = next((b for b in TARGET if L.get(b)), None)
    if not book: return None
    proj, cands = {}, []
    solo_all = {}
    for m, lad in L[book].items():
        refs = [x for x in (implied_mu(L[b][m], M.SD0[m]) for b in REF if b != book and m in L.get(b, {})) if x is not None]
        mu = median(refs) if refs else implied_mu(lad, M.SD0[m])
        if mu is None: continue
        proj[m] = {"mu": round(mu, 2), "ref": bool(refs)}; solo = not refs
        mu2, sd = mu + cal[m]["mu_shift"], cal[m]["sd"]
        for pt, s in lad.items():
            for side in "OU":
                if side not in s: continue
                d = M.dec(s[side]); pwin, plose = M.pw(mu2, sd, side, pt); e = M.ev(pwin, plose, d)
                rp = []
                for b in REF:
                    r = L.get(b, {}).get(m, {}).get(pt) if b != book else None
                    if r and "O" in r and "U" in r: rp.append(devig(r) if side == "O" else 1 - devig(r))
                refp = median(rp) if rp else None
                if s[side] >= M.MIN_ODDS and e >= M.min_ev(s[side]) and (refp is None or refp * d - 1 >= 0):
                    cands.append({"m": m, "side": side, "line": pt, "odds": s[side], "p": round(pwin, 4),
                                  "ev": round(e, 4), "ref_p": None if refp is None else round(refp, 4), "d": d, "solo": solo})
    best = {}
    for c in cands:
        k = c["m"]
        if k not in best or c["ev"] > best[k]["ev"]: best[k] = c
    return {"book": book, "books": sorted(L), "proj": proj, "cands": sorted(best.values(), key=lambda c: -c["ev"])}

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
    out = {"updated": now.isoformat(), "bankroll": round(bank, 2), "unit": M.UNIT, "record": rec, "equity": eq,
           "calibration": cal, "recent": recent,
           "today": [g for g in G if g["date"] == today and g["plays"]],
           "ungraded": sum(1 for g in G if not g.get("final") and g["plays"] and
                           dt.datetime.fromisoformat(g["commence"].replace("Z", "+00:00")) < now - dt.timedelta(hours=8))}
    json.dump(out, open("docs/data.json", "w"), indent=1)
    arch = [dict(p, game=f'{g["away"]} @ {g["home"]}', date=g["date"], tip=g["commence"], book=g["book"])
            for g in sorted(G, key=lambda g: g["commence"], reverse=True) for p in g["plays"]]
    json.dump(arch, open("docs/archive.json", "w"))

def main(now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    os.makedirs("data", exist_ok=True); os.makedirs("docs", exist_ok=True)
    h = json.load(open(HIST)) if os.path.exists(HIST) else {"games": {}}
    grade(h, now)
    cal = M.calib(list(h["games"].values())); bank = M.bank_of(list(h["games"].values()))
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    evs = get(API + "/events", commenceTimeFrom=now.strftime(fmt), commenceTimeTo=(now + dt.timedelta(hours=20)).strftime(fmt))
    pool, new_ids = [], []
    skipped, stop = 0, False
    for e in sorted(evs, key=lambda x: x["commence_time"]):
        if e["id"] in h["games"]: continue
        if stop or len(new_ids) >= MAX_GAMES: skipped += 1; continue
        try:
            od = get(f"{API}/events/{e['id']}/odds", bookmakers=",".join(sorted(set(TARGET + REF))),
                     markets=",".join(MKTS), oddsFormat="american")
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 429):
                print(f"STOP: odds API refused the request (HTTP {ex.code}). Most likely out of monthly credits."); stop = True; skipped += 1; continue
            print("odds fail", e["id"], ex); continue
        except Exception as ex: print("odds fail", e["id"], ex); continue
        r = price_game(od, cal, bank)
        if not r: continue
        print(e["away_team"], "@", e["home_team"], "| target:", r["book"], "| books:", r["books"], "| markets:", sorted(r["proj"]))
        h["games"][e["id"]] = {"id": e["id"], "commence": e["commence_time"], "away": e["away_team"], "home": e["home_team"],
                               "date": dt.datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")).astimezone(ET).strftime("%Y-%m-%d"),
                               "book": r["book"], "proj": r["proj"], "plays": [], "final": None}
        pool += [(e["id"], c) for c in r["cands"]]; new_ids.append(e["id"])
    tot, per, mk, new_u, newg = {}, {}, {}, 0.0, len(new_ids)
    for g in h["games"].values():
        for p in g["plays"]:
            tot[g["date"]] = tot.get(g["date"], 0) + p["u"]; mk[(g["date"], p["m"])] = mk.get((g["date"], p["m"]), 0) + 1
    for gid, c in sorted(pool, key=lambda x: -x[1]["ev"]):
        g = h["games"][gid]; d = g["date"]
        u = M.units(c["ev"], c["d"], bank)
        if c.get("solo"): u = min(u, 0.5)
        if not u or tot.get(d, 0) + u > M.DAILY_CAP or per.get(gid, 0) >= M.PER_GAME or mk.get((d, c["m"]), 0) >= M.PER_MARKET_DAY: continue
        c = {k: v for k, v in c.items() if k != "d"}; c["u"] = u; c["v"] = M.VERSION
        g["plays"].append(c); tot[d] = tot.get(d, 0) + u; mk[(d, c["m"])] = mk.get((d, c["m"]), 0) + 1
        per[gid] = per.get(gid, 0) + 1; new_u += u
    json.dump(h, open(HIST, "w"), indent=1)
    build(h, now)
    print(f"events {len(evs)}, new games priced {newg}, new plays {sum(per.values())}, new units {new_u}")
    print(f"not priced this run: {skipped} | odds credits remaining: {LAST.get('remaining')}")

if __name__ == "__main__": main()
