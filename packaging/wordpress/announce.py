#!/usr/bin/env python3
"""Post an EchoBook release announcement to the project's WordPress site (sepiidae.com).

    announce.py --product "EchoBook Server" --slug echobook-server \
        --blurb "The server for ..." [--docker ghcr.io/sepiidae/echobook-server] \
        [--release-json release.json] [--dry-run] v0.2.0

The same file is kept in echobook-server, echobook-web and echobook-clients
(packaging/wordpress/announce.py): change all three together.

release.json is the output of `gh release view <tag> --json body,assets`. Its notes become the
"What's new" section, and every release file gets a download link.

Environment:
  WP_URL            site, e.g. https://www.sepiidae.com
  WP_USER           WordPress user that posts
  WP_APP_PASSWORD   that user's application password (Users -> Profile -> Application Passwords)
  WP_CATEGORY       category slug (default: software; created if missing)
  WP_STATUS         publish (default) or draft
  GITHUB_REPOSITORY owner/name (set by GitHub Actions)

Uses the REST API with an application password, like RustyAmp's announce.py. Release notes are
rendered with GitHub's markdown API (gh). Running it again for the same tag does nothing: the
post's slug is checked first. --dry-run prints the post instead of sending it.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from html import escape

# (pattern on the file name, label). The first match wins; files matching nothing are listed
# under their own name, and SKIP patterns aren't listed at all.
LABELS = [
    (r"\.msi$", "Windows installer (.msi)"),
    (r"\.dmg$", "macOS (.dmg)"),
    (r"macos-arm64.*\.(tar\.gz|zip)$", "macOS, Apple silicon"),
    (r"macos-x86_64.*\.(tar\.gz|zip)$", "macOS, Intel"),
    (r"windows.*\.zip$", "Windows (.zip)"),
    (r"(amd64|x86_64)\.deb$", "Debian / Ubuntu, x86-64 (.deb)"),
    (r"(arm64|aarch64)\.deb$", "Debian / Ubuntu, ARM64 (.deb)"),
    (r"(x86_64)\.rpm$", "Fedora / RHEL, x86-64 (.rpm)"),
    (r"(aarch64|arm64)\.rpm$", "Fedora / RHEL, ARM64 (.rpm)"),
    (r"linux-x86_64.*\.(tar\.gz|zip)$", "Linux, x86-64"),
    (r"\.apk$", "Android (.apk)"),
    (r"android", "Android"),
    (r"\.whl$", "Python wheel"),
]
# Checksums, JSON, and Python source tarballs (name-version.tar.gz) aren't downloads people want.
SKIP = [r"^SHA256SUMS$", r"\.json$", r"^[A-Za-z0-9_]+-[0-9][0-9.]*\.tar\.gz$"]


def label_for(name):
    for pattern, label in LABELS:
        if re.search(pattern, name):
            return label
    return name


def download_links(assets):
    items = []
    for a in assets:
        name = a["name"]
        if any(re.search(p, name) for p in SKIP):
            continue
        items.append((label_for(name), a["url"]))
    return items


def api(method, path, body=None, tries=6):
    """Call the WordPress REST API with the application password; retry on 5xx."""
    site = os.environ["WP_URL"].rstrip("/")
    auth = base64.b64encode(
        f"{os.environ['WP_USER']}:{os.environ['WP_APP_PASSWORD']}".encode()
    ).decode()
    data = json.dumps(body).encode() if body is not None else None
    for i in range(tries):
        req = urllib.request.Request(
            f"{site}/wp-json/wp/v2/{path}",
            data=data,
            method=method,
            headers={
                "Authorization": "Basic " + auth,
                "Content-Type": "application/json",
                "User-Agent": "echobook-release",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as f:
                return json.load(f)
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                raise SystemExit(
                    f"{method} {path}: HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"
                ) from None
            time.sleep(20 * (i + 1))


def render_markdown(text, repo):
    if not text.strip():
        return "<p>See the release page for details.</p>"
    r = subprocess.run(
        ["gh", "api", "markdown", "-f", f"text={text}", "-f", "mode=gfm", "-f", f"context={repo}"],
        capture_output=True,
        text=True,
    )
    return r.stdout if r.returncode == 0 else "<pre>" + escape(text) + "</pre>"


def build_post(args, version, notes_html, links, repo):
    rel = f"https://github.com/{repo}/releases/tag/{args.tag}"
    owner = repo.split("/")[0]
    link_items = "".join(
        f'<li><a href="{escape(url)}">{escape(label)}</a></li>' for label, url in links
    )
    docker = ""
    if args.docker:
        docker = f"""
<!-- wp:paragraph -->
<p>Docker: <code>docker pull {escape(args.docker)}:{escape(version)}</code>. Kubernetes: the <a href="https://github.com/{owner}/echobook">EchoBook Helm chart</a>.</p>
<!-- /wp:paragraph -->
"""
    downloads = (
        f"""<!-- wp:list -->
<ul class="wp-block-list">{link_items}</ul>
<!-- /wp:list -->
"""
        if link_items
        else ""
    )
    content = f"""<!-- wp:paragraph -->
<p><strong>{escape(args.product)} {escape(version)}</strong> is out. {escape(args.blurb)}</p>
<!-- /wp:paragraph -->

<!-- wp:heading -->
<h2 class="wp-block-heading">What's new</h2>
<!-- /wp:heading -->

<!-- wp:html -->
{notes_html}
<!-- /wp:html -->

<!-- wp:heading -->
<h2 class="wp-block-heading">Download</h2>
<!-- /wp:heading -->

{downloads}{docker}
<!-- wp:paragraph -->
<p>All downloads, checksums and the source are on the <a href="{rel}">GitHub release page</a>. EchoBook is free and open source (MIT).</p>
<!-- /wp:paragraph -->

<!-- wp:paragraph -->
<p>Enjoying EchoBook? You can support it through <a href="https://github.com/sponsors/{owner}">GitHub Sponsors</a>.</p>
<!-- /wp:paragraph -->
"""
    return {
        "status": os.environ.get("WP_STATUS", "publish"),
        "title": f"{args.product} {version} released",
        "slug": f"{args.slug}-{version.replace('.', '-')}",
        "content": content,
        "excerpt": f"{args.product} {version} is out. {args.blurb}",
        "comment_status": "closed",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("tag")
    p.add_argument("--product", required=True)
    p.add_argument("--slug", required=True, help="post slug prefix, e.g. echobook-server")
    p.add_argument("--blurb", required=True, help="one or two sentences about the product")
    p.add_argument("--docker", help="image name, e.g. ghcr.io/sepiidae/echobook-server")
    p.add_argument("--release-json", help="output of gh release view <tag> --json body,assets")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    repo = os.environ.get("GITHUB_REPOSITORY", "Sepiidae/echobook")
    version = args.tag.lstrip("v")
    release = {"body": "", "assets": []}
    if args.release_json and os.path.exists(args.release_json):
        with open(args.release_json, encoding="utf-8") as f:
            release.update(json.load(f))

    notes_html = render_markdown(release.get("body") or "", repo)
    post = build_post(args, version, notes_html, download_links(release.get("assets") or []), repo)

    if args.dry_run:
        print(json.dumps(post, indent=2))
        return

    q = urllib.parse.quote
    existing = api(
        "GET",
        f"posts?slug={q(post['slug'])}&status=publish,future,draft,pending,private&context=edit&_fields=id,status",
    )
    if existing:
        print(f"already announced ({existing[0]['status']}): {post['slug']}")
        return
    cat_slug = os.environ.get("WP_CATEGORY", "software")
    cats = api("GET", f"categories?slug={q(cat_slug)}&_fields=id")
    post["categories"] = [
        cats[0]["id"]
        if cats
        else api("POST", "categories", {"name": cat_slug.title(), "slug": cat_slug})["id"]
    ]
    media = api("GET", "media?search=echobook-hero&_fields=id")
    if media:
        post["featured_media"] = media[0]["id"]
    pid = api("POST", "posts", post)["id"]
    print(f"posted {post['status']}: {os.environ['WP_URL'].rstrip('/')}/?p={pid}")


if __name__ == "__main__":
    main()
