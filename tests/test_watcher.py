"""Offline tests: every site, notification and sleep is faked. Run: python3 -m unittest discover -s tests"""
import io, json, sys, tempfile, time, unittest, urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import launcher, tracker, watcher as W


def ad(i, title="iPad Air 5 64GB", price=1200, desc="Stan bardzo dobry, wszystko dziala", **kw):
    return {"id": f"olx:{i}", "site": "OLX", "title": title, "price": price, "url": f"https://example.invalid/{i}", "place": "Kraków",
            "desc": f"{desc} ({i})", "user_created": "2015-01-01T00:00:00+01:00", "user_id": 1, **kw}


class Filters(unittest.TestCase):
    def test_faults_are_caught(self):
        for t in ("pęknięty ekran", "Touch ID nie działa", "bez rys, pęknięty tył", "ecran spart", "poškozený displej", "telefon uszkodzony",
                  "blokada MDM", "żółknięcie, przebarwienia ekranu"):
            self.assertIsNotNone(W.defect_flag(t), t)

    def test_good_news_is_not_a_fault(self):
        for t in ("brak blokady MDM", "ładowanie działa prawidłowo", "bez pęknięć", "brak pęknięć, uszkodzeń i blokad", "nieuszkodzony", "MDM: brak"):
            self.assertIsNone(W.defect_flag(t), t)

    def test_battery(self):
        for text, want in (("bateria 87%", 87), ("kondycja baterii: 91 %", 91), ("88% bateria", 88), ("nowa bateria", 100), ("128 GB", None)):
            self.assertEqual(W.battery_pct(text), want, text)

    def test_accessory_or_bundle(self):
        w = {"title_regex": "ipad", "accessory_words": ["etui"]}
        self.assertEqual(W.title_excluded("etui ipad air 4", w), "etui")
        self.assertIsNone(W.title_excluded("ipad air 4 + etui", w))

    def test_ipad_models(self):
        rules = next(w for w in W.load_config()["watch"] if w["name"] == "iPad")["rules"]
        for title, want in (("iPad Air (4th Gen)", "Air 4"), ("ipad air 5gen", "Air 5"), ('iPad 10.5"', 'Pro 10.5"'), ("ipad 9,7 2018", None),
                            ("ipad air m2 128", "Air M2"), ("ipad pro 11 m4", "Pro M4 / M5"), ("ipad pro 12.9 2017", 'Pro 12.9" 2015 / 2017')):
            got = next((r["label"] for r in rules if W.re.search(r["match"], W.fold(title), W.re.I)), None)
            self.assertEqual(got, want, title)


class Settings(unittest.TestCase):
    CFG = {"watch": [{"name": "A", "queries": ["a one", "a two"], "fast_queries": ["a"], "title_regex": "a", "min_price": 100, "max_price": 200,
                      "rules": [{"match": "x", "max": 200, "typical": 250}]}]}

    def one(self, o, market=None):
        return W.apply_ui(self.CFG, {"watches": {"A": o}}, market or {})["watch"]

    def test_switch_off_and_range(self):
        self.assertEqual(self.one({"enabled": False}), [])
        self.assertEqual(self.one({"mode": "manual", "min": 50, "max": 900})[0]["rules"][0]["max"], 900)

    def test_auto_bargain_needs_believable_data(self):
        def cap(median, n):
            return self.one({"mode": "auto", "factor": .5}, {"watches": {"A": {"rules": {"x": {"median": median, "n": n}}}}})[0]["rules"][0]["max"]
        self.assertEqual((cap(300, 9), cap(300, 2), cap(1499, 9)), (150, 200, 200))

    def test_own_phrases_replace_the_broad_search(self):
        self.assertNotIn("fast_queries", self.one({"queries": ["b"]})[0])
        self.assertEqual(self.one({})[0]["fast_queries"], ["a"])

    def test_private_file_overrides(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(W, "LOCAL_FILE", Path(d) / "local.toml"):
            self.assertEqual(W.load_config()["ntfy_topic"], "", "the published config must not hold a topic")
            W.LOCAL_FILE.write_text('ntfy_topic = "t"\n[watch_topics]\n"iPad" = "u"\n')
            c = W.load_config()
            self.assertEqual((c["ntfy_topic"], next(w for w in c["watch"] if w["name"] == "iPad")["ntfy_topic"]), ("t", "u"))


class Rounds(unittest.TestCase):
    """Drives cycle() with fake sites."""

    def setUp(self):
        self.calls, self.sent, self.ads, self.error = [], [], [], None
        self.cfg = {"radius_km": 1, "olx_scam_filter": False, "olx_check_every_seconds": 120, "olx_deep_every_minutes": 30, "watch": [
            {"name": "iPad", "queries": ["ipad air 5", "ipad 9"], "fast_queries": ["ipad"], "title_regex": "ipad", "non_olx_title_regex": "ipad",
             "min_price": 400, "max_price": 1500, "typical": 1900, "defect_check": True}]}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def fake(name):
            def f(cfg, q, lo, hi, cat=None):
                self.calls.append((name, q))
                W.requests_made += 1
                if self.error and name == "search_olx":
                    raise self.error
                return [dict(a) for a in self.ads] if name == "search_olx" else []
            f.__name__ = name
            return f
        patches = [mock.patch.object(W, n, fake(n)) for n in W.SITE_KEY] + [
            mock.patch.object(W, "notify", lambda c, w, o: self.sent.append(o["id"])), mock.patch.object(W, "offer_alive", lambda u: True),
            mock.patch.object(W.time, "sleep"), mock.patch.object(W, "FLAG_FILE", Path(tmp.name) / "f"), mock.patch.object(W, "typical_price", lambda w: None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        W.olx_last.update(fast=0.0, deep=0.0)
        W.prices.clear(), W.paused.clear(), W.fails.clear(), W.net.clear()
        W.net["down"] = False
        out = redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())
        for c in out:
            c.__enter__()
            self.addCleanup(c.__exit__, None, None, None)

    def olx(self):
        return [q for s, q in self.calls if s == "search_olx"]

    def test_fast_then_deep_then_only_broad(self):
        W.cycle(self.cfg, {})
        self.assertEqual(self.olx(), ["ipad", "ipad air 5", "ipad 9"])
        self.calls.clear()
        W.olx_last["fast"] = 0
        W.cycle(self.cfg, {})   # next full round: other sites, with the quick OLX look slipped in
        self.assertEqual(self.olx(), ["ipad"])
        self.assertIn(("search_sprzedajemy", "ipad 9"), self.calls)
        self.assertEqual(W.fast_olx(self.cfg, {}), 0)
        self.assertEqual(self.olx(), ["ipad"], "not due again yet")

    def test_alerts_once_and_skips_faulty(self):
        self.ads, seen = [ad(1), ad(2, desc="Pęknięty ekran, poza tym działa"), ad(3, price=5000), ad(4, "etui ipad", 5)], {}
        W.cycle(self.cfg, seen)
        W.olx_last["fast"] = 0
        W.fast_olx(self.cfg, seen)
        self.assertEqual(self.sent, ["olx:1"])

    def fast(self, seen, *ads):
        self.ads = list(ads)
        W.olx_last["fast"] = 0
        W.fast_olx(self.cfg, seen)

    def test_price_drop_alerts_again(self):
        seen, sent = {}, []
        with mock.patch.object(W, "notify", lambda c, w, o: sent.append((o["price"], o["_was"]))):
            for p in (1200, 1190, 1130, 1130, 1200, 1130, 1000):   # small step, real drop, same, back up, down again, real drop
                self.fast(seen, ad(1, price=p))
        self.assertEqual(sent, [(1200, None), (1130, 1200), (1000, 1130)])

    def test_price_drop_of_a_faulty_ad_stays_silent(self):
        seen = {}
        for p in (1200, 900):
            self.fast(seen, ad(1, price=p, desc="pęknięty ekran"))
        self.assertEqual(self.sent, [])

    def test_ads_known_before_prices_were_kept(self):
        seen = {"olx:1": time.time()}
        self.fast(seen, ad(1, price=1200))
        self.assertEqual(self.sent, [])
        self.fast(seen, ad(1, price=1000))
        self.assertEqual(self.sent, ["olx:1"])

    def test_many_price_drops_are_all_sent_as_drops(self):
        seen, was = {}, []
        def many(p):
            return [ad(i, f"ipad nr {i}", p) for i in range(20)]
        for _ in range(2):
            self.fast(seen, *many(1200))
        with mock.patch.object(W, "notify", lambda c, w, o: was.append(o["_was"])):
            for _ in range(3):
                self.fast(seen, *many(1000))
        self.assertEqual(was, [1200] * 20)

    def test_overflow_is_sent_next_round(self):
        self.ads, seen = [ad(i, f"ipad nr {i}") for i in range(20)], {}
        for _ in range(3):
            W.olx_last["fast"] = 0
            W.fast_olx(self.cfg, seen)
        self.assertEqual((len(self.sent), len(set(self.sent))), (20, 20))

    def test_baseline_records_silently_with_every_phrase(self):
        self.cfg["watch"][0]["baseline"], self.ads, seen = True, [ad(1)], {}
        W.olx_last["deep"] = time.time()
        W.cycle(self.cfg, seen)
        self.assertIn("ipad 9", self.olx())
        self.ads = [ad(1), ad(2, "ipad air 5 nowy", 1300)]
        W.olx_last["fast"] = 0
        W.fast_olx(self.cfg, seen)
        self.assertEqual(self.sent, ["olx:2"])

    def test_refused_site_is_left_alone(self):
        self.error = urllib.error.HTTPError("u", 429, "slow down", None, None)
        W.fast_olx(self.cfg, {})
        W.olx_last["fast"] = 0
        W.fast_olx(self.cfg, {})
        self.assertEqual(len(self.olx()), 1)

    def test_no_internet_stops_the_round(self):
        self.error = urllib.error.URLError("no route")
        W.cycle(self.cfg, {})
        self.assertTrue(W.net["down"])
        self.assertEqual(len(self.calls), 1)

    def test_no_pause_without_a_request(self):
        with mock.patch.object(W, "search_allegro", mock.Mock(__name__="search_allegro", return_value=[])):
            W.time.sleep.reset_mock()
            W.cycle(self.cfg, {})
            self.assertEqual(W.time.sleep.call_count, len(self.calls))


class Delivery(unittest.TestCase):
    def test_failed_phone_alert_is_resent(self):
        W.outbox[:] = [("s", b"1"), ("s", b"2")]
        with mock.patch.object(W, "push", return_value=False):
            W.flush_outbox()
        self.assertEqual(len(W.outbox), 2)
        with mock.patch.object(W, "push", return_value=True) as p:
            W.flush_outbox()
        self.assertEqual(([c.args[1] for c in p.call_args_list], W.outbox), ([b"1", b"2"], []))


class Tracker(unittest.TestCase):
    def test_old_ads_are_rechecked_less(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tracker, "DB", Path(d) / "x.db"), mock.patch.object(tracker.time, "sleep"):
            now, c = int(time.time()), tracker.connect()
            for i, posted_h, checked_min in (("new", 1, 20), ("old", 100, 20), ("old-due", 100, 150)):
                c.execute("INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,NULL)", (i, "PS5", i, 1, "", i, now - posted_h * 3600, now + 9e5, now, now - checked_min * 60))
            c.commit(), c.close()
            hit = []
            with mock.patch.object(tracker.watcher, "offer_alive", lambda u: hit.append(u) or u != "new"):
                self.assertEqual(tracker.check_alive(), 1)
            self.assertEqual(sorted(hit), ["new", "old-due"])


class Launcher(unittest.TestCase):
    def test_new_search_validation(self):
        self.assertIsNone(launcher.check_spec({"name": "Switch", "queries": ["switch oled"], "min_price": 300, "max_price": 800}, {})[0])
        for bad in ({"name": "iPad", "queries": ["x"], "min_price": 1, "max_price": 2}, {"name": "S", "queries": [], "min_price": 1, "max_price": 2},
                    {"name": "S", "queries": ["x"], "min_price": 9, "max_price": 2}, {"name": "S", "queries": ["x"], "title_regex": "(", "min_price": 1, "max_price": 2}):
            self.assertIsNotNone(launcher.check_spec(bad, {})[0], bad)


if __name__ == "__main__":
    unittest.main()
