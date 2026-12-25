#!/usr/bin/env python3
"""Gift hunter. Reads gifts.txt ("search words | reference price") and alerts on real deals only:
price <= reference x factor (see gifts.toml). OLX: Kraków area any ad, rest of Poland only OLX Dostawa. Vinted: protected checkout only.
Runs as its own service next to the console/MacBook watcher and reuses its helpers.
Flags: --dry (print matches, send nothing)  --only-olx  --limit N"""
import json, re, sys, time, tomllib, urllib.request, subprocess
from pathlib import Path

import watcher
from watcher import fold

DIR = watcher.DIR
STATE_FILE = DIR / "gifts_seen.json"
FOUND_FILE = DIR / "gifts_found.md"
GIFT_EXCL = [fold(x) for x in [
    "uszkodz", "na części", "zepsut", "wadliw", "kupię", "poszukuję", "szukam", "zamienię", "wymienię", "nie działa", "niedziała",
    "defekt", "defect", "broken", "damaged", "for parts", "etui na", "pokrowiec na", "akumulator do", "ładowarka do", "bateria do",
    "kabel do", "rezerwacja", "sprzedane", "sprzedany"]]


CAMERA_MUST = [fold(x) for x in ["aparat", "cyfrówk", "powershot", "cyber-shot", "cybershot", "coolpix", "easyshare", "digicam", "kompakt"]]
CAMERA_EXCL = [fold(x) for x in [
    "bateria", "baterii", "akumulator", "pokrowiec", "torba", "torebka", "etui", "instrukcj", "ekran", "lcd", "zasilacz", "ładowark",
    "drukark", "ramka", "dla dzieci", "dla dziecka", "dziecięc", "zegarek", "miernik", "waga", "wagą", "domofon", "telefon", "ericsson",
    "fotografia cyfrowa", "encyklopedia", "kurs ", "książk", "zabawk", "kamerka", "obiektyw", "zaślepka", "statyw", "pasek", "kabel",
    "karta pamięci", "kartę pamięci", "filtr", "osłona", "nerka", "uchwyt", "części", "akcesori", "lampa błyskowa", "flesz", "wizjer"]]
SILVER_EXCL = [fold(x) for x in ["stal", "chirurg", "kolor srebrn", "srebrnym kolorze", "srebrnego koloru", "w kolorze srebrnym", "bezbarwn"]]


def extra_rules(item, title):
    """Section-specific title rules on top of the shared ones. True = reject."""
    sec, q = item["section"].upper(), fold(item["q"])
    if sec.startswith("BIG GRAIL"):
        return not any(x in title for x in CAMERA_MUST) or any(x in title for x in CAMERA_EXCL)
    if "srebr" in q or "925" in q:
        return any(x in title for x in SILVER_EXCL)
    return False


def load_items():
    items, section = [], "General"
    for line in (DIR / "gifts.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            section = re.sub(r"\s*\(.*\)\s*$", "", line.lstrip("# ").strip())
            continue
        if "|" not in line:
            continue
        q, ref = line.rsplit("|", 1)
        try:
            items.append({"q": q.strip(), "ref": float(ref.strip()), "section": section})
        except ValueError:
            pass
    return items


def factor_for(g, section):
    for k, v in g.get("factors", {}).items():
        if section.upper().startswith(k.upper()):
            return v
    return g.get("default_factor", 0.7)


def terms_match(query, title):
    """Every word of the search must appear in the title (Polish endings tolerated via a word stem)."""
    for tok in fold(query).split():
        if len(tok) <= 3:
            if not re.search(r"(?<!\w)" + re.escape(tok) + r"(?!\w)", title):
                return False
        elif tok[:max(4, len(tok) - 2)] not in title:
            return False
    return True


def load_state():
    st = {"seen": {}, "olx_ptr": 0, "v_ptr": 0, "olx_passes": 0, "v_passes": 0, "digest_sent": False, "alerts": [], "digest": []}
    if STATE_FILE.exists():
        st.update(json.loads(STATE_FILE.read_text()))
    return st


def summary(cfg, st, lines):
    title = f"🎁 Gift hunter: {len(lines)} deals on the first pass"
    body = "Full list in gifts_found.md\n" + "\n".join(lines[:8])
    print(title, flush=True)
    watcher.popup(["notify-send", "-a", "Deal Watcher", "-u", "critical", title, body])
    if cfg.get("ntfy_topic"):
        try:
            urllib.request.urlopen(urllib.request.Request(
                cfg["ntfy_server"], headers={"Content-Type": "application/json"},
                data=json.dumps({"topic": cfg["ntfy_topic"], "title": title, "message": body, "priority": 3}).encode()), timeout=20)
        except Exception:
            pass


def vet(cfg, st, item, o, dry):
    """Same safety checks as the main watcher. Returns True if the deal looks real."""
    seen = st["seen"]
    if o["id"] in seen:
        return False
    seen[o["id"]] = time.time()
    dup = f'dup:{o["site"]}:{fold(o["title"])}:{o["price"]:.0f}'
    if dup in seen:
        return False
    seen[dup] = time.time()
    o["_typical"] = item["ref"]
    if o["site"] == "OLX":
        sus, info = watcher.olx_scam_check(cfg, o)
        young_cheap = o["price"] / item["ref"] < 0.5 and o.get("_age") is not None and o["_age"] < 180
        if sus or young_cheap:
            print(f"  skipped likely scam ({info}): {o['url']}", flush=True)
            return False
        o["place"] += f" · {info}"
        desc = o.get("desc")
    else:
        info = watcher.vinted_info(o["url"])
        if info and not info["ok"]:
            return False
        if info and info.get("reviews") and info["reviews"] >= 5 and (info["rating"] or 5) < 3.5:
            return False
        if info and info.get("rating") is not None:
            o["place"] += f" · seller {info['rating']:.1f}★ ({info['reviews']})"
        desc = info["desc"] if info else None
    if watcher.desc_red_flag(cfg, desc) or watcher.defect_flag(desc):
        return False
    return watcher.offer_alive(o["url"])


def emit(cfg, g, st, item, o, dry):
    now = time.time()
    day = [x for x in st.setdefault("qcount", {}).get(item["q"], []) if now - x < 86400]
    if len(day) >= g.get("max_per_query_per_day", 3):
        return  # this search already produced its quota today (cheapest listings come first)
    st["qcount"][item["q"]] = day + [now]
    disc = round((1 - o["price"] / item["ref"]) * 100)
    line = f"{o['price']:.0f} zł (ref {item['ref']:.0f}, -{disc}%) · {o['site']} · {o['title'][:60]} · {o['place'][:50]} · {o['url']}"
    print("  FOUND:", item["q"], "|", line, flush=True)
    if dry:
        return
    with FOUND_FILE.open("a", encoding="utf-8") as f:
        f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} **{item['q']}**: {line}\n")
    if not st["digest_sent"]:
        st["digest"].append(f"{item['q']}: {line}")
        return
    st["alerts"] = [t for t in st["alerts"] if now - t < 3600]
    if len(st["alerts"]) >= g.get("max_alerts_per_hour", 12):
        return
    st["alerts"].append(now)
    watcher.notify(cfg, f"🎁 {item['q']}", o)


def check_item(cfg, g, st, item, site, dry):
    if not cfg.get("_sites", {}).get(site, True):  # switched off in the launcher
        return
    factor = factor_for(g, item["section"])
    ceiling = round(item["ref"] * factor)
    floor = 40 if item["section"].upper().startswith("BIG GRAIL") else g.get("min_price", 5)
    if site == "olx":
        offers, seen_ids = [], set()
        for local in (True, False):
            for o in watcher._olx_query(cfg, item["q"], floor, ceiling, None, local):
                if o["id"] not in seen_ids:
                    seen_ids.add(o["id"])
                    offers.append(o)
    else:
        offers = list(watcher.search_vinted({**cfg, "vinted_check_every_minutes": 0}, item["q"], floor, ceiling))
    for o in sorted(offers, key=lambda o: o["price"]):
        t = " " + fold(o["title"]) + " "
        if (not terms_match(item["q"], t) or any(x in t for x in GIFT_EXCL) or extra_rules(item, t)
                or not floor <= o["price"] <= ceiling):
            continue
        if vet(cfg, st, item, o, dry):
            emit(cfg, g, st, item, o, dry)


def main():
    dry = "--dry" in sys.argv
    only_olx = "--only-olx" in sys.argv
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    st = load_state() if not dry else load_state() | {"seen": {}, "olx_ptr": 0, "v_ptr": 0, "olx_passes": 0, "v_passes": 0, "digest_sent": True}
    next_vinted = 0.0
    while True:
        cfg = watcher.apply_ui(watcher.load_config())
        g = tomllib.loads((DIR / "gifts.toml").read_text())
        items = load_items()
        if "--only" in sys.argv:
            needle = fold(sys.argv[sys.argv.index("--only") + 1])
            items = [i for i in items if needle in fold(i["q"]) or needle in fold(i["section"])]
        items = items[:limit] if limit else items
        warm = not st["digest_sent"]
        olx_gap = g["warmup_olx_gap"] if warm or dry else g["olx_gap_seconds"]
        v_gap = g["warmup_vinted_gap"] if warm or dry else g["vinted_gap_seconds"]
        try:
            item = items[st["olx_ptr"] % len(items)]
            print(f"[olx {st['olx_ptr'] % len(items) + 1}/{len(items)}] {item['q']}", flush=True)
            check_item(cfg, g, st, item, "olx", dry)
            st["olx_ptr"] += 1
            if st["olx_ptr"] % len(items) == 0:
                st["olx_passes"] += 1
            if not only_olx and time.time() >= next_vinted:
                vi = items[st["v_ptr"] % len(items)]
                print(f"[vinted {st['v_ptr'] % len(items) + 1}/{len(items)}] {vi['q']}", flush=True)
                check_item(cfg, g, st, vi, "vinted", dry)
                st["v_ptr"] += 1
                if st["v_ptr"] % len(items) == 0:
                    st["v_passes"] += 1
                next_vinted = time.time() + v_gap
            if warm and st["olx_passes"] >= 1 and (only_olx or st["v_passes"] >= 1):
                summary(cfg, st, sorted(st["digest"], key=lambda s: int(re.search(r"-(\d+)%", s).group(1)), reverse=True))
                st["digest_sent"] = True
                st["digest"] = []
        except Exception as e:
            if watcher.is_network_error(e):
                print("network down, retrying in 30 s", file=sys.stderr, flush=True)
                time.sleep(30)
                continue
            print("error:", repr(e)[:160], file=sys.stderr, flush=True)
            st["olx_ptr"] += 1
        if not dry:
            cutoff = time.time() - 60 * 86400
            st["seen"] = {k: v for k, v in st["seen"].items() if v > cutoff}
            STATE_FILE.write_text(json.dumps(st))
        if dry and st["olx_passes"] >= 1 and (only_olx or st["v_passes"] >= 1):
            break
        time.sleep(olx_gap)


if __name__ == "__main__":
    main()
