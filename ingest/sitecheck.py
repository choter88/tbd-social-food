"""Run the site's own self-test before anything is pushed: `ingest site-selftest DIR`.

The demo checks itself when opened at demo.html#selftest -- place count,
creator credits, Instagram links, coordinates, lock/unlock, the live map --
and writes "demo self-test passed" or "FAILED: <what>" into the page (and
"SELFTEST FAILED: <what>" to the console). That
check used to need a person with a browser. This serves DIR over HTTP, as
Replit does (from file:// the page's data fetch is blocked, so it can never
pass), opens the page in headless Chromium, and reads the verdict.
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
                browser.close()
        finally:
            srv.shutdown()
    line = m.group(0).strip() if m else ""
    return bool(m and PASSED.search(line)), line
