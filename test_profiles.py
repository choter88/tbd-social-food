"""Checks for the JSON-shaping half of profile fetching (no browser).

Instagram has used two shapes for the same data; both must parse.
Run with: python test_profiles.py
"""

from ingest.profiles import own_posts, post_record, profile_record, user_record, walk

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


# What the profile page also fetches: its own grid (v1 shape, `user` is the
# owner), an ad and a suggested post from other accounts, a post another
# account owns with this profile as co-author, and a node carrying no owner
# field at all.
V1_FEED = {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": {"edges": [
    {"node": {"code": "OWN1", "taken_at": 1758326400, "caption": {"text": "Pho night"},
              "user": {"username": "EatsATX", "pk": "42", "id": "42"}}},
    {"node": {"code": "COLLAB", "taken_at": 1758240000, "caption": {"text": "With friends"},
              "user": {"username": "tacoplace", "pk": "7"},
              "coauthor_producers": [{"username": "eatsatx"}]}},
    {"node": {"code": "BARE", "taken_at": 1758153600, "caption": {"text": "Ramen"}}},
]}}}
ADS = {"data": {"xdt_injected_story_units": {"ad_media_items": [
    {"node": {"code": "AD1", "taken_at": 1758400000,
              "caption": {"text": "October at HOLD \U0001f47b"}, "is_paid_partnership": True,
              "user": {"username": "holdbar", "pk": "999"}}}]}}}
SUGGESTED = {"data": {"suggested": [
    {"user": {"username": "someoneelse", "biography": "LA eats", "pk": "555"}},
    {"node": {"code": "SUG1", "taken_at": 1758500000,
              "caption": {"text": "Trying @tinys_burger at South Coast Plaza"},
              "owner": {"id": "555"}}}]}}
# graphql shape where the owner carries only an id: matched against the
# profile's own user record.
ID_ONLY = {"graphql": {"user": {
    "username": "eatsatx", "biography": "Austin eats", "id": "42",
    "edge_owner_to_timeline_media": {"edges": [
        {"node": {"shortcode": "OWN2", "taken_at_timestamp": 1758000000,
                  "edge_media_to_caption": {"edges": [{"node": {"text": "Brisket"}}]},
                  "owner": {"id": "42"}}},
        {"node": {"shortcode": "OTHER", "taken_at_timestamp": 1758000001,
                  "edge_media_to_caption": {"edges": [{"node": {"text": "Not mine"}}]},
                  "owner": {"id": "77"}}}]}}}}


def test_own_posts_only() -> None:
    user, posts = {}, {}
    for blob in (SUGGESTED, ADS, V1_FEED, ID_ONLY):
        walk(blob, user, posts, "eatsatx")
    assert set(posts) == {"OWN1", "COLLAB", "BARE", "AD1", "SUG1", "OWN2", "OTHER"}
    # The suggested account's user record came first; the profile's own wins.
    assert user["username"] == "eatsatx" and user["id"] == "42"
    assert set(own_posts(posts, "eatsatx", user)) == {"OWN1", "COLLAB", "BARE", "OWN2"}
    rec = profile_record("eatsatx", user, posts)
    assert [p["code"] for p in rec["posts"]] == ["OWN1", "COLLAB", "BARE", "OWN2"]
    assert not any("HOLD" in p["caption"] or "tinys" in p["caption"] for p in rec["posts"])


def test_own_posts_without_user_record() -> None:
    # No user JSON at all (fetch_profile falls back to meta tags): username
    # matches still work, id-only owners cannot be matched and are dropped.
    user, posts = {}, {}
    walk(V1_FEED, user, posts, "eatsatx")
    walk(ADS, user, posts, "eatsatx")
    assert set(own_posts(posts, "eatsatx", {"username": "eatsatx"})) == {"OWN1", "COLLAB", "BARE"}


def test_no_owner_fields_keeps_everything() -> None:
    # If Instagram renames the owner field, nothing is filtered rather than
    # every profile coming back empty.
    user, posts = {}, {}
    walk(NEW_SHAPE, user, posts, "eatsatx")
    walk(OLD_SHAPE, user, posts, "eatsatx")
    assert set(own_posts(posts, "eatsatx", user)) == {"AAA", "BBB"}


def test_renamed_handle() -> None:
    # The handle searched for redirected to a renamed account: its own user
    # record is the first (and only) one, and its posts are kept.
    user, posts = {}, {}
    walk({"data": {"user": {"username": "eatsatx_new", "biography": "", "pk": "42"}}},
         user, posts, "eatsatx")
    walk(V1_FEED, user, posts, "eatsatx")
    walk(ADS, user, posts, "eatsatx")
    assert set(own_posts(posts, "eatsatx", user)) == {"OWN1", "COLLAB", "BARE"}


def test_user_record_defaults() -> None:
    u = user_record({})
    assert u == {"username": None, "full_name": None, "bio": "", "followers": None,
                 "external_url": None, "private": False, "avatar_url": None}


if __name__ == "__main__":
    test_walk_both_shapes()
    test_post_record()
    test_user_record_defaults()
    test_own_posts_only()
    test_own_posts_without_user_record()
    test_no_owner_fields_keeps_everything()
    test_renamed_handle()
    print("profiles checks passed")
