#!/usr/bin/env python3
"""Learn the typical (median) OLX asking price for every search, so the launcher's "auto bargain" mode knows what is cheap.
Usage: calibrate.py [search name ...]   (no names = all). Writes market.json; progress goes to calib_status.json."""
import json, os, re, statistics, sys, time

import watcher
from watcher import DIR, MARKET_FILE, UI_FILE, fold, load_json

STATUS = DIR / "calib_status.json"


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(path)


def prices_for(cfg, w):
    """All matching OLX asking prices for a search, grouped by its model rules (or '' when it has none)."""
    rx = re.compile(w["title_regex"], re.I)
    excl = [fold(x) for x in cfg.get("exclude_words", []) + w.get("exclude_words", [])]
    rules = w.get("rules", [])
    top = max([r.get("typical") or r["max"] for r in rules], default=w["max_price"])
    lo, hi = max(5, int(w["min_price"] * 0.5)), int(top * 3)
    wcfg = {**cfg, "radius_km": w.get("radius_km", cfg["radius_km"])}
    groups, ids = {}, set()
    for q in w["queries"]:
        for local in ((True, False) if w.get("olx_nationwide") else (True,)):
            for o in watcher._olx_query(wcfg, q, lo, hi, w.get("olx_category_id"), local):
                t = " " + fold(o["title"]) + " "
                if o["id"] in ids or not rx.search(t) or watcher.title_excluded(t, w, excl) or watcher.defect_flag(o["title"]):
                    continue
                prm = o.get("_params", {})
                if prm.get("state") == "damaged" or (w.get("require_apple_silicon") and prm.get("laptops_series")
                                                     and not re.search(r"m[1-4]", prm["laptops_series"])):
                    continue
                key = ""
                if rules:
                    r = next((r for r in rules if re.search(r["match"], t.replace("pencil pro", "pencil"), re.I)), None)
                    if r is None:
                        continue
                    key = r["match"]
                ids.add(o["id"])
                groups.setdefault(key, []).append(o["price"])
            time.sleep(0.6)
    return groups


def main():
    names = sys.argv[1:]
    raw = watcher.load_config()
    ui = load_json(UI_FILE, {})
    todo = []
    for base in list(raw["watch"]) + ui.get("new_watches", []):
        if names and base["name"] not in names:
            continue
        w, o = dict(base), ui.get("watches", {}).get(base["name"], {})
        if o.get("queries"):
            w["queries"] = o["queries"]
        todo.append(w)
    market = load_json(MARKET_FILE, {"watches": {}})
    for i, w in enumerate(todo):
        save(STATUS, {"running": True, "done": i, "total": len(todo), "current": w["name"], "started": int(time.time()), "pid": os.getpid()})
        try:
            groups = prices_for(raw, w)
        except Exception as e:
            print(w["name"], "failed:", repr(e)[:120], file=sys.stderr)
            continue
        allp = [p for g in groups.values() for p in g]
        entry = {"median": round(statistics.median(allp)) if allp else None, "n": len(allp), "at": int(time.time())}
        if w.get("rules"):
            entry["rules"] = {k: {"median": round(statistics.median(v)), "n": len(v)} for k, v in groups.items()}
        market["watches"][w["name"]] = entry
        market["updated"] = int(time.time())
        save(MARKET_FILE, market)
        print(f"{w['name']}: n={len(allp)} median={entry['median']}", {k: (v['median'], v['n']) for k, v in entry.get('rules', {}).items()}, flush=True)
    save(STATUS, {"running": False, "done": len(todo), "total": len(todo), "finished": int(time.time())})


if __name__ == "__main__":
    main()
