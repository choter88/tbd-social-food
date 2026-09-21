"""Checks for the pure half of candidate scoring (no API calls).

Run with: python test_score.py
"""

from ingest.score import rank_key, reject_reason, summarize

PROFILE = {"posts": [
    {"caption": "Best tacos", "paid_partnership": False},
    {"caption": "Thanks for having us!", "paid_partnership": False},
    {"caption": "Tasting menu #hosted", "paid_partnership": False},
    {"caption": "Chef's table", "paid_partnership": True},   # native label
]}
VERDICT = {"is_person": True, "is_food_reviewer": True, "home_city_match": True,
           "home_city": "Austin", "posts": [
               {"i": 0, "hosted_signal": False, "disclosed": False, "local": True},
               {"i": 1, "hosted_signal": True, "disclosed": False, "local": True},
               {"i": 2, "hosted_signal": True, "disclosed": True, "local": False},
               {"i": 3, "hosted_signal": False, "disclosed": False, "local": True}]}


def test_summarize() -> None:
    s = summarize(PROFILE, VERDICT)
    assert s["n_posts"] == 4
    assert s["hosted"] == 3          # 1 inferred, 1 tagged, 1 native label
    assert s["disclosed"] == 2       # tag + native label
    assert s["undisclosed"] == 1
    assert s["disclosure_rate"] == 2 / 3
    assert s["local_rate"] == 0.75
    empty = summarize({"posts": []}, {**VERDICT, "posts": []})
    assert empty["disclosure_rate"] is None and empty["local_rate"] is None


def test_reject_reason() -> None:
    s = summarize(PROFILE, VERDICT)
    assert reject_reason(s, 5000) is None
    assert reject_reason(s, 500) == "under follower floor (500 < 3000)"
    assert reject_reason(s, None) is None            # unknown count: not a reason
    assert reject_reason({**s, "is_person": False}, 5000) == "not a person"
    assert reject_reason({**s, "is_food_reviewer": False}, 5000) == "not a food reviewer"
    assert reject_reason({**s, "home_city_match": False, "home_city": "Dallas"}, 5000) \
        == "based in Dallas"
    assert reject_reason({**s, "hosted": 3, "disclosed": 0}, 5000) \
        == "3 hosted-looking posts, none disclosed"
    assert reject_reason({**s, "hosted": 2, "disclosed": 0}, 5000) is None  # too few to say


def test_rank_key() -> None:
    a = {"endorsements": 2, "disclosure_rate": 0.5, "followers": 1000}
    b = {"endorsements": 1, "disclosure_rate": 1.0, "followers": 90000}
    c = {"endorsements": 1, "disclosure_rate": None, "followers": 2000}
    # c's None rate counts as 1.0, tying b on the first two keys; b wins on followers
    assert sorted([b, a, c], key=rank_key, reverse=True) == [a, b, c]


def test_sheet_renders() -> None:
    from ingest.sheet import render
    row = {"handle": "eatsatx", "city": "austin", "endorsements": 2, "followers": 5000,
           "status": "ranked", "avatar_path": "media/avatars/eatsatx.jpg",
           "sources": '[{"url":"https://r.com","quote":"honest <b>","polarity":"recommended","angle":"reddit"}]',
           "profile": '{"full_name":"E","bio":"Austin","posts":[{"caption":"Tacos & more"}]}',
           "scores": '{"disclosed":1,"hosted":2,"disclosure_rate":0.5}',
           "disclosure_rate": 0.5}
    page = render("austin", "Austin, Texas", [row], [{"handle": "brand", "reason": "not a person"}])
    assert "@eatsatx" in page and "honest &lt;b&gt;" in page and "Tacos &amp; more" in page
    assert "1/2 (50%)" in page and "not a person" in page
    assert "ingest keep austin" in page


if __name__ == "__main__":
    test_summarize()
    test_reject_reason()
    test_rank_key()
    test_sheet_renders()
    print("score checks passed")
