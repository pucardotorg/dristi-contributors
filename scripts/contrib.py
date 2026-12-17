#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx>=0.27", "tomli-w>=1.0"]
# ///
"""Collect contributor activity from GitHub repos into TOML files.

  uv run scripts/contrib.py collect                  # last 8 days up to yesterday
  uv run scripts/contrib.py collect --since 2025-01-01 --until 2025-06-30   # backfill
  uv run scripts/contrib.py aggregate                # daily -> weekly / monthly / all-time

Data layout (all under data/):
  daily/YYYY/YYYY-MM-DD.toml   one file per day, rewritten whenever that day is collected
  weekly/YYYY-Www.toml         ISO weeks
  monthly/YYYY-MM.toml
  all-time.toml
  people.toml                  login -> display name, profile url
  index.toml                   what exists, kind labels, repos (read by the website)
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import fnmatch
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import tomli_w

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
API = "https://api.github.com"

# kind -> (emoji, label, what counts)
KINDS: dict[str, tuple[str, str, str]] = {
    "code": ("💻", "Code", "Commits that change code"),
    "pr": ("🔀", "Pull requests", "Pull requests opened"),
    "prd": ("🧭", "PRD", "Commits to PRDs, or PRD-labelled issues/PRs"),
    "spec": ("📐", "Spec", "Commits to specs/design docs, or spec-labelled issues/PRs"),
    "doc": ("📖", "Docs", "Commits to documentation"),
    "issue": ("🐛", "Issues", "Issues opened"),
    "response": ("💬", "Responses", "Comments on other people's issues and PRs"),
    "review": ("👀", "Reviews", "Pull request reviews submitted"),
    "maintenance": ("🚧", "Maintenance", "PRs merged and others' issues closed"),
    "support": ("🤝", "Support", "Added by hand in config.toml"),
}
DOC_KINDS = ("prd", "spec", "doc")

NOREPLY = re.compile(r"^(?:\d+\+)?(?P<login>[A-Za-z0-9-]+)@users\.noreply\.github\.com$", re.I)
COAUTHOR = re.compile(r"^co-authored-by:\s*.*?<(?P<email>[^>]+)>\s*$", re.I | re.M)


# ---------------------------------------------------------------- helpers

def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def login_of(obj: dict | None) -> str | None:
    return (obj or {}).get("login")


def load_config() -> dict:
    return tomllib.loads((ROOT / "config.toml").read_text())


def write_toml(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomli_w.dumps(doc))


class GitHub:
    def __init__(self, token: str | None):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dristi-contributors",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.client = httpx.Client(base_url=API, headers=headers, timeout=30)
        self.calls = 0

    def _get(self, url: str, params: dict | None) -> httpx.Response:
        self.calls += 1
        r = self.client.get(url, params=params)
        if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
            reset = dt.datetime.fromtimestamp(int(r.headers.get("x-ratelimit-reset", "0")))
            sys.exit(f"GitHub rate limit hit after {self.calls} calls; resets at {reset}. "
                     "Use a personal access token or a shorter --since/--until window.")
        r.raise_for_status()
        return r

    def get(self, path: str, **params) -> dict:
        return self._get(path, params).json()

    def paginate(self, path: str, **params):
        params.setdefault("per_page", 100)
        url: str | None = path
        while url:
            r = self._get(url, params)
            yield from r.json()
            url = r.links.get("next", {}).get("url")
            params = None  # the next link already carries them


class Ledger:
    """days[date][login][repo][kind] = count, only for days inside the window."""

    def __init__(self, tz: ZoneInfo, start: dt.date, end: dt.date, ignore: list[str]):
        self.tz, self.start, self.end = tz, start, end
        self.ignore = {i.lower() for i in ignore}
        self.days: dict[dt.date, dict] = {
            start + dt.timedelta(days=n): {} for n in range((end - start).days + 1)
        }
        self.logins: set[str] = set()

    def in_window(self, when: dt.datetime) -> bool:
        return self.start <= when.astimezone(self.tz).date() <= self.end

    def add(self, when: dt.datetime, login: str | None, repo: str, kind: str) -> None:
        if not login or login.endswith("[bot]") or login.lower() in self.ignore:
            return
        if not self.in_window(when):
            return
        day = self.days[when.astimezone(self.tz).date()]
        kinds = day.setdefault(login, {}).setdefault(repo, {})
        kinds[kind] = kinds.get(kind, 0) + 1
        self.logins.add(login)


# ---------------------------------------------------------------- collection

def ensure_clone(repo: str, src_root: Path, token: str | None) -> Path:
    """Blob-less clone (commits + trees only): enough for `git log --name-only`, small and fast."""
    path = src_root / repo.split("/")[1]
    auth: list[str] = []
    if token:  # passed per command, never written to .git/config
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        auth = ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    if (path / ".git").exists():
        subprocess.run(["git", *auth, "-C", str(path), "fetch", "--quiet", "origin"], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "set-head", "origin", "--auto"],
                       check=True, capture_output=True)
    else:
        src_root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", *auth, "clone", "--quiet", "--filter=blob:none", "--no-checkout",
                        f"https://github.com/{repo}.git", str(path)], check=True)
    return path


def classify_files(files: list[str], kinds_cfg: dict) -> set[str]:
    out: set[str] = set()
    for f in files:
        for kind in DOC_KINDS:
            if any(fnmatch.fnmatchcase(f, p) for p in kinds_cfg.get(kind, {}).get("paths", [])):
                out.add(kind)
                break
        else:
            out.add("code")
    return out or {"code"}


def collect_commits(ledger: Ledger, gh: GitHub | None, repo: str, clone: Path,
                    kinds_cfg: dict, since: dt.datetime, until: dt.datetime) -> int:
    short = repo.split("/")[1]
    # The API knows which GitHub account a commit belongs to; git only knows the email.
    login_by_sha: dict[str, str] = {}
    login_by_email: dict[str, str] = {}
    if gh:
        for c in gh.paginate(f"/repos/{repo}/commits", since=iso(since), until=iso(until)):
            if login := login_of(c.get("author")):
                login_by_sha[c["sha"]] = login
                login_by_email[c["commit"]["author"]["email"].lower()] = login

    def resolve(email: str) -> str | None:
        email = email.lower()
        if m := NOREPLY.match(email):
            return m["login"]
        return login_by_email.get(email)

    fmt = "%x1e%H%x1f%cI%x1f%aE%x1f%B%x1f"
    out = subprocess.run(
        ["git", "-C", str(clone), "log", "origin/HEAD", "--no-merges", "--no-renames",
         "--name-only", f"--since={iso(since)}", f"--until={iso(until)}", f"--format={fmt}"],
        check=True, capture_output=True, text=True).stdout
    n = unresolved = 0
    for rec in out.split("\x1e")[1:]:
        sha, when, email, body, files_blob = rec.split("\x1f", 4)
        when_t = ts(when)
        kinds = classify_files([f for f in files_blob.splitlines() if f.strip()], kinds_cfg)
        people = {login_by_sha.get(sha) or resolve(email)}
        unresolved += None in people
        people |= {resolve(m["email"]) for m in COAUTHOR.finditer(body)}
        for login in people - {None}:
            for kind in kinds:
                ledger.add(when_t, login, short, kind)
        n += 1
    if unresolved:
        print(f"  {repo}: {unresolved} commits had no GitHub account for the author email", file=sys.stderr)
    return n


def collect_issues(ledger: Ledger, gh: GitHub, repo: str, kinds_cfg: dict,
                   since: dt.datetime) -> int:
    short = repo.split("/")[1]
    label_kinds = {k: {l.lower() for l in kinds_cfg.get(k, {}).get("labels", [])} for k in DOC_KINDS}
    authors: dict[int, str | None] = {}
    prs: list[int] = []

    # Issues *and* PRs, anything touched since the window start.
    for it in gh.paginate(f"/repos/{repo}/issues", state="all", since=iso(since)):
        num, author, is_pr = it["number"], login_of(it.get("user")), "pull_request" in it
        authors[num] = author
        created = ts(it["created_at"])
        ledger.add(created, author, short, "pr" if is_pr else "issue")
        labels = {l["name"].lower() for l in it.get("labels", [])}
        for kind, wanted in label_kinds.items():
            if labels & wanted:
                ledger.add(created, author, short, kind)

        if is_pr:
            prs.append(num)
            merged_at = it["pull_request"].get("merged_at")
            if merged_at and ledger.in_window(ts(merged_at)):
                pr = gh.get(f"/repos/{repo}/pulls/{num}")
                ledger.add(ts(merged_at), login_of(pr.get("merged_by")), short, "maintenance")
        elif it.get("closed_at") and ledger.in_window(ts(it["closed_at"])):
            closer = login_of(gh.get(f"/repos/{repo}/issues/{num}").get("closed_by"))
            if closer and closer != author:
                ledger.add(ts(it["closed_at"]), closer, short, "maintenance")

    for num in prs:
        for rv in gh.paginate(f"/repos/{repo}/pulls/{num}/reviews"):
            reviewer = login_of(rv.get("user"))
            if rv.get("submitted_at") and rv.get("state") != "PENDING" and reviewer != authors[num]:
                ledger.add(ts(rv["submitted_at"]), reviewer, short, "review")

    # Conversation comments on issues and PRs.
    for c in gh.paginate(f"/repos/{repo}/issues/comments", since=iso(since)):
        num = int(c["issue_url"].rsplit("/", 1)[1])
        who = login_of(c.get("user"))
        if who != authors.get(num):
            ledger.add(ts(c["created_at"]), who, short, "response")
    return len(authors)


def update_people(gh: GitHub | None, logins: set[str]) -> None:
    path = DATA / "people.toml"
    people = tomllib.loads(path.read_text()).get("people", {}) if path.exists() else {}
    for login in sorted(logins - people.keys()):
        entry = {"name": login, "url": f"https://github.com/{login}"}
        if gh:
            try:
                u = gh.get(f"/users/{login}")
                entry = {"name": u.get("name") or login, "url": u["html_url"]}
            except httpx.HTTPStatusError:
                pass
        people[login] = entry
    write_toml(path, {"people": dict(sorted(people.items(), key=lambda kv: kv[0].lower()))})


def cmd_collect(args, cfg) -> None:
    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    until = args.until or dt.datetime.now(tz).date() - dt.timedelta(days=1)
    since = args.since or until - dt.timedelta(days=args.days - 1)
    if since > until:
        sys.exit("--since is after --until")
    start = dt.datetime.combine(since, dt.time.min, tz)
    end = dt.datetime.combine(until + dt.timedelta(days=1), dt.time.min, tz)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or os.environ.get("GH_UMA_READ_ONLY")
    gh = None if args.no_api else GitHub(token)
    ledger = Ledger(tz, since, until, cfg.get("ignore", []))
    kinds_cfg = cfg.get("kinds", {})
    print(f"Collecting {since} → {until} ({tz})", file=sys.stderr)

    for repo in cfg["repos"]:
        clone = ensure_clone(repo, Path(args.src), token)
        n_commits = collect_commits(ledger, gh, repo, clone, kinds_cfg, start, end)
        n_issues = collect_issues(ledger, gh, repo, kinds_cfg, start) if gh else 0
        print(f"  {repo}: {n_commits} commits, {n_issues} issues/PRs touched", file=sys.stderr)

    for day, contributors in ledger.days.items():
        write_toml(DATA / "daily" / str(day.year) / f"{day.isoformat()}.toml", {
            "date": day,
            "timezone": str(tz),
            "contributors": {k: dict(sorted(v.items())) for k, v in
                             sorted(contributors.items(), key=lambda kv: kv[0].lower())},
        })
    update_people(gh, ledger.logins | {m["login"] for m in cfg.get("manual", [])})
    print(f"Wrote {len(ledger.days)} daily files"
          + (f", {gh.calls} API calls" if gh else " (no API: commits only)"), file=sys.stderr)


# ---------------------------------------------------------------- aggregation

def _empty_period(kind: str, key: str, start, end) -> dict:
    return {"period": kind, "key": key, "start": start, "end": end,
            "days_collected": 0, "totals": {}, "contributors": {}}


def _merge_day(period: dict, day: dt.date, contributors: dict) -> None:
    period["days_collected"] += 1
    for login, repos in contributors.items():
        c = period["contributors"].setdefault(
            login, {"total": 0, "first_seen": day, "last_seen": day, "kinds": {}, "repos": {}})
        c["first_seen"], c["last_seen"] = min(c["first_seen"], day), max(c["last_seen"], day)
        for repo, kinds in repos.items():
            r = c["repos"].setdefault(repo, {})
            for k, n in kinds.items():
                r[k] = r.get(k, 0) + n
                c["kinds"][k] = c["kinds"].get(k, 0) + n
                period["totals"][k] = period["totals"].get(k, 0) + n
                c["total"] += n


def _finish(period: dict) -> dict:
    order = {k: i for i, k in enumerate(KINDS)}
    for c in period["contributors"].values():
        c["kinds"] = dict(sorted(c["kinds"].items(), key=lambda kv: order.get(kv[0], 99)))
        c["repos"] = {r: dict(sorted(k.items(), key=lambda kv: order.get(kv[0], 99)))
                      for r, k in sorted(c["repos"].items())}
    period["totals"] = dict(sorted(period["totals"].items(), key=lambda kv: order.get(kv[0], 99)))
    period["contributors"] = dict(sorted(period["contributors"].items(),
                                         key=lambda kv: (-kv[1]["total"], kv[0].lower())))
    return {k: v for k, v in period.items() if v is not None}


def cmd_aggregate(args, cfg) -> None:
    weeks: dict[str, dict] = {}
    months: dict[str, dict] = {}
    alltime = _empty_period("all", "all-time", None, None)
    latest = None

    for f in sorted((DATA / "daily").glob("*/*.toml")):
        d = tomllib.loads(f.read_text())
        day: dt.date = d["date"]
        latest = max(latest or day, day)
        y, w, _ = day.isocalendar()
        mon = day - dt.timedelta(days=day.weekday())
        first = day.replace(day=1)
        last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
        week = weeks.setdefault(f"{y}-W{w:02d}", _empty_period("week", f"{y}-W{w:02d}", mon, mon + dt.timedelta(days=6)))
        month = months.setdefault(day.strftime("%Y-%m"), _empty_period("month", day.strftime("%Y-%m"), first, last))
        for p in (week, month, alltime):
            _merge_day(p, day, d.get("contributors", {}))
        alltime["start"] = min(alltime["start"] or day, day)
        alltime["end"] = max(alltime["end"] or day, day)

    for m in cfg.get("manual", []):
        c = alltime["contributors"].setdefault(m["login"], {"total": 0, "kinds": {}, "repos": {}})
        c["kinds"][m["kind"]] = c["kinds"].get(m["kind"], 0) + 1
        alltime["totals"][m["kind"]] = alltime["totals"].get(m["kind"], 0) + 1
        c["total"] += 1
        if note := m.get("note"):
            c.setdefault("notes", []).append(note)

    for key, p in weeks.items():
        write_toml(DATA / "weekly" / f"{key}.toml", _finish(p))
    for key, p in months.items():
        write_toml(DATA / "monthly" / f"{key}.toml", _finish(p))
    write_toml(DATA / "all-time.toml", _finish(alltime))

    write_toml(DATA / "index.toml", {
        "generated_at": dt.datetime.now(ZoneInfo(cfg.get("timezone", "UTC"))).replace(microsecond=0),
        "timezone": cfg.get("timezone", "UTC"),
        "latest_day": latest or dt.date.today(),
        "repos": {r.split("/")[1]: f"https://github.com/{r}" for r in cfg["repos"]},
        "weeks": sorted(weeks, reverse=True),
        "months": sorted(months, reverse=True),
        "kinds": {k: {"emoji": e, "label": l, "description": d} for k, (e, l, d) in KINDS.items()},
    })
    print(f"Aggregated {len(weeks)} weeks, {len(months)} months, "
          f"{len(alltime['contributors'])} contributors all-time", file=sys.stderr)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="fetch activity and write daily TOML files")
    c.add_argument("--since", type=dt.date.fromisoformat, help="first day (default: --days before --until)")
    c.add_argument("--until", type=dt.date.fromisoformat, help="last day (default: yesterday)")
    c.add_argument("--days", type=int, default=8, help="window length when --since is not given")
    c.add_argument("--src", default="_src", help="where repo clones are kept")
    c.add_argument("--no-api", action="store_true", help="git history only (no issues, reviews, comments)")
    sub.add_parser("aggregate", help="build weekly/monthly/all-time files from daily files")
    args = p.parse_args()
    cfg = load_config()
    {"collect": cmd_collect, "aggregate": cmd_aggregate}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
