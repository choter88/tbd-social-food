"""Checks for the JSON-shaping half of profile fetching (no browser).

Instagram has used two shapes for the same data; both must parse.
Run with: python test_profiles.py
"""

from ingest.profiles import post_record, user_record, walk

NEW_SHAPE = {"data": {"user": {
    "username": "eatsatx", "biography": "Austin eats", "follower_count": 12000,
    "profile_pic_url_hd": "https://cdn/a.jpg", "external_url": None,
    "is_private": False, "full_name": "Eats ATX",
    "timeline": {"edges": [{"node": {
        "code": "AAA", "taken_at": 1758326400,
        "caption": {"text": "Best tacos #ad"}, "is_paid_partnership": True,
        "coauthor_producers": [{"username": "tacoplace"}]}}]}}}}

OLD_SHAPE = {"graphql": {"user": {
    "username": "eatsatx", "biography": "Austin eats",
    "edge_followed_by": {"count": 12000}, "profile_pic_url": "https://cdn/b.jpg",
    "edge_owner_to_timeline_media": {"edges": [{"node": {
        "shortcode": "BBB", "taken_at_timestamp": 1758326400,
        "edge_media_to_caption": {"edges": [{"node": {"text": "Solid pho"}}]}}}]}}}}


def test_walk_both_shapes() -> None:
    for blob, code in ((NEW_SHAPE, "AAA"), (OLD_SHAPE, "BBB")):
        user, posts = {}, {}
        walk(blob, user, posts)
        assert user_record(user)["followers"] == 12000
        assert user_record(user)["avatar_url"].startswith("https://cdn/")
        assert list(posts) == [code]


def test_post_record() -> None:
    user, posts = {}, {}
    walk(NEW_SHAPE, user, posts)
    p = post_record("AAA", posts["AAA"])
    assert p == {"code": "AAA", "date": "2025-09-20", "caption": "Best tacos #ad",
                 "paid_partnership": True, "coauthors": ["tacoplace"]}
    user, posts = {}, {}
    walk(OLD_SHAPE, user, posts)
    p = post_record("BBB", posts["BBB"])
    assert p["caption"] == "Solid pho" and p["paid_partnership"] is False
    assert p["coauthors"] == []


def test_user_record_defaults() -> None:
    u = user_record({})
    assert u == {"username": None, "full_name": None, "bio": "", "followers": None,
                 "external_url": None, "private": False, "avatar_url": None}


if __name__ == "__main__":
    test_walk_both_shapes()
    test_post_record()
    test_user_record_defaults()
    print("profiles checks passed")
