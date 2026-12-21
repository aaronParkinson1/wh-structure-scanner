#!/usr/bin/env python3
"""
wh_check.py - guess whether a wormhole system has an Upwell structure (or POS)
from public data: zKillboard killmails + EVE ESI.

Usage:
    python wh_check.py J123456 [--days 90] [--pages 5]

Nothing here can *prove* a structure is absent - private structures are not
in any public API. It looks for evidence and scores it.
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

UA = "wh-structure-checker/1.0"
ESI = "https://esi.evetech.net/latest"
ZKB = "https://zkillboard.com/api"
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".wh_check_cache.json")

CAT_SHIP, CAT_DEPLOYABLE, CAT_STARBASE, CAT_STRUCTURE = 6, 22, 23, 65

# Wormhole regions by first letter -> class. Shattered/special regions noted separately.
REGION_CLASS = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6}
SPECIAL_REGIONS = {"G": "Thera", "H": "C13 (shattered frigate hole)", "K": "Drifter (C14-C18)"}

# Approximate largest mass that can jump INTO each class. A ship heavier than
# this, seen in the system, was very likely built there.
MAX_JUMP_MASS = {1: 62_000_000, 2: 375_000_000, 3: 375_000_000, 4: 375_000_000}


# ---------------------------------------------------------------- HTTP / cache
def http_json(url, data=None, retries=3):
    body = json.dumps(data).encode() if data is not None else None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, headers={
            "User-Agent": UA, "Accept": "application/json",
            **({"Content-Type": "application/json"} if body else {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
            if e.code in (420, 429, 503):  # rate limited - back off hard
                time.sleep(10 * (attempt + 1))
        except Exception:
            if attempt == retries - 1:
                raise
        time.sleep(1.5 * (attempt + 1))


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"types": {}, "groups": {}}


def save_cache(cache):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass


def type_info(type_ids, cache):
    """Return {type_id: {name, mass, group, category}} using ESI, cached."""
    types, groups = cache["types"], cache["groups"]
    missing = [t for t in type_ids if str(t) not in types]
    with ThreadPoolExecutor(12) as ex:
        for t, d in zip(missing, ex.map(lambda t: http_json(f"{ESI}/universe/types/{t}/"), missing)):
            if d:
                types[str(t)] = {"name": d.get("name"), "mass": d.get("mass") or 0, "group": d.get("group_id")}
    gmissing = {types[str(t)]["group"] for t in type_ids if str(t) in types} - {int(g) for g in groups}
    gmissing = [g for g in gmissing if g is not None]
    with ThreadPoolExecutor(12) as ex:
        for g, d in zip(gmissing, ex.map(lambda g: http_json(f"{ESI}/universe/groups/{g}/"), gmissing)):
            if d:
                groups[str(g)] = {"name": d.get("name"), "category": d.get("category_id")}
    out = {}
    for t in type_ids:
        ti = types.get(str(t))
        if ti:
            gi = groups.get(str(ti["group"]), {})
            out[t] = {**ti, "group_name": gi.get("name"), "category": gi.get("category")}
    return out


def names(ids):
    ids = [i for i in set(ids) if i]
    out = {}
    for i in range(0, len(ids), 900):
        res = http_json(f"{ESI}/universe/names/", ids[i:i + 900]) or []
        out.update({r["id"]: r["name"] for r in res})
    return out


# ---------------------------------------------------------------- data fetch
def resolve_system(name):
    res = http_json(f"{ESI}/universe/ids/", [name]) or {}
    systems = res.get("systems") or []
    if not systems:
        sys.exit(f"No system called {name!r} found.")
    sid = systems[0]["id"]
    s = http_json(f"{ESI}/universe/systems/{sid}/")
    c = http_json(f"{ESI}/universe/constellations/{s['constellation_id']}/")
    r = http_json(f"{ESI}/universe/regions/{c['region_id']}/")
    region = r["name"]
    moons = sum(len(p.get("moons", [])) for p in s.get("planets", []))
    wclass = REGION_CLASS.get(region[0]) if sid >= 31000000 else None
    special = SPECIAL_REGIONS.get(region[0]) if sid >= 31000000 else None
    return {"id": sid, "name": s["name"], "region": region, "class": wclass,
            "special": special, "moons": moons, "planets": len(s.get("planets", []))}


def fetch_kills(system_id, days, max_pages):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kills = []
    for page in range(1, max_pages + 1):
        batch = http_json(f"{ZKB}/systemID/{system_id}/page/{page}/") or []
        if not batch:
            break
        stop = False
        for k in batch:
            t = datetime.fromisoformat(k["killmail_time"].replace("Z", "+00:00"))
            if t < cutoff:
                stop = True
                continue
            k["_time"] = t
            kills.append(k)
        if stop or len(batch) < 200:
            break
        time.sleep(1.1)  # be polite to zKillboard
    return kills


def npc_kills_last_hour(system_id):
    data = http_json(f"{ESI}/universe/system_kills/") or []
    for row in data:
        if row["system_id"] == system_id:
            return row
    return {"npc_kills": 0, "ship_kills": 0, "pod_kills": 0}


# ---------------------------------------------------------------- analysis
def analyse(system, kills, npc):
    type_ids = set()
    for k in kills:
        type_ids.add(k["victim"]["ship_type_id"])
        for a in k["attackers"]:
            if a.get("ship_type_id"):
                type_ids.add(a["ship_type_id"])
    cache = load_cache()
    ti = type_info(sorted(type_ids), cache)
    save_cache(cache)

    cat = lambda t: (ti.get(t) or {}).get("category")
    ev = {"structure_attacker": [], "structure_loss": [], "pos": [], "oversize": [],
          "deployables": [], "near_structure": []}
    corp_days = defaultdict(set)
    corp_count = defaultdict(int)
    max_mass = MAX_JUMP_MASS.get(system["class"])

    for k in kills:
        day = k["_time"].date()
        v = k["victim"]
        vt = v["ship_type_id"]
        url = f"https://zkillboard.com/kill/{k['killmail_id']}/"
        involved_corps = {v.get("corporation_id")} | {a.get("corporation_id") for a in k["attackers"]}
        for c in involved_corps:
            if c and c > 2_000_000:  # skip NPC corps
                corp_days[c].add(day)
                corp_count[c] += 1

        if cat(vt) == CAT_STRUCTURE:
            ev["structure_loss"].append((k["_time"], ti[vt]["name"], v.get("corporation_id"), url))
        elif cat(vt) == CAT_STARBASE:
            ev["pos"].append((k["_time"], ti[vt]["name"], "lost", v.get("corporation_id"), url))
        elif cat(vt) == CAT_DEPLOYABLE:
            ev["deployables"].append((k["_time"], ti[vt]["name"], v.get("corporation_id"), url))

        for a in k["attackers"]:
            at = a.get("ship_type_id")
            if cat(at) == CAT_STRUCTURE:
                ev["structure_attacker"].append((k["_time"], ti[at]["name"], a.get("corporation_id"), url))
            elif cat(at) == CAT_STARBASE:
                ev["pos"].append((k["_time"], ti[at]["name"], "shooting", a.get("corporation_id"), url))

        if max_mass:
            pilots = [(vt, v.get("corporation_id"), "lost")] + \
                     [(a.get("ship_type_id"), a.get("corporation_id"), "flying") for a in k["attackers"]]
            for t, c, role in pilots:
                if t and cat(t) == CAT_SHIP and ti[t]["mass"] > max_mass:
                    ev["oversize"].append((k["_time"], ti[t]["name"], role, c, url))

        loc = k.get("zkb", {}).get("locationID") or 0
        if loc > 1_000_000_000_000:  # structure item IDs are huge
            ev["near_structure"].append((k["_time"], loc, url))

    # Residents: corps seen on many distinct days spread over 2+ weeks
    residents = []
    for c, days in corp_days.items():
        span = (max(days) - min(days)).days
        if len(days) >= 4 and span >= 14:
            residents.append((c, len(days), corp_count[c], min(days), max(days)))
    residents.sort(key=lambda r: -r[1])

    # Score
    score, reasons = 0, []
    if ev["structure_attacker"]:
        score += 100
        reasons.append("A structure fought on a killmail - a live structure was there on that date.")
    if ev["near_structure"]:
        score += 60
        reasons.append("zKillboard places kills next to a player structure.")
    if ev["oversize"]:
        score += 40
        reasons.append("Ships too heavy to jump into this class were seen - likely built in-system.")
    if ev["pos"]:
        score += 30
        reasons.append("Starbase (POS) activity seen - an older-style structure, not Upwell.")
    if ev["structure_loss"]:
        newest = max(e[0] for e in ev["structure_loss"])
        lost_corps = {e[2] for e in ev["structure_loss"]}
        still_here = any(c in corp_days and max(corp_days[c]) > newest.date() for c in lost_corps)
        score += 25 if still_here else 10
        reasons.append("Structure(s) destroyed here" +
                       (" and the owner kept operating afterwards - may have re-anchored." if still_here
                        else " - owner not seen since, may have been evicted."))
    if residents:
        score += 25
        reasons.append(f"{len(residents)} corp(s) look resident (active across 2+ weeks).")
    if npc.get("npc_kills", 0) > 0:
        score += 10
        reasons.append(f"{npc['npc_kills']} NPC kills in the last hour - someone is running sites.")
    if ev["deployables"]:
        score += 5
        reasons.append("Mobile depots / tractor units lost here - people stage in the system.")

    if score >= 100:
        verdict = "VERY LIKELY - direct evidence of a structure"
    elif score >= 50:
        verdict = "LIKELY - strong signs of residents/structure"
    elif score >= 25:
        verdict = "POSSIBLE - some signs of residents"
    else:
        verdict = "NO EVIDENCE - quiet in public data (does NOT prove empty)"
    return verdict, score, reasons, ev, residents


# ---------------------------------------------------------------- output
def main():
    ap = argparse.ArgumentParser(description="Guess if a wormhole has an Upwell structure.")
    ap.add_argument("system", help="J-code, e.g. J123456")
    ap.add_argument("--days", type=int, default=90, help="look-back window in days (default 90)")
    ap.add_argument("--pages", type=int, default=5, help="max zKillboard pages of 200 kills (default 5)")
    args = ap.parse_args()

    system = resolve_system(args.system.strip().upper())
    print(f"\n=== {system['name']}  (region {system['region']}) ===")
    if system["class"]:
        print(f"Class C{system['class']}, {system['planets']} planets, {system['moons']} moons")
    elif system["special"]:
        print(f"Special wormhole: {system['special']}")
    else:
        print("Not a wormhole system - results still shown, but mass checks are skipped.")

    kills = fetch_kills(system["id"], args.days, args.pages)
    npc = npc_kills_last_hour(system["id"])
    print(f"{len(kills)} killmails in the last {args.days} days; "
          f"last hour: {npc.get('npc_kills', 0)} NPC / {npc.get('ship_kills', 0)} ship kills")

    verdict, score, reasons, ev, residents = analyse(system, kills, npc)

    ids = [e[2] for e in ev["structure_attacker"] + ev["structure_loss"] + ev["deployables"]] + \
          [e[3] for e in ev["pos"] + ev["oversize"]] + [r[0] for r in residents[:8]]
    nm = names(ids)
    n = lambda i: nm.get(i, str(i)) if i else "?"
    d = lambda t: t.strftime("%Y-%m-%d")

    print(f"\nVERDICT: {verdict}  (score {score})")
    for r in reasons:
        print(f"  - {r}")

    def section(title, rows, fmt, limit=8):
        if rows:
            print(f"\n{title} ({len(rows)}):")
            for row in sorted(rows, key=lambda r: r[0], reverse=True)[:limit]:
                print("  " + fmt(row))

    section("Structures shooting on killmails", ev["structure_attacker"],
            lambda r: f"{d(r[0])}  {r[1]}  owner {n(r[2])}  {r[3]}")
    section("Kills next to a structure", ev["near_structure"],
            lambda r: f"{d(r[0])}  structure id {r[1]}  {r[2]}")
    section("Structures destroyed", ev["structure_loss"],
            lambda r: f"{d(r[0])}  {r[1]}  owner {n(r[2])}  {r[3]}")
    section("Starbase (POS) activity", ev["pos"],
            lambda r: f"{d(r[0])}  {r[1]} ({r[2]})  {n(r[3])}  {r[4]}")
    section("Ships too heavy to jump in", ev["oversize"],
            lambda r: f"{d(r[0])}  {r[1]} ({r[2]})  {n(r[3])}  {r[4]}")
    section("Deployables lost", ev["deployables"],
            lambda r: f"{d(r[0])}  {r[1]}  {n(r[2])}  {r[3]}", limit=5)
    if residents:
        print(f"\nLikely resident corps:")
        for c, ndays, nk, first, last in residents[:8]:
            print(f"  {n(c)}: active {ndays} days, {nk} killmails, {first} -> {last}")
    print(f"\nzKillboard: https://zkillboard.com/system/{system['id']}/")
    print("Note: private structures are invisible to public data; only being in system is certain.\n")


if __name__ == "__main__":
    main()
