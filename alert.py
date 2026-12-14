"""Prague Listing Alert Agent for ResiCo.

Runs every 10 minutes on GitHub Actions. It pulls flats for sale in Prague 1, 2, 3 and 10
from Sreality, applies the spec's filters, asks Claude for a verdict on each new match,
and emails it. State (listings already seen) lives in seen.json, kept in the Actions cache.

Logs are public in a public repo, so this script prints counts only, never listing details.
"""

import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------- settings
PRAGUE = ZoneInfo("Europe/Prague")
STATE_FILE = "seen.json"

DEFAULT_CAP = 145_000          # CZK per m2
CAP_BY_DISTRICT = {1: 150_000}  # Prague 1 gets a higher cap
MIN_M2, MAX_M2 = 50, 95
WHATSAPP_SCORE = 5              # used once WhatsApp is switched on

# district number -> (Sreality district id, priority, cadastral areas)
AREAS = {
    2: (5002, 1, ["Vinohrady", "Nové Město", "Vyšehrad", "Nusle"]),
    3: (5003, 2, ["Žižkov", "Vinohrady"]),
    1: (5001, 3, ["Staré Město", "Nové Město", "Malá Strana", "Josefov", "Hradčany"]),
    10: (5010, 4, ["Vinohrady", "Vršovice"]),
}

SUB_SLUG = {2: "1+kk", 3: "1+1", 4: "2+kk", 5: "2+1", 6: "3+kk", 7: "3+1", 8: "4+kk",
            9: "4+1", 10: "5+kk", 11: "5+1", 12: "6-a-vice", 16: "atypicky"}

API = "https://www.sreality.cz/api/cs/v2/estates"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal listing alert; low volume)"}

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
EMAIL_FROM = os.environ.get("GMAIL_ADDRESS", "")
EMAIL_TO = [a.strip() for a in os.environ.get("ALERT_TO", EMAIL_FROM).split(",") if a.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"listings": {}, "last_digest": "", "empty_runs": 0, "health_sent": ""}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------------------------------------------------------------- Sreality
def fetch_district(district_id, max_price, simple=False):
    """All flats for sale in one district inside the size and price band.
    simple=True drops the server-side size/price filters (they are applied in parse() anyway)."""
    out, page = [], 1
    while page <= (20 if simple else 10):
        params = {
            "category_main_cb": 1,          # flats
            "category_type_cb": 1,          # sale
            "locality_region_id": 10,       # Praha
            "locality_district_id": district_id,
            "per_page": 60,
            "page": page,
            "tms": int(time.time() * 1000),
        }
        if not simple:
            params["usable_area"] = f"{MIN_M2}|{MAX_M2}"
            params["czk_price_summary_order2"] = f"0|{max_price}"
        r = requests.get(API, params=params, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        estates = r.json().get("_embedded", {}).get("estates", [])
        out.extend(estates)
        if len(estates) < 60:
            break
        page += 1
        time.sleep(1)
    return out


def discover():
    """Print the shape of Sreality's newer v1 search feed so the parser can be adapted.
    Only public listing data is printed."""
    base = "https://www.sreality.cz/api/v1/estates/search"
    tries = [
        {"category_main_cb": 1, "category_type_cb": 1, "locality_region_id": 10, "locality_district_id": 5002, "per_page": 3, "offset": 0},
        {"category_main_cb": 1, "category_type_cb": 1, "locality_region_id": 10, "per_page": 3},
        {"per_page": 3},
    ]
    for i, params in enumerate(tries, 1):
        try:
            r = requests.get(base, params=params, headers=HEADERS, timeout=30)
            print(f"Discover {i}: HTTP {r.status_code}, {len(r.content)} bytes, params {params}")
            if r.status_code != 200:
                continue
            data = r.json()
            print("  top-level keys:", list(data)[:20] if isinstance(data, dict) else type(data).__name__)
            items = None
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        items = v; print(f"  listings under key '{k}', {len(v)} items"); break
                    if isinstance(v, dict):
                        for k2, v2 in v.items():
                            if isinstance(v2, list) and v2 and isinstance(v2[0], dict):
                                items = v2; print(f"  listings under '{k}.{k2}', {len(v2)} items"); break
                    if items: break
                for k in ("pagination", "result_size", "total", "count", "meta"):
                    if k in data:
                        print(f"  {k}: {json.dumps(data[k], ensure_ascii=False)[:300]}")
            if items:
                print("  first listing:", json.dumps(items[0], ensure_ascii=False)[:2500])
                hid = items[0].get("hash_id") or items[0].get("id") or items[0].get("hashId")
                if hid:
                    d = requests.get(f"https://www.sreality.cz/api/v1/estates/{hid}", headers=HEADERS, timeout=30)
                    print(f"  detail HTTP {d.status_code}:", d.text[:2500] if d.status_code == 200 else "")
            return
        except Exception as exc:
            print(f"Discover {i} failed: {type(exc).__name__}: {exc}")


def probe():
    """Print what Sreality answers to the simplest request, to diagnose blocks or API changes."""
    try:
        r = requests.get(API, params={"category_main_cb": 1, "category_type_cb": 1, "per_page": 1},
                         headers=HEADERS, timeout=30)
        print(f"Probe: HTTP {r.status_code}, type {r.headers.get('content-type', '?')}, "
              f"{len(r.content)} bytes, final URL host {requests.utils.urlparse(r.url).netloc}")
    except Exception as exc:
        print(f"Probe failed: {type(exc).__name__}")


def fetch_detail(hash_id):
    r = requests.get(f"{API}/{hash_id}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def listing_url(e):
    seo = e.get("seo", {})
    sub = SUB_SLUG.get(seo.get("category_sub_cb"), "x")
    return f"https://www.sreality.cz/detail/prodej/byt/{sub}/{seo.get('locality', 'x')}/{e['hash_id']}"


def parse(e):
    """Turn a raw Sreality item into a candidate dict, or None if it fails the basic rules."""
    name = e.get("name", "")
    locality = e.get("locality", "")
    m_area = re.search(r"(\d+)\s*m²", name)
    m_loc = re.search(r"Praha\s*(\d+)\s*-\s*([^,]+)", locality)
    if not m_area or not m_loc:
        return None
    area = int(m_area.group(1))
    district = int(m_loc.group(1))
    cad = m_loc.group(2).strip()
    if district not in AREAS or cad not in AREAS[district][2]:
        return None
    price = e.get("price_czk", {}).get("value_raw") or e.get("price") or 0
    if e.get("is_auction") or "podíl" in name.lower() or price < 500_000:
        return None
    if not (MIN_M2 <= area <= MAX_M2):
        return None
    per_m2 = price / area
    if per_m2 > CAP_BY_DISTRICT.get(district, DEFAULT_CAP):
        return None
    return {
        "id": str(e["hash_id"]), "name": name, "locality": locality, "district": district,
        "cadastral": cad, "priority": AREAS[district][1], "area": area, "price": int(price),
        "per_m2": int(per_m2), "url": listing_url(e),
    }


def detail_fields(detail):
    items = {i.get("name", ""): i.get("value") for i in detail.get("items", [])}
    text = (detail.get("text") or {}).get("value", "")
    images = []
    for img in (detail.get("_embedded", {}).get("images") or [])[:4]:
        links = img.get("_links", {})
        href = (links.get("view") or links.get("self") or {}).get("href")
        if href:
            images.append(href)
    return items, text, images


# ---------------------------------------------------------------- Claude
SCORING_PROMPT = """You assess Prague flats for ResiCo, a company that buys flats of about 70 m2
in Prague 1, 2, 3 and Vinohrady/Vrsovice in Prague 10, refurbishes them and sells them.
Purchase assumption is about CZK 141,000 per m2. Personal ownership (osobni) only.
Good fits: original or dated condition needing a full refurbishment, upper floors with a lift,
good street, clean title. Poor fits: ground floor, tenant in place, encumbrances, area inflated
by cellar/terrace/garden, already renovated (little margin left).

Reply with JSON only, no other text:
{"condition": "...", "ownership": "...", "floor_lift": "...", "area_check": "...",
 "red_flags": "...", "fit": "flip | long-term let | pass - one line of reasoning", "score": 1-10}"""


def score(c, items, text, images):
    import anthropic
    client = anthropic.Anthropic()
    facts = "\n".join(f"{k}: {v}" for k, v in items.items() if isinstance(v, (str, int, float)))
    body = (f"{c['name']}\n{c['locality']}\nPrice CZK {c['price']:,} ({c['per_m2']:,}/m2)\n\n"
            f"Key fields:\n{facts}\n\nDescription:\n{text[:4000]}")

    def ask(with_images):
        content = [{"type": "text", "text": body}]
        if with_images:
            content += [{"type": "image", "source": {"type": "url", "url": u}} for u in images]
        msg = client.messages.create(model=MODEL, max_tokens=600, system=SCORING_PROMPT,
                                     messages=[{"role": "user", "content": content}])
        raw = msg.content[0].text
        return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])

    try:
        return ask(bool(images))
    except Exception:
        try:
            return ask(False)
        except Exception as exc:
            return {"fit": f"Claude scoring failed ({type(exc).__name__})", "score": 0}


# ---------------------------------------------------------------- email
def send_email(subject, html):
    if DRY_RUN:
        print(f"[dry run] would email: {len(subject)}-char subject")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, EMAIL_FROM, ", ".join(EMAIL_TO)
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(EMAIL_FROM, os.environ["GMAIL_APP_PASSWORD"])
        s.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())


def label(c):
    return f"P{c['district']} · {c['cadastral']} · {c['area']} m²"


def alert_html(c, v, image, old_price=None):
    drop = (f"<p><b>Price drop:</b> CZK {old_price:,} → {c['price']:,}</p>" if old_price else "")
    rows = "".join(f"<tr><td><b>{escape(k.replace('_', ' ').title())}</b></td><td>{escape(str(v.get(k, '')))}</td></tr>"
                   for k in ["condition", "ownership", "floor_lift", "area_check", "red_flags", "fit", "score"])
    img = f'<p><img src="{escape(image)}" width="480"></p>' if image else ""
    return (f"<h3>{escape(c['name'])}</h3><p>{escape(c['locality'])} · priority {c['priority']}</p>"
            f"<p><b>CZK {c['price']:,}</b> · {c['per_m2']:,} CZK/m²</p>{drop}{img}"
            f"<table cellpadding='4'>{rows}</table>"
            f"<p><a href='{escape(c['url'])}'>Open on Sreality</a></p>")


def digest_html(entries):
    rows = "".join(
        f"<tr><td>P{e['district']}</td><td>{escape(e['cadastral'])}</td><td>{e['area']} m²</td>"
        f"<td>{e['price']:,}</td><td>{e['per_m2']:,}</td><td>{e.get('score', '')}</td>"
        f"<td>{escape(str(e.get('fit', '')))}</td><td><a href='{escape(e['url'])}'>link</a></td></tr>"
        for e in entries)
    return ("<table cellpadding='4' border='1' style='border-collapse:collapse'>"
            "<tr><th>District</th><th>Area</th><th>Size</th><th>Price CZK</th><th>CZK/m²</th>"
            f"<th>Score</th><th>Fit</th><th></th></tr>{rows}</table>")


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    listings = state["listings"]
    first_run = not listings
    now = datetime.now(PRAGUE)
    today = now.strftime("%Y-%m-%d")

    raw_total, candidates = 0, []
    for district, (did, _, _) in AREAS.items():
        max_price = MAX_M2 * CAP_BY_DISTRICT.get(district, DEFAULT_CAP)
        try:
            estates = fetch_district(did, max_price)
        except Exception as exc:
            print(f"District {district}: filtered fetch failed ({exc}); retrying without filters")
            try:
                estates = fetch_district(did, max_price, simple=True)
            except Exception as exc2:
                print(f"District {district}: fetch failed ({exc2})")
                continue
        raw_total += len(estates)
        candidates += [c for c in (parse(e) for e in estates) if c]
        time.sleep(1)

    print(f"Fetched {raw_total} listings, {len(candidates)} pass price/size/area rules")

    # Health check: nothing at all came back
    if raw_total == 0:
        probe()
        discover()
        state["empty_runs"] = state.get("empty_runs", 0) + 1
        if state["empty_runs"] >= 6 and state.get("health_sent") != today:
            send_email("Listing alert: no listings found for an hour",
                       "<p>Sreality returned nothing for 6 runs in a row. The API may have changed.</p>")
            state["health_sent"] = today
        save_state(state)
        return
    state["empty_runs"] = 0

    new_alerts = 0
    baseline = []
    for c in sorted(candidates, key=lambda x: (x["priority"], x["per_m2"])):
        prev = listings.get(c["id"])
        old_price = None
        if prev:
            if c["price"] >= prev["price"]:
                continue                      # already alerted, no drop
            old_price = prev["price"]

        try:
            items, text, images = detail_fields(fetch_detail(c["id"]))
        except Exception:
            items, text, images = {}, "", []
        ownership = str(items.get("Vlastnictví", ""))
        record = {**c, "first_seen": prev["first_seen"] if prev else today, "day": today}

        if "družstev" in ownership.lower():
            listings[c["id"]] = {**record, "excluded": "družstevní"}
            continue

        if first_run:
            record["digested"] = True         # already sent in the go-live email
            baseline.append(record)
            listings[c["id"]] = record
            continue

        verdict = score(c, items, text, images)
        record.update({"score": verdict.get("score", 0), "fit": verdict.get("fit", "")})
        listings[c["id"]] = record
        prefix = "Price drop · " if old_price else ""
        subject = f"🏠 {prefix}{label(c)} · {c['per_m2'] // 1000}k/m² · Claude {verdict.get('score', '?')}/10"
        send_email(subject, alert_html(c, verdict, images[0] if images else None, old_price))
        new_alerts += 1
        time.sleep(1)

    if baseline:
        send_email(f"Listing alert is live: {len(baseline)} flats currently match",
                   "<p>These match the filters today. From now on you'll get an email for each new "
                   "match, with Claude's verdict.</p>" + digest_html(baseline))

    # 7:00 digest of yesterday's matches
    if now.hour >= 7 and state.get("last_digest") != today and not first_run:
        yesterday = [e for e in listings.values()
                     if e.get("day") and e["day"] < today and e["day"] >= state.get("last_digest", "")
                     and not e.get("excluded") and e.get("digested") is not True]
        if yesterday:
            yesterday.sort(key=lambda e: (e["priority"], -int(e.get("score") or 0)))
            send_email(f"Daily digest: {len(yesterday)} matches", digest_html(yesterday))
            for e in yesterday:
                e["digested"] = True
        state["last_digest"] = today

    save_state(state)
    print(f"Sent {new_alerts} alerts" + (f"; baseline of {len(baseline)}" if baseline else ""))


if __name__ == "__main__":
    sys.exit(main())
