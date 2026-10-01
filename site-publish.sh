#!/bin/bash
# Rebuild the site from tonight's data, check it, and push it to GitHub --
# so the only step left is Replit's "pull, then Publish", which works from
# any browser. Called by publish.sh; safe to run by hand.
#
# Works in its own clone of the site repo (../nomnom-publish), never in
# ../nomnom. Every run starts from GitHub's main exactly (reset --hard), so
# the build uses the site code as it currently is, and nothing half-done in
# a person's working copy can be swept into a data commit and pushed. Your
# own checkout gets the result by `git pull`.
#
# Nothing is pushed unless the demo's own #selftest passes (see
# ingest/sitecheck.py). Any failure leaves GitHub as it was and says why.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

main() {
source .venv/bin/activate || { echo "site: no .venv — see README setup"; return 1; }
SITE="${NOMNOM_DIR:-$(cd .. && pwd)/nomnom-publish}"
if [ ! -d "$SITE/.git" ]; then
  echo "site: no clone at $SITE — skipping (README: 'Publishing to the site repo')"
  return 0
fi
echo "--- site: rebuilding in $SITE ---"
BUILD_LOG="$SITE.build.log"

# 1. GitHub's main, exactly. This clone is the pipeline's alone.
if ! { git -C "$SITE" fetch -q origin && git -C "$SITE" checkout -q main \
       && git -C "$SITE" reset -q --hard origin/main && git -C "$SITE" clean -qfd; }; then
  echo "site: could not sync with GitHub — nothing pushed tonight"; return 1
fi

# 2. Tonight's data. To temporaries first: a half-written demo.json is
# worse than a stale one -- export_db.py reads it without complaint and
# quietly publishes a smaller dataset.
TMP=$(mktemp -d)
if ! { ingest export-json > "$TMP/demo.json" && ingest export-places > "$TMP/places.tsv" \
       && ingest export-roster --min-places 1 > "$TMP/creators.txt" \
       && [ -s "$TMP/demo.json" ] && [ -s "$TMP/places.tsv" ]; }; then
  echo "site: export failed — nothing pushed tonight"; rm -rf "$TMP"; return 1
fi
mv "$TMP/demo.json" "$TMP/places.tsv" "$SITE/src/"
# The roster says "has enough on the map to show" -- one geocoded place
# (--min-places 1: every creator with anything mapped, 2026-09-29). A creator also needs a
# logo to render, and the build refuses one without -- which would hold
# back everyone's data for one missing photo. The creator's profile photo
# fills in (never over an existing logo): discovery's, or else fetched from
# their public profile in the logged-out browser (--fetch). Anyone still
# without one waits here, named in the log.
ingest site-logos --fetch "$TMP/creators.txt" "$SITE/src/logos" | sed 's/^/site: /'
HELD=""
while IFS= read -r line; do
  h="${line%% *}"
  if [ -z "$line" ] || [ "${line:0:1}" = "#" ] || ls "$SITE/src/logos/$h".* >/dev/null 2>&1; then
    printf '%s\n' "$line"
  else
    printf '# %s  (held: no logo yet, add src/logos/%s.jpg)\n' "$line" "$h"
    HELD="$HELD $h"
  fi
done < "$TMP/creators.txt" > "$SITE/src/creators.txt"
rm -rf "$TMP"
[ -n "$HELD" ] && echo "site: held back until they have a logo:$HELD"
# The picked dish frames, for supabase/upload_frames.py to push to storage.
# Gated on the same switch as the frames pass, so "frames off" means
# nothing about them moves either.
if [ "${RUN_FRAMES:-0}" = "1" ] && [ -d media/frames ]; then
  mkdir -p "$SITE/src/frames"
  rsync -a --delete media/frames/ "$SITE/src/frames/"
fi

# 3. Build: names for new creators, the index (twice, around the roster
# prune -- see sync_roster.py), the page data, then every page with the
# logo palette refreshed. The site repo's README steps, in order.
if ! {
  ingest export-names | python3 "$SITE/src/merge_names.py" \
  && ( cd "$SITE" && python3 src/export_db.py && python3 src/sync_roster.py \
       && python3 src/export_db.py \
       && cd src/pipeline && python3 from_db.py && python3 to_js.py && python3 assemble.py \
       && cd ../.. && python3 src/build_all.py --palette )
} > "$BUILD_LOG" 2>&1; then
  echo "site: build failed — nothing pushed tonight. Last lines ($BUILD_LOG):"
  tail -8 "$BUILD_LOG"; return 1
fi

# 4. The demo's own self-test, served over HTTP the way Replit serves it.
# Its dish-search and ranking checks ask the live database, under the
# anonymous daily allowance (300 calls) of this machine's public IP -- which
# everything else on this network shares, and which development and app
# testing here used up on most days (2026-09-28 to 10-01), failing the test
# with "dish search ... got 0". Clear this machine's counter for today first:
# one row of a rate limit, this IP's own.
DB_URL=$(python -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('SUPABASE_DB_URL') or '')")
PSQL=$(command -v psql || echo /opt/homebrew/opt/libpq/bin/psql)
ME_IP=$(curl -s --max-time 20 https://api.ipify.org || true)
if [ -n "$DB_URL" ] && [ -x "$PSQL" ] && [[ "$ME_IP" =~ ^[0-9a-fA-F.:]+$ ]]; then
  "$PSQL" "$DB_URL" -qAt -c "delete from api_usage where who = 'ip:' || md5('$ME_IP') and day = current_date" \
    >/dev/null 2>&1 || echo "site: could not clear this machine's search allowance; the self-test may hit it"
fi
if ! VERDICT=$(ingest site-selftest "$SITE/site"); then
  echo "site: self-test did not pass ($VERDICT) — nothing pushed tonight"; return 1
fi
echo "site: $VERDICT"

# 5. Anything to publish?
if [ -z "$(git -C "$SITE" status --porcelain)" ]; then
  echo "site: nothing new to publish"; return 0
fi
# 6. Load the cards into Supabase first. Since 2026-09-25 a build with
# backend config does not ship card text (quotes, dishes, prices): the page
# asks Postgres per place (place_get). A pushed index whose places are not
# loaded would publish them without their text -- so no load, no push.
# One transaction (seed_from_index.py --sql): all of it or none, and the
# verdicts creators published from the dashboard are carried across it.
if grep -q "supabase\.co" "$SITE/site/app.js"; then
  PSQL=$(command -v psql || echo /opt/homebrew/opt/libpq/bin/psql)
  DB_URL=$(python -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('SUPABASE_DB_URL') or '')")
  if [ -z "$DB_URL" ] || [ ! -x "$PSQL" ]; then
    echo "site: this build serves card text from Supabase, and there is no SUPABASE_DB_URL in .env (or no psql) to load it — not pushing, or the new places would publish without their text"
    return 1
  fi
  # refresh_db.py is the site repo's own loader: the seed (places, clips,
  # dishes) and then build/cards.json into place_cards -- the card text and
  # the dish-search names the map asks for. Running only the seed, as this
  # did until 2026-10-01, left place_cards at its Sep 26 state: 2,879 places
  # with no quotes on their cards and invisible to dish search. Two
  # transactions, places first; a failed card load still stops the push.
  # Its psql comes from PATH, and Homebrew's libpq is keg-only.
  if ! ( cd "$SITE" && PATH="$(dirname "$PSQL"):$PATH" SUPABASE_DB_URL="$DB_URL" \
         python3 supabase/refresh_db.py ) > "$SITE.seed.log" 2>&1; then
    echo "site: loading Supabase failed — not pushing. Last lines ($SITE.seed.log):"
    tail -4 "$SITE.seed.log"; return 1
  fi
  echo "site: Supabase loaded ($(grep -oE '[0-9]+ places, [0-9]+ clips' "$SITE.seed.log" | head -1); $(grep -oE '[0-9]+ places loaded into place_cards' "$SITE.seed.log" | sed 's/ places loaded into place_cards/ cards/'))"
fi

git -C "$SITE" add -A
if ! { git -C "$SITE" commit -q -m "data: nightly refresh $(date +%F)

Built and self-tested by tbd-social-food's site-publish.sh." \
       && git -C "$SITE" push -q origin main; }; then
  echo "site: commit/push failed — nothing new on GitHub tonight"; return 1
fi
echo "site: pushed $(git -C "$SITE" rev-parse --short HEAD) to GitHub main."
echo "site: to put it live — Replit: Git pane → Pull, then Publish."
}

main "$@"; exit $?

# `; exit` on the line above keeps a copy of this script that is running
# while the file is edited from reading on into the new text once main
# returns (see publish.sh). Notes go below it, never above.
