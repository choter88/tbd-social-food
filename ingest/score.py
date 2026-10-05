"""Stage 4 of creator discovery: one Claude call per fetched profile, then
hard filters and a rank.

The call reads the bio and the recent captions and answers, per caption,
whether the visit looks hosted or paid, whether that was disclosed, and
whether the place is in the target metro. Instagram's own paid-partnership
label counts as disclosed without asking the model.

No judgment of whether the creator ever posts a negative take: thirty
captions is too few to know (see the spec). Ranking is endorsements from
search, then disclosure rate, then followers -- a small honest reviewer
above a big promotional one.
"""

import json
import math
import os

import anthropic

from . import usage
from .discover import FALLBACK_BETA


# Sonnet 5.5 since 2026-10-05, at half Opus 5.5's price. On 30 scored
# profiles it matched Opus 5's keep/reject on 27 (Opus 5 re-run against
# itself: 28; Opus 5.5: 24). It counts hosted and disclosed posts a little
# differently (mean disclosure-rate gap 0.30 vs Opus 5's own 0.08 noise), so
# rankings from here on lean slightly differently from earlier rounds.
DEFAULT_MODEL = "claude-sonnet-5-5"


def model_id() -> str:
    return os.environ.get("SCORE_MODEL", DEFAULT_MODEL)

# Below this the account is probably dormant or brand new. Above it, size
# is only the last tiebreaker.
MIN_FOLLOWERS = int(os.environ.get("MIN_FOLLOWERS", "3000"))
# Fewer hosted-looking posts than this with zero disclosures is too little
# evidence to call a pattern.
UNDISCLOSED_MIN = 3

SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_person": {"type": "boolean"},
        "is_food_reviewer": {"type": "boolean"},
        "home_city_match": {"type": "boolean"},
        "home_city": {"type": ["string", "null"]},
        "posts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "hosted_signal": {"type": "boolean"},
                    "disclosed": {"type": "boolean"},
                    "local": {"type": "boolean"},
                },
                "required": ["i", "hosted_signal", "disclosed", "local"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["is_person", "is_food_reviewer", "home_city_match", "home_city", "posts"],
    "additionalProperties": False,
}

SYSTEM = """You assess an Instagram food account from its bio and recent captions.

Account-level:
- is_person: an individual or couple, not a restaurant, brand, agency, publication, or repost/collective account.
- is_food_reviewer: posts opinions about restaurants and dishes (not recipes, travel, or general lifestyle).
- home_city: where the account is based, from the bio and where most posts are; null if unclear.
- home_city_match: home_city is the target metro or its immediate suburbs.

Per caption (one entry per caption, i = its index):
- hosted_signal: the visit looks hosted, comped, or paid -- thanking the venue for having them, "invited", "hosted", "tasting", "got to try everything", "in partnership", "PR", "media night", or a marker like #ad, #gifted, #sponsored. Ordinary enthusiasm is not a signal.
- disclosed: the caption carries an explicit disclosure marker: #ad, #sponsored, #gifted, #hosted, #invited, #partner, #pr, #collab, "paid partnership", "sponsored", "gifted", "hosted by", "invited by", "comped". A caption marked [PAID PARTNERSHIP LABEL] is disclosed.
- local: the place in the caption is in the target metro (true when the caption names no place).

Captions and bios may be in any language: read them in their own language,
and count the local equivalents of the hosted and disclosure markers --
e.g. Japanese PR, 提供, タイアップ, 招待; Korean 협찬, 광고, 제공, 초대;
Chinese 合作, 業配, 邀請; Thai โฆษณา, ได้รับเชิญ; Spanish publicidad,
colaboración pagada, invitación; French partenariat, collaboration
commerciale, invité; Italian adv, collaborazione, ospite; Turkish reklam,
işbirliği, davet.

Judge only from the text given. Do not infer from the handle alone."""


def _prompt(profile: dict, city: str) -> str:
    lines = [f"TARGET METRO: {city}",
             f"HANDLE: @{profile.get('username')}",
             f"NAME: {profile.get('full_name') or ''}",
             f"BIO: {profile.get('bio') or '(none)'}",
             f"LINK: {profile.get('external_url') or '(none)'}",
             f"FOLLOWERS: {profile.get('followers')}", "", "CAPTIONS:"]
    for i, p in enumerate(profile.get("posts") or []):
        tag = " [PAID PARTNERSHIP LABEL]" if p.get("paid_partnership") else ""
        co = f" [with @{', @'.join(p['coauthors'])}]" if p.get("coauthors") else ""
        lines.append(f"[{i}]{tag}{co} {p.get('caption') or '(no caption)'}")
    return "\n".join(lines)


def score_params(profile: dict, city: str, model: str | None = None) -> dict:
    """The request for one profile -- shared by the direct call and the Batch
    API path (cli.cmd_score), so both ask exactly the same thing."""
    return dict(model=model or model_id(), max_tokens=8000, system=SYSTEM,
                messages=[{"role": "user", "content": _prompt(profile, city)}],
                output_config={"format": {"type": "json_schema", "schema": SCORE_SCHEMA},
                               "effort": "low"})


def parse_reply(content) -> dict:
    return json.loads(next(b.text for b in content if b.type == "text"))


def score_profile(profile: dict, city: str, *, client=None, model: str | None = None) -> dict:
    """One profile, now, with the refusal fallback. Logged to api_calls."""
    client = client or anthropic.Anthropic()
    resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default",
                                       **score_params(profile, city, model))
    usage.record("score", resp.model, resp.usage, ref=city)
    if resp.stop_reason == "refusal":
        raise RuntimeError("scoring declined")
    return parse_reply(resp.content)


def summarize(profile: dict, verdict: dict) -> dict:
    posts = profile.get("posts") or []
    labeled = {i for i, p in enumerate(posts) if p.get("paid_partnership")}
    seen = {v["i"]: v for v in verdict.get("posts", []) if 0 <= v["i"] < len(posts)}
    hosted = disclosed = local = 0
    for i in range(len(posts)):
        v = seen.get(i, {})
        d = bool(v.get("disclosed")) or i in labeled
        h = bool(v.get("hosted_signal")) or d
        hosted += h
        disclosed += d
        local += bool(v.get("local", True))
    n = len(posts)
    return {
        "is_person": bool(verdict.get("is_person")),
        "is_food_reviewer": bool(verdict.get("is_food_reviewer")),
        "home_city_match": bool(verdict.get("home_city_match")),
        "home_city": verdict.get("home_city"),
        "n_posts": n,
        "hosted": hosted,
        "disclosed": disclosed,
        "undisclosed": hosted - disclosed,
        "disclosure_rate": disclosed / hosted if hosted else None,
        "local_rate": local / n if n else None,
    }


def reject_reason(summary: dict, followers: int | None,
                  min_followers: int = MIN_FOLLOWERS) -> str | None:
    if not summary["is_person"]:
        return "not a person"
    if not summary["is_food_reviewer"]:
        return "not a food reviewer"
    if not summary["home_city_match"]:
        return f"based in {summary.get('home_city') or 'elsewhere'}"
    if followers is not None and followers < min_followers:
        return f"under follower floor ({followers} < {min_followers})"
    if summary["hosted"] >= UNDISCLOSED_MIN and summary["disclosed"] == 0:
        return f"{summary['hosted']} hosted-looking posts, none disclosed"
    return None


def rank_key(row: dict) -> tuple:
    """Sort descending on this. No hosted posts at all (rate None) is as good
    as full disclosure -- there was nothing to disclose."""
    rate = row.get("disclosure_rate")
    return (row.get("endorsements") or 0,
            1.0 if rate is None else rate,
            math.log10((row.get("followers") or 0) + 1))
