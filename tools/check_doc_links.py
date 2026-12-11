"""Check relative file paths in inline Markdown links and images."""

from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"""\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+["'][^\n]*?["'])?\s*\)""")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def missing_links(path: Path):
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
        for link in LINK.finditer(line):
            target = urlsplit(link[1] or link[2])
            if target.scheme or target.netloc or not target.path or target.path.startswith("/"):
                continue
            if not (path.parent / unquote(target.path)).exists():
                yield number, target.path


def main() -> int:
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=ROOT,
    ).decode("utf-8")
    count = failures = 0
    for filename in sorted(set(filter(None, listed.split("\0")))):
        path = ROOT / PurePosixPath(filename)
        if not path.is_file():
            continue
        count += 1
        for number, target in missing_links(path):
            print(f"{filename}:{number}: missing relative link: {target}")
            failures += 1
    print(f"Checked {count} Markdown files, {failures} missing relative links.")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
