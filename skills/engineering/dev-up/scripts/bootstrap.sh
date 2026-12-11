#!/usr/bin/env bash
# Idempotent bootstrap for a Rails checkout or git worktree.
# Does the deterministic setup, then prints a free port for the caller to use.
# Every step is a no-op when already satisfied, and skipped when not applicable,
# so this is safe to re-run and safe on repos that lack a given piece.
#
# Usage: bootstrap.sh [APP_DIR]
#   APP_DIR is the Rails root (the dir holding config/application.rb). Without
#   it the Rails root is found from cwd upward, then at the repo root, then in
#   a single direct subdirectory of the repo root (monorepos like web/).
set -uo pipefail

TOP="$(git rev-parse --show-toplevel 2>/dev/null)" || {
  echo "FAIL: not inside a git repository"; exit 1
}
TOP="$(cd "$TOP" && pwd -P)"

find_rails_root() {
  local d
  if [ -n "${1:-}" ]; then
    d="$(cd "$1" 2>/dev/null && pwd -P)" || return 1
    [ -f "$d/config/application.rb" ] && { echo "$d"; return 0; }
    return 1
  fi
  d="$(pwd -P)"
  while [ "${d#"$TOP"}" != "$d" ]; do
    [ -f "$d/config/application.rb" ] && { echo "$d"; return 0; }
    [ "$d" = "$TOP" ] && break
    d="$(dirname "$d")"
  done
  local hits=()
  while IFS= read -r f; do hits+=("$(dirname "$(dirname "$f")")"); done \
    < <(ls -1 "$TOP"/*/config/application.rb 2>/dev/null)
  if [ "${#hits[@]}" -eq 1 ]; then echo "${hits[0]}"; return 0; fi
  [ "${#hits[@]}" -gt 1 ] && echo "FAIL several Rails apps: ${hits[*]#"$TOP"/} -- pass one as the argument" >&2
  return 1
}

ROOT="$(find_rails_root "${1:-}")" || {
  echo "FAIL no Rails app found (no config/application.rb) -- pass its dir: bootstrap.sh path/to/app"; exit 1
}
cd "$ROOT" || exit 1
REL="${ROOT#"$TOP"}"; REL="${REL#/}"
APP="$(basename "$TOP")"

# The first entry of `git worktree list` is always the main working tree, so the
# donor checkout is derived rather than hardcoded. Override with MAIN_CHECKOUT
# (the main repo root). DONOR is the same app dir inside it.
MAIN_CHECKOUT="${MAIN_CHECKOUT:-$(git worktree list --porcelain 2>/dev/null | awk '/^worktree /{print $2; exit}')}"
DONOR=""
[ -n "$MAIN_CHECKOUT" ] && DONOR="$MAIN_CHECKOUT${REL:+/$REL}"
[ -n "$DONOR" ] && [ "$(cd "$DONOR" 2>/dev/null && pwd -P)" = "$ROOT" ] && DONOR=""

echo "== bootstrap: $ROOT${REL:+ (app dir $REL)}"
fail=0

# 1. Credentials keys for development and test. Gitignored, so worktrees
#    never get them. Without development.key credentials return nil,
#    secret_key_base falls back to tmp/local_secret.txt, and AR Encryption
#    derives a per-worktree key -- rows in a SHARED dev DB become undecryptable
#    and boot can fail with an AWS region error. Without test.key the test
#    suite errors wherever it reads credentials. Production/staging keys stay
#    in the main checkout. Paths only: key contents are never printed.
found=""
for env in development test; do
  key="config/credentials/$env.key"
  [ -f "config/credentials/$env.yml.enc" ] || continue
  found=1
  if [ -f "$key" ]; then
    echo "OK   $key present"
  elif [ -n "$DONOR" ] && [ -f "$DONOR/$key" ]; then
    cp "$DONOR/$key" "$key" && chmod 600 "$key" && echo "FIX  copied $key from $DONOR"
  else
    echo "FAIL $key missing (no donor copy -- set MAIN_CHECKOUT=...)"; fail=1
  fi
done
[ -z "$found" ] && echo "SKIP no per-env credentials in this repo"

# 1a. Gems. A develop merge that bumps the lockfile leaves gems missing, and
#     every later step that runs bin/rails (the Tailwind build, the DB checks)
#     then fails with a confusing error instead of naming the missing gem.
if [ -f Gemfile.lock ]; then
  if bundle check >/dev/null 2>&1; then
    echo "OK   gems installed"
  elif bundle install --quiet >/dev/null 2>&1; then
    echo "FIX  bundle install (lockfile had gems not installed)"
  else
    echo "FAIL bundle install failed -- run it by hand and read its error"; fail=1
  fi
fi

# 1b. Gitignored eval fixtures (test/eval/**/*.local.yml), e.g. expected
#     figures that are confidential and only hold against a local snapshot.
#     The donor checkout holds the master copy; never overwrite a local one.
if [ -n "$DONOR" ] && [ -d "$DONOR/test/eval" ]; then
  (cd "$DONOR" && find test/eval -name '*.local.yml' -type f) | while read -r f; do
    if [ -f "$f" ]; then
      echo "OK   $f present"
    else
      mkdir -p "$(dirname "$f")" && cp "$DONOR/$f" "$f" && echo "FIX  copied $f from $DONOR"
    fi
  done
fi

# 2. JS deps, via whichever package manager the lockfile names. Missing
#    node_modules also breaks the TEST suite: every layout render raises
#    Sprockets AssetNotPrecompiledError for application.css. That error is
#    about the empty builds dir, NOT about manifest.js.
PM=""
[ -f yarn.lock ] && PM="yarn"
[ -f pnpm-lock.yaml ] && PM="pnpm"
[ -f bun.lockb ] && PM="bun"
[ -f package-lock.json ] && PM="npm"

if [ -z "$PM" ]; then
  echo "SKIP no JS lockfile"
elif [ -d node_modules ]; then
  echo "OK   node_modules present ($PM)"
else
  echo "..   $PM install"
  "$PM" install >/dev/null 2>&1 \
    && echo "FIX  installed JS deps ($PM)" \
    || { echo "FAIL $PM install"; fail=1; }
fi

# 3. Built assets. Each output file in app/assets/builds/ gets its own line,
#    checked on disk after its build: a zero exit proves nothing.
#    application.css (build:css, or the JS bundler when app/javascript imports
#    CSS) and tailwind.css (tailwindcss-rails) are separate builds; a layout
#    linking both raises in every rendering test when either is missing.
#    tailwindcss:build runs under RAILS_ENV=test, which needs only test.key.
BUILDS=app/assets/builds
ensure_built() {
  local file="$1" cmd="$2"
  if [ -s "$BUILDS/$file" ]; then
    echo "OK   $file built ($cmd)"
    return
  fi
  echo "..   $cmd"
  mkdir -p "$BUILDS"
  bash -c "$cmd" >/dev/null 2>&1
  if [ -s "$BUILDS/$file" ]; then
    echo "FIX  built $file ($cmd)"
  else
    echo "FAIL $file missing from $BUILDS -- run: $cmd, and read its error"
    fail=1
  fi
}

has_js_build=""
[ -n "$PM" ] && grep -q '"build"' package.json 2>/dev/null && has_js_build=1
has_css_build=""
[ -n "$PM" ] && grep -q '"build:css"' package.json 2>/dev/null && has_css_build=1

[ -n "$has_js_build" ] && ensure_built application.js "$PM run build"

if [ -n "$has_css_build" ]; then
  ensure_built application.css "$PM run build:css"
elif [ -n "$has_js_build" ] && grep -rqE "^import .*\.css['\"]" app/javascript 2>/dev/null; then
  ensure_built application.css "$PM run build"
else
  echo "SKIP no application.css build (no build:css, no CSS import in app/javascript)"
fi

if grep -q "tailwindcss-rails" Gemfile.lock 2>/dev/null || grep -q "tailwindcss:" Procfile.dev 2>/dev/null; then
  ensure_built tailwind.css "RAILS_ENV=test bin/rails tailwindcss:build"
else
  echo "SKIP no tailwindcss-rails"
fi

# 4. Stale schema cache: gitignored, so it can outlive the branch that wrote it
#    and cause phantom "column X does not exist" on INSERT. Warn, never delete.
[ -f db/schema_cache.yml ] && echo "WARN db/schema_cache.yml exists -- delete it if you hit 'column does not exist'"

# 5. Database. A SQLite dev DB lives inside the checkout, so each worktree owns
#    one: create/migrate it with db:prepare. Any other adapter is usually a dev
#    DB shared with the main checkout: only report pending migrations.
#    A schema file that was clean before and whose lines only moved after (the
#    dump follows the local DB's column order) is restored; real changes warn.
dirty_schema_files() {
  local f
  for f in db/schema.rb db/structure.sql; do
    [ -f "$f" ] && [ -n "$(git status --porcelain -- "$f")" ] && echo "$f"
  done
}
restore_reordered_schema() {
  local f
  for f in db/schema.rb db/structure.sql; do
    [ -f "$f" ] || continue
    case " $1 " in *" $f "*) continue ;; esac
    [ -z "$(git status --porcelain -- "$f")" ] && continue
    if diff -q <(git show "HEAD:./$f" | sort) <(sort "$f") >/dev/null 2>&1; then
      git checkout -- "$f" && echo "FIX  restored $f (dump only reordered lines)"
    else
      echo "WARN $f changed by migration -- review: git diff -- $f"
    fi
  done
}

if [ -d db/migrate ] && [ -f config/database.yml ]; then
  dev_db="$(ruby -ryaml -rerb -e '
    c = YAML.safe_load(ERB.new(File.read("config/database.yml")).result, aliases: true)["development"] || {}
    c = (c["primary"] || c.values.find { |v| v.is_a?(Hash) } || {}) unless c.key?("adapter")
    puts c["database"].to_s if c["adapter"].to_s.start_with?("sqlite")
  ' 2>/dev/null)"
  if [ -n "$dev_db" ]; then
    dirty="$(dirty_schema_files | tr '\n' ' ')"
    pending="new"
    [ -f "$dev_db" ] && pending="$(bin/rails db:migrate:status 2>/dev/null | grep -c '^  *down')"
    if [ "$pending" = "new" ] || [ "${pending:-0}" -gt 0 ]; then
      echo "..   db:prepare (worktree-local SQLite $dev_db)"
      bin/rails db:prepare >/dev/null 2>&1 \
        && echo "FIX  prepared $dev_db" \
        || { echo "FAIL bin/rails db:prepare"; fail=1; }
      restore_reordered_schema "$dirty"
    else
      echo "OK   migrations up to date ($dev_db)"
    fi
  else
    pending="$(bin/rails db:migrate:status 2>/dev/null | grep -c '^  *down')"
    if [ "${pending:-0}" -gt 0 ]; then
      echo "WARN $pending pending migration(s) -- run: bin/rails db:migrate, then check git diff -- db/schema.rb"
    else
      echo "OK   migrations up to date"
    fi
  fi
fi

# 6. Sidekiq: shared Redis + shared dev DB means a second worker would
#    double-consume the same queues. Report, let the caller decide.
if grep -q "^    sidekiq " Gemfile.lock 2>/dev/null; then
  if pgrep -f "sidekiq.*$APP" >/dev/null 2>&1; then
    echo "NOTE sidekiq already running for $APP -- do NOT start another"
  else
    echo "NOTE no sidekiq running -- start with: bundle exec sidekiq"
  fi
fi

# 7. Free port. Start from PORT_BASE, else the port Procfile.dev asks for (its
#    hardcoded -p wins over bin/dev's PORT export, which never reaches the web
#    line), else 3000. In a worktree, RESERVED_PORTS are never picked, even
#    when free: they belong to the main checkout's bin/dev, which may just be
#    down. Default: the main port and the one after it (e.g. -p 4000: 4000 4001).
#    Set RESERVED_PORTS="" to reserve nothing.
main_port="$(grep -oE '\-p +[0-9]+' Procfile.dev 2>/dev/null | grep -oE '[0-9]+' | head -1)"
main_port="${main_port:-3000}"
base="${PORT_BASE:-$main_port}"
RESERVED_PORTS="${RESERVED_PORTS-$main_port $((main_port + 1))}"
[ -z "$DONOR" ] && RESERVED_PORTS=""
port=""
for p in $(seq "$base" $((base + 20))); do
  case " $RESERVED_PORTS " in *" $p "*) continue ;; esac
  lsof -ti:"$p" >/dev/null 2>&1 || { port="$p"; break; }
done
[ -z "$port" ] && { echo "FAIL no free port in $base-$((base + 20))${RESERVED_PORTS:+ (reserved: $RESERVED_PORTS)}"; exit 1; }

[ -n "$RESERVED_PORTS" ] && echo "NOTE reserved for the main checkout, never picked: $RESERVED_PORTS"
[ "$port" != "$base" ] && echo "NOTE port $base reserved or busy -- using $port"
echo "DIR  $ROOT"
echo "PORT $port"

# 8. Local MCP token: the repo's mcp:local_config writes a live token into its
#    gitignored .mcp.json, since a dev DB restore orphans the old one.
if grep -qs "task local_config" lib/tasks/mcp.rake && git check-ignore -q .mcp.json 2>/dev/null; then
  if PORT="$port" bin/rails mcp:local_config >/dev/null 2>&1; then
    echo "OK   .mcp.json token refreshed"
  else
    echo "WARN .mcp.json token not refreshed -- run: bin/rails mcp:local_config"
  fi
else
  echo "SKIP .mcp.json token (no mcp:local_config task or .mcp.json not ignored)"
fi

[ "$fail" -eq 1 ] && { echo "== bootstrap FAILED"; exit 1; }
echo "== bootstrap OK"
