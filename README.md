# Deal Hunter

A bot that watches Polish second-hand sites (**OLX, Vinted, Allegro Lokalnie, Sprzedajemy**) and sends a laptop popup and a phone notification when something is really cheap. It skips broken items and likely scams.

It runs on your own Linux machine, uses only the Python standard library, and needs no accounts or API keys.

## Install

You need Linux with systemd, Python 3.12+ and `notify-send`.

```bash
git clone https://github.com/deynesdev/deal-hunter.git
```
```bash
cd deal-hunter && ./install.sh
```

The installer prints a random [ntfy](https://ntfy.sh) topic. Subscribe to it in the ntfy phone app, then open **Deal Hunter** from your app menu.

The presets cover the area around Kraków. To move them, change `olx_city_id`, `allegro_city_slug` and `radius_km` in `config.toml`.

## What it does

**Finds deals**
- Price limits per model, so an iPad Air 4 and an iPad Pro M4 each have their own ceiling.
- "Auto bargain" learns the usual price from current ads and alerts below a percentage of it.
- Nearby ads, plus the rest of Poland when OLX Dostawa or Vinted's protected checkout is available.
- Alerts again when an ad it already knows gets clearly cheaper.
- Checks iPhone battery health, and works out whether a weak battery is still worth it after a swap.

**Filters out junk**
- Reads descriptions for faults in Polish, English and several other languages. It knows "brak pęknięć" (no cracks) is good news.
- Tells an accessory ("etui iPad") from a bundle ("iPad + etui").
- Flags likely scams: new accounts, prices far too low, and text copied from an earlier scam ad.
- Checks that an ad is still up before alerting.

**Lets you control it** through a local page, with no file editing
- Turn sites and searches on or off, set price ranges, and add new searches.
- Blacklist words such as "broken screen".
- Review ads that were held back, and let one through if the bot was wrong.
- Give a search its own ntfy topic, or mute laptop popups (`popups off 2h`).

**Extras**
- `tracker.py` records how quickly consoles sell (`stats.html`).
- `gifts.py` works slowly through a gift list (copy `gifts.example.txt` to `gifts.txt`).

## How often it checks

| What | How often |
|---|---|
| OLX, newest ads with a few broad searches | about every 2 minutes |
| OLX, every search phrase | about every 30 minutes |
| Vinted, Sprzedajemy | about every 5 minutes, plus the time a round takes |
| Allegro Lokalnie | one request per 15 minutes |

It waits between requests and pauses a site that refuses them. It does not try to get around bot checks. Please keep the intervals reasonable, and check each site's terms before you use it.

## Files

| File | Purpose |
|---|---|
| `watcher.py` | The bot |
| `launcher.py`, `launcher.html` | The settings page, on `127.0.0.1:8765` only |
| `calibrate.py` | Learns usual prices |
| `config.toml` | Presets |
| `local.toml` | Your private settings, ignored by git |

## Tests

They run offline and send nothing.

```bash
python3 -m unittest discover -s tests
```

## Limits

- The filters read text, not photos. Always look at the pictures and ask before paying.
- Vinted and Sprzedajemy are read from their web pages, so a redesign can break them. The bot warns you if a site keeps failing.
