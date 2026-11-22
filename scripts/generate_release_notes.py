#!/usr/bin/env python3
"""Generate GitHub Release notes for packaged lsp plugin archives."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path
from urllib.parse import quote


PLATFORMS = (
    ("Android", "Android"),
    ("Linux", "Linux"),
    ("Darwin", "macOS"),
    ("Windows", "Windows"),
)


def escape_markdown(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|")


def archive_links(plugin_id: str, dist_dir: Path, repository: str, tag: str) -> dict[str, str]:
    links = {platform: [] for platform, _ in PLATFORMS}
    prefix = f"{plugin_id}-"
    base_url = f"https://github.com/{repository}/releases/download/{quote(tag, safe='')}/"

    for archive in sorted(dist_dir.glob(f"{plugin_id}-*.pyrix")):
        suffix = archive.stem.removeprefix(prefix)
        platform, separator, architecture = suffix.partition("-")
        if platform not in links:
            continue
        label = architecture if separator else "Download"
        url = base_url + quote(archive.name)
        links[platform].append(f"[{escape_markdown(label)}]({url})")

    return {
        platform: "<br>".join(platform_links) if platform_links else "-"
        for platform, platform_links in links.items()
    }


def lsp_manifests(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("plugin.toml")
        if ".git" not in path.parts and "pyrite-sdk" not in path.parts
    )


def build_notes(root: Path, dist_dir: Path, repository: str, tag: str) -> str:
    lines = [
        "## LSP Downloads",
        "",
        "| LSP | Android | Linux | macOS | Windows |",
        "| --- | --- | --- | --- | --- |",
    ]

    for manifest_path in lsp_manifests(root):
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        links = archive_links(manifest["id"], dist_dir, repository, tag)
        cells = [escape_markdown(manifest["name"])]
        cells.extend(links[platform] for platform, _ in PLATFORMS)
        lines.append("| " + " | ".join(cells) + " |")

    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    notes = build_notes(Path.cwd(), args.dist, args.repository, args.tag)
    args.output.write_text(notes, encoding="utf-8")


if __name__ == "__main__":
    main()
