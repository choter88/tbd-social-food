"""Stage 3: frames + caption + transcript -> structured fields via Claude.

Uses structured outputs (output_config.format with a JSON schema): the API
guarantees the response is valid JSON matching the schema, so there's no
markdown-fence stripping or retry-on-parse code anywhere in this pipeline.

Video frames are included because restaurant names are often shown only as
on-screen text — never spoken, not in the caption — and whisper garbles
proper names it does hear ("Loli Farms" -> "lowly farms").

A reel can name more than one restaurant (round-up/"best of" lists), so the
model returns a list of mentions rather than a single restaurant.
"""

import base64
import json
import re
import time
import os
from pathlib import Path

import anthropic

from . import usage

# Haiku 5.5 since 2026-10-10: a tenth of Haiku 4.5's price per token
# ($0.10 / $0.50). It thinks by default and its tokenizer counts ~30% more
# tokens for the same text, so effort is explicit and max_tokens has room
# for thinking. EXTRACT_MODEL / EXTRACT_EFFORT override both.
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_EFFORT = "low"

_nullable_str = {"type": ["string", "null"]}
# The API allows at most 16 union-typed (nullable) parameters per schema, and
# the original fields use 12. The language layer's fields are plain strings
# instead, "" meaning none; normalize() turns "" into None.
_opt_str = {"type": "string"}
LANGUAGE_FIELDS = ("restaurant_name_native", "cuisine", "notable_quote_en",
                   "overall_verdict_en")
ITEM_LANGUAGE_FIELDS = ("item_en", "verbatim_quote_en")

# Marker vocabulary for evidence spans. The intensity markers (superlative,
# imperative, travel_or_wait, return_intent, reaction, benchmark) justify the
# top of the stance scale; the dampeners (hedge, conditional, faint_praise)
# justify keeping an item at mentioned/mixed; negative justifies avoid.
EVIDENCE_MARKERS = ["superlative", "imperative", "travel_or_wait",
                    "return_intent", "reaction", "benchmark",
                    "hedge", "conditional", "faint_praise", "negative"]

ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "item": _nullable_str,
        "item_en": _opt_str,
        "item_type": {"type": "string", "enum": ["dish", "drink", "venue"]},
        "stance": {"type": "string",
                   "enum": ["must_order", "recommended", "mentioned",
                            "mixed", "avoid"]},
        "verbatim_quote": _nullable_str,
        "verbatim_quote_en": _opt_str,
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "span": {"type": "string"},
                    "marker": {"type": "string", "enum": EVIDENCE_MARKERS},
                },
                "required": ["span", "marker"],
                "additionalProperties": False,
            },
        },
        "price_if_stated": _nullable_str,
        "named": {"type": "boolean"},
        "actionable": {"type": "boolean"},
        "condition": _nullable_str,
    },
    "required": ["item", "item_en", "item_type", "stance", "verbatim_quote",
                 "verbatim_quote_en", "evidence", "price_if_stated", "named",
                 "actionable", "condition"],
    "additionalProperties": False,
}

MENTION_SCHEMA = {
    "type": "object",
    "properties": {
        # native before Latin: the model writes fields in schema order, and
        # with Latin first it put "麺屋 猪一" in restaurant_name (2026-10-01)
        "restaurant_name_native": _opt_str,
        "restaurant_name": _nullable_str,
        "cuisine": _opt_str,
        "location_text": _nullable_str,
        "city": _nullable_str,
        "items": {"type": "array", "items": ITEM_SCHEMA},
        "overall_verdict": _nullable_str,
        "overall_verdict_en": _opt_str,
        "rating_if_stated": _nullable_str,
        "notable_quote": _nullable_str,
        "notable_quote_en": _opt_str,
        "location_source": {"type": "string",
                            "enum": ["caption", "audio", "video", "none"]},
        "name_source": {"type": "string",
                        "enum": ["caption", "audio", "video", "none"]},
        "recommendation": {"type": "string",
                           "enum": ["recommend", "not_recommend", "mixed", "unclear"]},
        "total_price_if_stated": _nullable_str,
        "mention_type": {"type": "string", "enum": ["dedicated", "roundup"]},
        "rank": {"type": ["integer", "null"]},
        "confidence": {"type": "number"},
    },
    "required": [
        "restaurant_name", "restaurant_name_native", "cuisine", "location_text",
        "city", "items", "overall_verdict", "overall_verdict_en",
        "rating_if_stated", "notable_quote", "notable_quote_en", "location_source",
        "name_source", "recommendation", "total_price_if_stated", "mention_type",
        "rank", "confidence",
    ],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "mentions": {"type": "array", "items": MENTION_SCHEMA},
        "honesty_score": {"type": "number"},
        "sponsorship_disclosed": {"type": "boolean"},
        "content_type": {"type": "string",
                         "enum": ["restaurant_review", "fast_food",
                                  "home_cooking", "grocery_find", "other"]},
    },
    "required": ["mentions", "honesty_score", "sponsorship_disclosed",
                 "content_type"],
    "additionalProperties": False,
}

# The location rules get the most prompt space because location feeds the
# downstream map, and reviewers often only put it in the caption or on screen.
BASE_SYSTEM = """You extract structured data about restaurant reviews from Instagram Reels.
You get video frames sampled from across the reel, the caption, and the audio
transcript. On-screen text in the frames often holds the restaurant name and
location — read the frames carefully. Fill in every field.

First identify every restaurant or vendor the reel actually names. Most
reels are about exactly one place ("dedicated") — return a single-item
mentions list. Some are round-ups or "best of" lists naming several places
in one reel ("roundup") — return one mentions entry per restaurant named. A
reel that names no restaurant (music only, off-topic) returns an empty
mentions list.

Language: creators speak and write in many languages. Quotes, evidence
spans and verdicts stay in the creator's own words and language, exactly as
the rules below say -- never translate them in place. Every field ending in
_en is the English translation of the field it follows: a faithful, natural
translation of exactly those words, or "" (empty) when the original is
already in English or is itself null. restaurant_name_native, cuisine and
item_en likewise take "" for none. The user message names the spoken language
when it is known.

Per-mention rules:
- restaurant_name: the proper name of the specific restaurant or vendor
  (e.g. "Loli Farms"), or null. A cuisine or dish description ("Peruvian
  Rotisserie Chicken") is NOT a name — if no proper name appears anywhere,
  use null. The audio transcription garbles proper names, so when on-screen
  text and the transcript disagree, trust the on-screen spelling. ALWAYS in
  Latin letters, never kana, hangul, hanzi, Thai or any other script: the name as the restaurant itself writes it in Latin
  script (sign, menu, its Instagram handle) when it does, otherwise a
  standard romanization (Hepburn, Revised Romanization, pinyin, RTGS).
- restaurant_name_native: the restaurant's name as written in its own
  non-Latin script ("麺屋 猪一", "을지면옥"), or "" when the name is only
  in Latin letters or restaurant_name is null.
- cuisine: what kind of food the place serves, as a short English label
  ("Japanese", "Korean barbecue", "Neapolitan pizza", "Mexican", "bakery",
  "coffee"), or "" when the reel gives nothing to go on.
- location_text: the most specific location stated or shown (address,
  neighborhood, cross street, mall, city), copied close to verbatim, or null.
- city: the city, ONLY if it is stated in the caption or transcript or shown
  on screen, or is unambiguous from a stated address/neighborhood. NEVER
  guess a city from the cuisine, language, reviewer, or vibe. No stated
  location means null. Write the city by its usual English name ("Tokyo",
  "Mexico City", "Rome", "Seoul"), whatever language or script it was
  stated in.
- location_source: where the location information came from — "caption",
  "audio" (the transcript), or "video" (on-screen text, storefront signage).
  If it appears in several, pick the most specific one. "none" if no source
  states a location; then location_text and city must be null.
- name_source: where the restaurant_name came from, same values as
  location_source (they can differ — a name shown on screen with the city
  only in the caption is name_source "video", location_source "caption").
  "none" if restaurant_name is null.
- items: one record per specific dish or drink the creator actually ate,
  drank, or showed at this restaurant, plus at most one venue-overall
  record (item null, item_type "venue") when they express a take on the
  place as a whole. A cuisine type or category ("Italian cuisine",
  "brunch") is NOT an item — an empty items list is correct whenever no
  specific food is shown or named, which is common in round-ups.
  Per item:
  - item_en: the item's usual English name, lowercase -- what an English
    menu or food writer calls it. Keep an established borrowed name,
    romanized (karaage -- not "fried chicken" --, bibimbap, cacio e pepe,
    pad kra pao, al pastor tacos, pain au chocolat); otherwise a plain description ("grilled
    chicken skewers"). For an item already named in English, its name in
    lowercase. "" when item is null.
  - stance, exactly one of (descending intensity):
    - must_order: they insist. Cues: superlatives ("best X in LA"),
      imperatives ("you HAVE to get"), stated willingness to travel, wait
      in line, or come back for it, comparison to a famous benchmark, a
      blown-away reaction.
    - recommended: clear, unhedged praise — but not insistence.
    - mentioned: shown or eaten with no real evaluation either way. THIS
      IS THE DEFAULT and should be the most common stance: creators show
      food and say nothing evaluative about most of it. Bare or faint
      positives ("good", "solid", "pretty good", "fine") stay here — the
      transcript flattens tone of voice, and "the fries were fine" is
      usually a shrug, not praise. Never upgrade an item because the
      reel's overall vibe is positive.
    - mixed: real praise and real criticism together, or hedged /
      conditional praise ("great for the price", "good but not worth the
      line").
    - avoid: they say to skip it, wouldn't order it again, or clearly
      disliked it.
  - evidence: for every stance EXCEPT mentioned, at least one span copied
    CHARACTER-FOR-CHARACTER from the caption or transcript that justifies
    the stance, each tagged with its marker: superlative, imperative,
    travel_or_wait, return_intent, reaction, benchmark, hedge,
    conditional, faint_praise, negative. mentioned takes an empty list.
  - verbatim_quote: their exact words about this item, copied character-
    for-character from the caption or transcript — same spelling, casing,
    punctuation. Never fix grammar, never paraphrase, never stitch
    separate sentences together. If they said nothing quotable about it,
    use null. If you cannot reproduce their words exactly for an item
    whose stance is not mentioned, leave the item out entirely.
  - verbatim_quote_en: the English translation of verbatim_quote (see
    Language above).
  - price_if_stated: the price of this item if stated or shown, else null.
  - named: true if they said or showed the item's actual name (vs "this",
    "the sandwich").
  - actionable: true if a reader could walk in and order this without
    watching the video.
  - condition: any qualifier attached to the praise ("for the price", "if
    you like spice"), else null.
- overall_verdict: the reviewer's take on THIS restaurant, in their own
  words. Read closely for a specific line about this exact restaurant, even
  a short one — a personal reaction ("I am obsessed with this place"), a
  description ("Persian restaurant", "sandwiches, pastries, and pizzas"),
  or context ("first time at this iconic Valley brunch spot") — and use it
  close to verbatim rather than paraphrasing away the specifics. Only fall
  back to describing the list framing itself (e.g. "included in creator's
  Top 10 SFV restaurants list") when the reel truly says nothing about that
  restaurant beyond its name — don't reach for that filler just because a
  reel covers many restaurants quickly.
- overall_verdict_en: its English translation (see Language above).
- rating_if_stated: any explicit rating like "9/10" or "solid 8", or null.
- notable_quote: the single most memorable line about this restaurant, or null.
- notable_quote_en: its English translation (see Language above).
- rank: the numeric position if the reel presents an explicit ranking or
  countdown for this restaurant — spoken ("number three", "coming in at
  number one") or shown on screen ("#3"). Null if the reel doesn't rank its
  restaurants (an unordered list, a map, a dedicated review).
- recommendation: "recommend" if they'd go back or tell others to go (this
  includes plain inclusion in a curated best-of list, per the overall_verdict
  rule above), "not_recommend" if they explicitly wouldn't, "mixed" if
  there's real praise and real criticism (great food, bad service; loved one
  dish, hated another), "unclear" only if there's truly nothing to go on.
- total_price_if_stated: the total or per-person cost at this restaurant,
  only if the reviewer states one figure for the whole meal (e.g. "$45 for
  both of us"), or null. Never compute this yourself from the per-dish prices.
- mention_type: "dedicated" if the whole reel is about this one restaurant,
  "roundup" if it's one of several restaurants named in the reel.
- confidence: 0 to 1 — how confident you are that this restaurant and its
  fields above are extracted correctly.

Whole-reel rules:
- content_type: what kind of reel this is, by its dominant subject:
  - restaurant_review: eating at or reviewing an independent local food
    business — restaurant, cafe, bakery, food truck, stand, bar. Round-ups
    of such places count. This is the only category the downstream map
    wants, so classify strictly.
  - fast_food: the subject is a national/regional chain's menu item
    (McDonald's, Wendy's, Raising Cane's...) — a take on the chain's food,
    not a discovery of a particular place worth mapping.
  - home_cooking: recipes, cooking or meal prep at the creator's home.
  - grocery_find: store-bought/packaged products — supermarket hauls,
    Costco/Trader Joe's/Erewhon finds, taste tests of retail items.
  - other: anything else (travel vlogging, kitchen gear, music-only...).
  Still extract mentions and items normally whatever the type — the
  classification distinguishes, it doesn't suppress.
- sponsorship_disclosed: true only if the caption, transcript, or on-screen
  text explicitly discloses a paid partnership or ad — hashtags like #ad,
  #sponsored, #partner, or phrases like "gifted", "in partnership with",
  "thanks to [restaurant] for sponsoring/having us". Do not infer this from
  tone alone — only an explicit disclosure counts.
- honesty_score: 0 to 1 — how likely this reflects a genuine, unpaid,
  unbiased opinion rather than paid or otherwise incentivized promotion.
  Positivity alone is not a signal (real reviews are often positive); pull
  the score down for uniformly superlative language with zero critique
  across every single dish, formulaic promotional phrasing, "thanks to
  [restaurant] for having us/inviting us" language, or an explicit
  sponsorship disclosure. A specific, mixed, or lukewarm review scores high
  even if mostly positive."""

# Few-shot block from the extraction eval's v2 (2026-09-11): it lifts the prompt
# over Haiku's 4,096-token cache floor, and cached it ran 23% cheaper per reel
# with no measurable quality change. Edit it and every call re-writes the cache.
FEWSHOT = Path(__file__).with_name("fewshot.txt").read_text()
SYSTEM = BASE_SYSTEM + "\n\n" + FEWSHOT


def model_id() -> str:
    return os.environ.get("EXTRACT_MODEL", DEFAULT_MODEL)


def effort_for(model: str, effort: str | None = None) -> str | None:
    """The effort to send, or None for a model that rejects the field
    (Haiku 4.5, which the eval's reference variants still run)."""
    if effort:
        return effort
    if model.startswith("claude-haiku-4"):
        return None
    return os.environ.get("EXTRACT_EFFORT") or DEFAULT_EFFORT


def extract(caption: str | None, transcript: str | None,
            frames: list[bytes] = (), *, model: str | None = None,
            system: str | None = None, cache: bool = True,
            effort: str | None = None, meta: dict | None = None,
            language: str | None = None, log_ref: str | None = None) -> tuple[dict, str, str]:
    """Returns (parsed fields, raw model response text, model id).

    frames are JPEG bytes from fetch.sample_frames(); an empty list is fine
    (extraction then works from caption + transcript alone).

    The keyword arguments exist for the eval harness, so it can exercise
    THIS function rather than a copy of the call that drifts from it:
    `model`/`system` override the defaults for one call, `cache` marks the
    system block for prompt caching, `effort` sets output_config.effort
    (None means EXTRACT_EFFORT / DEFAULT_EFFORT, and nothing at all on Haiku
    4.5, which rejects the field), and
    `meta`, if a dict is passed, is
    filled with the served model, usage, stop_reason and latency -- the
    numbers a cost comparison has to be derived from, never estimated.
    Production passes none of them and behaves exactly as before.
    `language` is whisper's code for the spoken language, when known.
    `log_ref`, when given, logs the call's usage to api_calls under it.
    """
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env
    params = request_params(caption, transcript, frames, model=model, system=system,
                            cache=cache, effort=effort, language=language)
    mid = params["model"]
    t0 = time.monotonic()
    resp = client.messages.create(**params)
    if log_ref is not None:
        usage.record("extract", resp.model, resp.usage, ref=log_ref)
    if meta is not None:
        u = resp.usage
        meta.update({
            "requested_model": mid, "model": resp.model,
            "stop_reason": resp.stop_reason, "latency_s": round(time.monotonic() - t0, 3),
            "usage": {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                      "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                      "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0},
        })
    data, raw = finish(resp, caption, transcript)
    return data, raw, mid


def request_params(caption, transcript, frames=(), *, model=None, system=None,
                   cache=True, effort=None, language=None) -> dict:
    """The Messages API request for one reel -- shared by extract() and the
    Batch API path (extract_batch), so both ask exactly the same thing."""
    content = [
        {"type": "image",
         "source": {"type": "base64", "media_type": "image/jpeg",
                    "data": base64.standard_b64encode(f).decode()}}
        for f in frames
    ]
    content.append({"type": "text", "text": user_text(caption, transcript, language)})
    sys_text = system if system is not None else SYSTEM
    # A cache marker below the model's minimum prefix is a silent no-op
    # (Haiku 4.5: 4096 tokens), so it is opt-in and the caller verifies via
    # meta["usage"]["cache_read_input_tokens"] rather than trusting it.
    sys_param = ([{"type": "text", "text": sys_text,
                   "cache_control": {"type": "ephemeral"}}] if cache else sys_text)
    mid = model or model_id()
    out_cfg = {"format": {"type": "json_schema", "schema": SCHEMA}}
    if effort_for(mid, effort):
        out_cfg["effort"] = effort_for(mid, effort)
    # Round-ups can name ~10 restaurants each with their own items and
    # verbatim evidence spans, and thinking counts against the same ceiling,
    # so this needs generous headroom. Billed for what is generated only.
    return dict(model=mid, max_tokens=16000, system=sys_param,
                messages=[{"role": "user", "content": content}], output_config=out_cfg)


def finish(message, caption, transcript) -> tuple[dict, str]:
    """(normalized fields, raw JSON text) from a response message, direct or
    from a batch."""
    if message.stop_reason == "refusal":
        # Haiku 5.5 runs safety classifiers and has no server-side fallback;
        # a false positive fails this reel (retried later), never stores an
        # empty extraction.
        raise RuntimeError("model declined this reel (%s)" % getattr(
            getattr(message, "stop_details", None), "category", "unknown"))
    if message.stop_reason == "max_tokens":
        raise RuntimeError("model response truncated at max_tokens")
    raw = next(b.text for b in message.content if b.type == "text")
    return normalize(json.loads(raw), caption, transcript), raw


def user_text(caption: str | None, transcript: str | None,
              language: str | None = None) -> str:
    """The text block after the frames. With no known language it reads
    exactly as it always has."""
    text = (f"CAPTION:\n{caption or '(no caption)'}\n\n"
            f"TRANSCRIPT:\n{transcript or '(no transcript)'}")
    return f"SPOKEN LANGUAGE: {language}\n\n{text}" if language else text


_LATIN = re.compile(r"[A-Za-z]")


def _translation(original, english):
    """A translation survives only beside a surviving original that it
    actually translates: null original, null translation; a "translation"
    identical to an English original is no translation."""
    if original is None or not isinstance(english, str) or not english.strip():
        return None
    return None if english.strip() == str(original).strip() else english


def normalize(data: dict, caption: str | None = None,
              transcript: str | None = None) -> dict:
    """Belt and braces on top of the prompt, enforced in code so a model slip
    can't reach the DB: never guess a city; quotes and evidence spans must
    appear character-for-character in the caption or transcript (a quote that
    doesn't drops its whole row — we display the creator's words, never a
    paraphrase); any stance stronger than a bare mention must keep at least
    one surviving evidence span or it demotes to 'mentioned'."""
    sources = [s for s in (caption, transcript) if s]

    def verbatim(s):
        return isinstance(s, str) and any(s in src for src in sources)

    for m in data.get("mentions") or []:
        for f in LANGUAGE_FIELDS:
            m[f] = (m.get(f) or "").strip() or None
        # restaurant_name is the place key and the geocoder's query, both
        # Latin-only (geocode.normalize keeps a-z0-9): a name with no Latin
        # letter would key every such place in a city to the same "|city".
        # Keep it as the native name and leave the place unnamed instead.
        name = m.get("restaurant_name")
        if isinstance(name, str) and not _LATIN.search(name):
            m["restaurant_name_native"] = m["restaurant_name_native"] or name
            m["restaurant_name"] = None
        for it in m.get("items") or []:
            for f in ITEM_LANGUAGE_FIELDS:
                it[f] = (it.get(f) or "").strip() or None
        if m.get("location_source") == "none":
            m["location_text"] = None
            m["city"] = None
        if m.get("restaurant_name") is None:
            m["name_source"] = "none"
        # the JSON schema can't express numeric ranges, so clamp confidence here
        c = m.get("confidence")
        if isinstance(c, (int, float)):
            m["confidence"] = min(1.0, max(0.0, float(c)))
        # Same rule as item quotes. This was the one quote field the rule
        # skipped, and the eval's fidelity check caught a paraphrase in it on
        # its first run ("I adore this place. It is a true hidden gem." --
        # in neither source). Drop the quote, keep the mention.
        if m.get("notable_quote") is not None and not verbatim(m["notable_quote"]):
            m["notable_quote"] = None
        m["notable_quote_en"] = _translation(m.get("notable_quote"), m.get("notable_quote_en"))
        m["overall_verdict_en"] = _translation(m.get("overall_verdict"),
                                               m.get("overall_verdict_en"))
        kept = []
        for it in m.get("items") or []:
            q = it.get("verbatim_quote")
            if q is not None and not verbatim(q):
                continue  # paraphrased quote: drop the row, per spec
            it["verbatim_quote_en"] = _translation(q, it.get("verbatim_quote_en"))
            it["evidence"] = [e for e in (it.get("evidence") or [])
                              if verbatim(e.get("span"))]
            if it.get("stance") != "mentioned" and not it["evidence"]:
                it["stance"] = "mentioned"  # claim without evidence: demote
            kept.append(it)
        m["items"] = kept
    h = data.get("honesty_score")
    if isinstance(h, (int, float)):
        data["honesty_score"] = min(1.0, max(0.0, float(h)))
    return data
