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
    # removed or hidden reels that say so in the title (2026-10-11): these read
    # as "unknown" and, three in a row, stopped two runs as a block
    assert c(REEL, "", False, title="This content is unavailable \u2022 Instagram") == "unavailable"
    assert c(REEL, "Log in This content is unavailable", False) == "unavailable"
    # the title only where it starts: a caption quoted in one is not the page
    assert c(REEL, "", False, title='x on Instagram: "this content is unavailable lol"') == "unknown"
    assert c(REEL, "", False, title="Instagram") == "unknown"
    assert c("https://www.instagram.com/accounts/login/?next=/reel/x/", "Log in", False) == "login_wall"
    assert c(REEL, "Phone number, username, or email", False, has_login_form=True) == "login_wall"
    assert c("https://www.instagram.com/challenge/?next=x", "", False) == "challenge"
    assert c(REEL, "Please wait a few minutes before you try again.", False) == "challenge"
    assert c(REEL, "", False, status=429) == "challenge"
    assert c(REEL, "", False) == "unknown"
    # visible to nobody logged out -- the reel, not a block (texts as served 2026-09-23)
    assert c(REEL, "Log In Sign Up People under 18 can't see this content", False) == "restricted"
    assert c(REEL, "Age-restricted content This content is age-restricted", False) == "restricted"
    assert c(REEL, "Log In Sign Up This profile is private Follow x to see", False) == "restricted"
    # a caption that happens to say so does not turn a real post into one
    assert c(REEL, "our age-restricted bar menu", has_post=True) == "ok"
    # a challenge outranks a post object that happens to be present
    assert c("https://www.instagram.com/challenge/", "", has_post=True) == "challenge"
    assert c(REEL, "", has_post=True, status=429) == "challenge"
    # ...but challenge *wording* on a page that has the post is a caption or a
    # comment, not a challenge page (the breaker tripped on one reel 3 days running)
    assert c(REEL, "Great tacos, will try again later!", has_post=True) == "ok"
    assert c(REEL, "this sauce looks suspicious lol", has_post=True) == "ok"


class FakeCtx:
    def __init__(self, cookies):
        self.jar, self.cleared = cookies, []
    def cookies(self, url=None):
        return list(self.jar)
    def clear_cookies(self, **kw):
        self.cleared.append(kw)
        self.jar = [c for c in self.jar if not kw["domain"].search(c["domain"])]


IG = ".instagram.com"


def test_ensure_logged_out() -> None:
    logged_in = FakeCtx([{"name": "sessionid", "value": "abc", "domain": IG},
                         {"name": "mid", "value": "m", "domain": IG},
                         {"name": "other", "value": "x", "domain": ".example.com"}])
    assert reelpage.ensure_logged_out(logged_in) is True
    assert [c["name"] for c in logged_in.jar] == ["other"]      # every instagram cookie gone
    anon = FakeCtx([{"name": "mid", "value": "m", "domain": IG}])
    assert reelpage.ensure_logged_out(anon) is False and anon.cleared == []
    empty = FakeCtx([{"name": "sessionid", "value": "", "domain": IG}])
    assert reelpage.ensure_logged_out(empty) is False          # an emptied cookie is not a login


def test_fetch_reel_checks_before_loading() -> None:
    order = []
    ctx = FakeCtx([{"name": "sessionid", "value": "abc", "domain": IG}])
    class Page:
        context = ctx
        def goto(self, url, **kw):
            order.append(("goto", [c["name"] for c in ctx.jar]))
            raise RuntimeError("stop here")
    try:
        reelpage.fetch_reel(Page(), REEL)
    except reelpage.ReelUnavailable:
        pass
    assert order == [("goto", [])], order                   # logged out before the page loaded


# The logged-out modal's shape as Instagram served it on 2026-09-23: a
# role=dialog whose close control is an svg labelled "Close" inside a
# role=button div. Escape does nothing to it; only the X closes it.
MODAL = """<div role="dialog" id="m">
  <div role="button" onclick="document.getElementById('m').remove()">
    <svg aria-label="Close" width="24" height="24"><rect width="24" height="24"/></svg>
  </div>
  <p>Never miss a post from someone</p>
</div>"""


def test_dismiss_signup_clicks_the_x() -> None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content(MODAL)
        page.keyboard.press("Escape")                              # what the code used to do
        assert page.locator('[role="dialog"]').count() == 1       # ...and it does nothing
        assert reelpage.dismiss_signup(page, wait=(0.0, 0.0)) is True
        assert page.locator('[role="dialog"]').count() == 0       # the X closed it
        page.set_content("<p>no modal this time</p>")
        assert reelpage.dismiss_signup(page, wait=(0.0, 0.0), appear_ms=300) is False
        b.close()


# A 1x1 JPEG: stands in for the 150px profile photo a logged-out profile
# page shows in its header (img alt "<handle>'s profile picture").
PIXEL = ("data:image/jpeg;base64,/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////"
         "////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QA"
         "FBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=")


def test_avatar_from_page() -> None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content(f'''<header><img alt="garetheats's profile picture" src="{PIXEL}">
            <img alt="garetheats's highlight story picture" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="></header>''')
        data = reelpage.avatar_from_page(page, "garetheats", wait_ms=500)
        assert data and data[:2] == b"\xff\xd8", data[:4]           # the profile photo, a JPEG
        page.set_content("<header><p>no photo on this profile</p></header>")
        assert reelpage.avatar_from_page(page, "garetheats", wait_ms=300) is None
        b.close()


if __name__ == "__main__":
    test_to_meta()
    test_pick_video()
    test_find_post()
    test_classify()
    test_ensure_logged_out()
    test_fetch_reel_checks_before_loading()
    test_dismiss_signup_clicks_the_x()
    test_avatar_from_page()
    print("reelpage checks passed")
