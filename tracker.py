#!/usr/bin/env python3
"""Tracks OLX PS5 / Xbox Series X|S listings: when they were posted and when they disappeared (usually sold).
watcher.py calls record(), check_alive() and report() every cycle.
Run `python3 tracker.py` to refresh the data and rebuild stats.html + stats.csv."""
import csv, html, json, re, sqlite3, statistics, time, urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import watcher

DIR = watcher.DIR
DB = DIR / "listings.db"
HTML_OUT = DIR / "stats.html"
CSV_OUT = DIR / "stats.csv"
WARSAW = ZoneInfo("Europe/Warsaw")
CONSOLES = [("PS5", re.compile(r"ps ?5|play ?station ?5", re.I)),
            ("Xbox Series X", re.compile(r"series ?x\b", re.I)),
            ("Xbox Series S", re.compile(r"series ?s\b", re.I))]
CATEGORIES = (2268, 2269)  # OLX: PlayStation, Xbox
RECHECK_SECONDS = 15 * 60          # ads under 2 days old: this is where the fast sales happen
OLD_RECHECK_SECONDS = 2 * 3600     # older ads change slowly
MAX_CHECKS_PER_CYCLE = 60
PRICE_BANDS = [(0, 800), (800, 1000), (1000, 1200), (1200, 1400), (1400, 99999)]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
TIME_BLOCKS = [("night 00-06", 0, 6), ("morning 06-12", 6, 12), ("afternoon 12-18", 12, 18), ("evening 18-24", 18, 24)]


def connect():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS listings (
        id TEXT PRIMARY KEY, console TEXT, title TEXT, price REAL, town TEXT, url TEXT,
        posted INTEGER, valid_to INTEGER, first_seen INTEGER,
        last_alive INTEGER, gone_seen INTEGER)""")
    return c


def record(cfg):
    """Store the newest OLX console listings (no price filter, so the stats cover the whole market)."""
    c = connect()
    now = int(time.time())
    new = 0
    for cat in CATEGORIES:
        url = "https://www.olx.pl/api/v1/offers/?" + urllib.parse.urlencode({
            "category_id": cat, "city_id": cfg["olx_city_id"], "distance": cfg["radius_km"],
            "limit": 50, "sort_by": "created_at:desc"})
        for o in json.loads(watcher.get(url)).get("data", []):
            console = next((n for n, rx in CONSOLES if rx.search(o["title"])), None)
            pv = next((p["value"] for p in o.get("params", []) if p["key"] == "price"), {})
            if not console or pv.get("type") != "price":
                continue
            try:
                posted = int(datetime.fromisoformat(o["created_time"]).timestamp())
                valid = int(datetime.fromisoformat(o["valid_to_time"]).timestamp())
            except (KeyError, TypeError, ValueError):
                continue
            town = o.get("location", {}).get("city", {}).get("name", "")
            cur = c.execute(
                "INSERT OR IGNORE INTO listings (id, console, title, price, town, url, posted, valid_to, first_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (f"olx:{o['id']}", console, o["title"], pv["value"], town, o["url"], posted, valid, now))
            new += cur.rowcount
    c.commit()
    c.close()
    return new


def check_alive(cfg=None):
    """Recheck listings every ~15 min in their first 2 days, then every ~2 h. A 404/410 means it was removed (sold, or deleted by the seller)."""
    c = connect()
    now = int(time.time())
    rows = c.execute(
        "SELECT id, url FROM listings WHERE gone_seen IS NULL AND (last_alive IS NULL OR last_alive <= CASE WHEN posted > ? THEN ? ELSE ? END)"
        " ORDER BY COALESCE(last_alive, 0) LIMIT ?", (now - 2 * 86400, now - RECHECK_SECONDS, now - OLD_RECHECK_SECONDS, MAX_CHECKS_PER_CYCLE)).fetchall()
    gone = 0
    for lid, url in rows:
        if watcher.offer_alive(url):
            c.execute("UPDATE listings SET last_alive = ? WHERE id = ?", (now, lid))
        else:
            c.execute("UPDATE listings SET gone_seen = ? WHERE id = ?", (now, lid))
            gone += 1
        c.commit()  # don't hold the database while waiting
        time.sleep(1)
    c.commit()
    c.close()
    return gone


def load():
    c = connect()
    cur = c.execute("SELECT * FROM listings ORDER BY posted DESC")
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    c.close()
    now = time.time()
    for r in rows:
        if r["gone_seen"] is None:
            r["status"] = "active"
            r["hours"] = None
            r["hours_up"] = (now - r["posted"]) / 3600
        elif r["gone_seen"] >= r["valid_to"]:
            r["status"] = "expired"  # ran out after 30 days, not a sale
            r["hours"] = None
            r["hours_up"] = None
        else:
            r["status"] = "removed"  # most likely sold
            r["hours"] = (r["gone_seen"] - r["posted"]) / 3600
            r["hours_up"] = None
    return rows


def fmt(x):
    return "–" if x is None else f"{x:.1f}"


def cell(text, v=None):
    v = text if v is None else v
    return f'<td data-v="{html.escape(str(v), quote=True)}">{html.escape(str(text))}</td>'


def table(headers, body):
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    return '<table class="sortable"><thead><tr>' + head + "</tr></thead><tbody>" + "".join(body) + "</tbody></table>"


def summary(title, label_header, groups):
    body = []
    for label, g in groups:
        sold = [r["hours"] for r in g if r["status"] == "removed"]
        prices = [r["price"] for r in g]
        med_h = statistics.median(sold) if sold else None
        avg_h = statistics.mean(sold) if sold else None
        body.append("<tr>" + cell(label)
                    + cell(len(g))
                    + cell(len(sold))
                    + cell(fmt(med_h), med_h if med_h is not None else 1e9)
                    + cell(fmt(avg_h), avg_h if avg_h is not None else 1e9)
                    + cell(f"{statistics.median(prices):.0f}" if prices else "–",
                           statistics.median(prices) if prices else 1e9)
                    + "</tr>")
    head = [label_header, "Listings", "Gone (sold)", "Median h to gone", "Avg h to gone", "Median price zł"]
    return f"<h2>{html.escape(title)}</h2>" + table(head, body)


def report():
    rows = load()
    now_local = time.time()
    console_groups = [(name, [r for r in rows if r["console"] == name]) for name, _ in CONSOLES]
    band_groups = [(f"{lo}–{hi if hi < 99999 else '+'} zł", [r for r in rows if lo <= r["price"] < hi])
                   for lo, hi in PRICE_BANDS]
    day_groups = [(WEEKDAYS[d], [r for r in rows if datetime.fromtimestamp(r["posted"], WARSAW).weekday() == d])
                  for d in range(7)]
    time_groups = [(label, [r for r in rows if lo <= datetime.fromtimestamp(r["posted"], WARSAW).hour < hi])
                   for label, lo, hi in TIME_BLOCKS]

    detail = []
    for r in rows:
        posted = datetime.fromtimestamp(r["posted"], WARSAW)
        status = {"active": "still up", "removed": "gone (sold?)", "expired": "expired"}[r["status"]]
        detail.append("<tr>" + cell(r["console"]) + cell(r["title"]) + cell(f"{r['price']:.0f}", r["price"])
                      + cell(r["town"]) + cell(posted.strftime("%Y-%m-%d %H:%M"), r["posted"])
                      + cell(status) + cell(fmt(r["hours"]), r["hours"] if r["hours"] is not None else 1e9)
                      + cell(fmt(r["hours_up"]), r["hours_up"] if r["hours_up"] is not None else 1e9)
                      + f'<td><a href="{html.escape(r["url"], quote=True)}">open</a></td></tr>')
    detail_html = table(["Console", "Title", "Price zł", "Town", "Posted", "Status",
                         "Hours to gone", "Hours up so far", "Link"], detail)

    sold_all = [r["hours"] for r in rows if r["status"] == "removed"]
    note = ("<p><b>How to read this:</b> \"gone\" means the OLX page was removed, which is usually a sale but can be "
            "the seller deleting it. Hours are measured from posting to the first recheck that found it gone, so "
            "they're accurate to about 15 minutes for ads under 2 days old, 2 hours after that. Tracking started when this was set up, so early numbers are small "
            "samples; groups with under 5 sold listings are unreliable. Click any column header to sort.</p>"
            f"<p>Tracked: {len(rows)} listings, {len(sold_all)} gone, "
            f"{sum(1 for r in rows if r['status'] == 'active')} still up, "
            f"{sum(1 for r in rows if r['status'] == 'expired')} expired. "
            f"Generated {datetime.fromtimestamp(now_local, WARSAW):%Y-%m-%d %H:%M}.</p>")

    page = ("<!doctype html><html lang='pl'><head><meta charset='utf-8'><title>Console listing stats</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:24px;color:#222}"
            "table{border-collapse:collapse;margin:8px 0 24px;font-size:14px}"
            "th,td{border:1px solid #ddd;padding:4px 8px;text-align:left}"
            "th{background:#f3f3f3;user-select:none}td a{color:#0a6}</style></head><body>"
            "<h1>Console listings: how fast they sell</h1>" + note
            + summary("By console", "Console", console_groups)
            + summary("By price", "Price band", band_groups)
            + summary("By weekday posted", "Posted on", day_groups)
            + summary("By time of day posted", "Posted at", time_groups)
            + "<h2>All listings</h2>" + detail_html
            + "<script>document.querySelectorAll('table.sortable th').forEach(function(th,i){"
            "th.addEventListener('click',function(){var tb=th.closest('table').tBodies[0];"
            "var rows=Array.from(tb.rows);var asc=th.dataset.asc!=='1';th.dataset.asc=asc?'1':'0';"
            "rows.sort(function(a,b){var x=a.cells[i].dataset.v||'',y=b.cells[i].dataset.v||'';"
            "var n=parseFloat(x),m=parseFloat(y);var r=(!isNaN(n)&&!isNaN(m))?n-m:x.localeCompare(y,'pl');"
            "return asc?r:-r;});rows.forEach(function(r){tb.appendChild(r);});});});</script>"
            "</body></html>")
    HTML_OUT.write_text(page, encoding="utf-8")
    with CSV_OUT.open("w", newline="", encoding="utf-8") as f:
        fields = ["console", "title", "price", "town", "posted", "status", "hours", "hours_up", "url"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "posted": datetime.fromtimestamp(r["posted"], WARSAW).strftime("%Y-%m-%d %H:%M"),
                        "hours": fmt(r["hours"]), "hours_up": fmt(r["hours_up"])})
    return len(rows)


if __name__ == "__main__":
    cfg = watcher.load_config()
    print("new:", record(cfg), "| gone:", check_alive(cfg), "| tracked:", report())
