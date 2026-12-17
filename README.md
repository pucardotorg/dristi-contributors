# DRISTI contributors

A weekly GitHub Action that counts every kind of contribution to
[dristi-be](https://github.com/pucardotorg/dristi-be) and
[dristi-fe-develop](https://github.com/pucardotorg/dristi-fe-develop), stores it as plain
TOML in this repo, and publishes a contributors page with GitHub Pages.

## What counts

| Kind | Emoji | Source |
|---|---|---|
| code | 💻 | Commits on the default branch that touch code (author + `Co-authored-by`) |
| pr | 🔀 | Pull requests opened |
| prd | 🧭 | Commits to `PRDs/`, `docs/product/`; issues/PRs labelled `prd` |
| spec | 📐 | Commits to `spec/`, `docs/design/`, sequence diagrams; issues/PRs labelled `spec`/`rfc` |
| doc | 📖 | Commits to `docs/` and Markdown files |
| issue | 🐛 | Issues opened |
| response | 💬 | Comments on someone else's issue or PR |
| review | 👀 | PR reviews submitted (not on your own PR) |
| maintenance | 🚧 | PRs merged, other people's issues closed |
| support | 🤝 | Listed by hand under `[[manual]]` in `config.toml` |

Paths and labels live in `config.toml`. Bots (`*[bot]`) are skipped.

## Data

```
data/
  daily/2026/2026-12-14.toml   # source of truth, one per day
  weekly/2026-W51.toml         # ISO weeks, rebuilt from daily files
  monthly/2026-12.toml
  all-time.toml
  people.toml                  # login → display name
  index.toml                   # what the website loads first
```

A daily file looks like:

```toml
date = 2026-12-14
timezone = "Asia/Kolkata"

[contributors.alice.dristi-be]
code = 3
review = 2
```

Each run re-collects the last 8 days (one day of overlap), so a missed run heals itself.
Weekly, monthly and all-time files are always rebuilt from the daily files.

## Setup

1. Create a repo (e.g. `pucardotorg/dristi-contributors`) and push this folder.
2. **Settings → Pages → Source: GitHub Actions.**
3. **Actions → Contributors → Run workflow** with `since` set to the first commit date
   to backfill history. Long backfills can exceed the built-in token's 1,000 calls/hour:
   add a fine-grained PAT (read-only, public repos) as the `CONTRIB_TOKEN` secret, or
   backfill a few months per run.
4. After that it runs every Monday at 02:13 IST.

## Run locally

```sh
export GITHUB_TOKEN=$(gh auth token)
uv run scripts/contrib.py collect --since 2026-08-01
uv run scripts/contrib.py aggregate
cp -r site/. _site/ && cp -r data _site/data && python3 -m http.server -d _site
```

`--no-api` collects from git history only (no issues, reviews or comments) and needs no token.

Links like `#week/2026-W51?repo=dristi-be&kind=review` open the page on a given view.
