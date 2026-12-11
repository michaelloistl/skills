---
name: dev-up
description: Bootstrap a Rails checkout or git worktree and start the local dev server (Rails + JS bundler + Tailwind). Use when starting the dev server, running bin/dev, setting up a fresh worktree, or when hitting Aws::Errors::MissingRegionError on boot, ActiveRecord::Encryption Decryption errors, "api_key must be a string" in tests, or Sprockets AssetNotPrecompiledError / AssetNotFound for application.css or tailwind.css in tests.
---

# dev-up

Fresh worktrees are missing several gitignored things, and `bin/dev` collides with the main checkout's server. This does the setup, then starts the processes.

## Quick start

```bash
bash ~/.agents/skills/dev-up/scripts/bootstrap.sh [APP_DIR]
```

Idempotent — safe to re-run, and each step is skipped when the repo doesn't use that piece. It copies `development.key` and `test.key` from the main checkout, installs JS deps, builds assets, prepares or checks the DB, and prints `DIR <rails root>` and `PORT <n>`. Then start the processes below from `DIR` on that port.

**Rails app in a subdirectory** (monorepo, e.g. `web/`): run from anywhere in the worktree. The script finds the Rails root (the dir with `config/application.rb`) from cwd upward, then at the repo root, then in a single direct subdirectory. With several apps, pass the one you want: `bootstrap.sh web` (path relative to cwd). Donor files come from the same subdirectory of the main checkout.

## Workflow

1. **Run the bootstrap script.** It derives everything from the repo — donor checkout from `git worktree list`, package manager from the lockfile, base port from `Procfile.dev`. Read its output line by line:
   - `FAIL` on a credentials key → no donor checkout found. Point at one with `MAIN_CHECKOUT=/path/to/main/checkout bash …`. Don't continue; nothing else will work.
   - SQLite dev DB (inside the checkout, so per-worktree): the script runs `db:prepare` itself. If that rewrote `db/schema.rb` with only reordered lines it restores it (`FIX restored`); a `WARN … changed by migration` is a real diff — review, don't blindly commit or discard.
   - `WARN` pending migrations (non-SQLite, usually a DB shared with the main checkout) → if you only run tests, skip it: tests prepare their own DB. Otherwise don't migrate a shared DB that holds a customer snapshot (for example, a `myapp_development` restored from production): migrate a scratch DB instead, or ask. For a DB you own: run `bin/rails db:migrate`, then `git diff -- db/schema.rb`; `git checkout` it if the diff only reorders columns.
   - `NOTE sidekiq already running` → **do not** start a second one (shared Redis + dev DB means two workers competing for the same queues).
   - Assets: one line per file in `app/assets/builds/` — `application.js`, `application.css`, `tailwind.css` — each checked on disk after its build. `FAIL <file> missing` names the command to run by hand; read its error. Every layout-rendering test raises `AssetNotFound` until both CSS files exist.
   - `SKIP` → that piece isn't part of this repo. Expected, not a problem.
   - `.mcp.json token refreshed` → the repo's `mcp:local_config` wrote a live token for the local MCP server; restart the Claude session to reconnect. `WARN` → run it by hand and read its error.
   - `NOTE reserved for the main checkout` → in a worktree the script never picks the Procfile's port or the one after it (for example, with `web: bin/rails server -p 4000` in `Procfile.dev`: 4000 and 4001), even when free: the main checkout's `bin/dev` owns them and may just be down. Override with `RESERVED_PORTS="4000 4001 4100" bash …`; `RESERVED_PORTS=""` reserves nothing. The main checkout itself reserves nothing.
   - Want a port range clear of other sessions? `PORT_BASE=5300 bash …`.
2. **Start the processes** from `DIR`, each as a separate background shell, on the printed `PORT`. Use the package manager the script reported:

```bash
bin/rails server -p <PORT> > log/dev-server.log 2>&1        # web
yarn build --watch=forever                                  # JS (esbuild)
tail -f /dev/null | bin/rails "tailwindcss:watch[poll]"     # CSS, tailwindcss-rails
yarn build:css --watch=always                               # CSS, package.json build:css (Tailwind v4 CLI)
```

   The watcher commands look odd on purpose — see [Gotchas](#gotchas). Use the CSS line matching the script's output (`tailwind.css built` → tailwindcss-rails; `application.css built (… build:css)` → the CLI); skip JS/CSS if it reported no JS lockfile or no Tailwind. Never edit `Procfile.dev` to change the port; it is tracked.
3. **Confirm the server bound** before reporting success:

```bash
until grep -qE "Listening on|Address already in use|Exiting" log/dev-server.log; do sleep 1; done
```

4. **Smoke-test.** `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:<PORT>/` → `200`, or `302` (redirect to login) when signed out. A `500` means bootstrap didn't take.
5. **Report the URL** plus anything skipped (Sidekiq) or deviating (port ≠ the Procfile's). Never hand-pick a reserved port for a worktree's server.

## Gotchas

- **Watchers exit instantly when backgrounded** — they quit on stdin close. esbuild needs `--watch=forever`, the Tailwind v4 CLI `--watch=always`; `tailwindcss:watch` has no equivalent, so hold its stdin open with `tail -f /dev/null |`.
- **Quote `"tailwindcss:watch[poll]"`** — zsh glob-expands the brackets and the task fails with exit 1.
- **Don't kill whatever already holds the base port.** It's usually the main checkout's server. The script picks the next free port past the reserved ones instead. Confirm ownership with `lsof -a -d cwd -p <pid>`.
- **`AssetNotPrecompiledError: application.css`** or **`AssetNotFound: "tailwind.css"`** in tests is a missing file in `app/assets/builds/`, not a `manifest.js` problem. Adding the `//= link` line the error suggests will not help; re-run the bootstrap.
- **A missing `test.key` fails tests with `api_key must be a string`** (credentials read as nil). Re-run the bootstrap; it copies the key from the main checkout.
- **A missing `development.key` masquerades as an AWS error** (`No region was provided`, instance-profile timeout). Same root cause as Decryption errors on encrypted columns: credentials silently return nil, so `secret_key_base` falls back to a per-worktree `tmp/local_secret.txt`.
- **Rows already written under a derived key stay unrecoverable** even after copying the key — `update!` also raises, since writing an encrypted attribute reads the old value for dirty tracking. Delete and recreate those rows.
- **Feature flags gated on `production?`** stay off locally by design. Check before "fixing" one that looks broken in development.
