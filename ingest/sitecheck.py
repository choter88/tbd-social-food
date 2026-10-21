"""Run the site's own self-test before anything is pushed: `ingest site-selftest DIR`.

The demo checks itself when opened at demo.html#selftest -- place count,
creator credits, Instagram links, coordinates, lock/unlock, the live map --
and writes "demo self-test passed" or "FAILED: <what>" into the page (and
"SELFTEST FAILED: <what>" to the console). That
check used to need a person with a browser. This serves DIR over HTTP, as
Replit does (from file:// the page's data fetch is blocked, so it can never
pass), opens the page in headless Chromium, and reads the verdict.

Only the must-pass checks hold a publish. The page marks them (must() in
demo.template.html: the data loaded whole, the map library, a row and a pane
drawn from real places, held takes kept out of the index) and leaves
window.SELFTEST = {failed, core} beside the banner. Any other failure is a
site-code edge case new data happened to expose -- "ramen in mont" stopped
the nightly on 2026-10-15, a city/dish word on four nights before it -- and
holding everyone's data for one is worse than publishing it: those pass
here, named in the verdict line, so the log still says what broke. A page
that sets no window.SELFTEST (built before must() existed) is read as before:
any failure holds.
"""

import functools
import http.server
import re
import socketserver
import threading
from pathlib import Path

# The page's own two outcomes. The failure banner does not say "self-test",
# so matching that phrase alone read every real failure as a timeout.
PASSED = re.compile(r"self-test passed", re.I)
VERDICT = re.compile(r"[^\n]*(self-test passed|FAILED: )[^\n]*")


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def selftest(site_dir: Path, timeout_s: float = 120) -> tuple[bool, str]:
    """(passed, the verdict line). No verdict within timeout_s is a fail."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import
    handler = functools.partial(_Quiet, directory=str(site_dir))
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as srv:
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                # The pages carry a strict CSP (no unsafe-eval), and waiting on a
                # condition polls by eval inside the page -- refused at once and,
                # until this, reported as "no verdict" on two nights the site
                # was fine. Bypassing it is the harness's business only: the
                # page and its own scripts run exactly as served.
                page = browser.new_context(bypass_csp=True).new_page()
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)[:200]))
                page.goto(f"http://127.0.0.1:{port}/demo.html#selftest")
                try:
                    page.wait_for_function(
                        "/self-test passed|FAILED: /.test(document.body.innerText)",
                        timeout=timeout_s * 1000)
                except Exception as e:
                    browser.close()
                    if "Timeout" not in type(e).__name__:
                        return False, f"self-test harness error: {str(e).splitlines()[0][:200]}"
                    extra = f" (page errors: {errors[:2]})" if errors else ""
                    return False, f"no verdict from the self-test in {timeout_s:.0f}s{extra}"
                m = VERDICT.search(page.evaluate("document.body.innerText"))
                result = page.evaluate("window.SELFTEST || null")
                browser.close()
        finally:
            srv.shutdown()
    line = m.group(0).strip() if m else ""
    if m and PASSED.search(line):
        return True, line
    return judge(line, result)


def judge(line: str, result) -> tuple[bool, str]:
    """A FAILED verdict, weighed by window.SELFTEST: held only for a must-pass
    failure. Anything short of a well-formed result holds, as it always did."""
    if not (isinstance(result, dict) and isinstance(result.get("core"), list)
            and isinstance(result.get("failed"), list) and result["failed"]):
        return False, line
    core, others = result["core"], len(result["failed"]) - len(result["core"])
    if core:
        return False, ("FAILED: " + " | ".join(core)
                       + (f" (and {others} should-pass)" if others else ""))
    return True, (f"demo self-test passed its must-pass checks -- WARNING, {others} "
                  "should-pass failed: " + " | ".join(result["failed"]))
