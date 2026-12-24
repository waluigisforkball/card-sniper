#!/usr/bin/env python3
"""
Card Sniper: alerts on big eBay discounts for Pokemon cards missing from your
Fossil / Team Rocket / Gym Heroes / Gym Challenge collection.

Matching is number-first: "29/62" in a title identifies the card, "holo" claims
are ignored. Benchmark price = cheapest TCGplayer market price across editions
(you want any copy), compared against listing price + shipping.

Usage:
  python sniper.py --selftest      offline parser test, no network
  python sniper.py --dry-run       real eBay search, prints alerts, sends nothing
  python sniper.py                 real run (GitHub Actions does this)
"""
import argparse, base64, csv, io, json, os, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ---------------- Config (edit these) ----------------
DISCOUNT_THRESHOLD = 0.40      # alert when total cost <= 60% of market
MIN_MARKET = 3.00              # ignore cards whose market price is under this ($)
AUCTION_WINDOW_HOURS = 3       # auctions: only alert when ending within this window
DIGEST_SIZE = 20               # deals per daily summary notification, best first
MAX_CHECKS = 100               # listings to inspect per run when screening out reprints
SEARCH_PAGES = 2              # 200 listings per page per query
CSV_PATH = Path("dexcollection.csv")
STATE_PATH = Path("seen.json")
WANT_PATH = Path("wantlist.json")
GOT_PATH = Path("got.txt")
SHIP_FROM = ("US", "CA")       # only listings located in these countries

SETS = {  # name -> (pokemontcg.io id, printed total)
    "Fossil": ("base3", 62),
    "Team Rocket": ("base5", 82),
    "Gym Heroes": ("gym1", 132),
    "Gym Challenge": ("gym2", 132),
}
ENABLE_PROMOS = False          # True = also hunt the Wizards Black Star Promos below
PROMO_SET = "Wizards Promos"   # Wizards Black Star Promos (pokemontcg.io id basep)
PROMO_ID = "basep"
WANT_PROMOS = {"1", "3", "5", "9", "10", "11", "12", "13", "25", "26", "28"}
TOTAL_TO_SETS = {}
for _name, (_id, _tot) in SETS.items():
    TOTAL_TO_SETS.setdefault(_tot, []).append(_name)

# eBay search queries. Add more if you notice misses.
QUERIES = [
    "pokemon fossil", "pokemon team rocket", "pokemon gym heroes", "pokemon gym challenge",
    "pokemon wotc 1999 /62", "pokemon wotc 2000 /82", "pokemon wotc 2000 /132",
    "pokemon 1st edition /132", "pokemon 1st edition /62", "pokemon 1st edition /82",
] + ([
    "pokemon black star promo wotc", "pokemon wizards black star promo",
    "pokemon black star promo dragonite", "pokemon black star promo venusaur",
    "pokemon black star promo eevee", "pokemon black star promo meowth",
    "pokemon black star promo mew mewtwo", "pokemon black star promo pikachu",
] if ENABLE_PROMOS else [])
CATEGORY_ID = "183454"  # CCG Individual Cards

SKIP_WORDS = re.compile(
    r"\b(psa|bgs|cgc|sgc|ace|graded|slab|lot|bundle|proxy|custom|reprint|digital|"
    r"replica|orica|fan\s*made|sealed|booster|pack|complete set|master set|bulk|"
    r"collection|cards? lot|set of|choose your|pick your|anniversary|celebrations?|"
    r"25th|30th|gold|jumbo|oversized?)\b", re.I)
NUM_RE = re.compile(r"(?<!\d)(\d{1,3})\s*/\s*(62|82|132)(?!\d)")

EBAY_API = "https://api.ebay.com"


# ---------------- Want list ----------------
def read_csv_text(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-16", "utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    raise SystemExit("Could not decode CSV")


def owned_numbers(csv_path):
    """{set: {number}} where any edition has Quantity > 0."""
    owned = {s: set() for s in [*SETS, PROMO_SET]}
    for r in csv.DictReader(io.StringIO(read_csv_text(csv_path)), delimiter=";"):
        s = r["Set"].strip()
        if s in owned and int(r["Quantity"] or 0) > 0:
            owned[s].add(r["Number"].split("/")[0].strip())
    return owned


def best_market(card):
    prices = (card.get("tcgplayer") or {}).get("prices") or {}
    vals = []
    for p in prices.values():
        v = p.get("market") or p.get("mid")
        if v:
            vals.append(v)
    return min(vals) if vals else None


def fetch_set(set_id, headers, tries=5, select="name,number,tcgplayer"):
    """pokemontcg.io throws random 500s/timeouts, so retry with backoff."""
    import time
    last = None
    for i in range(tries):
        try:
            r = requests.get("https://api.pokemontcg.io/v2/cards", headers=headers, timeout=90,
                             params={"q": f"set.id:{set_id}", "pageSize": 250,
                                     "select": select})
            r.raise_for_status()
            return r.json()["data"]
        except requests.RequestException as e:
            last = e
            wait = 5 * (2 ** i)
            print(f"pokemontcg.io {set_id} failed ({e}); retry in {wait}s")
            time.sleep(wait)
    raise last


def load_index(csv_path):
    """Index of EVERY card in the four sets: {"num/total": [ {set,name,number,market,owned} ]}.
    Owned cards are included so the matcher can tell that a title like
    "Brock's Rhydon 2/132" is a card you already have. Cached in wantlist.json:
    refreshed daily or when the CSV changes; a stale cache is used if the site is down."""
    import hashlib
    csv_hash = hashlib.sha1(Path(csv_path).read_bytes()
                            + (",".join(sorted(WANT_PROMOS)) + str(ENABLE_PROMOS)).encode()).hexdigest()
    cache = json.loads(WANT_PATH.read_text()) if WANT_PATH.exists() else None
    fallback = cache.get("index") if cache else None   # any older cache beats crashing
    if cache and (cache.get("v") != 3 or cache.get("csv") != csv_hash):
        cache = None
    if cache:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cache["at"])
        if age < timedelta(hours=24):
            return cache["index"]
    owned = owned_numbers(csv_path)
    headers = {"X-Api-Key": os.environ["POKEMONTCG_API_KEY"]} if os.environ.get("POKEMONTCG_API_KEY") else {}
    index = {}
    try:
        for set_name, (set_id, total) in SETS.items():
            for c in fetch_set(set_id, headers):
                index.setdefault(f"{c['number']}/{total}", []).append(
                    {"set": set_name, "name": c["name"], "number": c["number"],
                     "market": best_market(c), "owned": c["number"] in owned[set_name]})
        for c in (fetch_set(PROMO_ID, headers) if ENABLE_PROMOS else []):
            index.setdefault(f"{c['number']}/promo", []).append(
                {"set": PROMO_SET, "name": c["name"], "number": c["number"],
                 "market": best_market(c),
                 "owned": c["number"] not in WANT_PROMOS or c["number"] in owned[PROMO_SET]})
    except requests.RequestException:
        if fallback:
            print("Card-data site down; using stale cached card list"
                  + ("" if cache else " (older format: promos skipped until the site is back)"))
            return fallback
        raise
    WANT_PATH.write_text(json.dumps({"v": 3, "csv": csv_hash,
                                     "at": datetime.now(timezone.utc).isoformat(),
                                     "index": index}))
    return index


def read_got():
    """got.txt has two kinds of lines (// starts a comment):
      'Gym Heroes 12'       you picked this card up since the CSV export
      'need Team Rocket 5'  the CSV wrongly says you own it; keep searching for it
    Promos work the same way: 'Wizards Promos 9' (got) or 'need Wizards Promos 2'.
    Returns (got, need)."""
    got, need = set(), set()
    if not GOT_PATH.exists():
        return got, need
    for line in GOT_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        is_need = bool(re.match(r"(need|missing|not owned)\b", line, re.I))
        sets = [n for n, rx in SET_WORDS.items() if re.search(rx, norm(line))]
        if not sets and re.search(r"\bpromos?\b|black star", line, re.I):
            sets = [PROMO_SET]
        m = re.search(r"\d+", line)
        if len(sets) == 1 and m:
            (need if is_need else got).add((sets[0], str(int(m.group()))))
        else:
            print(f"got.txt: couldn't read this line, ignoring it: {line!r}")
    return got, need


def build_want_list(csv_path):
    """Card index with your CSV plus got.txt applied (got.txt is applied after the
    cache, so editing it never needs a refetch)."""
    index = load_index(csv_path)
    got, need = read_got()
    marked = reopened = 0
    for cards in index.values():
        for c in cards:
            key = (c["set"], c["number"])
            if key in need:
                if c["owned"]:
                    reopened += 1
                c["owned"] = False
            elif key in got and not c["owned"]:
                c["owned"] = True
                marked += 1
    if got or need:
        print(f"got.txt: {marked} cards marked off, {reopened} put back on the want list")
    return index


# ---------------- Matching ----------------
def norm(s):
    s = s.lower().replace("\u2019", "'").replace("\u2018", "'")
    s = re.sub(r"[.'`]", "", s)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


SET_WORDS = {"Fossil": r"\bfossil\b", "Team Rocket": r"\bteam rocket\b",
             "Gym Heroes": r"\bgym heroes\b", "Gym Challenge": r"\bgym challenge\b"}


def match_title(title, index):
    """Return match dict or None. The number is the source of truth; the index holds
    every card (owned or not) so titles naming a card you own are dropped."""
    if SKIP_WORDS.search(title):
        return None
    nums = NUM_RE.findall(title)
    if len(set(nums)) != 1:      # none, or several cards in one listing
        return None
    num, total = nums[0][0].lstrip("0") or "0", nums[0][1]
    cands = index.get(f"{num}/{total}")
    if not cands:
        return None
    t = norm(title)
    named_sets = [n for n, rx in SET_WORDS.items() if re.search(rx, t)]
    named = [c for c in cands if re.search(r"\b" + re.escape(norm(c["name"])) + r"\b", t)]
    if named:
        if named_sets and not any(c["set"] in named_sets for c in named):
            return None          # title contradicts itself (card from one set, name of another)
        cands = [c for c in named if not named_sets or c["set"] in named_sets]
    elif named_sets:
        cands = [c for c in cands if c["set"] in named_sets]
        if not cands:
            return None          # title names a set this number doesn't belong to
    unowned = [c for c in cands if not c["owned"]]
    if not unowned:
        return None              # it's a card you already have
    if len(cands) > 1 and len(unowned) < len(cands):
        return None              # could be a card you own: too noisy to alert
    notes = []
    if len(cands) > 1:
        notes.append("set unclear: " + " or ".join(c["set"] for c in cands))
    card = min(unowned, key=lambda c: c["market"] if c["market"] else 1e9)
    if not named:
        notes.append(f"title doesn't name the card; number says {card['name']}")
    return {"card": card, "notes": notes}


PROMO_WORDS = re.compile(r"\bblack star\b|\bpromos?\b", re.I)
MODERN_PROMO = re.compile(
    r"\b(swsh\d*|svp\d*|hgss\d*|sm\d{1,3}|xy\d{1,3}|bw\d{1,3}|dp\d{1,3}|sv\d{1,3}|sword|shield|"
    r"sun moon|scarlet|violet|black white|diamond|pearl|heartgold|soulsilver|mcdonalds?|"
    r"pop series|southern islands|nintendo black star|nintendo promo|world championships?|"
    r"vmax|vstar|gx|v|tag team|mega|ex|lv x|prime|detective|151|champions path|crown zenith|"
    r"pokemon center|etb|build battle)\b", re.I)
FOREIGN = re.compile(r"\b(japanese|jpn|jp|korean|chinese|german|french|italian|spanish|portuguese)\b", re.I)
PROMO_ERA = re.compile(
    r"\b(wotc|wizards|wizards of the coast|1999|2000|2001|2002|2003|pokemon league|strikes back|"
    r"first movie|1st movie|nintendo power|players guide|game boy)\b", re.I)
PROMO_NUM_RES = [r"#\s*(\d{1,2})\b", r"(?<!\d)(\d{1,2})\s*/\s*5[34](?!\d)",
                 r"\bno\.?\s*(\d{1,2})\b", r"\bpromo\s*#?\s*(\d{1,2})\b"]


def _name_in(name, t):
    return all(re.search(r"\b" + re.escape(w) + r"\b", t) for w in norm(name).split())


def match_promo(title, index):
    """Wizards Black Star Promos, strict: needs 'promo'/'black star', no modern-set or
    foreign wording, a card name that fits exactly one promo (or a number that agrees
    with the name). Titles with no Wizards-era wording come back need_era=True and must
    pass the eBay Year Manufactured check (1999-2003) in verify_item."""
    if not PROMO_WORDS.search(title) or SKIP_WORDS.search(title) or MODERN_PROMO.search(title) \
            or FOREIGN.search(title) or NUM_RE.search(title):
        return None
    t, low = norm(title), title.lower()
    if any(re.search(rx, t) for rx in SET_WORDS.values()):
        return None
    for _, den in re.findall(r"(\d{1,3})\s*/\s*(\d{1,3})", low):
        if den not in ("53", "54"):
            return None          # fraction of some other set
    nums = set()
    for rx in PROMO_NUM_RES:
        nums.update(n.lstrip("0") or "0" for n in re.findall(rx, low))
    if len(nums) > 1:
        return None
    promos = [c for k, v in index.items() if k.endswith("/promo") for c in v]
    named = [c for c in promos if _name_in(c["name"], t)]
    if not named:
        return None
    best = max(len(norm(c["name"]).split()) for c in named)
    named = [c for c in named if len(norm(c["name"]).split()) == best]
    notes = []
    if nums:
        card = next((c for c in named if c["number"] in nums), None)
        if not card:
            return None          # number and name disagree
    else:
        if len(named) != 1:
            return None          # e.g. plain "Pikachu": too many promos share the name
        card = named[0]
        notes.append("no promo number in title; matched by card name")
    if card["owned"]:
        return None
    return {"card": card, "notes": notes, "promo": True,
            "need_era": not PROMO_ERA.search(title)}


# ---------------- eBay ----------------
def ebay_token():
    cid = os.environ.get("EBAY_CLIENT_ID", "").strip()
    secret = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    # Safe diagnostics: never prints the secret itself
    env = "PRODUCTION" if "-PRD-" in cid else "SANDBOX" if "-SBX-" in cid else "unknown"
    print(f"eBay keys: id length={len(cid)} ({env} key), secret length={len(secret)}")
    if not cid or not secret:
        raise SystemExit("EBAY_CLIENT_ID or EBAY_CLIENT_SECRET is empty: check the GitHub secret NAMES are exact")
    # App IDs look like Name-app-PRD-xxxx; Cert IDs start with PRD-. Swapped if the reverse.
    if cid.startswith(("PRD-", "SBX-")) and ("-PRD-" in secret or "-SBX-" in secret):
        raise SystemExit("EBAY_CLIENT_ID and EBAY_CLIENT_SECRET look swapped")
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = requests.post(f"{EBAY_API}/identity/v1/oauth2/token", timeout=30,
                      headers={"Authorization": f"Basic {auth}",
                               "Content-Type": "application/x-www-form-urlencoded"},
                      data={"grant_type": "client_credentials",
                            "scope": "https://api.ebay.com/oauth/api_scope"})
    if r.status_code != 200:
        raise SystemExit(f"eBay rejected the keys ({r.status_code}): {r.text[:300]}")
    return r.json()["access_token"]


def ebay_search(token, q, options, sort, page):
    flt = f"buyingOptions:{{{options}}},deliveryCountry:US"
    r = _ebay_get(token, q, flt + ",itemLocationCountry:{" + "|".join(SHIP_FROM) + "}", sort, page)
    if r.status_code == 400:     # filter syntax rejected: fall back; the client-side check still applies
        r = _ebay_get(token, q, flt, sort, page)
    if r.status_code == 429:
        print("eBay rate limit hit, stopping early")
        return []
    r.raise_for_status()
    return [it for it in r.json().get("itemSummaries", []) if located_ok(it)]


def located_ok(it):
    """Item location country must be US/CA. Unknown location is kept (rare)."""
    c = (it.get("itemLocation") or {}).get("country")
    return not c or c.upper() in SHIP_FROM


def _ebay_get(token, q, flt, sort, page):
    return requests.get(f"{EBAY_API}/buy/browse/v1/item_summary/search", timeout=30,
                     headers={"Authorization": f"Bearer {token}",
                              "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
                     params={"q": q, "category_ids": CATEGORY_ID, "limit": 200,
                             "offset": page * 200, "sort": sort,
                             "filter": flt})


def money(x):
    try:
        return float(x["value"])
    except (KeyError, TypeError, ValueError):
        return None


def listing_cost(item, is_auction):
    base = money(item.get("currentBidPrice")) if is_auction else None
    if base is None:
        base = money(item.get("price"))
    ship = 0.0
    opts = item.get("shippingOptions") or []
    if opts:
        s = money(opts[0].get("shippingCost"))
        ship = s if s is not None else 0.0
    return base, ship


def verify_item(token, item_id, card, promo=False, need_era=False):
    """Read the listing's item specifics. Returns (keep, notes, year).
    Drops reprints (Year Manufactured after 2001, or an anniversary/celebrations Set) and
    flags a Card Number field that disagrees with the title. Sellers who leave these
    blank (or lie) still get through."""
    try:
        r = requests.get(f"{EBAY_API}/buy/browse/v1/item/{item_id}", timeout=30,
                         headers={"Authorization": f"Bearer {token}",
                                  "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
        if r.status_code != 200:
            return (not need_era), ([] if not need_era else ["couldn't read item specifics to confirm era"]), ""
        aspects = {a.get("name", "").lower(): str(a.get("value", ""))
                   for a in r.json().get("localizedAspects", [])}
    except requests.RequestException:
        return (not need_era), ([] if not need_era else ["couldn't read item specifics to confirm era"]), ""
    year = aspects.get("year manufactured", "")
    m = re.search(r"(?:19|20)\d\d", year)
    if promo and need_era and not (m and 1999 <= int(m.group()) <= 2003):
        return False, [f"promo era unproven: Year Manufactured {year or 'blank'}"], year
    if m and int(m.group()) > (2003 if promo else 2001):
        return False, [f"reprint: Year Manufactured {year}"], year
    setname = aspects.get("set", "").lower()
    if re.search(r"anniversary|celebrations|reprint|classic|legendary", setname) or \
            (promo and MODERN_PROMO.search(setname)):
        return False, [f"reprint: Set says {aspects['set']}"], year
    notes = []
    num = aspects.get("card number", "")
    v = num.split("/")[0].strip().lstrip("0")
    if v and v != card["number"]:
        notes.append(f"eBay 'Card Number' field says {num}")
    return True, notes, year


# ---------------- Alerts ----------------
def short_url(d):
    """eBay's own links carry a long tracking query string; /itm/<number> is enough."""
    parts = d["iid"].split("|")
    if len(parts) >= 2 and parts[1].isdigit():
        return f"https://www.ebay.com/itm/{parts[1]}"
    return d["url"]


def send_digest(deals, dry):
    """One notification listing the deals. Returns the deals that were included
    (empty list = nothing sent / send failed)."""
    included, parts, size = [], [], 0
    for i, d in enumerate(deals, 1):
        c = d["card"]
        line = (f"{len(included) + 1}. {d['pct']:.0f}% off {c['set']} #{c['number']} {c['name']}: "
                f"${d['total']:.2f} vs ${c['market']:.2f} market")
        extras = [x for x in (d.get("condition"), d.get("year")) if x]
        if d["auction"]:
            extras.append("AUCTION, current bid")
        extras += d["notes"]
        if extras:
            line += " (" + "; ".join(extras) + ")"
        entry = line + "\n" + short_url(d) + f"\ngot.txt line: {c['set']} {c['number']}"
        if size + len(entry.encode("utf-8")) > 3900:
            break
        parts.append(entry)
        size += len(entry.encode("utf-8")) + 2
        included.append(d)
    if not included:
        return []
    top = included[0]
    n = len(included)
    title = f"{n} card deal{'s' if n > 1 else ''}: {top['pct']:.0f}% off {top['card']['name']}"
    body = "\n\n".join(parts)
    if dry or not os.environ.get("NTFY_TOPIC"):
        print(f"\n[NOTIFICATION] {title}\n{body}")
        return included
    try:
        r = requests.post(f"https://ntfy.sh/{os.environ['NTFY_TOPIC'].strip()}", timeout=30,
                          data=body.encode("utf-8"),
                          headers={"Title": title.encode("ascii", "ignore").decode(),
                                   "Click": short_url(top), "Tags": "money_with_wings"})
    except requests.RequestException as e:
        print(f"ntfy push failed: {e}")
        return []
    if r.status_code != 200:
        print(f"ntfy push failed ({r.status_code}): {r.text[:150]}")
        return []
    return included


def send_heartbeat(text, dry):
    """Quiet 'it ran, nothing to report' notification, so silence means something broke."""
    if dry or not os.environ.get("NTFY_TOPIC"):
        print(f"\n[HEARTBEAT] {text}")
        return
    try:
        r = requests.post(f"https://ntfy.sh/{os.environ['NTFY_TOPIC'].strip()}", timeout=30,
                          data=text.encode("utf-8"),
                          headers={"Title": "Card sniper: no deals today",
                                   "Priority": "low", "Tags": "zzz"})
        if r.status_code != 200:
            print(f"ntfy heartbeat failed ({r.status_code}): {r.text[:150]}")
    except requests.RequestException as e:
        print(f"ntfy heartbeat failed: {e}")


# ---------------- Main ----------------
def run(dry):
    want = build_want_list(CSV_PATH)
    print(f"Want list: {sum(1 for v in want.values() for c in v if not c['owned'])} cards missing")
    seen = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    token = ebay_token()
    now = datetime.now(timezone.utc)
    window = now + timedelta(hours=AUCTION_WINDOW_HOURS)
    items = {}
    for q in QUERIES:
        for page in range(SEARCH_PAGES):
            for it in ebay_search(token, q, "FIXED_PRICE", "newlyListed", page):
                items[it["itemId"]] = (it, False)
        for it in ebay_search(token, q, "AUCTION", "endingSoonest", 0):
            end = it.get("itemEndDate")
            if end and datetime.fromisoformat(end.replace("Z", "+00:00")) <= window:
                items[it["itemId"]] = (it, True)
    print(f"Scanned {len(items)} listings")
    deals = []
    matched = 0
    for iid, (it, is_auction) in items.items():
        if iid in seen:
            continue
        m = match_title(it.get("title", ""), want) or (match_promo(it.get("title", ""), want) if ENABLE_PROMOS else None)
        if not m or not m["card"]["market"] or m["card"]["market"] < MIN_MARKET:
            continue
        matched += 1
        base, ship = listing_cost(it, is_auction)
        if base is None:
            continue
        total = base + ship
        market = m["card"]["market"]
        if total > market * (1 - DISCOUNT_THRESHOLD):
            continue
        deals.append({"iid": iid, "card": m["card"], "title": it["title"], "total": total,
                      "pct": (1 - total / market) * 100, "auction": is_auction,
                      "ends": it.get("itemEndDate", ""), "notes": list(m["notes"]),
                      "url": it.get("itemWebUrl", ""), "condition": it.get("condition", ""),
                      "promo": bool(m.get("promo")), "need_era": bool(m.get("need_era"))})
    deals.sort(key=lambda d: d["pct"], reverse=True)
    print(f"Matched {matched} listings to your want list; {len(deals)} cleared the discount bar")
    for d in deals[:60]:   # full detail in the log so you can sanity-check
        print(f"  {d['pct']:.0f}% off{' [AUCTION]' if d['auction'] else ''} | {d['card']['set']} "
              f"#{d['card']['number']} {d['card']['name']} | ${d['total']:.2f} vs ${d['card']['market']:.2f} "
              f"| {d['condition'][:12]} | {d['title'][:70]}")
    keep, checks = [], 0
    for d in deals:
        if len(keep) >= DIGEST_SIZE or checks >= MAX_CHECKS:
            break
        checks += 1
        ok, notes, year = verify_item(token, d["iid"], d["card"], d["promo"], d["need_era"])
        if not ok:
            print(f"  skipped: {d['title'][:60]} | {notes[0]}")
            seen[d["iid"]] = now.isoformat()
            continue
        d["notes"] += notes
        d["year"] = year
        keep.append(d)
    sent = send_digest(keep, dry)
    for d in sent:
        seen[d["iid"]] = now.isoformat()
    alerts = len(sent)
    if not keep:
        missing = sum(1 for v in want.values() for c in v if not c["owned"])
        bar = int(DISCOUNT_THRESHOLD * 100)
        if deals:
            what = f"{len(deals)} cleared the {bar}% bar but all looked like reprints"
        else:
            what = f"none cleared the {bar}% bar"
        send_heartbeat(f"Ran fine. Scanned {len(items)} listings, {matched} matched your "
                       f"{missing} missing cards, {what}.", dry)
    if len(deals) > checks:
        print(f"{len(deals) - checks} more deals not inspected this run")
    # prune state older than 30 days
    cutoff = now - timedelta(days=30)
    seen = {k: v for k, v in seen.items() if datetime.fromisoformat(v) > cutoff}
    if not dry:
        STATE_PATH.write_text(json.dumps(seen))
    print(f"Alerts: {alerts}")


def selftest():
    def card(st, name, n, mk, owned):
        return {"set": st, "name": name, "number": n, "market": mk, "owned": owned}
    idx = {
        "2/132": [card("Gym Heroes", "Brock's Rhydon", "2", 40, True),
                  card("Gym Challenge", "Blaine's Charizard", "2", 586, False)],
        "6/132": [card("Gym Heroes", "Lt. Surge's Electabuzz", "6", 53, False),
                  card("Gym Challenge", "Giovanni's Machamp", "6", 85, False)],
        "121/132": [card("Gym Heroes", "Blaine's Gamble", "121", 10, True),
                    card("Gym Challenge", "Sabrina's Psychic Control", "121", 9, False)],
        "29/62": [card("Fossil", "Kabutops", "29", 8, False)],
        "4/82": [card("Team Rocket", "Dark Charizard", "4", 90, False)],
    }
    cases = [  # (title, expected card name or None)
        ("2000 Pokemon Gym Heroes Brock's Rhydon Holo #002/132", None),
        ("Brock\u2019s Rhydon 2/132 Gym Challenge Holo", None),
        ("Blaine's Gamble 121/132 Gym Heroes Regular", None),
        ("Giovanni's Machamp 6/132 Gym Challenge Holo Rare", "Giovanni's Machamp"),
        ("Lt. Surge's Electabuzz 6/132 Gym Heroes Rare", "Lt. Surge's Electabuzz"),
        ("Pokemon card 6/132 wotc", "Lt. Surge's Electabuzz"),      # both unowned: flagged unclear
        ("Pokemon card 2/132 wotc", None),                           # might be one you own
        ("Rocket's Zapdos 15/132 25th Anniversary Holo", None),
        ("Misty 018/132 Gym Heroes Gold Holo 30th Anniversary", None),
        ("PSA 9 Kabutops 29/62", None),
        ("Lot of 10 fossil cards 29/62 3/62", None),
        ("Pokemon Fossil Kabutops 29/62 Holo NM", "Kabutops"),
        ("Mystery holo 4/82 Team Rocket", "Dark Charizard"),
        ("Kabutops 28/62", None),
        ("Pokemon Kabutops 29/64 Neo", None),
    ]
    ok = True
    for t, expect in cases:
        m = match_title(t, idx)
        got = m["card"]["name"] if m else None
        good = got == expect
        ok &= good
        print(f"{'.' if good else 'X'} {t!r} -> {got}" + (f" {m['notes']}" if m and m["notes"] else ""))
    pn = [("1","Pikachu",False),("3","Mewtwo",False),("4","Pikachu",True),("5","Dragonite",False),
          ("8","Mew",True),("9","Mew",False),("10","Meowth",False),("11","Eevee",False),
          ("12","Mewtwo",False),("13","Venusaur",False),("14","Mewtwo",True),("18","Team Rocket's Meowth",True),
          ("25","Flying Pikachu",False),("26","Pikachu",False),("27","Pikachu",True),("28","Surfing Pikachu",False)]
    pidx = {f"{n}/promo": [card(PROMO_SET, nm, n, 20, ow)] for n, nm, ow in pn}
    pcases = [  # (title, expected (name, need_era) or None)
        ("Pokemon Dragonite Black Star Promo WOTC Holo", ("Dragonite", False)),
        ("Dragonite Black Star Promo Holo Rare", ("Dragonite", True)),
        ("Dragonite 5 Black Star Promo", ("Dragonite", True)),
        ("Pikachu SWSH Black Star Promo", None),
        ("Pikachu V Black Star Promo SWSH061", None),
        ("Pikachu Black Star Promo WOTC", None),                      # which Pikachu?
        ("Pikachu #26 Black Star Promo Wizards", ("Pikachu", False)),
        ("Pikachu #27 Black Star Promo Wizards", None),               # you own 27
        ("Mew #9 Black Star Promo 2000", ("Mew", False)),
        ("Mew Black Star Promo Wizards", None),                        # 8 owned, 9 not: ambiguous
        ("Mewtwo #14 Black Star Promo Wizards", None),                 # owned
        ("Mewtwo Black Star Promo Wizards 3", None),                    # bare 3 is not a number marker
        ("Team Rocket's Meowth #18 Black Star Promo WOTC", None),
        ("Meowth Black Star Promo WOTC 2000", ("Meowth", False)),
        ("Flying Pikachu Black Star Promo Wizards", ("Flying Pikachu", False)),
        ("Pikachu Surfing Black Star Promo #28 WOTC", ("Surfing Pikachu", False)),
        ("Surfing Pikachu #26 Black Star Promo WOTC", None),           # number disagrees
        ("PSA 9 Dragonite Black Star Promo", None),
        ("Dragonite holo rare wotc", None),                            # no 'promo'
        ("Eevee Black Star Promo Japanese", None),
        ("Venusaur #3 Black Star Promo WOTC", None),                   # #3 is Mewtwo
        ("Eevee Black Star Promo 58/102 WOTC", None),
    ]
    for t, expect in pcases:
        m = match_promo(t, pidx)
        got = (m["card"]["name"], m["need_era"]) if m else None
        good = got == expect
        ok &= good
        print(f"{'.' if good else 'X'} {t!r} -> {got}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    selftest() if a.selftest else run(a.dry_run)
