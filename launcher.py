#!/usr/bin/env python3
"""Deal Hunter launcher: a small local web app for the deal watcher (http://127.0.0.1:8765).
Everything is saved in ui_state.json, which the bot reads on every check. Local only: binds to 127.0.0.1 and
every API call needs the page's token."""
import json, os, re, secrets, shutil, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import watcher
from watcher import DIR, FLAG_FILE, MARKET_FILE, UI_FILE, load_json

PORT = 8765
TOKEN = secrets.token_urlsafe(24)
NONCE = secrets.token_urlsafe(16)
CSP = f"default-src 'none'; script-src 'nonce-{NONCE}'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'"
LOCK = threading.Lock()
UNITS = {"deal": "deal-watcher.service", "gift": "gift-watcher.service"}
POPUPS = os.path.expanduser("~/.local/bin/popups")
ALERT_RX = re.compile(r"^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)\S* \S+ \S+: \d\d:\d\d (.+?): (\d+) zł \(([^)]+)\) \| (.*) \| (https?://\S+)")


def sh(*args, timeout=20):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.stdout.strip() or r.stderr.strip()


def save_ui(ui):
    tmp = UI_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(ui, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(UI_FILE)


def raw_config():
    return watcher.load_config()


def recent_alerts(days=3, limit=80):
    out = []
    text = sh("journalctl", "--user", "-u", UNITS["deal"], "-u", UNITS["gift"], "--since", f"-{days}d", "-o", "short-iso", "--no-pager")
    for line in text.splitlines():
        m = ALERT_RX.match(line)
        if m:
            d, hm, watch, price, site, title, url = m.groups()
            out.append({"date": d, "time": hm, "watch": watch, "price": int(price), "site": site, "title": title, "url": url})
    newest = {}
    for a in reversed(out):  # one line per ad
        newest.setdefault(a["url"], a)
    return list(newest.values())[:limit]


def flagged(ui, limit=250):
    gone = set(ui.get("dismissed", [])) | set(ui.get("allow_ids", []))
    try:
        lines = FLAG_FILE.read_text(encoding="utf-8").splitlines()[-1500:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("id") not in gone:
            out.append(r)
        if len(out) >= limit:
            break
    return out


def calib_status():
    st = load_json(DIR / "calib_status.json", {})
    if st.get("running") and not os.path.exists(f"/proc/{st.get('pid', 0)}"):
        st["running"] = False  # the scan was killed: don't look busy forever
    return st


def watch_view(raw, ui, market, base, custom):
    name, o = base["name"], ui.get("watches", {}).get(base["name"], {})
    # effective values come from the same function the bot uses, so the page can't disagree with it
    one = {"watches": {name: {**o, "enabled": True}}, "new_watches": []}
    eff = watcher.apply_ui({**raw, "watch": [base]}, one, market)["watch"][0]
    mk = market.get("watches", {}).get(name, {})
    rules = [{"label": r.get("label") or name, "max": r["max"], "preset": b["max"], "typical": b.get("typical"),
              "usual": m["median"] if watcher.trusted(m := mk.get("rules", {}).get(r["match"], {}), b.get("typical")) else None, "n": m.get("n", 0)}
             for r, b in zip(eff.get("rules", []), base.get("rules", []))]
    return {
        "name": name, "custom": custom, "enabled": o.get("enabled", True), "queries": eff["queries"], "mode": o.get("mode", "config"),
        "factor": o.get("factor", 0.75), "min": eff["min_price"], "max": eff["max_price"], "preset_min": base["min_price"],
        "preset_max": base["max_price"], "manual_min": o.get("min"), "manual_max": o.get("max"), "usual": mk["median"] if watcher.trusted(mk) else None, "n": mk.get("n", 0),
        "scanned": mk.get("at"), "rules": rules, "blacklist": o.get("blacklist", []), "ntfy_topic": o.get("ntfy_topic", ""),
        "preset_topic": base.get("ntfy_topic", ""),
    }


def state():
    ui, raw, market = load_json(UI_FILE, {}), raw_config(), load_json(MARKET_FILE, {})
    views = [watch_view(raw, ui, market, b, False) for b in raw["watch"]] + [watch_view(raw, ui, market, b, True) for b in ui.get("new_watches", [])]
    muted, until = watcher.desktop_muted(), ""
    try:
        txt = watcher.MUTE_FILE.read_text().strip()
        until = time.strftime("%H:%M %d.%m", time.localtime(int(txt))) if txt.isdigit() else "until you turn them on"
    except OSError:
        pass
    n = ui.get("ntfy", {})
    return {
        "services": {k: {"active": sh("systemctl", "--user", "is-active", u) == "active",
                         "enabled": sh("systemctl", "--user", "is-enabled", u) == "enabled"} for k, u in UNITS.items()},
        "sites": {k: ui.get("sites", {}).get(k, True) for k in ("olx", "allegro", "sprzedajemy", "vinted")},
        "watches": views, "flagged": flagged(ui), "alerts": recent_alerts(),
        "global_blacklist": ui.get("global_blacklist", []), "allow_count": len(ui.get("allow_ids", [])),
        "ntfy": {"topic": n.get("topic", ""), "server": n.get("server", ""), "base_topic": raw.get("ntfy_topic", ""), "base_server": raw.get("ntfy_server", "https://ntfy.sh")},
        "muted": muted, "muted_until": until, "calib": calib_status(), "market_updated": market.get("updated"),
        "agy": bool(shutil.which("agy")), "gifts": (DIR / "gifts.txt").read_text(encoding="utf-8") if (DIR / "gifts.txt").exists() else "",
        "interval": raw.get("olx_check_every_seconds", 300),
    }


def clean_words(words):
    return sorted({str(w).strip().lower()[:60] for w in words if str(w).strip()})


def update_ui(body):
    """Merge one change from the page into ui_state.json. Returns an error string or None."""
    with LOCK:
        ui = load_json(UI_FILE, {})
        if isinstance(body.get("sites"), dict):
            ui.setdefault("sites", {}).update({k: bool(v) for k, v in body["sites"].items() if k in ("olx", "allegro", "sprzedajemy", "vinted")})
        if "global_blacklist" in body:
            ui["global_blacklist"] = clean_words(body["global_blacklist"])
        if isinstance(body.get("ntfy"), dict):
            topic, server = str(body["ntfy"].get("topic", "")).strip(), str(body["ntfy"].get("server", "")).strip().rstrip("/")
            if topic and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
                return "A topic can only use letters, digits, - and _ (max 64)."
            if server and not re.match(r"https?://", server):
                return "The server must start with https://"
            ui["ntfy"] = {k: v for k, v in (("topic", topic), ("server", server)) if v}
        for name, ch in (body.get("watches") or {}).items():
            o = ui.setdefault("watches", {}).setdefault(name, {})
            if ch.get("reset"):
                ui["watches"].pop(name, None)
                continue
            if "enabled" in ch:
                o["enabled"] = bool(ch["enabled"])
            if "queries" in ch:
                qs = [str(q).strip() for q in ch["queries"] if str(q).strip()][:12]
                o["queries"] = qs or None
            if ch.get("mode") in ("config", "manual", "auto"):
                o["mode"] = ch["mode"]
            for k in ("min", "max"):
                if k in ch:
                    o[k] = int(ch[k]) if str(ch[k]).strip().isdigit() else None
            if "factor" in ch:
                o["factor"] = min(1.0, max(0.3, float(ch["factor"])))
            if "blacklist" in ch:
                o["blacklist"] = clean_words(ch["blacklist"])
            if "ntfy_topic" in ch:
                tp = str(ch["ntfy_topic"]).strip()
                if tp and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tp):
                    return "A topic can only use letters, digits, - and _ (max 64)."
                o["ntfy_topic"] = tp
        if isinstance(body.get("flag_blacklist"), dict):  # "Blacklist a word" on the Review page
            word, scope = str(body["flag_blacklist"].get("word", "")).strip().lower(), body["flag_blacklist"].get("watch")
            if len(word) < 3:
                return "Pick a word with at least 3 letters."
            if scope:
                o = ui.setdefault("watches", {}).setdefault(scope, {})
                o["blacklist"] = clean_words(o.get("blacklist", []) + [word])
            else:
                ui["global_blacklist"] = clean_words(ui.get("global_blacklist", []) + [word])
        for key in ("allow", "dismiss"):
            if body.get(key):
                field = "allow_ids" if key == "allow" else "dismissed"
                ui[field] = list(dict.fromkeys(ui.get(field, []) + [str(body[key])]))[-2000:]
        if body.get("clear_allow"):
            ui["allow_ids"] = []
        if isinstance(body.get("new_watch"), dict):
            err, spec = check_spec(body["new_watch"], ui)
            if err:
                return err
            ui.setdefault("new_watches", []).append(spec)
        if body.get("delete_watch"):
            ui["new_watches"] = [w for w in ui.get("new_watches", []) if w["name"] != body["delete_watch"]]
            ui.get("watches", {}).pop(body["delete_watch"], None)
        save_ui(ui)
    return None


def check_spec(s, ui):
    """Validate a new search (typed by hand or proposed by agy) and fill in the safe defaults."""
    name = str(s.get("name", "")).strip()[:40]
    names = {w["name"] for w in raw_config()["watch"]} | {w["name"] for w in ui.get("new_watches", [])}
    if not name or name in names:
        return "Give the search a new, unique name.", None
    queries = [str(q).strip() for q in s.get("queries", []) if str(q).strip()][:8]
    if not queries:
        return "Add at least one search phrase.", None
    rx = str(s.get("title_regex", "")).strip() or "(?=.*" + ")(?=.*".join(re.escape(watcher.fold(w)) for w in queries[0].split()) + ")"
    try:
        re.compile(rx)
        lo, hi = int(s.get("min_price") or 0), int(s.get("max_price") or 0)
    except (re.error, ValueError) as e:
        return f"Invalid value: {e}", None
    if not 0 < lo < hi:
        return "Set a minimum and maximum price (min lower than max).", None
    return None, {"name": name, "queries": queries, "title_regex": rx, "non_olx_title_regex": rx, "olx_nationwide": bool(s.get("olx_nationwide", True)),
                  "baseline": not s.get("alert_existing"), "defect_check": True, "min_price": lo, "max_price": hi, "vinted_queries": queries[:1], "vinted_min_price": lo,
                  "exclude_words": clean_words(s.get("exclude_words", []))}


SCOUT_PROMPT = """You set up a bargain watcher for Polish second-hand sites (OLX, Vinted, Allegro Lokalnie). The user wants: "%s"
Reply with ONE JSON object and nothing else (no markdown, no explanation outside it):
{"name": short name, "queries": [2-4 search phrases in Polish or English a seller would use],
"title_regex": a Python regex tested against the lowercase title with Polish letters replaced by ASCII; it must match the exact product and not others,
"exclude_words": [lowercase ASCII words that mean accessories, cases, parts, empty boxes, broken items or wanted ads for this product; leave out anything an ad for the complete product may mention, such as its box, charger, dock, battery or screen],
"min_price": integer PLN below which it is an accessory or a scam, "max_price": integer PLN that would be a really good price for a used one in good condition in Poland,
"olx_nationwide": true if it is easy to ship, "reason": one short sentence}
Do not use any tools."""


def scout(text):
    """Ask agy (the user's own agent CLI) to propose a search. Nothing is saved until the user presses Add."""
    agy = shutil.which("agy")
    if not agy:
        return {"error": "agy is not installed"}
    try:
        r = subprocess.run([agy, "--model", "gemini-4-neon-low", "--print-timeout", "120s", "-p", SCOUT_PROMPT % text.replace('"', "'")[:500]],
                           capture_output=True, text=True, timeout=150, cwd=os.path.expanduser("~/.config/deal-watcher"))
    except subprocess.TimeoutExpired:
        return {"error": "agy took too long, try again"}
    m = re.search(r"\{.*\}", r.stdout, re.S)
    try:
        spec = json.loads(m.group(0)) if m else None
    except ValueError:
        spec = None
    if not spec:
        return {"error": "agy did not return a usable answer: " + (r.stdout or r.stderr).strip()[:200]}
    return {"spec": spec}


def ntfy_test(topic, server):
    body = json.dumps({"topic": topic, "title": "🔔 Deal Hunter test", "message": "This topic works. Deals will arrive here.", "tags": ["bell"]}).encode()
    with urllib.request.urlopen(urllib.request.Request(server, data=body, headers={"Content-Type": "application/json"}), timeout=15) as r:
        return r.status


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (body if ctype != "application/json" else json.dumps(body, ensure_ascii=False)).encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype + "; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("X-Frame-Options", "DENY"), ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def ok(self):
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.send(403, {"error": "local only"})
            return False
        if self.path.startswith("/api/") and self.headers.get("X-Token") != TOKEN:
            self.send(403, {"error": "reload the page"})
            return False
        return True

    def do_GET(self):
        if not self.ok():
            return
        if self.path.split("?")[0] in ("/", "/index.html"):
            page = (DIR / "launcher.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN).replace("__NONCE__", NONCE)
            return self.send(200, page, "text/html")
        if self.path == "/api/state":
            return self.send(200, state())
        if self.path == "/api/calib":
            return self.send(200, calib_status())
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.ok():
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(n, 500_000)) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad request"})
        try:
            if self.path == "/api/ui":
                err = update_ui(body)
                return self.send(400 if err else 200, {"error": err} if err else {"ok": True})
            if self.path == "/api/service" and body.get("unit") in UNITS and body.get("action") in ("start", "stop", "restart", "enable", "disable"):
                a = body["action"]
                args = ["systemctl", "--user", a] + (["--now"] if a in ("enable", "disable") else []) + [UNITS[body["unit"]]]
                return self.send(200, {"ok": True, "output": sh(*args)})
            if self.path == "/api/popups":
                return self.send(200, {"ok": True, "output": sh(POPUPS, "on") if body.get("on") else sh(POPUPS, "off", *([str(body["for"])] if body.get("for") else []))})
            if self.path == "/api/calibrate":
                if calib_status().get("running"):
                    return self.send(409, {"error": "a price scan is already running"})
                subprocess.Popen([sys.executable, str(DIR / "calibrate.py"), *[str(x) for x in body.get("names", [])]], cwd=DIR,
                                 stdout=open(DIR / "calibrate.log", "w"), stderr=subprocess.STDOUT, start_new_session=True)
                time.sleep(0.5)
                return self.send(200, {"ok": True})
            if self.path == "/api/scout":
                return self.send(200, scout(str(body.get("text", ""))))
            if self.path == "/api/ntfy/new":
                return self.send(200, {"topic": "deal-hunter-" + secrets.token_hex(5)})
            if self.path == "/api/ntfy/test":
                raw = raw_config()
                topic = str(body.get("topic") or raw.get("ntfy_topic", ""))
                return self.send(200, {"ok": True, "status": ntfy_test(topic, str(body.get("server") or raw.get("ntfy_server", "https://ntfy.sh")))})
            if self.path == "/api/gifts":
                (DIR / "gifts.txt").write_text(str(body.get("text", "")), encoding="utf-8")
                return self.send(200, {"ok": True})
        except Exception as e:
            return self.send(500, {"error": repr(e)[:200]})
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    os.makedirs(os.path.expanduser("~/.config/deal-watcher"), exist_ok=True)
    print(f"Deal Hunter launcher on http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
