"""site-photos.sh: the nightly dish-photo upload, which never fails the publish.
Run with: python test_site_photos.py"""
import os
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEY = "SECRET-SERVICE-KEY-123"
CFG = ["SUPABASE_URL=https://x.supabase.co", f"SUPABASE_SERVICE_KEY={KEY}"]
# stands in for the site repo's supabase/upload_frames.py: records how it was called
STUB = '''import os, sys, time
open(os.environ["MARK"], "w").write(" ".join(sys.argv[1:]) + "|" + os.environ.get("SUPABASE_URL", "")
                                    + "|" + ("key" if os.environ.get("SUPABASE_SERVICE_KEY") else ""))
if os.environ.get("STUB_HANG"):
    open(os.environ["MARK"] + ".pid", "w").write(str(os.getpid()))
    time.sleep(int(os.environ["STUB_HANG"]))
print("uploaded 3, deleted 1; public prefix x")
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
'''


def run(tmp: str, env_lines: list, mode: str = "up", manifest: bool = True, **extra):
    site = Path(tmp) / "site"
    (site / "supabase").mkdir(parents=True, exist_ok=True)
    (site / "supabase" / "upload_frames.py").write_text(STUB)
    if manifest:
        (site / "supabase" / ".frames-uploaded.json").write_text("{}")
    envf = Path(tmp) / "env"
    envf.write_text("\n".join(env_lines) + "\n")
    mark = Path(tmp) / "mark"
    env = dict(os.environ, SITE=str(site), ENV_FILE=str(envf), MARK=str(mark), **extra)
    p = subprocess.run([str(HERE / "site-photos.sh"), mode], env=env, capture_output=True, text=True, timeout=60)
    return p, (mark.read_text() if mark.exists() else None)


def test_no_key_skips() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, ["SUPABASE_URL=https://x.supabase.co"])
        assert p.returncode == 0 and mark is None and "skipped" in p.stdout, (p.stdout, mark)


def test_up_uploads_and_never_prunes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, CFG, "up")
        assert p.returncode == 0 and mark == "|https://x.supabase.co|key", (p.stdout, mark)
        assert "site: photos (up): uploaded 3, deleted 1" in p.stdout, p.stdout
        assert KEY not in p.stdout + p.stderr, "the key is never printed"


def test_prune_prunes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, CFG, "prune")
        assert p.returncode == 0 and mark == "--prune|https://x.supabase.co|key", (p.stdout, mark)
        assert "site: photos (prune): uploaded 3, deleted 1" in p.stdout, p.stdout


def test_the_first_upload_is_not_the_nightlys_job() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ("up", "prune"):
            p, mark = run(tmp, CFG, mode, manifest=False)
            assert p.returncode == 0 and mark is None and "no first upload yet" in p.stdout, (mode, p.stdout, mark)


def test_a_failed_upload_does_not_fail_the_publish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, _ = run(tmp, CFG, "up", STUB_EXIT="1")
        assert p.returncode == 0 and "did not finish" in p.stdout, p.stdout


def test_a_stalled_upload_is_stopped_and_does_not_fail_the_publish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        t0 = time.time()
        p, _ = run(tmp, CFG, "up", STUB_HANG="20", PHOTOS_TIMEOUT="1")
        assert time.time() - t0 < 15, "the bound did not stop the uploader"
        assert p.returncode == 0 and "site: photos (up): stopped after 1s" in p.stdout, p.stdout
        pid = int((Path(tmp) / "mark.pid").read_text())
        try:
            os.kill(pid, 0)
            raise AssertionError("the uploader is still running")
        except ProcessLookupError:
            pass


def test_an_uploader_that_cannot_start_is_not_reported_as_done() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        bare = Path(tmp) / "bin"            # a PATH with the script's own tools and no python3
        bare.mkdir()
        for tool in ("dirname", "tail"):
            (bare / tool).symlink_to(f"/usr/bin/{tool}")
        p, mark = run(tmp, CFG, "up", PATH=str(bare))
        assert p.returncode == 0 and mark is None and "did not finish" in p.stdout, (p.stdout, mark)


def test_an_unknown_mode_is_harmless() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, CFG, "wipe")
        assert p.returncode == 0 and mark is None, (p.stdout, p.stderr, mark)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("site-photos checks passed")
