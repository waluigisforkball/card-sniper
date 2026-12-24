#!/usr/bin/env python3
"""
TCGplayer hunt list (weekly). Does NOT touch TCGplayer: it uses the same pokemontcg.io
data as sniper.py to list your still-missing holos/rares, richest first, each with a
link to its TCGplayer page. You then do the hand check from the tip you were given:
filter to Damaged / Heavily Played / Moderately Played, look for storefront sellers
with 5000+ sales and 99%+ feedback, and call the shop for photos.

Usage:
  python tcg_hunt.py --selftest   offline test
  python tcg_hunt.py --dry-run    real card data, prints the report, writes/sends nothing
  python tcg_hunt.py              real run (GitHub Actions does this weekly)
"""
import argparse, json, os, sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

import requests

import sniper

REPORT_PATH = Path("tcg-hunt.md")
CACHE_PATH = Path("tcg-cache.json")        # last good card data; used when pokemontcg.io is down
TARGET = 1 - sniper.DISCOUNT_THRESHOLD      # same 40%-off bar as the eBay sniper
TOP_N = 10                                  # cards in the phone notification
SELECT = "name,number,rarity,tcgplayer"
HOWTO = ("On the TCGplayer page: Condition = Damaged + Heavily Played + Moderately Played, "
         "sort by price. Look for storefront sellers (little stall icon) with 5000+ sales and "
         "99%+ feedback, then call the shop and ask for photos.")


def is_rare(rarity):
    """Holos and rares: 'Rare', 'Rare Holo', ... Commons/uncommons are left out."""
    return "rare" in (rarity or "").lower()


def card_link(c, set_name=None):
    url = (c.get("tcgplayer") or {}).get("url")
    if url:
        return url
    return ("https://www.tcgplayer.com/search/pokemon/product?productLineName=pokemon&q="
            + quote_plus(f"{c['name']} {set_name or c.get('set', '')}".strip()))


def owned_map():
    """{set: set(numbers)} from the Dex CSV, plus got.txt, minus 'need' lines."""
    owned = sniper.owned_numbers(sniper.CSV_PATH)
    got, need = sniper.read_got()
    for st, n in got:
        owned.setdefault(st, set()).add(n)
    for st, n in need:
        owned.setdefault(st, set()).discard(n)
    return owned


def fetch_cards():
    """Every holo/rare in the four sets (owned or not). Falls back to the last saved copy
    if pokemontcg.io is down, since it throws random 500s."""
    headers = ({"X-Api-Key": os.environ["POKEMONTCG_API_KEY"]}
               if os.environ.get("POKEMONTCG_API_KEY") else {})
    cards = []
    try:
        for set_name, (set_id, _total) in sniper.SETS.items():
            for c in sniper.fetch_set(set_id, headers, select=SELECT):
                if is_rare(c.get("rarity")):
                    cards.append({"set": set_name, "number": c["number"], "name": c["name"],
                                  "rarity": c.get("rarity", ""), "market": sniper.best_market(c),
                                  "url": card_link(c, set_name)})
    except requests.RequestException:
        if CACHE_PATH.exists():
            print("Card-data site down; using the saved copy from the last good run")
            return json.loads(CACHE_PATH.read_text())["cards"]
        raise
    CACHE_PATH.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "cards": cards}))
    return cards


def fetch_missing(owned):
    rows = [c for c in fetch_cards() if c["number"] not in owned.get(c["set"], set())]
    # richest first; unpriced cards last
    rows.sort(key=lambda r: (r["market"] is None, -(r["market"] or 0)))
    return rows


def target(r):
    return r["market"] * TARGET if r["market"] else None


def render_md(rows, now):
    out = [f"# TCGplayer hunt list", "",
           f"Updated {now:%Y-%m-%d}. {len(rows)} missing holos/rares, biggest market price first. "
           f"Target = {int(TARGET * 100)}% of market (the same {int(sniper.DISCOUNT_THRESHOLD * 100)}%-off bar as the eBay sniper).",
           "", HOWTO, ""]
    for st in sniper.SETS:
        part = [r for r in rows if r["set"] == st]
        if not part:
            continue
        out += [f"## {st} ({len(part)})", "", "| Card | Market | Target | |", "|---|---:|---:|---|"]
        for r in part:
            m = f"${r['market']:.2f}" if r["market"] else "n/a"
            t = f"${target(r):.2f}" if r["market"] else "n/a"
            out.append(f"| #{r['number']} {r['name']} | {m} | {t} | [TCGplayer]({r['url']}) |")
        out.append("")
    return "\n".join(out)


def render_ntfy(rows):
    """Top cards that fit ntfy's 4096-byte limit. Returns (title, body)."""
    parts, size = [HOWTO], len(HOWTO.encode())
    n = 0
    for r in rows:
        if n >= TOP_N or not r["market"]:
            break
        entry = (f"{n + 1}. {r['set']} #{r['number']} {r['name']}: ${r['market']:.2f} market, "
                 f"aim for ${target(r):.2f} or less\n{r['url']}")
        if size + len(entry.encode()) + 2 > 3900:
            break
        parts.append(entry)
        size += len(entry.encode()) + 2
        n += 1
    return f"TCG hunt: top {n} of {len(rows)} missing rares", "\n\n".join(parts)


def send(title, body, click, dry):
    if dry or not os.environ.get("NTFY_TOPIC"):
        print(f"\n[NOTIFICATION] {title}\n{body}\n(click -> {click})")
        return True
    try:
        r = requests.post(f"https://ntfy.sh/{os.environ['NTFY_TOPIC'].strip()}", timeout=30,
                          data=body.encode("utf-8"),
                          headers={"Title": title.encode("ascii", "ignore").decode(),
                                   "Click": click, "Tags": "mag"})
    except requests.RequestException as e:
        print(f"ntfy push failed: {e}")
        return False
    if r.status_code != 200:
        print(f"ntfy push failed ({r.status_code}): {r.text[:150]}")
        return False
    return True


def run(dry):
    rows = fetch_missing(owned_map())
    now = datetime.now(timezone.utc)
    md = render_md(rows, now)
    repo = os.environ.get("GITHUB_REPOSITORY", "waluigisforkball/card-sniper")
    click = f"https://github.com/{repo}/blob/main/{REPORT_PATH}"
    print(f"{len(rows)} missing holos/rares")
    if dry:
        print(md[:3000])
    else:
        REPORT_PATH.write_text(md, encoding="utf-8")
    title, body = render_ntfy(rows)
    send(title, body, click, dry)


def selftest():
    cards = [
        {"set": "Gym Heroes", "number": "1", "name": "Blaine's Moltres", "rarity": "Rare Holo", "market": 80.0, "url": "u1"},
        {"set": "Fossil", "number": "5", "name": "Gengar", "rarity": "Rare Holo", "market": 120.0, "url": "u2"},
        {"set": "Gym Challenge", "number": "17", "name": "Blaine", "rarity": "Rare", "market": None, "url": "u3"},
    ]
    ok = is_rare("Rare Holo") and is_rare("Rare") and not is_rare("Uncommon") and not is_rare("Common") and not is_rare(None)
    cards.sort(key=lambda r: (r["market"] is None, -(r["market"] or 0)))
    ok &= [c["name"] for c in cards] == ["Gengar", "Blaine's Moltres", "Blaine"]
    ok &= abs(target(cards[0]) - 72.0) < 1e-9
    md = render_md(cards, datetime(2026, 12, 27, tzinfo=timezone.utc))
    ok &= "| #5 Gengar | $120.00 | $72.00 | [TCGplayer](u2) |" in md and "n/a" in md
    t, body = render_ntfy(cards)
    ok &= t == "TCG hunt: top 2 of 3 missing rares" and "aim for $72.00 or less" in body and "Blaine\nu3" not in body
    many = [{"set": "Fossil", "number": str(i), "name": "X" * 60, "rarity": "Rare", "market": 50.0 + i,
             "url": "https://example.com/" + "a" * 80} for i in range(40)]
    t2, b2 = render_ntfy(many)
    ok &= len(b2.encode()) <= 3900 and t2.startswith("TCG hunt: top ")
    ok &= card_link({"name": "Gengar"}, "Fossil").endswith("q=Gengar+Fossil")
    ok &= card_link({"tcgplayer": {"url": "http://x"}, "name": "a"}, "b") == "http://x"
    import tempfile
    def boom(*a, **k):
        raise requests.RequestException("down")
    orig_fetch, orig_cache = sniper.fetch_set, CACHE_PATH
    sniper.fetch_set = boom
    globals()["CACHE_PATH"] = Path(tempfile.mkdtemp()) / "c.json"
    try:
        fetch_cards()
        ok = False                                  # no cache: must raise
    except requests.RequestException:
        pass
    CACHE_PATH.write_text(json.dumps({"at": "x", "cards": cards}))
    ok &= fetch_cards() == cards                    # cache: used
    sniper.fetch_set, globals()["CACHE_PATH"] = orig_fetch, orig_cache
    print("selftest", "OK" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    selftest() if a.selftest else run(a.dry_run)
