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

API = "https://www.sreality.cz/api/v1/estates"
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


# ---------------------------------------------------------------- Sreality (v1 feed)
def fetch_district(district_id):
    """All flats for sale in one Prague district (the feed returns 100 per page)."""
    out, offset = [], 0
    while offset < 3000:
        params = {"category_main_cb": 1, "category_type_cb": 1, "locality_region_id": 10,
                  "locality_district_id": district_id, "limit": 100, "offset": offset}
        r = requests.get(f"{API}/search", params=params, headers=HEADERS, timeout=40)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        data = r.json()
        results = data.get("results") or []
        out.extend(results)
        total = (data.get("pagination") or {}).get("total", 0)
        offset += len(results)
        if not results or offset >= total:
            break
        time.sleep(1)
    return out


def fetch_detail(hash_id):
    r = requests.get(f"{API}/{hash_id}", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json().get("result") or {}


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, dict):
        for k in ("value_raw", "value", "amount"):
            if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool):
                return v[k]
    return None


def find_price(e):
    for k in ("price_czk", "price_summary_czk", "price", "price_total_czk"):
        n = _num(e.get(k))
        if n:
            return n
    for k, v in e.items():   # any other price-like field that is a whole-flat amount
        if "price" in k and "m2" not in k and "unit" not in k:
            n = _num(v)
            if n and n > 100_000:
                return n
    return None


def listing_url(e, loc):
    sub = (e.get("category_sub_cb") or {}).get("name", "byt").replace(" ", "-")
    slug = "-".join(s for s in (loc.get("city_seo_name"), loc.get("citypart_seo_name"),
                                loc.get("street_seo_name")) if s) or "praha"
    return f"https://www.sreality.cz/detail/prodej/byt/{sub}/{slug}/{e['hash_id']}"


STATS = {"no_price": 0, "keys_shown": False}


def parse(e):
    """Turn a raw listing into a candidate dict, or None if it fails the basic rules."""
    name = e.get("advert_name") or e.get("name") or ""
    loc = e.get("locality") or {}
    m_area = re.search(r"(\d+)\s*m²", name)
    district_text = loc.get("district") or ""
    m_d = re.search(r"Praha\s*(\d+)", district_text)
    cad = (loc.get("citypart") or "").strip()
    if not m_area or not m_d:
        return None
    area, district = int(m_area.group(1)), int(m_d.group(1))
    if district not in AREAS or cad not in AREAS[district][2]:
        return None
    if not (MIN_M2 <= area <= MAX_M2):
        return None
    lname = name.lower()
    if "podíl" in lname or "draž" in lname or any("auction" in k and e.get(k) for k in e):
        return None
    price = find_price(e)
    if not price:
        STATS["no_price"] += 1
        return None
    if price < 500_000:
        return None
    per_m2 = price / area
    if per_m2 > CAP_BY_DISTRICT.get(district, DEFAULT_CAP):
        return None
    street = loc.get("street") or ""
    images = ["https:" + u if u.startswith("//") else u for u in (e.get("advert_images") or [])][:4]
    return {
        "id": str(e["hash_id"]), "name": name,
        "locality": ", ".join(s for s in (street, f"{district_text} - {cad}") if s),
        "district": district, "cadastral": cad, "priority": AREAS[district][1], "area": area,
        "price": int(price), "per_m2": int(per_m2), "url": listing_url(e, loc), "images": images,
        "source": "Sreality",
    }


def _find_named(obj, words):
    """Look through the detail record for a field whose key mentions one of `words`."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if any(w in k.lower() for w in words):
                if isinstance(v, dict) and "name" in v:
                    return str(v["name"])
                if isinstance(v, (str, int)):
                    return str(v)
            found = _find_named(v, words)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_named(v, words)
            if found:
                return found
    return ""


def _strip(obj):
    """Detail record without images and long text, for Claude's key fields."""
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items()
                if "image" not in k and k not in ("advert_description",) and v not in (None, "", [], {})}
    if isinstance(obj, list):
        return [_strip(v) for v in obj[:10]]
    return obj


def detail_fields(detail):
    ownership = _find_named(detail, ("ownership", "vlastnictvi", "vlastnictví"))
    text = detail.get("advert_description") or ""
    facts = json.dumps(_strip(detail), ensure_ascii=False)[:5000]
    return ownership, text, facts


# ---------------------------------------------------------------- Bezrealitky (GraphQL feed)
BZ_API = "https://api.bezrealitky.cz/graphql/"
BZ_HEADERS = {"Content-Type": "application/json", "Accept": "application/json", **HEADERS}
BZ_LIST_FULL = """
query AdvertList($limit: Int, $offset: Int) {
  listAdverts(offerType: [PRODEJ], estateType: [BYT], regionOsmIds: ["R435541"],
              ownership: [OSOBNI], surfaceFrom: %d, surfaceTo: %d,
              limit: $limit, offset: $offset, order: TIMEORDER_DESC) {
    totalCount
    list { id uri price surface address(locale: CS) disposition ownership }
  }
}""" % (MIN_M2, MAX_M2)
BZ_LIST_MINIMAL = """
query AdvertList($limit: Int, $offset: Int) {
  listAdverts(offerType: [PRODEJ], estateType: [BYT], regionOsmIds: ["R435541"],
              limit: $limit, offset: $offset, order: TIMEORDER_DESC) {
    totalCount
    list { id uri price surface address(locale: CS) }
  }
}"""
BZ_DETAIL = """
query Advert($id: ID!) {
  advert(id: $id) { description(locale: CS) ownership etage lift condition }
}"""


def _bz_post(query, variables):
    r = requests.post(BZ_API, json={"query": query, "variables": variables}, headers=BZ_HEADERS, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    data = r.json()
    if data.get("errors"):
        raise RuntimeError("; ".join(e.get("message", "?") for e in data["errors"])[:400])
    return data["data"]


def fetch_bezrealitky():
    for label, query in (("full", BZ_LIST_FULL), ("minimal", BZ_LIST_MINIMAL)):
        try:
            out, offset = [], 0
            while offset < 3000:
                d = _bz_post(query, {"limit": 100, "offset": offset})["listAdverts"]
                batch = d.get("list") or []
                out += batch
                offset += len(batch)
                if not batch or offset >= (d.get("totalCount") or 0):
                    break
                time.sleep(1)
            return out
        except Exception as exc:
            print(f"Bezrealitky {label} query failed: {exc}")
    return []


BZ_CITYPART = {"Vinohrady": 2, "Nové Město": 1, "Vyšehrad": 2, "Žižkov": 3, "Staré Město": 1,
               "Malá Strana": 1, "Josefov": 1, "Hradčany": 1, "Vršovice": 10}


def parse_bz(a):
    addr = a.get("address") or ""
    m = re.search(r"Praha\s*(\d*)\s*[-–]\s*([^,]+)", addr)
    area, price = a.get("surface"), a.get("price")
    if not m or not area or not price:
        return None
    cad = m.group(2).strip()
    if m.group(1):
        district = int(m.group(1))
        if district not in AREAS or cad not in AREAS[district][2]:
            return None
    else:
        # Bezrealitky gives only the city part; Nusle is left out because most of it is Prague 4
        district = BZ_CITYPART.get(cad)
        if not district:
            return None
    area = float(area)
    if not (MIN_M2 <= area <= MAX_M2) or price < 500_000:
        return None
    if "DRUZ" in str(a.get("ownership") or "").upper():
        return None
    per_m2 = price / area
    if per_m2 > CAP_BY_DISTRICT.get(district, DEFAULT_CAP):
        return None
    img = None
    disp = str(a.get("disposition") or "").replace("DISP_", "").replace("_", "+").lower()
    return {
        "id": f"bz-{a['id']}", "name": f"Prodej bytu {disp} {int(area)} m²".replace("  ", " "),
        "locality": addr, "district": district, "cadastral": cad, "priority": AREAS[district][1],
        "area": int(area), "price": int(price), "per_m2": int(per_m2), "source": "Bezrealitky",
        "url": f"https://www.bezrealitky.cz/nemovitosti-byty-domy/{a.get('uri') or a['id']}",
        "images": [img] if img else [],
    }


def bz_detail(bz_id):
    try:
        d = _bz_post(BZ_DETAIL, {"id": bz_id.removeprefix("bz-")})["advert"] or {}
    except Exception as exc:
        return "", "", f"(details unavailable: {exc})", []
    imgs = []
    facts = json.dumps({k: d.get(k) for k in ("ownership", "etage", "lift", "condition")}, ensure_ascii=False)
    return str(d.get("ownership") or ""), d.get("description") or "", facts, imgs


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


def score(c, facts, text, images):
    import anthropic
    client = anthropic.Anthropic()
    body = (f"{c['name']}\n{c['locality']}\nPrice CZK {c['price']:,} ({c['per_m2']:,}/m2)\n\n"
            f"Key fields:\n{facts}\n\nDescription:\n{text[:4000]}")

    def ask(with_images):
        content = [{"type": "text", "text": body}]
        if with_images:
            content += [{"type": "image", "source": {"type": "url", "url": u}} for u in images]
        msg = client.messages.create(model=MODEL, max_tokens=2000, system=SCORING_PROMPT,
                                     thinking={"type": "between_tools"},
                                     messages=[{"role": "user", "content": content}])
        raw = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")
        if "{" not in raw:
            raise ValueError(f"no JSON in reply (stop_reason={msg.stop_reason}, "
                             f"blocks={[getattr(b, 'type', '?') for b in msg.content]}, text={raw[:200]!r})")
        return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])

    try:
        return ask(bool(images))
    except Exception:
        try:
            return ask(False)
        except Exception as exc:
            print(f"Claude scoring failed: {type(exc).__name__}: {str(exc)[:300]}")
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


def card_html(c, v, image, old_price=None):
    drop = (f"<p><b>Price drop:</b> CZK {old_price:,} → {c['price']:,}</p>" if old_price else "")
    rows = "".join(f"<tr><td><b>{escape(k.replace('_', ' ').title())}</b></td><td>{escape(str(v.get(k, '')))}</td></tr>"
                   for k in ["condition", "ownership", "floor_lift", "area_check", "red_flags", "fit", "score"])
    img = f'<p><img src="{escape(image)}" width="420"></p>' if image else ""
    return (f"<hr><h3>P{c['district']} · {escape(c['cadastral'])} · {escape(c['name'])}</h3>"
            f"<p>{escape(c['locality'])} · priority {c['priority']} · {escape(c.get('source', ''))}</p>"
            f"<p><b>CZK {c['price']:,}</b> · {c['per_m2']:,} CZK/m²</p>{drop}{img}"
            f"<table cellpadding='4'>{rows}</table>"
            f"<p><a href='{escape(c['url'])}'>Open listing</a></p>")


def table_html(entries):
    rows = "".join(
        f"<tr><td>P{e['district']}</td><td>{escape(e['cadastral'])}</td><td>{e['area']} m²</td>"
        f"<td>{e['price']:,}</td><td>{e['per_m2']:,}</td><td>{escape(e.get('source', ''))}</td>"
        f"<td><a href='{escape(e['url'])}'>link</a></td></tr>"
        for e in entries)
    return ("<table cellpadding='4' border='1' style='border-collapse:collapse'>"
            "<tr><th>District</th><th>Area</th><th>Size</th><th>Price CZK</th><th>CZK/m²</th>"
            f"<th>Source</th><th></th></tr>{rows}</table>")


def details_for(c):
    """ownership, description, key facts, photo URLs for one candidate."""
    if c.get("source") == "Bezrealitky":
        own, text, facts, imgs = bz_detail(c["id"])
        return own, text, facts, imgs or c.get("images", [])
    try:
        own, text, facts = detail_fields(fetch_detail(c["id"]))
    except Exception:
        own, text, facts = "", "", ""
    return own, text, facts, c.get("images", [])


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    listings = state["listings"]
    now = datetime.now(PRAGUE)
    today = now.strftime("%Y-%m-%d")
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    test_verdict = os.environ.get("TEST_VERDICT", "") == "1"

    # Two UTC triggers cover 8:00 Prague in winter and summer; run once, between 8:00 and 9:59.
    if scheduled and (now.hour not in (8, 9) or state.get("last_run") == today):
        print("Not the morning slot, skipping")
        return

    sr_total, candidates = 0, []
    for district, (did, _, _) in AREAS.items():
        try:
            estates = fetch_district(did)
        except Exception as exc:
            print(f"Sreality district {district}: fetch failed ({exc})")
            continue
        sr_total += len(estates)
        candidates += [c for c in (parse(e) for e in estates) if c]
        time.sleep(1)
    bz_raw = fetch_bezrealitky()
    bz = [c for c in (parse_bz(a) for a in bz_raw) if c]
    if bz_raw and not bz:
        print("Bezrealitky sample addresses:", [a.get("address") for a in bz_raw[:5]],
              "sample surface/price:", [(a.get("surface"), a.get("price")) for a in bz_raw[:3]])
    candidates += bz
    print(f"Sreality {sr_total} fetched; Bezrealitky {len(bz_raw)} fetched; "
          f"{len(candidates)} pass the rules ({len(bz)} from Bezrealitky)")

    candidates.sort(key=lambda x: (x["priority"], x["per_m2"]))

    if test_verdict:
        for c in candidates:
            own, text, facts, imgs = details_for(c)
            if "družstev" in own.lower() or "DRUZ" in own.upper():
                continue
            v = score(c, facts, text, imgs)
            send_email(f"TEST verdict · {label(c)} · Claude {v.get('score', '?')}/10",
                       card_html(c, v, imgs[0] if imgs else None))
            print(f"Test verdict sent (score {v.get('score', '?')})")
            break
        return

    bz_first = not any(k.startswith("bz-") for k in listings)
    scored, baseline = [], []
    for c in candidates:
        prev = listings.get(c["id"])
        old_price = None
        if prev:
            if c["price"] >= prev["price"]:
                continue
            old_price = prev["price"]
        images = c.pop("images", [])
        record = {**c, "first_seen": prev["first_seen"] if prev else today, "day": today}
        if c.get("source") == "Bezrealitky" and bz_first:
            baseline.append(record); listings[c["id"]] = record
            continue
        own, text, facts, imgs = details_for({**c, "images": images})
        if "družstev" in own.lower() or "DRUZ" in own.upper():
            listings[c["id"]] = {**record, "excluded": "družstevní"}
            continue
        v = score(c, facts, text, imgs)
        record.update({"score": v.get("score", 0), "fit": v.get("fit", "")})
        listings[c["id"]] = record
        scored.append((c, v, imgs[0] if imgs else None, old_price))
        time.sleep(1)

    scored.sort(key=lambda t: (-int(t[1].get("score") or 0), t[0]["priority"]))
    warn = ("<p><b>Warning:</b> Sreality returned no listings today; its feed may have changed.</p>"
            if sr_total == 0 else "")
    if scored:
        body = warn + "".join(card_html(*t) for t in scored)
        subject = (f"🏠 {len(scored)} new match{'es' if len(scored) != 1 else ''} · "
                   f"top: {label(scored[0][0])} · Claude {scored[0][1].get('score', '?')}/10")
    else:
        body = warn + "<p>No new matching flats since the last report.</p>"
        subject = "Listing alert: no new matches today"
    if baseline:
        body += (f"<hr><h3>Bezrealitky added as a source: {len(baseline)} flats currently match</h3>"
                 + table_html(baseline))
    send_email(subject, body)

    if scheduled:
        state["last_run"] = today
    save_state(state)
    print(f"Report sent: {len(scored)} scored" + (f", Bezrealitky baseline {len(baseline)}" if baseline else ""))


def label(c):
    return f"P{c['district']} · {c['cadastral']} · {c['area']} m²"


if __name__ == "__main__":
    sys.exit(main())
