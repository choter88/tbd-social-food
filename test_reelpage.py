"""Checks for the parts of the reel-page fetcher that need no browser.
Run with: python test_reelpage.py"""

import json
from pathlib import Path

from ingest import reelpage

POST = json.loads(Path("test_fixtures/reelpage_post.json").read_text())
REEL = "https://www.instagram.com/reel/DdRdwzPuqlV/"


def test_to_meta() -> None:
    m = reelpage.to_meta(POST, duration=35.7)
    assert m["id"] == "DdRdwzPuqlV"
    assert m["channel"] == "laoc.eats"                       # what cli._handle reads
    assert m["uploader"] == "Los Angeles & Orange County Eats"
    assert m["uploader_id"] == "51968692729"                 # numeric, like yt-dlp's
    assert m["description"].startswith("📍 @theredbird_ca")
    assert m["timestamp"] == 1789400032
    assert m["upload_date"] == "20260914"                    # YYYYMMDD UTC, as process_url expects
    assert m["duration"] == 35.7
    assert m["source"] == "reelpage" and m["ig"] is POST
    bare = dict(POST, caption=None, user={"username": "x"})
    m = reelpage.to_meta(bare, None)
    assert m["description"] is None and m["uploader"] is None and m["uploader_id"] == ""


def test_pick_video() -> None:
    # no sizes -> lowest type number is Instagram's best rendition
    assert reelpage.pick_video(POST["video_versions"])["type"] == 101
    sized = [{"type": 1, "height": 1920, "url": "a"}, {"type": 2, "height": 1080, "url": "b"},
             {"type": 3, "height": 640, "url": "c"}]
    assert reelpage.pick_video(sized, min_height=800)["url"] == "b"    # smallest >= 800
    assert reelpage.pick_video(sized[2:], min_height=800)["url"] == "c"  # none tall enough: largest
    try:
        reelpage.pick_video([])
        assert False, "expected ReelUnavailable"
    except reelpage.ReelUnavailable as e:
        assert e.outcome == "no_video"


def test_find_post() -> None:
    wrapped = {"require": [["a", None, None, [{"__bbox": {"result": {"data": {
        "xig_polaris_media": {"if_not_gated_logged_out": POST}}}}}]]]}
    assert reelpage.find_post(wrapped, "DdRdwzPuqlV") is POST
    assert reelpage.find_post(wrapped, "OTHER") is None
    # a stray object with the right code but no media_type is not the post
    decoy = {"x": [{"code": "DdRdwzPuqlV", "text": "no"}], "y": wrapped}
    assert reelpage.find_post(decoy, "DdRdwzPuqlV") is POST


def test_classify() -> None:
    c = reelpage.classify
    assert c(REEL, "Log in Sign up", has_post=True) == "ok"
    assert c(REEL, "Log in Post isn't available The link may be broken", False) == "unavailable"
    assert c(REEL, "Sorry, this page isn't available.", False) == "unavailable"
    assert c("https://www.instagram.com/accounts/login/?next=/reel/x/", "Log in", False) == "login_wall"
    assert c(REEL, "Phone number, username, or email", False, has_login_form=True) == "login_wall"
    assert c("https://www.instagram.com/challenge/?next=x", "", False) == "challenge"
    assert c(REEL, "Please wait a few minutes before you try again.", False) == "challenge"
    assert c(REEL, "", False, status=429) == "challenge"
    assert c(REEL, "", False) == "unknown"
    # a challenge outranks a post object that happens to be present
    assert c("https://www.instagram.com/challenge/", "", has_post=True) == "challenge"


if __name__ == "__main__":
    test_to_meta()
    test_pick_video()
    test_find_post()
    test_classify()
    print("reelpage checks passed")
