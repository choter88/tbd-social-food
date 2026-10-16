"""Checks for `ingest site-selftest`: serve a built site over HTTP (as
Replit does) and read the demo's own #selftest verdict.
Run with: python test_sitecheck.py"""

import base64
import hashlib
import json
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
  // the real page's two outcomes, verbatim (demo.template.html, 2026-09-23);
  // since 2026-10-16 it also leaves which checks failed, and which were must()
  const failed = d.failed || ['a check', 'another'];
  if (d.failed) window.SELFTEST = {failed: d.failed, core: d.core};
  console.log(d.ok ? 'Cuddlefish demo self-test passed' : 'SELFTEST FAILED: ' + failed.join(' | '));
  document.body.insertAdjacentHTML('beforeend',
    '<div>' + (d.ok ? 'demo self-test passed' : 'FAILED: ' + failed.join(' | ')) + '</div>');
}), 2000);
"""
_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
PAGE = (f"""<!doctype html><head><meta http-equiv="Content-Security-Policy" """
        f"""content="script-src 'self' 'sha256-{_HASH}'"></head>"""
        f"""<body><script>{SCRIPT}</script></body>""")

def site(tmp: str, ok: bool | None, result: dict | None = None) -> Path:
    d = Path(tmp)
    (d / "data").mkdir()
    (d / "demo.html").write_text(PAGE if ok is not None else "<body>no verdict</body>")
    (d / "data" / "x.json").write_text(json.dumps({"ok": bool(ok), **(result or {})}))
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


def test_only_must_pass_holds() -> None:
    with tempfile.TemporaryDirectory() as tmp:   # a search edge case: published, and named
        ok, line = sitecheck.selftest(site(tmp, False, {"failed": ["ramen in mont"], "core": []}),
                                      timeout_s=20)
        assert ok and "WARNING, 1 should-pass failed: ramen in mont" in line, (ok, line)
    with tempfile.TemporaryDirectory() as tmp:   # the data did not load whole: held
        ok, line = sitecheck.selftest(site(tmp, False, {"failed": ["18950 places, got 12", "ramen in mont"],
                                                        "core": ["18950 places, got 12"]}), timeout_s=20)
        assert not ok and line == "FAILED: 18950 places, got 12 (and 1 should-pass)", (ok, line)


def test_judge() -> None:
    j = sitecheck.judge
    assert j("FAILED: x", None) == (False, "FAILED: x")                    # a page from before must()
    assert j("FAILED: x", {"failed": [], "core": []}) == (False, "FAILED: x")   # says FAILED, names nothing
    assert j("FAILED: x", {"failed": "x", "core": []})[0] is False         # malformed
    assert j("FAILED: a | b", {"failed": ["a", "b"], "core": ["a"]}) == (False, "FAILED: a (and 1 should-pass)")
    assert j("FAILED: a", {"failed": ["a"], "core": ["a"]}) == (False, "FAILED: a")
    ok, line = j("FAILED: a | b", {"failed": ["a", "b"], "core": []})
    assert ok and line.endswith("WARNING, 2 should-pass failed: a | b"), line


if __name__ == "__main__":
    test_judge()
    test_passed_failed_and_silent()
    test_only_must_pass_holds()
    print("sitecheck checks passed")
