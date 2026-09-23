"""Checks for `ingest site-selftest`: serve a built site over HTTP (as
Replit does) and read the demo's own #selftest verdict.
Run with: python test_sitecheck.py"""

import tempfile
from pathlib import Path

from ingest import sitecheck

# Stand-ins for site/demo.html: the verdict only appears after a data fetch,
# which is what fails from file:// and why this serves over HTTP.
PAGE = """<!doctype html><body><script>
fetch('data/x.json').then(r => r.json()).then(d => {
  document.body.insertAdjacentHTML('beforeend',
    '<div>demo self-test ' + (d.ok ? 'passed' : 'failed: 2 checks') + '</div>');
});
</script></body>"""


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
        assert not ok and "failed" in line, (ok, line)
    with tempfile.TemporaryDirectory() as tmp:
        ok, line = sitecheck.selftest(site(tmp, None), timeout_s=2)
        assert not ok and "no verdict" in line, (ok, line)


if __name__ == "__main__":
    test_passed_failed_and_silent()
    print("sitecheck checks passed")
