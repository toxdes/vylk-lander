#!/usr/bin/env python3
"""Build the static lander and release-matched documentation without a runtime service."""

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.dont_write_bytecode = True

from announcements import releases_for_version, render_announcements
from api_reference import render_guide, render_reference, validate_specification
from docs_pages import PAGES, navigation, render_pages

ROOT = Path(__file__).resolve().parents[1]
VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RELEASE_URL = "https://api.github.com/repos/toxdes/vylk/releases/latest"
SOURCE_URL = "https://raw.githubusercontent.com/toxdes/vylk"
# A Markdown page that llms.txt points AI agents to.
AGENT_PAGE = re.compile(r"https://vylk\.app/docs/([\w/-]+\.md)")


class MissingSource(ValueError):
    pass


def download(url):
    request = Request(
        url, headers={"User-Agent": "vylk-lander-build", "Cache-Control": "no-cache"}
    )
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:
                data = response.read(4 * 1024 * 1024 + 1)
                if len(data) > 4 * 1024 * 1024:
                    raise ValueError("Documentation download exceeds 4 MiB")
                return data.decode("utf-8")
        except HTTPError as error:
            if error.code == 404:
                raise MissingSource(
                    f"Release source is missing: {url}. Publish a release containing "
                    "docs/ before deploying, or use VYLK_API_SOURCE for a local preview."
                ) from error
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
        except (OSError, UnicodeError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def release_version():
    if value := os.environ.get("VYLK_VERSION"):
        version = value
    elif url := os.environ.get("VYLK_VERSION_URL"):
        version = download(url).strip()
    else:
        # Release hooks can fire immediately after publication; avoid a CDN's
        # cached latest-release response selecting the previous documentation.
        url = f"{RELEASE_URL}?build={time.time_ns()}"
        version = json.loads(download(url))["tag_name"].removeprefix("v")
    if not VERSION_PATTERN.fullmatch(version):
        raise ValueError("Expected a stable VYLK version in X.Y.Z form")
    return version


def documentation(version):
    local = os.environ.get("VYLK_API_SOURCE")
    if local:
        source = Path(local).expanduser().resolve()
        version_text = (source / "VERSION").read_text().strip()
        spec_text = (source / "docs/api/openapi.json").read_text()
        guide = (source / "docs/api/client-protocol.md").read_text()
        pages = {name: (source / "docs" / name).read_text() for name, _, _ in PAGES}
    else:
        base = f"{SOURCE_URL}/v{version}"
        version_text = download(f"{base}/VERSION").strip()
        spec_text = download(f"{base}/docs/api/openapi.json")
        guide = download(f"{base}/docs/api/client-protocol.md")
        pages = {name: download(f"{base}/docs/{name}") for name, _, _ in PAGES}
    if version_text != version:
        raise ValueError("Selected source VERSION does not match the lander version")
    spec = json.loads(spec_text)
    validate_specification(spec)
    spec["info"]["version"] = version
    return spec, guide, pages, bool(local)


def agent_documentation(version):
    """llms.txt and the Markdown it links by path in docs/; nothing for a release without it."""
    local = os.environ.get("VYLK_API_SOURCE")

    def read(name):
        if local:
            return (Path(local).expanduser().resolve() / "docs" / name).read_text()
        return download(f"{SOURCE_URL}/v{version}/docs/{name}")

    try:
        index = read("llms.txt")
    except (MissingSource, FileNotFoundError):
        return {}
    return {"llms.txt": index} | {name: read(name) for name in AGENT_PAGE.findall(index)}


def release_descriptions():
    if local := os.environ.get("VYLK_API_SOURCE"):
        return (Path(local).expanduser().resolve() / "releases.md").read_text()
    # The curated history lives on main so existing release tags can be
    # announced retroactively. The renderer excludes versions newer than the
    # selected stable release; API documentation remains pinned to its tag.
    return download(f"{SOURCE_URL}/main/releases.md?build={time.time_ns()}")


def build():
    version = release_version()
    spec, guide, sources, preview = documentation(version)
    agent_pages = agent_documentation(version)
    destination = ROOT / "dist"
    if destination.is_symlink():
        raise ValueError("Refusing to replace a symlinked dist directory")
    template = (ROOT / "scripts/api-template.html").read_text()
    announcements_template = (ROOT / "scripts/announcements-template.html").read_text()
    history = release_descriptions()
    announcements_html = render_announcements(history, version, announcements_template)
    latest_tag = releases_for_version(history, version)[0].tag
    nav = navigation(sources, guide)
    docs_html = render_pages(
        sources,
        (ROOT / "scripts/docs-template.html").read_text(),
        version,
        "main" if preview else f"v{version}",
        nav,
        preview,
    )
    # Acquire and validate everything before replacing the last successful build.
    with tempfile.TemporaryDirectory(prefix=".build-", dir=ROOT) as directory:
        output = Path(directory) / "dist"
        output.mkdir()
        for pattern in ("index.html", "_headers", "*.css", "*.js"):
            for file in ROOT.glob(pattern):
                shutil.copy2(file, output / file.name)
        # Capture provenance is used by source tooling/tests, not by visitors.
        shutil.copytree(
            ROOT / "assets",
            output / "assets",
            ignore=shutil.ignore_patterns("capture.json", "workflows.json"),
        )
        shutil.copytree(ROOT / "docs", output / "docs")
        for name, html in docs_html.items():
            (output / "docs" / name).write_text(html)
        announcements = output / "releases"
        announcements.mkdir()
        (announcements / "index.html").write_text(announcements_html)
        api = output / "docs/api"
        api.mkdir(exist_ok=True)
        (api / "openapi.json").write_text(json.dumps(spec, indent=2) + "\n")
        (api / "client-protocol.md").write_text(guide)
        (api / "index.html").write_text(render_reference(spec, template, nav, preview))
        (api / "client-protocol.html").write_text(
            render_guide(guide, spec, template, nav, preview)
        )
        # The guides link one another, so all of them are there as Markdown too.
        for name, text in (sources | agent_pages).items():
            # Agents look for the index at the root of the site.
            page = output / name if name == "llms.txt" else output / "docs" / name
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(text)
        (output / "version.js").write_text(f'window.VYLK_VERSION = "{version}";\n')
        for file in output.rglob("*"):
            if file.is_file() and file.suffix in (".html", ".js", ".md"):
                file.write_text(
                    file.read_text()
                    .replace("__VYLK_VERSION__", version)
                    .replace("__VYLK_RELEASE_TAG__", latest_tag)
                )
        if destination.exists():
            shutil.rmtree(destination)
        output.rename(destination)
    print(
        f"Prepared VYLK lander and documentation for v{version}"
        + (" (local preview)" if preview else "")
    )


if __name__ == "__main__":
    try:
        build()
    except (OSError, ValueError, KeyError) as error:
        print(f"Lander build failed: {error}", file=sys.stderr)
        sys.exit(1)
