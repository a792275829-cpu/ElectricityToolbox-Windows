import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit


TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[3]


class MaintenanceDocumentationTests(unittest.TestCase):
    def test_local_links_in_current_maintenance_docs(self):
        documents = (
            ROOT / "docs/README.md",
            ROOT / "docs/project-structure.md",
            ROOT / "docs/windows-maintenance-model.md",
            ROOT / "packaging/windows/README.md",
        )
        for document in documents:
            for target in re.findall(r"\[[^\]\n]+\]\(([^)\n]+)\)", document.read_text(encoding="utf-8")):
                url = urlsplit(target)
                if not url.scheme and not url.netloc and url.path:
                    with self.subTest(document=document.name, link=target):
                        self.assertTrue((document.parent / unquote(url.path)).exists())

    def test_runtime_lock_tracks_all_direct_pins_and_playwright_matches_node(self):
        import json

        windows = ROOT / "packaging/windows"
        pins = re.findall(r"^([\w-]+)==([^\s]+)", (windows / "requirements.txt").read_text(), re.M)
        locked = dict(re.findall(r"^([\w-]+)==([^\s]+)", (windows / "runtime-win-x64.lock.txt").read_text(), re.M))
        for name, version in pins:
            with self.subTest(dependency=name):
                self.assertEqual(locked[name.lower()], version)
        package = ROOT / "电力工具脚本/private-data-uploader-tool/package.json"
        playwright = json.loads(package.read_text(encoding="utf-8"))["dependencies"]["playwright"]
        self.assertEqual(playwright, locked["playwright"])
