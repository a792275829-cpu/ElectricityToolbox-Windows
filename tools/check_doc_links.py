"""Check relative file paths and Markdown heading anchors in inline links and HTML hrefs."""

from pathlib import Path, PurePosixPath
import re
import subprocess
import unicodedata
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"""\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+["'][^\n]*?["'])?\s*\)""")
HTML_HREF = re.compile(r"""<a\b[^>]*?\bhref\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")


def github_heading_slug(text: str) -> str:
    cleaned = re.sub(r"`([^`]+)`", r"\1", text)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = cleaned.strip().lower()
    out: list[str] = []
    for ch in cleaned:
        if ch in (" ", "-"):
            out.append("-")
        elif ch == "_":
            out.append("_")
        elif unicodedata.category(ch)[0] in ("L", "N"):
            out.append(ch)
    return "".join(out)


def markdown_anchors(path: Path, cache: dict[Path, set[str]] | None = None) -> set[str]:
    resolved = path.resolve()
    if cache is not None and resolved in cache:
        return cache[resolved]
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    fence = ""
    for line in resolved.read_text(encoding="utf-8-sig").splitlines():
        boundary = FENCE.match(line)
        if boundary:
            token = boundary[1]
            if not fence:
                fence = token
            elif token.startswith(fence) and not line[boundary.end():].strip():
                fence = ""
            continue
        if fence:
            continue
        match = HEADING.match(line)
        if not match:
            continue
        slug = github_heading_slug(match[1])
        if not slug:
            continue
        if slug in counts:
            counts[slug] += 1
            anchors.add(f"{slug}-{counts[slug]}")
        else:
            counts[slug] = 0
            anchors.add(slug)
    if cache is not None:
        cache[resolved] = anchors
    return anchors


def relative_links(path: Path):
    fence = ""
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        boundary = FENCE.match(line)
        if boundary:
            token = boundary[1]
            if not fence:
                fence = token
            elif token.startswith(fence) and not line[boundary.end():].strip():
                fence = ""
            continue
        if fence:
            continue
        raw_targets = [link[1] or link[2] for link in LINK.finditer(line)]
        raw_targets.extend(HTML_HREF.findall(line))
        for raw in raw_targets:
            target = urlsplit(raw)
            if target.scheme or target.netloc or target.path.startswith("/"):
                continue
            if not target.path and not target.fragment:
                continue
            resolved_target = path if not target.path else (path.parent / unquote(target.path))
            yield number, raw, resolved_target, unquote(target.fragment).lower()


def missing_links(path: Path, anchor_cache: dict[Path, set[str]] | None = None):
    cache = anchor_cache if anchor_cache is not None else {}
    for number, raw, target, fragment in relative_links(path):
        if not target.exists():
            yield number, raw
        elif fragment and target.is_file() and target.suffix.lower() == ".md":
            if fragment not in markdown_anchors(target, cache):
                yield number, f"{raw} (missing anchor #{fragment})"


def git_visible_markdown_files() -> list[str]:
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ":(icase)*.md"],
        cwd=ROOT,
    ).decode("utf-8")
    return sorted(
        filename
        for filename in set(filter(None, listed.split("\0")))
        if (ROOT / PurePosixPath(filename)).is_file()
    )


def main() -> int:
    count = failures = 0
    anchor_cache: dict[Path, set[str]] = {}
    for filename in git_visible_markdown_files():
        path = ROOT / PurePosixPath(filename)
        count += 1
        for number, target in missing_links(path, anchor_cache):
            print(f"{filename}:{number}: broken relative link or anchor: {target}")
            failures += 1
    print(f"Checked {count} Markdown files, {failures} broken relative links or anchors.")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
