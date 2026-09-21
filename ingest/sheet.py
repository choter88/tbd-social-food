"""Stage 5 of creator discovery: the review sheet. One static HTML page per
metro: every ranked candidate with avatar, bio, who vouched for them and
what they said, disclosure numbers, and three recent captions, plus a
keep checkbox. Rejected candidates are listed underneath with the reason,
so an over-eager filter is visible rather than silent.

Checkbox state lives in localStorage keyed by city and handle, so closing
the tab does not lose a half-finished review. The page cannot write to the
repo; it composes the `ingest keep` command and copies it to the clipboard.
"""

import html
import json

from .score import rank_key

TARGET = 30


def _sources(row: dict) -> str:
    out = []
    for s in json.loads(row["sources"] or "[]"):
        mark = "+" if s.get("polarity") == "recommended" else "-"
        q = f" <q>{html.escape(s['quote'])}</q>" if s.get("quote") else ""
        out.append(f'<li><span class="m{mark}">{mark}</span> '
                   f'<a href="{html.escape(s["url"])}">{html.escape(s.get("angle") or "source")}</a>{q}</li>')
    return f"<ul>{''.join(out)}</ul>"


def _row(rank: int, row: dict) -> str:
    profile = json.loads(row["profile"] or "{}")
    scores = json.loads(row["scores"] or "{}")
    h = html.escape(row["handle"])
    img = (f'<img src="{html.escape(row["avatar_path"])}" alt="">'
           if row.get("avatar_path") else '<div class="noimg"></div>')
    rate = scores.get("disclosure_rate")
    disc = ("n/a" if rate is None
            else f"{scores.get('disclosed')}/{scores.get('hosted')} ({rate:.0%})")
    caps = "".join(f"<li>{html.escape(p.get('caption') or '')[:280]}</li>"
                   for p in (profile.get("posts") or [])[:3])
    checked = " checked" if row.get("status") == "kept" else ""
    return f"""<tr data-handle="{h}">
<td class="rank">{rank}</td>
<td>{img}</td>
<td><a href="https://www.instagram.com/{h}/">@{h}</a><br>
<small>{html.escape(profile.get('full_name') or '')}</small><br>
<small>{row.get('followers') or '?'} followers</small></td>
<td class="bio">{html.escape(profile.get('bio') or '')}</td>
<td>{row.get('endorsements')}{_sources(row)}</td>
<td>{disc}</td>
<td><ul class="caps">{caps}</ul></td>
<td><input type="checkbox" class="keep"{checked}></td>
</tr>"""


def render(city: str, name: str, ranked: list[dict], rejected: list[dict]) -> str:
    ranked = sorted(ranked, key=rank_key, reverse=True)
    rows = []
    for i, r in enumerate(ranked, 1):
        rows.append(_row(i, r))
        if i == TARGET:
            rows.append(f'<tr class="cut"><td colspan="8">top {TARGET}</td></tr>')
    rej = "".join(f"<li>@{html.escape(r['handle'])} — {html.escape(r.get('reason') or '')}</li>"
                  for r in rejected)
    c = html.escape(city)
    return f"""<!doctype html>
<meta charset="utf-8">
<title>{html.escape(name)} creators</title>
<style>
body{{font:14px/1.4 system-ui;margin:16px}} table{{border-collapse:collapse;width:100%}}
td{{border-top:1px solid #ddd;padding:6px;vertical-align:top}} img{{width:64px;height:64px;border-radius:50%;object-fit:cover}}
.noimg{{width:64px;height:64px;border-radius:50%;background:#eee}} .bio{{max-width:22em;white-space:pre-wrap}}
ul{{margin:0;padding-left:1.2em}} .caps li{{max-width:30em;color:#444}} q{{color:#666}}
.m\\+{{color:green}} .m-{{color:#b00}} .rank{{color:#888}} .cut td{{background:#fff3cd;text-align:center}}
#cmd{{position:sticky;bottom:0;background:#fff;padding:8px;border-top:2px solid #333}}
code{{user-select:all}}
</style>
<h1>{html.escape(name)}: {len(ranked)} ranked, {len(rejected)} rejected</h1>
<p>Tick the ones to keep. The command at the bottom updates as you go.</p>
<table>
<tr><th></th><th></th><th>handle</th><th>bio</th><th>endorsed</th><th>disclosed/hosted</th><th>recent captions</th><th>keep</th></tr>
{''.join(rows)}
</table>
<details><summary>{len(rejected)} rejected</summary><ul>{rej}</ul></details>
<div id="cmd"><code id="k">ingest keep {c}</code> <button id="copy">copy</button></div>
<script>
const key = "keep:{c}";
let kept = new Set(JSON.parse(localStorage.getItem(key) || "[]"));
document.querySelectorAll("tr[data-handle]").forEach(tr => {{
  const h = tr.dataset.handle, box = tr.querySelector(".keep");
  if (box.checked) kept.add(h); else box.checked = kept.has(h);
  box.onchange = () => {{ box.checked ? kept.add(h) : kept.delete(h); save(); }};
}});
function save() {{
  localStorage.setItem(key, JSON.stringify([...kept]));
  document.getElementById("k").textContent = "ingest keep {c} " + [...kept].join(" ");
}}
document.getElementById("copy").onclick = () =>
  navigator.clipboard.writeText(document.getElementById("k").textContent);
save();
</script>
"""
