"""Stages 1-2 of creator discovery: web search -> candidates -> prefilter.

Neither stage touches Instagram. Stage 1 finds pages that name food
reviewers in a metro, reads them in a real browser, and has one
structured-output call turn the page text into handles with a source URL
and a verbatim quote. Stage 2 is one cheap classification call per batch
of handles: person or not, food reviewer or not, this metro or not.

Three angles per metro, each a different kind of source:
  press   -- local press and listicles, found by a bounded web-search call
  trust   -- pages arguing about which accounts are honest or sponsored,
             found the same way
  reddit  -- Reddit threads, found through Reddit's own search in the
             browser (Reddit blocks Anthropic's crawler, so its threads
             never appear in the web-search tool's results)

The model's search call only returns URLs. It does not read the pages:
listicles usually carry the handle inside an embed or a link, not in the
prose, and a model reading fetched text either misses it or guesses. The
browser reads the page, and every instagram.com/<handle> link on it is a
handle for certain. Reddit's JS challenge and its "network security"
block both trip on headless, hence a visible window.
"""

import json
import os
import re
import sys
from pathlib import Path

import anthropic

from . import pace, usage

# Opus 5.5 since 2026-10-05: the Opus 5 work at 20% lower prices. Its effort
# defaults to medium (Opus 5's was high), so every call sets it explicitly.
DEFAULT_MODEL = "claude-opus-5-5"
# On a refusal the API re-runs the request on a fallback model inside the
# same call ("default" routes by refusal category). Not on the Batch API.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def create(client, kind, ref=None, **kw):
    """messages.create on the discovery model, with the refusal fallback,
    logged to api_calls."""
    resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kw)
    usage.record(kind, resp.model, resp.usage, ref=ref)
    if resp.stop_reason == "refusal":   # declined by the whole fallback chain
        raise RuntimeError("%s declined (%s)" % (kind, getattr(
            getattr(resp, "stop_details", None), "category", None)))
    return resp

# slug -> how the metro is written in a search query. The slug is what the
# CLI takes and what candidates.city stores.
CITIES = {
    "portland": "Portland, Oregon",
    "seattle": "Seattle",
    "austin": "Austin, Texas",
    "miami": "Miami",
    "new-orleans": "New Orleans",
    "nyc": "New York City",
    "boston": "Boston",
    "chicago": "Chicago",
    "phoenix": "Phoenix, Arizona",
    "minneapolis": "Minneapolis",
    "nashville": "Nashville",
    "philadelphia": "Philadelphia",
    "dc": "Washington, DC",
    "denver": "Denver, Colorado",
    "atlanta": "Atlanta, Georgia",
    # Northern California (2026-10-14)
    "san-francisco": "San Francisco, California",
    "san-jose": "San Jose, California",
    "sacramento": "Sacramento, California",
    # The rest of the 50 biggest US metros -- Los Angeles, San Diego, the
    # Inland Empire and Seattle already have hand-picked creators -- then one
    # city for each state still without any (2026-10-31)
    "dallas": "Dallas-Fort Worth, Texas",
    "houston": "Houston, Texas",
    "san-antonio": "San Antonio, Texas",
    "detroit": "Detroit, Michigan",
    "tampa": "Tampa Bay, Florida",
    "orlando": "Orlando, Florida",
    "jacksonville": "Jacksonville, Florida",
    "baltimore": "Baltimore, Maryland",
    "st-louis": "St. Louis, Missouri",
    "kansas-city": "Kansas City, Missouri",
    "charlotte": "Charlotte, North Carolina",
    "raleigh": "Raleigh-Durham, North Carolina",
    "pittsburgh": "Pittsburgh, Pennsylvania",
    "las-vegas": "Las Vegas, Nevada",
    "cincinnati": "Cincinnati, Ohio",
    "columbus": "Columbus, Ohio",
    "cleveland": "Cleveland, Ohio",
    "indianapolis": "Indianapolis, Indiana",
    "virginia-beach": "Virginia Beach, Virginia",
    "richmond": "Richmond, Virginia",
    "providence": "Providence, Rhode Island",
    "milwaukee": "Milwaukee, Wisconsin",
    "oklahoma-city": "Oklahoma City, Oklahoma",
    "memphis": "Memphis, Tennessee",
    "louisville": "Louisville, Kentucky",
    "salt-lake-city": "Salt Lake City, Utah",
    "hartford": "Hartford, Connecticut",
    "buffalo": "Buffalo, New York",
    "birmingham": "Birmingham, Alabama",
    "anchorage": "Anchorage, Alaska",
    "little-rock": "Little Rock, Arkansas",
    "wilmington-de": "Wilmington, Delaware",
    "honolulu": "Honolulu, Hawaii",
    "boise": "Boise, Idaho",
    "des-moines": "Des Moines, Iowa",
    "wichita": "Wichita, Kansas",
    "portland-maine": "Portland, Maine",
    "jackson-ms": "Jackson, Mississippi",
    "billings": "Billings, Montana",
    "omaha": "Omaha, Nebraska",
    "manchester-nh": "Manchester, New Hampshire",
    "jersey-city": "Jersey City, New Jersey",
    "albuquerque": "Albuquerque, New Mexico",
    "fargo": "Fargo, North Dakota",
    "sioux-falls": "Sioux Falls, South Dakota",
    "charleston-sc": "Charleston, South Carolina",
    "burlington-vt": "Burlington, Vermont",
    "charleston-wv": "Charleston, West Virginia",
    "cheyenne": "Cheyenne, Wyoming",
    # The whole state, where its city found under 8 candidates (2026-11-01):
    # Sioux Falls found none, Fargo two
    "alaska": "Alaska",
    "iowa": "Iowa",
    "mississippi": "Mississippi",
    "montana": "Montana",
    "new-hampshire": "New Hampshire",
    "north-dakota": "North Dakota",
    "south-dakota": "South Dakota",
    "vermont": "Vermont",
    "west-virginia": "West Virginia",
    "wyoming": "Wyoming",
    # International, first round (2026-10-01)
    "tokyo": "Tokyo, Japan",
    "seoul": "Seoul, South Korea",
    "bangkok": "Bangkok, Thailand",
    "taipei": "Taipei, Taiwan",
    "mexico-city": "Mexico City, Mexico",
    "paris": "Paris, France",
    "rome": "Rome, Italy",
    "barcelona": "Barcelona, Spain",
    "istanbul": "Istanbul, Turkey",
    "london": "London, United Kingdom",
}

# A metro whose press and creators mostly write in another language: its web
# searches run in that language as well as English. English-speaking metros
# are absent, and their prompts read exactly as before.
CITY_LANGUAGE = {
    "tokyo": "Japanese", "seoul": "Korean", "bangkok": "Thai",
    "taipei": "Traditional Chinese", "mexico-city": "Spanish", "paris": "French",
    "rome": "Italian", "barcelona": "Spanish and Catalan", "istanbul": "Turkish",
}

HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
QUOTE_MAX = 200


def model_id() -> str:
    return os.environ.get("DISCOVER_MODEL", DEFAULT_MODEL)


def city_name(slug: str) -> str:
    try:
        return CITIES[slug]
    except KeyError:
        raise SystemExit(f"unknown city {slug!r} -- one of: {', '.join(CITIES)}") from None


def clean_finding(f: dict) -> dict | None:
    """One search finding, normalized, or None if it cannot be used.

    Handles come back as '@Name', 'name/', 'NAME.' -- all the same account.
    Anything that is not a valid Instagram username after that is dropped,
    not guessed at: a bad handle costs a paced profile load later.
    """
    handle = str(f.get("handle") or "").strip().lstrip("@").rstrip("./").lower()
    url = str(f.get("url") or "").strip()
    if not HANDLE_RE.match(handle) or not url.startswith("http"):
        return None
    quote = f.get("quote")
    quote = str(quote).strip()[:QUOTE_MAX] if quote else None
    return {"handle": handle, "url": url, "quote": quote or None,
            "polarity": "called_out" if f.get("polarity") == "called_out" else "recommended"}


def passes(verdict: dict) -> bool:
    return bool(verdict.get("is_person") and verdict.get("is_food_reviewer")
                and verdict.get("city_match"))


# Where to look, per angle. The model's only job is to return page URLs.
PAGE_PROMPTS = {
    "press": (
        "Find web pages that list or profile food Instagram accounts, food "
        "influencers, or food reviewers in {city}: local press (Eater, The "
        "Infatuation, CultureMap, the city's newspapers, magazines and TV "
        "stations), 'best {city} food Instagram accounts' listicles, and local "
        "blogs. Run several different searches. Return up to 25 URLs, one per "
        "line and nothing else -- no commentary. Skip instagram.com and "
        "reddit.com URLs."),
    "trust": (
        "Find web pages that discuss which {city} food influencers or Instagram "
        "food reviewers are honest, trusted, unbiased, or not sponsored, and "
        "which are sponsored, pay-to-play, or shills: articles, blog posts, "
        "newsletters, forum threads, podcasts' show notes. Run several different "
        "searches. Return up to 25 URLs, one per line and nothing else -- no "
        "commentary. Skip instagram.com and reddit.com URLs."),
}
ANGLES = ("press", "reddit", "trust")

LANGUAGE_CLAUSE = (
    " Most of {city}'s food press and food creators write in {language}: run "
    "searches in {language} as well as English (in {language}'s own script and "
    "words for 'food Instagram', 'food influencer', 'gourmet blogger' and the "
    "like), and include pages written in {language}.")


def page_prompt(slug: str, angle: str) -> str:
    """The web-search prompt for one metro and angle."""
    prompt = PAGE_PROMPTS[angle].format(city=CITIES[slug])
    if slug in CITY_LANGUAGE:
        prompt += LANGUAGE_CLAUSE.format(city=CITIES[slug].split(",")[0],
                                         language=CITY_LANGUAGE[slug])
    return prompt

# The metro's subreddit, for one search restricted to it. The sitewide
# searches use the short city name and find these threads anyway; this is
# the belt to that suspenders.
SUBREDDITS = {
    "portland": "Portland", "seattle": "Seattle", "austin": "Austin",
    "miami": "Miami", "new-orleans": "NewOrleans", "nyc": "FoodNYC",
    "boston": "boston", "chicago": "chicago", "phoenix": "phoenix",
    "minneapolis": "Minneapolis", "nashville": "nashville",
    "philadelphia": "philadelphia", "dc": "washingtondc",
    "denver": "Denver", "atlanta": "Atlanta",
    "san-francisco": "sanfrancisco", "san-jose": "SanJose", "sacramento": "Sacramento",
    "dallas": "Dallas", "houston": "houston", "san-antonio": "sanantonio",
    "detroit": "Detroit", "tampa": "tampa", "orlando": "orlando",
    "jacksonville": "jacksonville", "baltimore": "baltimore", "st-louis": "StLouis",
    "kansas-city": "kansascity", "charlotte": "Charlotte", "raleigh": "raleigh",
    "pittsburgh": "pittsburgh", "las-vegas": "vegas", "cincinnati": "cincinnati",
    "columbus": "Columbus", "cleveland": "Cleveland", "indianapolis": "indianapolis",
    "virginia-beach": "VirginiaBeach", "richmond": "rva", "providence": "providence",
    "milwaukee": "milwaukee", "oklahoma-city": "okc", "memphis": "memphis",
    "louisville": "Louisville", "salt-lake-city": "SaltLakeCity",
    "hartford": "Connecticut", "buffalo": "Buffalo", "birmingham": "Birmingham",
    "anchorage": "anchorage", "little-rock": "LittleRock", "wilmington-de": "Delaware",
    "honolulu": "Honolulu", "boise": "Boise", "des-moines": "desmoines",
    "wichita": "wichita", "portland-maine": "portlandme", "jackson-ms": "jacksonms",
    "billings": "billings", "omaha": "Omaha", "manchester-nh": "newhampshire",
    "jersey-city": "jerseycity", "albuquerque": "Albuquerque", "fargo": "fargo",
    "sioux-falls": "SiouxFalls", "charleston-sc": "Charleston",
    "burlington-vt": "burlington", "charleston-wv": "WestVirginia", "cheyenne": "wyoming",
    "alaska": "alaska", "iowa": "Iowa", "mississippi": "mississippi", "montana": "Montana",
    "new-hampshire": "newhampshire", "north-dakota": "northdakota",
    "south-dakota": "SouthDakota", "vermont": "vermont", "west-virginia": "WestVirginia",
    "wyoming": "wyoming",
    "tokyo": "Tokyo", "seoul": "seoul", "bangkok": "Bangkok", "taipei": "taipei",
    "mexico-city": "MexicoCity", "paris": "paris", "rome": "rome",
    "barcelona": "Barcelona", "istanbul": "istanbul", "london": "london",
}

# Between pages in the notes read_pages builds -- and where parse splits
# them when the findings for all of them do not fit in one answer.
PAGE_SEP = "\n\n=====\n\n"

BROWSER_PROFILE = Path(".pw-reddit")   # its own profile: no Instagram cookies
PAGES_PER_ANGLE = 20
PAGE_CHARS = 15000
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
IG_LINK_RE = re.compile(r"instagram\.com/([A-Za-z0-9._]{1,30})/?(?:[?#]|$)")
IG_RESERVED = {"p", "reel", "reels", "explore", "accounts", "stories", "share",
               "tv", "about", "legal", "direct", "s"}
MAX_PAUSES = 5


def find_pages(slug: str, angle: str, *, client=None) -> list[str]:
    """URLs of pages worth reading for one metro and angle, via web search."""
    client = client or anthropic.Anthropic()
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 12}]
    messages = [{"role": "user",
                 "content": page_prompt(slug, angle)}]
    # Server tools run a sampling loop capped at 10 iterations; past that the
    # turn pauses and is resumed by sending the same conversation back.
    for _ in range(MAX_PAUSES + 1):
        resp = create(client, "discover_search", ref=slug, model=model_id(), max_tokens=4000,
                      tools=tools, messages=messages, output_config={"effort": "medium"})
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    text = "\n".join(b.text for b in resp.content if b.type == "text")
    urls = []
    for u in URL_RE.findall(text):
        u = u.rstrip(".,;")
        if "instagram.com" in u or "reddit.com" in u or u in urls:
            continue
        urls.append(u)
    return urls


def reddit_pages(slug: str, page) -> list[str]:
    """Reddit threads about food Instagram accounts in one metro: four
    sitewide searches plus one inside the metro's subreddit."""
    short = CITIES[slug].split(",")[0]
    queries = [f"{short} food instagram", f"{short} food influencers",
               f"{short} food influencer trusted", f"{short} food influencer sponsored"]
    searches = [f"https://www.reddit.com/search/?q={q.replace(' ', '+')}" for q in queries]
    searches.append(f"https://www.reddit.com/r/{SUBREDDITS[slug]}/search/"
                    "?q=food+influencers&restrict_sr=1")
    urls: list[str] = []
    for u in searches:
        page.goto(u, wait_until="domcontentloaded")
        page.wait_for_timeout(pace.jitter(3, 6) * 1000)
        for href in page.eval_on_selector_all(
                'a[href*="/comments/"]', "els => els.map(e => e.href)"):
            # /r/x/comments/<id>/<slug>/ -- drop comment permalinks and
            # dedupe on the thread
            m = re.match(r"(https://www\.reddit\.com/r/[^/]+/comments/[^/]+/[^/]*/?)", href)
            if m and m.group(1) not in urls:
                urls.append(m.group(1))
        print(f"  reddit: {len(urls)} threads so far", file=sys.stderr)
    return urls


def ig_handles(hrefs: list[str]) -> list[str]:
    """Handles from instagram.com links, in page order, deduped."""
    out = []
    for h in hrefs:
        if not isinstance(h, str):
            continue
        m = IG_LINK_RE.search(h)
        if m and m.group(1).lower() not in IG_RESERVED and m.group(1).lower() not in out:
            out.append(m.group(1).lower())
    return out


def read_pages(urls: list[str], page) -> str:
    """Each page's instagram links and text, as notes for parse()."""
    notes = []
    for u in urls:
        try:
            page.goto(u, wait_until="domcontentloaded")
        except Exception as e:
            print(f"  skip {u[:60]}: {str(e)[:60]}", file=sys.stderr)
            continue
        page.wait_for_timeout(pace.jitter(2, 4) * 1000)
        for _ in range(4):  # lazily loaded comments / embeds
            page.mouse.wheel(0, 2500)
            page.wait_for_timeout(pace.jitter(0.6, 1.2) * 1000)
        try:
            # an SVG <a>'s href is an SVGAnimatedString, not a string: its
            # baseVal is the URL (a hobokengirl.com page had one, 2026-11-01)
            hrefs = page.eval_on_selector_all('a[href*="instagram.com/"]',
                                              "els => els.map(e => e.href.baseVal ?? e.href)")
            text = page.inner_text("body")
        except Exception as e:
            print(f"  skip {u[:60]}: {str(e)[:60]}", file=sys.stderr)
            continue
        handles = ig_handles(hrefs)
        if not handles and "instagram" not in text.lower() and "@" not in text:
            continue  # nothing here names an account
        head = f"URL: {u}\n"
        if handles:
            head += "INSTAGRAM LINKS ON THIS PAGE: " + ", ".join(handles) + "\n"
        notes.append(head + text[:PAGE_CHARS])
        print(f"  read {u[:60]} ({len(handles)} ig links)", file=sys.stderr)
    return PAGE_SEP.join(notes)


def search(slug: str, angle: str, *, client=None) -> str:
    """Notes for one metro and angle: find pages, read them in a browser."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(BROWSER_PROFILE), headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        urls = (reddit_pages(slug, page) if angle == "reddit"
                else find_pages(slug, angle, client=client))
        print(f"  {angle}: {len(urls)} pages to read", file=sys.stderr)
        notes = read_pages(urls[:PAGES_PER_ANGLE], page)
        ctx.close()
    return notes


FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "url": {"type": "string"},
                    "quote": {"type": ["string", "null"]},
                    "polarity": {"type": "string",
                                 "enum": ["recommended", "called_out"]},
                },
                "required": ["handle", "url", "quote", "polarity"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["findings"],
    "additionalProperties": False,
}

PARSE_SYSTEM = (
    "You turn page notes into JSON findings about Instagram food reviewer "
    "accounts. Each page is under a 'URL:' header, optionally followed by "
    "'INSTAGRAM LINKS ON THIS PAGE:' -- those handles are confirmed; each one "
    "the page recommends, profiles or discusses is a finding. Accounts may "
    "also appear in the text as @name, 'name on Instagram/IG', or a bare "
    "handle-like word. The source url is that page's URL. The quote is the "
    "verbatim sentence or phrase from the page about the account, or null. "
    "polarity is called_out when the page says the account is sponsored, "
    "paid, pay-to-play, a shill, dishonest, or not worth following; "
    "otherwise recommended. Skip Reddit usernames (u/name), subreddits, the "
    "site's own social links, and restaurants' accounts. Do not invent "
    "accounts that are not in the notes."
)


def _parse_once(notes: str, client) -> list[dict] | None:
    """One structured-output call. None if the answer was cut off."""
    resp = create(
        client, "discover_parse",
        model=model_id(), max_tokens=16000, system=PARSE_SYSTEM,
        messages=[{"role": "user", "content": notes or "(no notes)"}],
        output_config={"format": {"type": "json_schema", "schema": FINDINGS_SCHEMA},
                       "effort": "low"})
    if resp.stop_reason == "max_tokens":
        return None
    return json.loads(next(b.text for b in resp.content if b.type == "text"))["findings"]


def parse(notes: str, *, client=None) -> list[dict]:
    """Notes -> cleaned findings, via a structured-output call.

    A busy metro's pages can name more accounts than one answer holds: the
    JSON came back cut off and Phoenix, Chicago and Nashville died on it
    (2026-09-27). A cut-off answer is thrown away and the notes are split
    in half at a page boundary, each half parsed the same way -- so any
    number of pages works, and nothing is guessed from a partial answer.
    """
    client = client or anthropic.Anthropic()
    found = _parse_once(notes, client)
    if found is None:
        pages = (notes or "").split(PAGE_SEP)
        if len(pages) < 2:
            raise RuntimeError("one page's findings overflow a whole answer")
        mid = len(pages) // 2
        found = (parse(PAGE_SEP.join(pages[:mid]), client=client)
                 + parse(PAGE_SEP.join(pages[mid:]), client=client))
    out, seen = [], set()
    for f in found:
        c = clean_finding(f)
        if c and (c["handle"], c["url"]) not in seen:
            seen.add((c["handle"], c["url"]))
            out.append(c)
    return out

PREFILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "handle": {"type": "string"},
                    "is_person": {"type": "boolean"},
                    "is_food_reviewer": {"type": "boolean"},
                    "city_match": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["handle", "is_person", "is_food_reviewer",
                             "city_match", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}

PREFILTER_SYSTEM = (
    "You judge Instagram handles from what web pages said about them. For each "
    "handle decide: is_person -- an individual or a couple, not a restaurant, "
    "brand, agency, publication, or repost collective; is_food_reviewer -- "
    "posts opinions about restaurants, not recipes, travel, or lifestyle; "
    "city_match -- based in, or mostly covering, the named city. When the "
    "evidence does not say, answer true: this is a coarse filter and the "
    "profile itself is checked later. reason is one short phrase. Return one "
    "verdict per handle, same handles as given."
)

PREFILTER_BATCH = 25


def prefilter(rows: list[dict], city: str, *, client=None) -> list[dict]:
    """One verdict per row. `rows` need `handle` and `sources` (JSON text)."""
    client = client or anthropic.Anthropic()
    out = []
    for i in range(0, len(rows), PREFILTER_BATCH):
        batch = rows[i:i + PREFILTER_BATCH]
        lines = []
        for r in batch:
            quotes = [s.get("quote") for s in json.loads(r["sources"]) if s.get("quote")]
            lines.append(f"@{r['handle']}: " + (" / ".join(quotes) or "(no quotes)"))
        resp = create(
            client, "prefilter", ref=city,
            model=model_id(), max_tokens=8000, system=PREFILTER_SYSTEM,
            messages=[{"role": "user",
                       "content": f"CITY: {city}\n\n" + "\n".join(lines)}],
            output_config={"format": {"type": "json_schema", "schema": PREFILTER_SCHEMA},
                           "effort": "low"})
        got = {v["handle"].lstrip("@").lower(): v for v in
               json.loads(next(b.text for b in resp.content if b.type == "text"))["verdicts"]}
        for r in batch:
            # A handle the model skipped passes: the profile stage is the
            # real check, and a silent drop here is invisible later.
            # The verdict carries the row's own handle: the model writes it
            # back as "@handle" (since Opus 5.5), and the caller saves by it.
            out.append({**got.get(r["handle"], {
                "is_person": True, "is_food_reviewer": True,
                "city_match": True, "reason": "no verdict returned"}), "handle": r["handle"]})
    return out
