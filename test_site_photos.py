"""site-photos.sh: the nightly dish-photo upload, which never fails the publish.
Run with: python test_site_photos.py"""
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEY = "SECRET-SERVICE-KEY-123"
CFG = ["SUPABASE_URL=https://x.supabase.co", f"SUPABASE_SERVICE_KEY={KEY}"]
# stands in for the site repo's supabase/upload_frames.py: records how it was called.
# STUB_SELFTEST picks what --selftest does: ok (the manifest-aware uploader), noline (exits 0
# without the line), badexit (the line, then exit 1), old (the stamp-based uploader that
# ignores every flag, and uploads when it has the key), slow (ok, after STUB_SELFTEST_HANG seconds)
STUB = '''import os, sys, time
mode = os.environ.get("STUB_SELFTEST", "ok")
if "--selftest" in sys.argv and mode != "old":
    if mode == "slow":
        open(os.environ["MARK"] + ".selftest.pid", "w").write(str(os.getpid()))
        time.sleep(int(os.environ["STUB_SELFTEST_HANG"]))
    print("nothing to check" if mode == "noline" else "upload_frames self-check OK")
    sys.exit(1 if mode == "badexit" else 0)
if mode == "old" and not (os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY")):
    print("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set", file=sys.stderr)
    sys.exit(2)
open(os.environ["MARK"], "w").write(" ".join(sys.argv[1:]) + "|" + os.environ.get("SUPABASE_URL", "")
                                    + "|" + ("key" if os.environ.get("SUPABASE_SERVICE_KEY") else ""))
if os.environ.get("STUB_HANG"):
    open(os.environ["MARK"] + ".pid", "w").write(str(os.getpid()))
    time.sleep(int(os.environ["STUB_HANG"]))
fail = os.environ.get("STUB_FAIL")
if fail == "keys":      # what the real uploader does: the plan line to stdout (block-buffered into a file),
    print("5 published photos: 5 to upload (0.2 MB), 0 no longer published, 0 with no file in src/frames")
    n = int(os.environ.get("STUB_KEYS", "3"))
    print(f"{n} failed; a rerun retries them:", file=sys.stderr)      # then the header and the keys on stderr
    for i in range(1, n + 1):
        print(f"  AAA/dish{i}.jpg: HTTP Error 500: boom", file=sys.stderr)
    sys.exit(1)
if fail == "order":
    print("first, on stdout")
    print("second, on stderr", file=sys.stderr)
    sys.exit(1)
print("uploaded 3, deleted 1; public prefix x")
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
'''


def run(tmp: str, env_lines: list, mode: str = "up", manifest: bool = True, script=None, during=None, **extra):
    site = Path(tmp) / "site"
    (site / "supabase").mkdir(parents=True, exist_ok=True)
    (site / "supabase" / "upload_frames.py").write_text(STUB)
    if manifest:
        (site / "supabase" / ".frames-uploaded.json").write_text("{}")
    envf = Path(tmp) / "env"
    envf.write_text("\n".join(env_lines) + "\n")
    mark = Path(tmp) / "mark"
    env = dict(os.environ, SITE=str(site), ENV_FILE=str(envf), MARK=str(mark), **extra)
    cmd = [str(script or HERE / "site-photos.sh"), mode]
    if during is None:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    else:       # `during` runs once the stub is up (STUB_HANG), while the script is still going
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if Path(str(mark) + ".pid").exists():
                break
            time.sleep(0.1)
        during()
        out, err = proc.communicate(timeout=60)
        p = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    return p, (mark.read_text() if mark.exists() else None)


def test_no_venv_says_so() -> None:
    # the keys are there, but the script's own .venv is not (a fresh worktree, a
    # broken install): it says that, not that the keys are missing, and still
    # never fails the publish
    with tempfile.TemporaryDirectory() as tmp:
        bare = Path(tmp) / "bare"
        bare.mkdir()
        script = bare / "site-photos.sh"
        script.write_text((HERE / "site-photos.sh").read_text())
        script.chmod(0o755)
        p, mark = run(tmp, CFG, script=script)
        assert p.returncode == 0 and mark is None, (p.stdout, p.stderr, mark)
        assert ".venv/bin/python" in p.stdout and "no SUPABASE_URL" not in p.stdout, p.stdout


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
            # where to read how: a file that is on this repo's main, not a plan on a site branch
            assert "FRAMES_RUNBOOK.md, section 5" in p.stdout and "dish-photos-web" not in p.stdout, p.stdout


def test_the_readme_names_the_secrets_and_the_photo_log() -> None:
    readme = (HERE / "README.md").read_text()
    for needle in ("SUPABASE_DB_URL", "SUPABASE_SERVICE_KEY", "service_role", "../nomnom-publish.photos.log", "ENV_FILE"):
        assert needle in readme, needle


def test_both_time_limits_are_documented() -> None:
    assert "PHOTOS_TIMEOUT" in (HERE / ".env.example").read_text()
    assert "PHOTOS_SELFTEST_TIMEOUT" in (HERE / ".env.example").read_text()
    for name in ("FRAMES_RUNBOOK.md", "site-photos.sh"):
        assert "PHOTOS_SELFTEST_TIMEOUT" in (HERE / name).read_text(), name


def test_the_docs_do_not_send_the_reader_to_a_plan_that_is_on_a_branch() -> None:
    for name in ("FRAMES_RUNBOOK.md", "site-photos.sh", "README.md", ".env.example"):
        assert "dish-photos-web" not in (HERE / name).read_text(), name


def test_a_site_checkout_with_the_old_uploader_is_not_run() -> None:
    # the stamp-based upload_frames.py ignores --prune and sends every src/frames/*.jpg, held
    # takes included, to a public bucket: only an uploader that passes its own --selftest runs
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ("up", "prune"):
            for stub in ("old", "noline", "badexit"):
                # the key is in this process's environment too: the check must not pass it on
                p, mark = run(tmp, CFG, mode, STUB_SELFTEST=stub, SUPABASE_URL="https://x.supabase.co",
                              SUPABASE_SERVICE_KEY=KEY)
                assert p.returncode == 0 and mark is None, (mode, stub, p.stdout, mark)
                assert f"site: photos ({mode}):" in p.stdout and "--selftest" in p.stdout \
                    and "skipped" in p.stdout, (mode, stub, p.stdout)
                assert KEY not in p.stdout + p.stderr, "the key is never printed"


def _gone(pidfile: Path) -> bool:
    try:
        os.kill(int(pidfile.read_text()), 0)
    except ProcessLookupError:
        return True
    return False


def test_a_selftest_that_hangs_is_stopped_and_the_uploader_skipped() -> None:
    # the --selftest gate runs while the publish lock is held, twice a night: it is bounded like
    # the upload (PHOTOS_SELFTEST_TIMEOUT, default 60), and a timeout counts as a failed self-test
    with tempfile.TemporaryDirectory() as tmp:
        for mode in ("up", "prune"):
            t0 = time.time()
            p, mark = run(tmp, CFG, mode, STUB_SELFTEST="slow", STUB_SELFTEST_HANG="8", PHOTOS_SELFTEST_TIMEOUT="1",
                          SUPABASE_URL="https://x.supabase.co", SUPABASE_SERVICE_KEY=KEY)
            assert time.time() - t0 < 6, f"the bound did not stop the self-test ({mode})"
            assert p.returncode == 0 and mark is None, (mode, p.stdout, p.stderr, mark)
            assert f"site: photos ({mode}):" in p.stdout and "--selftest" in p.stdout \
                and "timed out after 1s" in p.stdout and "skipped" in p.stdout, (mode, p.stdout)
            assert KEY not in p.stdout + p.stderr, "the key is never printed"
            assert _gone(Path(tmp) / "mark.selftest.pid"), "the self-test is still running"


def test_a_slow_selftest_within_the_limit_still_lets_the_uploader_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, CFG, "up", STUB_SELFTEST="slow", STUB_SELFTEST_HANG="1")      # the default limit
        assert p.returncode == 0 and mark == "|https://x.supabase.co|key", (p.stdout, p.stderr, mark)
        assert "uploaded 3, deleted 1" in p.stdout, p.stdout


def test_a_failed_upload_does_not_fail_the_publish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, _ = run(tmp, CFG, "up", STUB_EXIT="1")
        assert p.returncode == 0 and "did not finish" in p.stdout, p.stdout


def test_a_failed_upload_shows_the_failed_header_and_keeps_the_order() -> None:
    # the uploader's stdout is block-buffered when it writes to a file, so it reached the log after
    # its stderr; and `tail -3` alone dropped the "N failed; a rerun retries them:" header
    with tempfile.TemporaryDirectory() as tmp:
        p, _ = run(tmp, CFG, "up", STUB_FAIL="keys")
        assert p.returncode == 0 and "did not finish" in p.stdout, p.stdout
        assert "3 failed; a rerun retries them:" in p.stdout, p.stdout
        lines = p.stdout.splitlines()
        head = lines.index("3 failed; a rerun retries them:")
        assert [ln.strip() for ln in lines[head + 1:]] == [f"AAA/dish{i}.jpg: HTTP Error 500: boom" for i in (1, 2, 3)], p.stdout
        assert p.stdout.count("3 failed;") == 1, p.stdout
        p, _ = run(tmp, CFG, "up", STUB_FAIL="keys", STUB_KEYS="1")     # the header is in the last three lines too
        assert p.stdout.count("1 failed; a rerun retries them:") == 1, "the header is shown once"
        shown = p.stdout.index("5 published photos"), p.stdout.index("1 failed; a rerun"), p.stdout.index("AAA/dish1.jpg")
        assert list(shown) == sorted(shown), "and the lines are in the order the uploader said them"
        assert KEY not in p.stdout + p.stderr, "the key is never printed"
        p, _ = run(tmp, CFG, "up", STUB_FAIL="order")
        assert p.stdout.index("first, on stdout") < p.stdout.index("second, on stderr"), p.stdout


def test_a_stalled_upload_is_stopped_and_does_not_fail_the_publish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        t0 = time.time()
        p, _ = run(tmp, CFG, "up", STUB_HANG="20", PHOTOS_TIMEOUT="1")
        assert time.time() - t0 < 15, "the bound did not stop the uploader"
        assert p.returncode == 0 and "site: photos (up): stopped after 1s" in p.stdout, p.stdout
        assert _gone(Path(tmp) / "mark.pid"), "the uploader is still running"


def test_an_uploader_that_cannot_start_is_not_reported_as_done() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        bare = Path(tmp) / "bin"            # a PATH with the script's own tools, and a python3 that
        bare.mkdir()                        # passes --selftest and is gone by the time it is run for real
        for tool in ("dirname", "tail", "env"):
            (bare / tool).symlink_to(f"/usr/bin/{tool}")
        (bare / "python3").write_text('#!/bin/bash\necho "upload_frames self-check OK"; /bin/rm "$0"\n')
        (bare / "python3").chmod(0o755)
        p, mark = run(tmp, CFG, "up", PATH=str(bare))
        assert p.returncode == 0 and mark is None and "did not finish" in p.stdout, (p.stdout, mark)


def _first_upload_section() -> str:
    text = (HERE / "FRAMES_RUNBOOK.md").read_text()
    return text.split("### First upload, by hand", 1)[1].split("\n## 6.", 1)[0]


def _steps(section: str) -> dict:
    """{step number: its text} for the numbered steps (a bold title after "N. ")."""
    parts = re.split(r"(?m)^(\d+)\. \*\*", section)
    return {int(parts[i]): parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def test_the_runbook_looks_for_strays_in_the_bucket_before_the_first_upload() -> None:
    # site main's old stamp-based uploader sent every src/frames/*.jpg, held takes and
    # below-threshold picks included, and nobody has checked it was never run against the
    # production bucket: --reconcile --dry-run lists what is there that is not published
    section = _first_upload_section()
    steps = _steps(section)
    assert sorted(steps) == list(range(1, len(steps) + 1)), f"numbering is not 1..N: {sorted(steps)}"
    where = {}
    for n, body in steps.items():
        for name, needle in (("probe", "--probe"), ("strays", "--reconcile --dry-run"), ("dry", "upload_frames.py --dry-run"),
                             ("upload", "caffeinate -i env SUPABASE_URL"), ("count", "distinct published photos")):
            if needle in body:
                assert name not in where, f"{name} appears in steps {where[name]} and {n}"
                where[name] = n
    assert set(where) == {"probe", "strays", "dry", "upload", "count"}, where
    assert where["probe"] < where["strays"] < where["dry"] < where["upload"], where
    assert 'SUPABASE_URL="$SB" SUPABASE_SERVICE_KEY="$SK" python3 supabase/upload_frames.py --reconcile --dry-run' \
        in steps[where["strays"]]
    body = steps[where["strays"]]
    for needle in ("old stamp-based uploader", "held takes", "0 not published", "--reconcile", "manifest", "gate",
                   "mtime 0", "2.2 GB", "by hand"):
        assert needle in body, (needle, body)
    # the cross-references follow the numbers: the intro's range, and "step N's count"
    assert f"steps 2 to {len(steps)} in one shell" in section, f"the intro should say steps 2 to {len(steps)}"
    assert f"step {where['count']}'s count" in steps[where["dry"]], "the dry run compares with the count step"
    # the key is only ever passed on in an environment assignment or tested for being set, never printed
    fenced = False
    for line in section.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        if not fenced:
            continue                            # prose may name $SK
        if "$SK" in line:
            assert re.search(r'SUPABASE_SERVICE_KEY="\$SK"|\[ -n "\$SK" \]', line), line
        assert not re.search(r"\b(echo|printf|cat)\b[^\n]*\$\{?(SK|SUPABASE_SERVICE_KEY)\b", line), line


def test_the_runbook_says_how_to_turn_it_off_and_what_it_costs() -> None:
    text = (HERE / "FRAMES_RUNBOOK.md").read_text()
    assert "## 5. Publish" in text, "site-photos.sh and the README point at section 5"
    off = text.split("### Turning it off", 1)[1].split("\n## ", 1)[0]
    for needle in ("SUPABASE_SERVICE_KEY", ".env", "skipped", "dish-photos-page", "revert", "bucket", "pruned", "dashboard"):
        assert needle in off, (needle, off)
    cost = _first_upload_section().split("**What it costs", 1)[1].split("\n1. **", 1)[0]
    for needle in ("2.2 GB", "storage", "egress", "44x78", "35 KB"):
        assert needle in cost, (needle, cost)


def _publish_calls() -> tuple:
    """site-publish.sh as (code lines, {mode: index of its site-photos.sh call}, the if
    conditions open at that call). Comments are skipped; a one-line if...fi opens nothing."""
    lines = (HERE / "site-publish.sh").read_text().splitlines()
    found, stack = {}, []
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#"):
            continue
        for mode in ("up", "prune"):
            if re.search(rf"\./site-photos\.sh {mode}\b", s):
                assert mode not in found, f"two {mode} calls"
                found[mode] = (i, stack + ([s] if s.startswith("if ") else []))
        if s.startswith("if ") and not s.endswith("; fi"):
            stack.append(s)
        elif s == "fi":
            stack.pop()
    assert not stack, "unbalanced if/fi"
    return lines, found


def test_the_photos_run_every_night_not_only_with_the_frames_pass() -> None:
    # RUN_FRAMES is the switch for a paid model pass. With it off the build still
    # publishes img (export-json, the load), so photos keep being served: the upload
    # and above all the takedown of a creator who left must not depend on it.
    _, found = _publish_calls()
    assert set(found) == {"up", "prune"}, found
    for mode, (_, conds) in found.items():
        assert not any("RUN_FRAMES" in c for c in conds), (mode, conds)


def test_the_photos_go_up_before_the_load_and_come_down_after_it() -> None:
    lines, found = _publish_calls()
    up, prune = found["up"][0], found["prune"][0]
    load = next(i for i, ln in enumerate(lines) if "exec python3 supabase/refresh_db.py" in ln)
    add = max(i for i, ln in enumerate(lines) if ln.strip() == 'git -C "$SITE" add -A')
    assert up < load < prune < add, (up, load, prune, add)
    assert lines[up + 1].strip() == "", "a blank line after the up call, so it does not read as part of step 6's comment"


def test_editing_the_script_while_it_runs_does_not_derail_it() -> None:
    # bash reads a script by byte offset as it goes and the uploader runs for up to PHOTOS_TIMEOUT:
    # a git pull of the live checkout in that time must not change what the running copy does,
    # which is why publish.sh and site-publish.sh keep everything in main()
    with tempfile.TemporaryDirectory() as tmp:
        app = Path(tmp) / "app"
        app.mkdir()
        script = app / "site-photos.sh"
        script.write_text((HERE / "site-photos.sh").read_text())
        script.chmod(0o755)
        (app / ".venv").symlink_to(HERE / ".venv")

        def edit() -> None:         # in place, as an editor does: the same file, longer, near the top
            text = script.read_text()
            with open(script, "r+") as f:
                f.write(text.replace("\n", "\n# " + "padding " * 30 + "\n", 1))
        p, _ = run(tmp, CFG, "up", script=script, during=edit, STUB_HANG="2", PHOTOS_TIMEOUT="30")
        assert p.returncode == 0 and p.stderr == "", (p.returncode, p.stdout, p.stderr)
        assert p.stdout == "site: photos (up): uploaded 3, deleted 1; public prefix x\n", (p.stdout, p.stderr)


def test_an_unset_site_is_a_skip_not_a_failure() -> None:
    # "never fails the publish", also from a hand call: SITE unset or empty exits 0, saying why
    with tempfile.TemporaryDirectory() as tmp:
        for setting in ({"SITE": None}, {"SITE": ""}):
            for mode in ("up", "prune"):
                env = {k: v for k, v in os.environ.items() if k != "SITE"}
                env.update({k: v for k, v in setting.items() if v is not None}, ENV_FILE=str(Path(tmp) / "env"))
                p = subprocess.run([str(HERE / "site-photos.sh"), mode], env=env, capture_output=True, text=True, timeout=60)
                assert p.returncode == 0 and p.stderr == "", (setting, mode, p.returncode, p.stdout, p.stderr)
                assert p.stdout == "site: photos: SITE is not set -- skipped\n", (setting, mode, p.stdout)


def test_an_unknown_mode_is_harmless() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p, mark = run(tmp, CFG, "wipe")
        assert p.returncode == 0 and mark is None, (p.stdout, p.stderr, mark)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("site-photos checks passed")
