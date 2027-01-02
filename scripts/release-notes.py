#!/usr/bin/env python3
"""Draft the release notes for one EchoBook release from GitHub (merged PRs and closed issues).

    scripts/release-notes.py --tag v0.4.0 [--previous v0.3.1] [--head main] [--output notes.md]
    scripts/release-notes.py --from-file docs/releases/v0.4.0.md --output notes.md

The same file is kept in echobook-server, echobook-web, echobook-clients and echobook (the
umbrella repository, for the Helm chart): change all four together.

The notes list every pull request merged between the previous tag and this one, grouped into
Features, Bug fixes, Security and Other changes by the PR's label (feature, bug, security,
dependencies, docs, chore; see .github/release.yml), then the open bugs (Known issues) and the
issues closed. Compatibility lines come from .github/release-notes.json at the released commit.
A person then edits the draft for clarity (AGENTS.md, "Releases").

--tag may name a tag that doesn't exist yet: the notes then cover --head (default: the default
branch), which is how to preview the next release. --from-file skips GitHub and only cleans up a
hand-edited file. Nothing is published: the output is Markdown on stdout or in --output.

Every option can also be given through the environment, which is how workflows pass them (inputs
reach scripts only through env:): GH_REPO or GITHUB_REPOSITORY, RELEASE_TAG, PREVIOUS_TAG,
HEAD_REF, TAG_PREFIX, NOTES_FROM_FILE, NOTES_OUTPUT. Needs the gh CLI, signed in (GH_TOKEN).

Contributors are never @-mentioned: any @name that reaches the notes is put in backticks.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any

MARKER = "<!-- echobook-release-notes -->"
SECTIONS = ["feature", "bug", "security", "other"]
HEADINGS = {
    "feature": "Features",
    "bug": "Bug fixes",
    "security": "Security",
    "other": "Other changes",
}
# PR or issue label -> category. Other-changes labels are kept as a prefix on the line.
LABELS = {
    "feature": "feature",
    "enhancement": "feature",
    "bug": "bug",
    "security": "security",
    "dependencies": "dependencies",
    "docs": "docs",
    "documentation": "docs",
    "chore": "chore",
}
OTHER_KINDS = {"dependencies": "Dependencies", "docs": "Docs", "chore": "Chore", "": ""}
CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+((?:[\w.-]+/[\w.-]+)?#\d+)", re.IGNORECASE
)
CONVENTIONAL = re.compile(
    r"^(feat|feature|fix|bug|docs?|chore|build|ci|refactor|perf|test|deps|security)"
    r"(\([^)]*\))?!?:\s*",
    re.IGNORECASE,
)
MENTION = re.compile(r"(?<![\w`/.@-])@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[\w.-]+)?)")


def gh(path: str) -> Any:
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()}")
    return json.loads(r.stdout) if r.stdout.strip() else None


def gh_or_none(path: str) -> Any:
    try:
        return gh(path)
    except RuntimeError:
        return None


def pages(path: str, key: str | None = None, limit: int = 50) -> list[Any]:
    """Every item of a paginated list endpoint (page/per_page), or of the list under key."""
    out: list[Any] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, limit + 1):
        data = gh(f"{path}{sep}per_page=100&page={page}")
        items = data.get(key, []) if key else data
        out.extend(items)
        if len(items) < 100:
            break
    return out


def no_mentions(text: str) -> str:
    """Put every @name in backticks, so no one is notified when the notes are published."""
    return MENTION.sub(lambda m: f"`@{m.group(1)}`", text)


def version_key(tag: str, prefix: str) -> tuple[int, ...] | None:
    m = re.fullmatch(re.escape(prefix) + r"(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(int(g) for g in m.groups()) if m else None


def previous_tag(repo: str, tag: str | None, prefix: str) -> str | None:
    tags = [t["name"] for t in pages(f"repos/{repo}/tags")]
    keyed = sorted((k, t) for t in tags if (k := version_key(t, prefix)) is not None)
    new = version_key(tag, prefix) if tag else None
    older = [t for k, t in keyed if new is None or k < new]
    return older[-1] if older else None


def commit_date(repo: str, ref: str) -> str:
    return str(gh(f"repos/{repo}/commits/{ref}")["commit"]["committer"]["date"])


def clean_title(title: str) -> str:
    title = CONVENTIONAL.sub("", title.strip())
    return title[:1].upper() + title[1:]


def categorise(pr: dict[str, Any], issues: list[dict[str, Any]]) -> str:
    """feature, bug, security, dependencies, docs, chore or '' (unlabelled)."""
    for source in [pr, *issues]:
        labels = [lb["name"] for lb in source.get("labels", [])]
        kinds = [LABELS[n] for n in labels if n in LABELS]
        for kind in ("security", "bug", "feature", "dependencies", "docs", "chore"):
            if kind in kinds:
                return kind
    text = f"{pr.get('head', {}).get('ref', '')} {pr['title']}".lower()
    if re.search(r"\b(security|cve-\d+)", text):
        return "security"
    if re.match(r"(fix|bug|hotfix)[/:(-]", text) or re.match(r"fix\b", pr["title"].lower()):
        return "bug"
    if re.match(r"(dependabot|renovate|deps)[/:(-]", text) or re.match(
        r"(bump|update) \S+ from ", pr["title"].lower()
    ):
        return "dependencies"
    if re.match(r"(docs?)[/:(-]", text):
        return "docs"
    if re.match(r"(chore|ci|release)[/:(-]", text) or re.match(r"version \d", pr["title"].lower()):
        return "chore"
    if re.match(r"(feat|feature)[/:(-]", text):
        return "feature"
    return ""


def config(repo: str, ref: str) -> dict[str, Any]:
    data = gh_or_none(f"repos/{repo}/contents/.github/release-notes.json?ref={ref}")
    if not data or "content" not in data:
        return {}
    parsed: dict[str, Any] = json.loads(base64.b64decode(data["content"]).decode())
    return parsed


def draft(repo: str, tag: str | None, previous: str | None, head: str | None, prefix: str) -> str:
    meta = gh(f"repos/{repo}")
    branch = meta["default_branch"]
    released = bool(tag) and gh_or_none(f"repos/{repo}/git/ref/tags/{tag}") is not None
    ref = tag if released and tag else (head or branch)
    prev = previous or previous_tag(repo, tag, prefix)
    cfg = config(repo, ref)
    product = cfg.get("product") or meta["name"]
    version = (tag or "").removeprefix(prefix) or "unreleased"

    # Commits in the release, then the PRs they came from.
    if prev:
        commits = pages(f"repos/{repo}/compare/{prev}...{ref}", key="commits")
    else:
        commits = pages(f"repos/{repo}/commits?sha={ref}")
    shas = {c["sha"] for c in commits}
    prs: dict[int, dict[str, Any]] = {}
    for pr in pages(f"repos/{repo}/pulls?state=closed&base={branch}&sort=updated&direction=desc"):
        if pr.get("merged_at") and pr.get("merge_commit_sha") in shas:
            prs[pr["number"]] = pr
    covered = {pr["merge_commit_sha"] for pr in prs.values()}
    direct: list[dict[str, Any]] = []
    for c in commits:
        if c["sha"] in covered:
            continue
        found = [
            p for p in gh(f"repos/{repo}/commits/{c['sha']}/pulls") or [] if p.get("merged_at")
        ]
        if found:
            for p in found:
                prs.setdefault(p["number"], p)
        else:
            direct.append(c)

    # Issues each PR closes, by its "Fixes #n" lines.
    issue_cache: dict[str, dict[str, Any] | None] = {}

    def issue(ref_: str) -> dict[str, Any] | None:
        if ref_ not in issue_cache:
            r, _, n = ref_.partition("#")
            issue_cache[ref_] = gh_or_none(f"repos/{r or repo}/issues/{n}")
        return issue_cache[ref_]

    items: dict[str, list[tuple[str, str]]] = {s: [] for s in SECTIONS}
    closed: dict[str, str] = {}
    for number in sorted(prs):
        pr = prs[number]
        refs = list(dict.fromkeys(CLOSING.findall(f"{pr['title']}\n{pr.get('body') or ''}")))
        pairs = [(r, i) for r in refs if (i := issue(r)) is not None]
        linked = [i for _, i in pairs]
        kind = categorise(pr, linked)
        section = kind if kind in ("feature", "bug", "security") else "other"
        prefix_ = f"{OTHER_KINDS[kind]}: " if section == "other" and OTHER_KINDS[kind] else ""
        line = f"{prefix_}{clean_title(pr['title'])} (#{number}"
        if refs:
            line += "; fixes " + ", ".join(refs)
        items[section].append((kind, line + ")"))
        for r, i in pairs:
            if i.get("state") == "closed" and "pull_request" not in i:
                closed[r] = i["title"]
    for c in direct:
        subject = c["commit"]["message"].splitlines()[0]
        items["other"].append(("~", f"{clean_title(subject)} (commit {c['sha'][:7]})"))

    # Issues closed in the same window that no PR named (closed by hand or from another repo).
    if prev:
        # Skip the first minutes: the previous release's own PR closes its issues then.
        start = (
            datetime.fromisoformat(commit_date(repo, prev).replace("Z", "+00:00"))
            + timedelta(minutes=5)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = commit_date(repo, ref)
        q = f"repo:{repo}+is:issue+is:closed+reason:completed+closed:{start}..{end}"
        for i in gh(f"search/issues?q={q}&per_page=100").get("items", []):
            closed.setdefault(f"#{i['number']}", i["title"])

    known = [
        i for i in pages(f"repos/{repo}/issues?state=open&labels=bug") if "pull_request" not in i
    ]

    out = [MARKER, ""]
    since = f"[{prev}...{ref}](https://github.com/{repo}/compare/{prev}...{ref})" if prev else ""
    out.append(
        f"**{product} {version}**: "
        + (f"every change since {prev} ({since})." if prev else "the first release.")
    )
    out += ["", "## Compatibility", ""]
    compat = cfg.get("compatibility") or {}
    out += [f"- {k}: {v}" for k, v in compat.items()] or ["- Not recorded for this release."]
    for s in SECTIONS:
        order = {"feature": 0, "bug": 0, "security": 0, "": 1, "docs": 2, "chore": 3}
        lines = [t for _, t in sorted(items[s], key=lambda kt: order.get(kt[0], 4))]
        out += ["", f"## {HEADINGS[s]}", ""]
        out += [f"- {t}" for t in lines] or ["- None."]
    out += ["", "## Known issues", ""]
    out += [f"- {i['title']} (#{i['number']})" for i in known] or ["- None known."]
    out += ["", "## Issues closed", ""]
    key = lambda r: (r.count("/"), r.split("#")[0], int(r.split("#")[1]))  # noqa: E731
    out += [f"- {r}: {closed[r]}" for r in sorted(closed, key=key)] or ["- None."]
    return no_mentions("\n".join(out)) + "\n"


def main() -> int:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--repo", default=env("GH_REPO") or env("GITHUB_REPOSITORY"))
    p.add_argument("--tag", default=env("RELEASE_TAG") or None, help="e.g. v0.4.0")
    p.add_argument("--previous", default=env("PREVIOUS_TAG") or None, help="default: the last")
    p.add_argument("--head", default=env("HEAD_REF") or None, help="ref when --tag isn't pushed")
    p.add_argument("--tag-prefix", default=env("TAG_PREFIX") or "v")
    p.add_argument("--from-file", default=env("NOTES_FROM_FILE") or None)
    p.add_argument("--output", default=env("NOTES_OUTPUT") or None)
    a = p.parse_args()
    if a.from_file:
        with open(a.from_file, encoding="utf-8") as f:
            text = no_mentions(f.read())
        if MARKER not in text:
            text = f"{MARKER}\n\n{text}"
    else:
        if not a.repo:
            p.error("--repo (or GH_REPO / GITHUB_REPOSITORY) is required")
        text = draft(a.repo, a.tag, a.previous, a.head, a.tag_prefix)
    if a.output:
        with open(a.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
