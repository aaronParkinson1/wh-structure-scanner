#!/usr/bin/env python3
"""
scan_all.py - run the wh_check analysis over every C1-C3 wormhole and build
report.html (a filterable table). Safe to stop and restart: systems scanned
in the last --max-age hours are skipped.

Usage:
    python scan_all.py [--classes 1 2 3] [--days 90] [--limit N] [--workers 2]
"""
import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import wh_check as wc

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "results.json")
SYSTEMS = os.path.join(HERE, ".wh_systems.json")
REPORT = os.path.join(HERE, "report.html")
TEMPLATE = os.path.join(HERE, "report_template.html")

# Wormhole regions 11000001..11000015 are A-R00001 .. C-R00015 (C1-C3).
WH_REGION_IDS = range(11000001, 11000031)

_zkb_lock = threading.Lock()
_zkb_last = [0.0]


def zkb_throttle(min_gap=0.6):
    """Global spacing between zKillboard requests across all workers."""
    with _zkb_lock:
        wait = _zkb_last[0] + min_gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _zkb_last[0] = time.time()


def list_systems():
    """All wormhole systems C1-C6 with class, cached on disk."""
    if os.path.exists(SYSTEMS):
        with open(SYSTEMS, encoding="utf-8") as f:
            return json.load(f)
    print("Building system list from ESI (one-off)...")
    systems = []
    with ThreadPoolExecutor(10) as ex:
        regions = list(ex.map(lambda r: wc.http_json(f"{wc.ESI}/universe/regions/{r}/"), WH_REGION_IDS))
        for reg in regions:
            if not reg:
                continue
            wclass = wc.REGION_CLASS.get(reg["name"][0])
            if not wclass:
                continue
            consts = list(ex.map(lambda c: wc.http_json(f"{wc.ESI}/universe/constellations/{c}/"),
                                 reg["constellations"]))
            for c in consts:
                for sid in c["systems"]:
                    systems.append({"id": sid, "class": wclass, "region": reg["name"]})
    nm = wc.names([s["id"] for s in systems])
    for s in systems:
        s["name"] = nm.get(s["id"], str(s["id"]))
    with open(SYSTEMS, "w", encoding="utf-8") as f:
        json.dump(systems, f)
    print(f"  {len(systems)} wormhole systems found.")
    return systems


def load_results():
    try:
        with open(RESULTS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"systems": {}}


def save(results, total, running):
    results["meta"] = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                       "done": len(results["systems"]), "total": total, "running": running}
    tmp = RESULTS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(results, f)
    os.replace(tmp, RESULTS)
    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read().replace("/*__DATA__*/null", json.dumps(results))
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(html)


def verdict_key(score):
    return "very_likely" if score >= 100 else "likely" if score >= 50 else \
        "possible" if score >= 25 else "none"


def summarise(system, kills, npc_row):
    verdict, score, reasons, ev, residents = wc.analyse(system, kills, npc_row)
    ids = [e[2] for e in ev["structure_attacker"] + ev["structure_loss"]] + \
          [e[3] for e in ev["pos"] + ev["oversize"]] + [r[0] for r in residents[:3]]
    nm = wc.names(ids) if ids else {}
    n = lambda i: nm.get(i, str(i)) if i else "?"
    d = lambda t: t.strftime("%Y-%m-%d")
    newest = lambda rows: max(rows, key=lambda r: r[0]) if rows else None

    sa, sl, ov, pos = (newest(ev["structure_attacker"]), newest(ev["structure_loss"]),
                       newest(ev["oversize"]), newest(ev["pos"]))
    return {
        "id": system["id"], "name": system["name"], "class": system["class"],
        "score": score, "verdict": verdict_key(score), "reasons": reasons,
        "kills": len(kills),
        "last_kill": d(max(k["_time"] for k in kills)) if kills else None,
        "npc_last_hour": npc_row.get("npc_kills", 0),
        "structure_seen": {"date": d(sa[0]), "type": sa[1], "owner": n(sa[2]), "url": sa[3]} if sa else None,
        "structure_lost": {"date": d(sl[0]), "type": sl[1], "owner": n(sl[2]), "url": sl[3],
                           "count": len(ev["structure_loss"])} if sl else None,
        "oversize": {"date": d(ov[0]), "type": ov[1], "corp": n(ov[3]), "url": ov[4],
                     "count": len(ev["oversize"])} if ov else None,
        "pos": {"date": d(pos[0]), "type": pos[1], "corp": n(pos[3]), "url": pos[4]} if pos else None,
        "residents": [{"name": n(r[0]), "days": r[1], "last": str(r[4])} for r in residents[:3]],
        "scanned": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--classes", type=int, nargs="+", default=[1, 2, 3])
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0, help="only scan N systems (testing)")
    ap.add_argument("--max-age", type=float, default=24, help="re-scan systems older than this many hours")
    args = ap.parse_args()

    systems = [s for s in list_systems() if s["class"] in args.classes]
    systems.sort(key=lambda s: (s["class"], s["name"]))
    results = load_results()
    now = datetime.now(timezone.utc)

    def fresh(s):
        r = results["systems"].get(str(s["id"]))
        return r and (now - datetime.fromisoformat(r["scanned"])).total_seconds() < args.max_age * 3600

    todo = [s for s in systems if not fresh(s)]
    if args.limit:
        todo = todo[:args.limit]
    total = len(systems)
    print(f"{total} systems in C{args.classes}; {len(todo)} to scan.")

    npc_all = {r["system_id"]: r for r in (wc.http_json(f"{wc.ESI}/universe/system_kills/") or [])}

    orig_fetch = wc.http_json

    def throttled(url, data=None, retries=4):
        if url.startswith(wc.ZKB):
            zkb_throttle()
        return orig_fetch(url, data, retries)
    wc.http_json = throttled

    def fetch(s):
        return s, wc.fetch_kills(s["id"], args.days, args.pages)

    started = time.time()
    with ThreadPoolExecutor(args.workers) as ex:
        futures = {ex.submit(fetch, s): s for s in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            s = futures[fut]
            try:
                _, kills = fut.result()
                row = summarise(s, kills, npc_all.get(s["id"], {}))
                results["systems"][str(s["id"])] = row
                tag = row["verdict"].upper()
            except Exception as e:
                tag = f"ERROR {e} (will retry next run)"
            rate = i / (time.time() - started)
            eta = (len(todo) - i) / rate / 60 if rate else 0
            print(f"[{i}/{len(todo)}] {s['name']}: {tag}  (~{eta:.0f} min left)", flush=True)
            if i % 10 == 0:
                save(results, total, True)
    save(results, total, False)
    print(f"Done. Open {REPORT}")


if __name__ == "__main__":
    main()
