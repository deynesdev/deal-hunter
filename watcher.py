#!/usr/bin/env python3
"""Watches OLX, Allegro Lokalne, Sprzedajemy and Vinted for deals and alerts via desktop pop-up + ntfy.
Stdlib only. Usage: python3 watcher.py [--once]"""
import hashlib, http.cookiejar, unicodedata, urllib.error
import html, json, re, subprocess, sys, threading, time, tomllib, urllib.parse, urllib.request
from pathlib import Path

DIR = Path(__file__).resolve().parent
SEEN_FILE = DIR / "seen.json"
PRICE_FILE = DIR / "prices.json"          # lowest price seen per ad, to notice price drops
LOCAL_FILE = DIR / "local.toml"           # private settings (ntfy topics), never committed
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
MAX_ALERTS_PER_CYCLE = 15



def fold(s):
    """lowercase + strip Polish diacritics, so 'wyświetlacz' also matches 'wyswietlacz'."""
    s = unicodedata.normalize("NFKD", (s or "").lower().replace("ł", "l"))
    return "".join(c for c in s if not unicodedata.combining(c))


MUTE_FILE = Path.home() / ".config" / "deal-watcher" / "mute"


def desktop_muted():
    """True while the user has turned laptop popups off (file holds an end time, or 'forever')."""
    try:
        txt = MUTE_FILE.read_text().strip()
    except FileNotFoundError:
        return False
    if txt.isdigit() and time.time() > int(txt):
        MUTE_FILE.unlink(missing_ok=True)  # timed mute ran out
        return False
    return True


def popup(args):
    return None if desktop_muted() else subprocess.Popen(args)


UI_FILE = DIR / "ui_state.json"        # settings made in the Deal Hunter launcher
MARKET_FILE = DIR / "market.json"      # typical prices learned by calibrate.py
FLAG_FILE = DIR / "flagged.jsonl"      # listings the bot flagged, shown on the launcher's Review page
SITE_KEY = {"search_olx": "olx", "search_allegro": "allegro", "search_sprzedajemy": "sprzedajemy", "search_vinted": "vinted"}


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def load_config():
    """config.toml plus the private local.toml: top-level keys override, [watch_topics] gives a search its own ntfy topic."""
    cfg = tomllib.loads((DIR / "config.toml").read_text(encoding="utf-8"))
    local = tomllib.loads(LOCAL_FILE.read_text(encoding="utf-8")) if LOCAL_FILE.exists() else {}
    topics = local.pop("watch_topics", {})
    cfg.update(local)
    for w in cfg["watch"]:
        if topics.get(w["name"]):
            w["ntfy_topic"] = topics[w["name"]]
    return cfg


def trusted(m, typical=None):
    """Is a learned price good enough to act on? Needs 5+ ads and, where a typical price is known, a believable median
    (three iPads sold with a Pencil Pro must not make the pencil "usually 1499 zł")."""
    return bool(m and m.get("median") and m.get("n", 0) >= 5 and (not typical or 0.5 <= m["median"] / typical <= 2))


def apply_ui(cfg, ui=None, market=None):
    """Merge the launcher's settings (ui_state.json) over config.toml: site switches, per-search overrides, blacklists, ntfy."""
    ui = load_json(UI_FILE, {}) if ui is None else ui
    market = load_json(MARKET_FILE, {}) if market is None else market
    cfg = dict(cfg)
    cfg["_sites"] = ui.get("sites", {})
    cfg["_global_bl"] = ui.get("global_blacklist", [])
    cfg["_allow"] = set(ui.get("allow_ids", []))
    n = ui.get("ntfy", {})
    if n.get("topic"):
        cfg["ntfy_topic"] = n["topic"]
    if n.get("server"):
        cfg["ntfy_server"] = n["server"]
    out = []
    for base in list(cfg["watch"]) + ui.get("new_watches", []):
        w, o = dict(base), ui.get("watches", {}).get(base["name"], {})
        if o.get("enabled") is False:
            continue
        if o.get("queries"):
            w["queries"] = o["queries"]
            w.pop("fast_queries", None)  # the preset's broad search may not cover the user's own phrases
        w["_ui_bl"] = o.get("blacklist", [])
        if o.get("ntfy_topic"):
            w["ntfy_topic"] = o["ntfy_topic"]
        rules = [dict(r) for r in w.get("rules", [])]
        mode, mk = o.get("mode", "config"), market.get("watches", {}).get(w["name"], {})
        if mode == "manual" and o.get("max"):
            w["min_price"], w["max_price"] = int(o.get("min") or w["min_price"]), int(o["max"])
            for r in rules:
                r["max"] = int(o["max"])
        elif mode == "auto":  # bargain = factor x the typical (median) price learned by calibrate.py
            f = float(o.get("factor", 0.75))
            for r in rules:
                m = mk.get("rules", {}).get(r["match"])
                if trusted(m, r.get("typical")):
                    r["max"], r["typical"] = round(m["median"] * f), round(m["median"])
            if not rules and trusted(mk, w.get("typical")):
                w["max_price"], w["typical"] = round(mk["median"] * f), round(mk["median"])
        if rules:
            w["rules"], w["max_price"] = rules, max(r["max"] for r in rules)
        if mode == "auto":  # a learned ceiling can end up below the preset minimum: keep the range usable
            low = min([r["max"] for r in rules], default=w["max_price"])
            w["min_price"] = min(w["min_price"], round(low * 0.5))
            w["vinted_min_price"] = min(w.get("vinted_min_price", w["min_price"]), w["min_price"])
        elif mode == "manual" and o.get("max"):
            w["vinted_min_price"] = w["min_price"]
        out.append(w)
    cfg["watch"] = out
    return cfg


def log_flag(cfg, seen, w, o, kind, reason):
    """Remember a flagged listing so the launcher can show it for review (once per listing and kind)."""
    key = f"flag:{o['id']}:{kind}"
    if key in seen:
        return
    seen[key] = time.time()
    rec = {"ts": int(time.time()), "watch": w["name"], "site": o["site"], "id": o["id"], "title": o["title"], "price": o["price"],
           "place": o.get("place", ""), "url": o["url"], "kind": kind, "reason": reason}
    try:
        with FLAG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def trim_flags(keep=1500):
    try:
        lines = FLAG_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > keep * 1.4:
            FLAG_FILE.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
    except OSError:
        pass


requests_made = 0   # lets cycle() pause only after a search that really contacted a site


def get(url):
    global requests_made
    requests_made += 1
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pl-PL,pl"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:  # 4xx (e.g. 429) is not transient; 5xx is retried
                raise
            time.sleep(4 * (attempt + 1))


def is_network_error(e):
    """True for 'my connection is down' errors (DNS, no route, timeout), not for site errors like 4xx/5xx."""
    return (isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError)) \
        or isinstance(e, (TimeoutError, ConnectionError, OSError)) and not isinstance(e, urllib.error.HTTPError)


vinted_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
vinted_state = {"session": 0, "blocked_until": 0, "last": {}}


def search_vinted(cfg, query, lo, hi, cat=None):
    """Vinted ships Europe-wide (with buyer protection), no location filter. Checked every vinted_check_every_minutes."""
    global requests_made
    now = time.time()
    if now < vinted_state["blocked_until"] or now - vinted_state["last"].get(query, 0) < cfg.get("vinted_check_every_minutes", 5) * 60 - 20:
        return
    vinted_state["last"][query] = now
    requests_made += 1
    hdr = {"User-Agent": UA, "Accept-Language": "pl-PL,pl"}
    try:
        if now - vinted_state["session"] > 3600:  # refresh session cookies hourly
            vinted_opener.open(urllib.request.Request("https://www.vinted.pl/", headers=hdr), timeout=30).read()
            vinted_state["session"] = now
        url = "https://www.vinted.pl/catalog?" + urllib.parse.urlencode(
            {"search_text": query, "price_from": lo, "price_to": hi, "currency": "PLN", "order": "newest_first"})
        page = vinted_opener.open(urllib.request.Request(url, headers=hdr), timeout=60).read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code not in (403, 429):
            raise
        page = ""
    items = re.findall(r'alt="([^"]+)" class="web_ui__Image__content" data-testid="product-item-id-(\d+)--image--img"', page)
    if not items and "feed-grid" in page:
        return  # a normal page with zero results in this price range: nothing to do
    if not items:
        vinted_state["blocked_until"] = now + 1800
        vinted_state["session"] = 0
        print("Vinted: blocked or layout changed, pausing it for 30 min", file=sys.stderr)
        return
    for alt, item_id in items:
        alt = html.unescape(alt)
        m = re.search(r"([\d  ,]+(?:\.\d+)?) zł", alt)
        slug = re.search(rf'href="(/items/{item_id}-[^"?]*)', page)
        if not m or not slug:
            continue
        digits = re.sub(r"[^\d.]", "", m.group(1).replace(",", ""))
        if not digits or digits == ".":  # a malformed price must not lose the whole page of results
            continue
        yield {"id": f"vi:{item_id}", "site": "Vinted", "title": re.split(r", (?:Marka|Stan|Rozmiar):", alt, flags=re.I)[0],
               "url": "https://www.vinted.pl" + slug.group(1),
               "price": float(digits), "place": "wysyłka (Vinted)"}


def search_olx(cfg, query, lo, hi, cat=None):
    yield from _olx_query(cfg, query, lo, hi, cat, local=True)
    if cfg.get("olx_nationwide"):  # also all of Poland, but only ads you can buy safely with OLX Dostawa
        yield from _olx_query(cfg, query, lo, hi, cat, local=False)


def _olx_query(cfg, query, lo, hi, cat, local):
    params = {
        "query": query, "limit": 50, "sort_by": "created_at:desc",
        "filter_float_price:from": lo, "filter_float_price:to": hi,
    }
    if local:
        params["city_id"], params["distance"] = cfg["olx_city_id"], cfg["radius_km"]
    if cat:
        params["category_id"] = cat
    data = json.loads(get("https://www.olx.pl/api/v1/offers/?" + urllib.parse.urlencode(params)))
    for o in data.get("data", []):
        dostawa = bool(o.get("delivery", {}).get("rock", {}).get("active"))
        if not local and not dostawa:
            continue
        price = next((p["value"] for p in o.get("params", []) if p["key"] == "price"), {})
        if price.get("type") != "price":  # skip "Zamienię" / "Za darmo"
            continue
        yield {"id": f"olx:{o['id']}", "site": "OLX", "title": o["title"], "url": o["url"],
               "price": price["value"], "place": o.get("location", {}).get("city", {}).get("name", "?") + (" · 📦 OLX Dostawa" if dostawa else ""),
               "delivery": dostawa, "_params": {p["key"]: (p["value"].get("key") or p["value"].get("label") or "") for p in o.get("params", []) if p["key"] != "price"},
               "user_id": o.get("user", {}).get("id"), "user_created": o.get("user", {}).get("created"),
               "desc": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(o.get("description", ""))))}


DEFAULT_SCAM_PHRASES = [
    "tylko zdjęcia", "tylko zdjecia", "sprzedaję zdjęcia", "sprzedaje zdjecia", "sprzedaję tylko zdj", "sprzedaje tylko zdj",
    "nie samą konsol", "nie sama konsol", "nie sprzedaję konsol", "zdjęcia na sprzedaż", "to tylko zdjęcie",
    "buy now is not", "buy now not", "do not buy now", "nie kupuj teraz", "nie używaj kup teraz", "nie klikaj kup",
    "message me before", "contact me before", "whatsapp", "telegram", "zaliczk", "przedpłat",
]


def desc_red_flag(cfg, text):
    low = " " + (text or "").lower() + " "
    for ph in cfg.get("scam_phrases", DEFAULT_SCAM_PHRASES):
        if ph.lower() in low:
            return ph
    return None


DEFECT_WORDS = ["nie dziala", "niedziala", "nie wlacza", "nie wlancza", "touch id nie", "nie laduje", "wymaga naprawy", "do naprawy",
                "na czesci", "uszkodz", "zalan", "peknie", "pekl", "rozbit", "icloud lock", "blokada", "zablokowan", "mdm",
                "usterk", "awari", "wada", "wadliw", "nadpek", "nad pek",
                # screen flaws that matter for drawing, and dead Face ID
                "przejasnien", "zzolk", "przebarwien", "zarozowien", "wypalen", "wypalon", "martwy piksel", "martwe piksele", "face id nie",
                "ne deluje", "sa l repar", "de reparat", "defekt", "defect",
                # Romanian / Czech / Slovak / Lithuanian / German / Hungarian / English: Vinted is Europe-wide
                "pentru piese", "dungi", "ca atare", "fara garantie", "nu functioneaza", "nu porneste", "stricat", "spart", "fisurat",
                "crapat", "ecran spart", "na dily", "nahradni dily", "rozbit", "nefunk", "poskoz", "praskl", "dalims", "sugedus",
                "neveikia", "pazeist", "kaputt", "bastler", "ersatzteil", "alkatresz", "hibas", "nem mukodik", "spare parts",
                "sold as is", "cracked", "does not work", "doesn't work", "screen issue", "lines on the screen", "dead pixel", "broken", "damaged", "faulty", "not working", "for parts", "problem z", "nie reaguje", "nie startuje", "nie uruchamia"]
NEGATIONS = ["bez uszkodzen", "brak uszkodzen", "nie ma uszkodzen", "nieuszkodzon", "nie uszkodzon", "bez wad", "bez usterek",
             "nie ma problem", "bez problem", "nic nie dziala zle", "zadnych uszkodzen", "zadnych wad", "zadnych usterek",
             "zadnych problem", "nie posiada uszkodzen", "bez zadnych"]


def battery_pct(text):
    """Battery health % mentioned in a listing (None if not stated). 'New/replaced battery' counts as 100."""
    low = fold(text)
    if re.search(r"(nowa|wymieniona|wymieniony|po wymianie|swiezo wymieniona) (bateria|baterii|ogniwo)|bateria (nowa|wymieniona)|nowa bateria", low):
        return 100
    for pat in (r"(?:bateri\w*|kondycj\w*|battery|batt\w*|zdrowi\w*|health|\bbh\b|pojemnosc\w*)[^\d%\n]{0,30}(\d{2,3}) ?%?",
                r"(\d{2,3}) ?% ?(?:bateri\w*|kondycj\w*|battery|health|\bbh\b|pojemnosc\w*)"):
        for m in re.finditer(pat, low):
            v = int(m.group(1))
            if 40 <= v <= 100:
                return v
    return None


def desc_key(text):
    """Fingerprint of a description, so a scammer re-posting the same text from a new account is recognised."""
    s = re.sub(r"[^a-z0-9]", "", fold(text))[:200]
    return hashlib.md5(s.encode()).hexdigest()[:12] if len(s) >= 60 else None


def foreign_text(text):
    """True when a description looks like neither Polish nor English (e.g. Romanian, Czech)."""
    low = " " + fold(text) + " "
    if len(low) < 40:
        return False
    pl_en = [" i ", " w ", " z ", " nie ", " jest ", " stan", " na ", " do ", " po ", " the ", " and ", " is ", " with ", " in ",
             " for ", " has ", " no ", " sprawn", " laptop", " komputer", " sie ", " bez ", " lub ", " jak ", " ale ", " tylko ",
             "bardzo", "bateri", "dziala", "odbior", "wysylk", "sprzedaj", "uzywan", "idealn", "kupion", "gwarancj", " macbook ",
             " battery", " condition", " used", " good", " sale", " selling", " charger", " works", " box"]
    return sum(low.count(x) for x in pl_en) < 4


# "brak blokady MDM", "bez pęknięć", "nie ma blokady ... (mdm)": good news, not a fault. Only noun forms can be negated this way,
# so "bez rys, pęknięty tył" is still a fault; a full stop, " - " or "ale" ends the reach of the negation.
NEG_NOUN = (r"(?<![a-z])(brak|bez|nie ma|nie posiada|zadnych|zadnej|zero|no|not|without)(?![a-z])((?:(?! - | ale | posiada | ma )[^.;!?\n]){0,60}?)"
            r"(?<![a-z])(pekniec|pekniecia|uszkodzen|uszkodzenia|zalan|zalania|usterek|usterki|awarii|defektow|wad|wady|wypalen|przebarwien|przejasnien|zzolkniec|cracks|damage|blokad|blokady|mdm|icloud lock|activation lock)(?![a-z])")
NEG_AFTER = r"(?<![a-z])(blokad[ay][^.;,\n]{0,25}|mdm|uszkodzenia|pekniecia)\s*[:\-–]\s*(brak|nie|no)(?! ?(?:ma|posiada)(?![a-z]))(?![a-z])"


def strip_negated(low):
    """Remove negated faults from already folded text."""
    for n in NEGATIONS:
        low = low.replace(n, " ")
    low = re.sub(NEG_AFTER, " ", low)
    while True:  # repeat for lists: "brak pęknięć, uszkodzeń i blokad"
        new = re.sub(NEG_NOUN, r"\1\2 ", low)
        if new == low:
            return low
        low = new


def defect_flag(text):
    """A description that admits a fault (e.g. 'Touch ID nie działa'), ignoring negated ones like 'brak pęknięć'."""
    low = strip_negated(fold(text))
    for w_ in DEFECT_WORDS:
        if re.search(r"(?<![a-z0-9])" + re.escape(w_), low):  # whole word start: "ładowanie działa" is not "nie działa"
            return w_
    return None


JOINER = re.compile(r"[+&,/|]|(?<![a-z])(z|ze|i|oraz|plus|with|and|gratis|zestaw\w*)(?![a-z])")


def title_excluded(t, w, excl=()):
    """The word that rules a (folded) title out, or None. exclude_words always count; accessory_words only when the accessory is
    what's being sold ("etui iPad Air 4"), not when it comes with the product ("iPad Air 4 + etui")."""
    clean = strip_negated(t)
    hit = next((x for x in excl if x in clean), None)
    if hit:
        return hit
    prod = re.search(w.get("product_regex") or w["title_regex"], t, re.I)
    start, end = (prod.start(), prod.end()) if prod else (len(t), len(t))
    for x in w.get("accessory_words", []):
        m = re.search(r"(?<![a-z])" + re.escape(fold(x)), t)
        if m and (m.start() < start or not JOINER.search(t[end:m.start()])):
            return x
    return None


def vinted_info(url):
    """Description plus whether the item can be bought through Vinted's protected checkout (None if unreadable)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pl-PL,pl"})
        page = vinted_opener.open(req, timeout=40).read().decode("utf-8", "replace")
    except Exception:
        return None
    def flag(name):
        m = re.search(r'\\?"' + name + r'\\?":\s*(true|false)', page)
        return None if not m else m.group(1) == "true"
    m = re.search(r'<meta[^>]+(?:name|property)="(?:og:)?description"[^>]+content="([^"]*)"', page)
    can_buy, instant = flag("can_buy"), flag("instant_buy")
    ok = not (can_buy is False or instant is False or flag("is_closed") or flag("is_reserved"))
    q = page.replace('\\"', '"')
    def field(title):
        mm = re.search(r'"title":"' + title + r'","(?:[^"}]|"(?!value"))*?"value":"([^"]*)"', q)
        return html.unescape(mm.group(1)) if mm else None
    rep_ = re.search(r'"feedback_reputation":\s*([\d.]+)', q)
    cnt = re.search(r'"feedback_count":\s*(\d+)', q)
    return {"desc": html.unescape(m.group(1)) if m else None, "ok": ok, "condition": field("Stan"), "model": field("Model"),
            "rating": float(rep_.group(1)) * 5 if rep_ else None, "reviews": int(cnt.group(1)) if cnt else None}


PL_MONTHS = {"sty": 1, "lut": 2, "mar": 3, "kwi": 4, "maj": 5, "cze": 6, "lip": 7, "sie": 8, "wrz": 9, "paź": 10, "paz": 10, "lis": 11, "gru": 12}


def sprzedajemy_scam_check(cfg, o):
    """Same idea as OLX: skip sellers who joined this month, or recently with a single ad."""
    from datetime import datetime
    try:
        page = get(o["url"])
    except Exception:
        return False, ""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S))))
    m = re.search(r"Na Sprzedajemy\.pl od (\w+) (\d{4})", text)
    ads = re.search(r"Oferty użytkownika \((\d+)\)", text)
    if not m:
        return False, ""
    month = PL_MONTHS.get(m.group(1).lower()[:3])
    if not month:
        return False, ""
    joined = datetime(int(m.group(2)), month, 1)
    age = (datetime.now() - joined).days  # month granularity: 0-30 days means "joined this month"
    n_ads = int(ads.group(1)) if ads else None
    info = f"konto od {m.group(2)}-{month:02d}, ogłoszeń: {n_ads if n_ads is not None else '?'}"
    o["_age"], o["_ads"] = age, n_ads
    if age < cfg.get("olx_min_account_age_days", 30):
        return True, info
    if age < cfg.get("olx_young_account_days", 180) and n_ads is not None and n_ads <= 1:
        return True, info
    return False, info


def olx_scam_check(cfg, o):
    """Returns (is_suspicious, info). New account + few listings = classic OLX scam."""
    from datetime import datetime, timezone
    try:
        created = datetime.fromisoformat(o["user_created"])
    except (TypeError, ValueError):
        return False, ""
    age = (datetime.now(timezone.utc) - created).days
    try:
        ads = json.loads(get(f"https://www.olx.pl/api/v1/offers/?user_id={o['user_id']}&limit=1"))["metadata"]["total_elements"]
    except Exception:
        ads = None
    info = f"konto od {created:%Y-%m}, ogłoszeń: {ads if ads is not None else '?'}"
    o["_age"], o["_ads"] = age, ads
    if age < cfg.get("olx_min_account_age_days", 30):
        return True, info
    if age < cfg.get("olx_young_account_days", 180) and ads is not None and ads <= 1:
        return True, info
    return False, info


allegro_blocked_until = 0
allegro_last = {}


def search_allegro(cfg, query, lo, hi, cat=None):
    global allegro_blocked_until
    now = time.time()
    # Polite rate: at most one Allegro request per 15 min, each query at most once per hour.
    if (now < allegro_blocked_until or now - allegro_last.get("_any", 0) < 15 * 60
            or now - allegro_last.get(query, 0) < 60 * 60):
        return
    allegro_last["_any"] = allegro_last[query] = now
    params = {"odleglosc": cfg["radius_km"], "price_from": lo, "price_to": hi, "zrodlo": "lokalnie"}
    url = (f"https://allegrolokalnie.pl/oferty/q/{urllib.parse.quote(query)}/"
           f"{cfg['allegro_city_slug']}?" + urllib.parse.urlencode(params))
    try:
        page = get(url)
    except urllib.error.HTTPError as e:
        page = "" if e.code in (403, 429) else None
        if page is None:
            raise
    if "ld+json" not in page:  # anti-bot challenge page -> back off for 30 min
        allegro_blocked_until = time.time() + 2 * 3600
        print("Allegro Lokalnie: bot check hit, pausing it for 2 h", file=sys.stderr)
        return
    yield from parse_allegro(page, cfg)


def search_sprzedajemy(cfg, query, lo, hi, cat=None):
    params = {"inp_text[v]": query, "inp_distance": cfg["radius_km"],
              "inp_price[from]": lo, "inp_price[to]": hi}
    page = get(f"https://sprzedajemy.pl/{cfg['allegro_city_slug']}?" + urllib.parse.urlencode(params))
    for art in re.findall(r'<article class="element[^"]*">(.*?)</article>', page, re.S):
        link = re.search(r'href="(/[^"]*-nr(\d+))"[^>]*title="zobacz szczegóły ogłoszenia ([^"]*)"', art)
        price = re.search(r'class="price[^"]*">\s*([\d\s ]+)\s*zł', art)
        if not link or not price:
            continue
        city = re.search(r'<strong class="city">\s*([^<]+)', art)
        yield {"id": f"sp:{link.group(2)}", "site": "Sprzedajemy", "title": html.unescape(link.group(3)),
               "url": "https://sprzedajemy.pl" + link.group(1),
               "price": float(re.sub(r"\D", "", price.group(1))),
               "place": city.group(1).strip() if city else f"≤{cfg['radius_km']} km"}


def parse_allegro(page, cfg):
    for block in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(html.unescape(block))
        except json.JSONDecodeError:
            continue
        for el in data.get("itemListElement", []) if isinstance(data, dict) else []:
            it = el.get("item", {})
            try:
                price = float(it["offers"]["price"])
            except (KeyError, TypeError, ValueError):
                continue
            yield {"id": "al:" + it["url"], "site": "Allegro Lokalnie", "title": it.get("name", ""),
                   "url": it["url"], "price": price, "place": f"≤{cfg['radius_km']} km"}


FALLBACK_TYPICAL = {"PS5": 2900, "Xbox Series X": 2400, "Xbox Series S": 1500}
SAFE_BUY = "📦 Order only through OLX Dostawa / Vinted checkout, never pay or chat outside the platform. Check the description and battery cycles."
REPLY = "Dzień dobry, czy aktualne? Mogę być dziś, gotówka lub BLIK na miejscu."


def typical_price(watch):
    """Median price of listings that actually sold (from the tracker DB), with a fallback."""
    try:
        import tracker
        sold = sorted(r["price"] for r in tracker.load() if r["console"] == watch and r["status"] == "removed")
        if len(sold) >= 10:
            return sold[len(sold) // 2]
    except Exception:
        pass
    return FALLBACK_TYPICAL.get(watch)


def verdict(watch, o):
    """One line that tells you how fast to move."""
    typ = o.get("_typical") or typical_price(watch)
    ratio = o["price"] / typ if typ else 1
    age, ads = o.get("_age"), o.get("_ads")
    cheap = f"{ratio:.0%} of typical price" if typ else ""
    if ratio < 0.4:
        return f"⚠️ VERY cheap ({cheap}): reply NOW, but verify in person, no prepayment"
    if age is not None and age >= 365 and (ads or 0) >= 2:
        return f"🟢 Established seller, {cheap}: reply NOW"
    if age is not None:
        return f"🟡 Newer seller, {cheap}: reply, verify before paying"
    return f"🟡 {o['site']} seller unknown, {cheap}: read the description first"


outbox = []   # phone alerts that ntfy did not accept yet; retried every round


def push(server, msg):
    try:
        with urllib.request.urlopen(urllib.request.Request(server, data=msg, headers={"Content-Type": "application/json"}), timeout=20):
            return True
    except Exception as e:
        print("ntfy failed, will retry:", e, file=sys.stderr)
        return False


def flush_outbox():
    """Resend phone alerts that failed, oldest first; stop at the first failure (ntfy is still down)."""
    del outbox[:-50]
    while outbox and push(*outbox[0]):
        outbox.pop(0)


def notify(cfg, watch, o):
    was = o.get("_was")
    title = f"{'📉 ' if was else ''}{watch}: {o['price']:.0f} zł ({o['site']})"
    drop = f"📉 Price dropped: {was:.0f} → {o['price']:.0f} zł\n" if was else ""
    body = f"{drop}{verdict(watch, o)}\n{o['title']}\n📍 {o['place']}\n{SAFE_BUY if (o.get("delivery") or o["site"] == "Vinted") else "💬 " + REPLY}\n{o['url']}"
    print(time.strftime("%H:%M"), title, "|", o["title"], "|", o["url"], flush=True)

    def desktop():
        if desktop_muted():
            return
        try:
            r = subprocess.run(["notify-send", "-a", "Deal Watcher", "-u", "critical",
                                "-A", "open=Otwórz ogłoszenie", "--wait", title, body],
                               capture_output=True, text=True, timeout=3600)
            if r.stdout.strip() == "open":
                subprocess.Popen(["xdg-open", o["url"]])
        except subprocess.TimeoutExpired:
            pass  # nobody clicked it for an hour: fine
        except Exception as e:
            print("notify-send failed:", e, file=sys.stderr)
    threading.Thread(target=desktop, daemon=True).start()

    if cfg.get("ntfy_topic"):
        msg = json.dumps({"topic": cfg["ntfy_topic"], "title": title, "message": body,
                          "click": o["url"], "tags": ["video_game"], "priority": 5,
                          "actions": [{"action": "view", "label": "Otwórz", "url": o["url"]}]}).encode()
        if not push(cfg["ntfy_server"], msg):
            outbox.append((cfg["ntfy_server"], msg))


fails = {}   # site -> time of first failure in the current streak
warned = {}
net = {"down": False}
paused = {}  # site -> don't contact it before this time


def warn(cfg, text):
    print("WARNING:", text, file=sys.stderr)
    popup(["notify-send", "-a", "Deal Watcher", "⚠️ Deal watcher", text])
    if cfg.get("ntfy_topic"):
        try:
            urllib.request.urlopen(urllib.request.Request(
                cfg["ntfy_server"], headers={"Content-Type": "application/json"},
                data=json.dumps({"topic": cfg["ntfy_topic"], "title": "⚠️ Deal watcher", "message": text}).encode()), timeout=20)
        except Exception:
            pass


def offer_alive(url):
    """Re-check the listing right before alerting: sold/removed ads return 404/410."""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20):
            return True
    except urllib.error.HTTPError as e:
        return e.code not in (404, 410)
    except Exception:
        return True  # network hiccup: don't drop a real deal


prices = {}   # ad id -> lowest price seen


def price_drop(cfg, o):
    """The ad's earlier price if it is now clearly cheaper (small steps add up, because the reference only moves on a real drop)."""
    old = prices.get(o["id"])
    return old if old and old - o["price"] >= max(cfg.get("price_drop_min_zl", 20), old * cfg.get("price_drop_min_percent", 5) / 100) else None


def save_seen(seen):
    for path, data in ((SEEN_FILE, seen), (PRICE_FILE, prices)):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)


olx_last = {"fast": 0.0, "deep": 0.0}   # when OLX was last searched broadly / with every phrase


def plan(cfg, w, fast, deep, baseline):
    """The searches one watch needs this round. OLX gets few broad phrases in a fast round and every phrase in a deep one."""
    if fast:
        return [(search_olx, q, w["min_price"]) for q in w.get("fast_queries", w["queries"])]
    sites = (search_olx, search_allegro, search_sprzedajemy) if deep or baseline else (search_allegro, search_sprzedajemy)
    tasks = [(s, q, w["min_price"]) for q in w["queries"] for s in sites]
    # Vinted pages are ~4 MB and full of Portals/PS4s: use its own tighter phrases and minimum price
    return tasks + [(search_vinted, q, w.get("vinted_min_price", w["min_price"])) for q in w.get("vinted_queries", w["queries"][:1])]


def fast_olx(cfg, seen):
    """A quick OLX look at the newest ads, when one is due. Also called in the middle of a full round, which takes minutes."""
    if time.time() - olx_last["fast"] < cfg.get("olx_check_every_seconds", 120):
        return 0
    olx_last["fast"] = time.time()
    return cycle(cfg, seen, fast=True)


def cycle(cfg, seen, fast=False):
    excl = [w.lower() for w in cfg.get("exclude_words", [])]
    console_rx = re.compile(cfg.get("vinted_console_regex", "konsol|console"), re.I)
    alerts = extra = 0
    deep = not fast and time.time() - olx_last["deep"] >= cfg.get("olx_deep_every_minutes", 30) * 60
    sites, allow = cfg.get("_sites", {}), cfg.get("_allow", set())
    for w in cfg["watch"]:
        rx = re.compile(w["title_regex"], re.I)
        ui_bl = [fold(x) for x in cfg.get("_global_bl", []) + w.get("_ui_bl", [])]
        wexcl = [fold(x) for x in excl + w.get("exclude_words", [])]  # per-watch extras
        w_console_rx = re.compile(w["non_olx_title_regex"], re.I) if "non_olx_title_regex" in w else console_rx
        rules = w.get("rules", [])  # optional per-model price ceilings: [{match, max, typical}]
        search_max = max([r["max"] for r in rules], default=w["max_price"])
        bonus = w.get("site_price_bonus", cfg.get("site_price_bonus", {}))  # per-site price offset, can be negative
        baseline = w.get("baseline") and f"seeded:{w['name']}" not in seen  # first pass: record, don't alert
        vinted_min = w.get("vinted_min_price", w["min_price"])
        for search, q, lo in plan(cfg, w, fast, deep, baseline):
            if not fast:
                extra += fast_olx(cfg, seen)
                if net["down"]:
                    return alerts + extra
            before = requests_made
            if not sites.get(SITE_KEY.get(search.__name__, ""), True) or time.time() < paused.get(search.__name__, 0):  # switched off in the launcher, or it refused us
                continue
            try:
                hi = search_max + max(max(bonus.values(), default=0), 0)
                offers = list(search({**cfg, "olx_nationwide": w.get("olx_nationwide", False), "radius_km": w.get("radius_km", cfg["radius_km"])}, q, lo, hi, w.get("olx_category_id")))
            except Exception as e:
                if is_network_error(e):  # our connection is down: not the site's fault, retry soon
                    net["down"] = True
                    net.setdefault("since", time.time())
                    if time.time() - net["since"] > 600 and not net.get("warned"):
                        net["warned"] = True
                        popup(["notify-send", "-a", "Deal Watcher", "-u", "critical", "⚠️ Deal watcher offline",
                                          "No internet/DNS for 10+ min: no alerts until it's back. Check Wi-Fi / router."])
                    print(f"network down ({e}); aborting this cycle, retrying in 30 s", file=sys.stderr, flush=True)
                    return alerts
                print(f"{search.__name__}({q!r}) failed: {e}", file=sys.stderr)
                if isinstance(e, urllib.error.HTTPError) and e.code in (403, 429):  # the site asks us to slow down: do so
                    paused[search.__name__] = time.time() + 15 * 60
                    print(f"{search.__name__}: refused with {e.code}, pausing it for 15 min", file=sys.stderr, flush=True)
                first = fails.setdefault(search.__name__, time.time())
                if time.time() - first > 45 * 60 and not warned.get(search.__name__):  # failing for 45+ min
                    warned[search.__name__] = True
                    warn(cfg, f"{search.__name__} has been failing for 45+ min (site changed or blocked?): {e}")
                continue
            fails.pop(search.__name__, None)
            warned.pop(search.__name__, None)
            for o in offers:
                t = " " + fold(o["title"]) + " "
                if o["site"] != "OLX" and not w_console_rx.search(t):
                    continue  # only OLX filters by category: elsewhere demand a product word
                prm = o.get("_params", {})
                if prm.get("state") == "damaged":  # OLX's own condition field: seller marked it damaged
                    continue
                if w.get("require_apple_silicon") and prm.get("laptops_series") and not re.search(r"m[1-4]", prm["laptops_series"]):
                    continue  # OLX's structured model says Intel/old, whatever the title claims
                cap, o["_typical"] = w["max_price"], w.get("typical")
                if rules:  # price ceiling depends on the model (e.g. the chip generation)
                    rt = t.replace("pencil pro", "pencil")  # the "pro" of a bundled Pencil Pro must not turn an Air into a Pro
                    rule = next((r for r in rules if re.search(r["match"], rt, re.I)), None)
                    if rule is None:
                        continue
                    cap, o["_typical"] = rule["max"], rule.get("typical")
                    if rule.get("typical") and o["price"] < rule["typical"] * 0.2:  # a keyboard or case, not the device
                        continue
                    pb = rule.get("pencil_bonus", 0)
                    if (pb and "pencil" in t and not re.search(r"bez (apple )?(pencil|rysik)", t)
                            and not (rule.get("pencil_gen") == 2 and re.search(r"pencil ?1\b|1 ?gen\w* pencil|pencil.*lightning|pierwszej", t))):
                        cap += pb  # a bundle with a usable Pencil is worth more
                        o["place"] += " · ✏️ Pencil mentioned: check that it's included"
                old_price = prices.get(o["id"])
                was = price_drop(cfg, o) if o["id"] in seen else None
                reseen = o["id"] in seen and not was and not (o["id"] in allow and f"allowed:{o['id']}" not in seen)
                if o["id"] in seen:
                    prices.setdefault(o["id"], o["price"])  # ads recorded before prices were kept
                if (reseen or not rx.search(t) or title_excluded(t, w, wexcl)
                        or not (vinted_min if o["site"] == "Vinted" else w["min_price"]) <= o["price"] <= cap + bonus.get(o["site"], 0)):
                    continue
                seen[o["id"]] = time.time()
                prices[o["id"]] = min(o["price"], old_price or o["price"])
                o["_was"] = was
                if o["id"] in allow:
                    seen[f"allowed:{o['id']}"] = time.time()  # the user marked this listing as fine: process it once more
                dup = f'dup:{o["site"]}:{t.strip()}:{o["price"]:.0f}'  # same ad posted twice
                if dup in seen and o["id"] not in allow:
                    continue
                seen[dup] = time.time()
                if baseline:
                    continue
                dkey = desc_key(o.get("desc"))
                if dkey and f"scamdesc:{dkey}" in seen and o["id"] not in allow:  # same text as an ad we already judged a scam
                    print(f"skipped, same text as a known scam ad: {o['url']}", flush=True)
                    continue
                if o["site"] in ("OLX", "Sprzedajemy") and cfg.get("olx_scam_filter", True):
                    sus, info = (olx_scam_check if o["site"] == "OLX" else sprzedajemy_scam_check)(cfg, o)
                    typ_ = o.get("_typical") or typical_price(w["name"])
                    too_cheap_young = bool(typ_ and o["price"] / typ_ < 0.5 and o.get("_age") is not None and o["_age"] < 180)
                    if (sus or too_cheap_young) and o["id"] not in allow:
                        why = "far below market from a young account" if too_cheap_young and not sus else info
                        print(f"skipped likely scam ({why}; {info}): {o['url']}", flush=True)
                        log_flag(cfg, seen, w, o, "scam", why)
                        if dkey:
                            seen[f"scamdesc:{dkey}"] = time.time() + 365 * 86400
                        continue
                    if info:
                        o["place"] += f" · {info}"
                if o["site"] == "OLX" and prm.get("ramsize_laptops"):
                    o["place"] += f" · RAM {prm['ramsize_laptops'].replace('gb', ' GB')}"
                desc = o.get("desc")
                if desc is None and o["site"] == "Vinted":
                    info = vinted_info(o["url"])
                    if info and not info["ok"]:  # not buyable via Vinted checkout (or reserved/closed): no protection
                        print(f"skipped, not buyable through Vinted checkout: {o['url']}", flush=True)
                        continue
                    if info:
                        cond, model = fold(info.get("condition")), fold(info.get("model"))
                        if any(x in cond for x in ("uszkodz", "naprawy", "czesci")) and o["id"] not in allow:
                            log_flag(cfg, seen, w, o, "text", f"Vinted condition: {info['condition']}")
                            print(f"skipped, Vinted condition says {info['condition']!r}: {o['url']}", flush=True)
                            continue
                        if w.get("require_apple_silicon") and re.search(r"\b201\d\b|intel", model) and o["id"] not in allow:
                            log_flag(cfg, seen, w, o, "model", f"Vinted model: {info['model']}")
                            print(f"skipped, Vinted model says {info['model']!r} (not Apple silicon): {o['url']}", flush=True)
                            continue
                        if info.get("reviews") and info["reviews"] >= 5 and (info["rating"] or 5) < 3.5 and o["id"] not in allow:
                            log_flag(cfg, seen, w, o, "seller", f"seller rated {info['rating']:.1f}/5 ({info['reviews']} reviews)")
                            print(f"skipped, poorly rated Vinted seller ({info['rating']:.1f}/5, {info['reviews']} reviews): {o['url']}", flush=True)
                            continue
                        bits = [x for x in (info.get("model"), info.get("condition")) if x]
                        if info.get("rating") is not None:
                            bits.append(f"seller {info['rating']:.1f}★ ({info['reviews']})")
                        o["place"] += " · " + ", ".join(bits)
                        if foreign_text(info.get("desc")):
                            o["place"] += " · 🌐 description NOT in Polish/English: translate it before buying"
                    desc = info["desc"] if info else None
                    if not desc:
                        o["place"] += " · ⚠️ description could not be read: check it for damage"
                allowed = o["id"] in allow
                hay = fold(o["title"] + " . " + (desc or ""))
                ui_hit = next((x for x in ui_bl if x in hay), None)  # words from the launcher's blacklist
                if ui_hit and not allowed:
                    print(f"skipped, blacklisted word {ui_hit!r}: {o['url']}", flush=True)
                    log_flag(cfg, seen, w, o, "blacklist", f"contains '{ui_hit}'")
                    continue
                flag = desc_red_flag(cfg, desc)
                if not flag and w.get("defect_check"):
                    flag = defect_flag(o["title"] + " . " + (desc or ""))
                if flag and not allowed:
                    print(f"skipped, description says {flag!r}: {o['url']}", flush=True)
                    log_flag(cfg, seen, w, o, "text", f"says '{flag}'")
                    continue
                br = w.get("battery_rule")
                if br:
                    pct = battery_pct(o["title"] + " " + (desc or ""))
                    total = o["price"] + br["swap_cost"]
                    if pct is None:
                        o["place"] += " · 🔋 % NOT stated: ask for a Battery Health screenshot"
                    elif pct >= br["min"]:
                        o["place"] += f" · 🔋 {pct}%"
                    elif total <= br["total_cap"]:
                        o["place"] += f" · 🔋 {pct}% but ~{total:.0f} zł with a ~{br['swap_cost']} zł battery swap"
                    elif not allowed:
                        print(f"skipped, battery {pct}% and {total:.0f} zł with a swap is over {br['total_cap']}: {o['url']}", flush=True)
                        log_flag(cfg, seen, w, o, "battery", f"battery {pct}%, {total:.0f} zł with a swap")
                        continue
                typ_now = o.get("_typical") or typical_price(w["name"])
                if typ_now and o["price"] / typ_now < 0.5:  # unusually cheap: still alerts, but also listed for review
                    log_flag(cfg, seen, w, o, "cheap", f"only {o['price'] / typ_now:.0%} of the typical price")
                if alerts < MAX_ALERTS_PER_CYCLE:
                    if not offer_alive(o["url"]):
                        print(f"skipped, already removed/sold: {o['url']}", flush=True)
                        continue
                    notify({**cfg, "ntfy_topic": w.get("ntfy_topic", cfg.get("ntfy_topic"))}, w["name"], o)  # a watch can have its own ntfy topic
                    if cfg.get("_save_seen"):  # remember it now: a restart mid-round must not repeat the alert
                        save_seen(seen)
                else:  # over this round's limit: forget it again, so the next round sends it
                    seen.pop(o["id"], None)
                    seen.pop(dup, None)
                    if was:  # still a price drop next round
                        seen[o["id"]], prices[o["id"]] = time.time(), old_price
                alerts += 1
            if requests_made > before:
                time.sleep(cfg.get("pause_seconds", 2))  # be polite
        if baseline and not fast:  # a full pass finished: from now on new listings alert
            seen[f"seeded:{w['name']}"] = time.time() + 10 * 365 * 86400
    if alerts > MAX_ALERTS_PER_CYCLE:
        print(f"(+{alerts - MAX_ALERTS_PER_CYCLE} more will be sent next round)")
    if deep and alerts <= MAX_ALERTS_PER_CYCLE:  # unsent ones must be found again next round, not in half an hour
        olx_last["deep"] = time.time()
    return alerts + extra


def track(cfg):
    """Console sell-time statistics. Runs beside the alerts: its rechecks take a minute or more and must never delay a deal."""
    try:
        import tracker
        tracker.record(cfg)
        tracker.check_alive(cfg)
        tracker.report()
    except Exception as e:
        print("tracker failed:", e, file=sys.stderr)


def main():
    seen = load_json(SEEN_FILE, {})
    prices.update(load_json(PRICE_FILE, {}))
    once = "--once" in sys.argv
    last_full, tracking = 0.0, None
    while True:
        cfg = apply_ui(load_config())
        cfg["_save_seen"] = True
        trim_flags()
        flush_outbox()
        # New OLX ads are looked at every olx_check_every_seconds, the other sites every check_every_minutes.
        full_due = time.time() - last_full >= cfg["check_every_minutes"] * 60
        net["down"] = False
        started = time.time()
        n = cycle(cfg, seen) if full_due else fast_olx(cfg, seen)
        if net["down"]:
            save_seen(seen)
            time.sleep(30)
            continue
        if net.get("since"):  # a cycle just succeeded after an outage
            mins = (time.time() - net["since"]) / 60
            if mins > 10:
                warn(cfg, f"Back online after {mins/60:.1f} h without internet. Listings posted meanwhile that are still up will alert now; fast ones may be gone.")
            net.clear()
        cutoff = time.time() - 30 * 86400  # forget after 30 days
        seen = {k: v for k, v in seen.items() if v > cutoff}
        for k in [k for k in prices if k not in seen]:
            del prices[k]
        save_seen(seen)
        if full_due:
            last_full = time.time()
            if not (tracking and tracking.is_alive()):
                tracking = threading.Thread(target=track, args=(cfg,), daemon=True)
                tracking.start()
        if full_due or n:
            print(time.strftime("%H:%M"), "full" if full_due else "olx", f"cycle done in {time.time() - started:.0f} s, {n} new", flush=True)
        if once:
            tracking.join()
            break
        time.sleep(max(5, olx_last["fast"] + cfg.get("olx_check_every_seconds", 120) - time.time()))


if __name__ == "__main__":
    main()
