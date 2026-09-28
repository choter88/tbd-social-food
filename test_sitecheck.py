"""Checks for `ingest site-selftest`: serve a built site over HTTP (as
Replit does) and read the demo's own #selftest verdict.
Run with: python test_sitecheck.py"""

import base64
import hashlib
import tempfile
from pathlib import Path

from ingest import sitecheck

# Stand-ins for site/demo.html: the verdict only appears after a data fetch,
# which is what fails from file:// and why this serves over HTTP.
# The real pages ship a hash-based Content-Security-Policy with no
# unsafe-eval (since 2026-09-25), as build.py writes it: a harness that evals
# in the page is refused instantly, and read that as "no verdict".
SCRIPT = """
// ~2s, like the real one: an instant verdict is read by the harness's first
// check, which the policy does not cover -- only its polling is refused.
setTimeout(() => fetch('data/x.json').then(r => r.json()).then(d => {
  // the real page's two outcomes, verbatim (demo.template.html, 2026-09-23)
  console.log(d.ok ? 'Cuddlefish demo self-test passed' : 'SELFTEST FAILED: a check | another');
  document.body.insertAdjacentHTML('beforeend',
    '<div>' + (d.ok ? 'demo self-test passed' : 'FAILED: a check | another') + '</div>');
}), 2000);
"""
_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
PAGE = (f"""<!doctype html><head><meta http-equiv="Content-Security-Policy" """
        f"""content="script-src 'self' 'sha256-{_HASH}'"></head>"""
        f"""<body><script>{SCRIPT}</script></body>""")

def site(tmp: str, ok: bool | None) -> Path:
    d = Path(tmp)
    (d / "data").mkdir()
    (d / "demo.html").write_text(PAGE if ok is not None else "<body>no verdict</body>")
    (d / "data" / "x.json").write_text('{"ok": %s}' % ("true" if ok else "false"))
    return d


def test_passed_failed_and_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ok, line = sitecheck.selftest(site(tmp, True), timeout_s=20)
        assert ok and "passed" in line, (ok, line)
    with tempfile.TemporaryDirectory() as tmp:
        ok, line = sitecheck.selftest(site(tmp, False), timeout_s=20)
        assert not ok and "FAILED: a check" in line, (ok, line)   # the reason, not a timeout
    with tempfile.TemporaryDirectory() as tmp:
        ok, line = sitecheck.selftest(site(tmp, None), timeout_s=4)
        assert not ok and "no verdict" in line, (ok, line)


if __name__ == "__main__":
    test_passed_failed_and_silent()
    print("sitecheck checks passed")
