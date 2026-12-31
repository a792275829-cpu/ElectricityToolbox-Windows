from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shared.common.file_dialogs import FileDialogState
from shared.excel.workbook_defaults import annual_workbook

TOOLBOX_TEST_TAGS = ()


class WorkbookDefaultsTests(unittest.TestCase):
    def test_previous_choice_then_current_file_then_previous_year(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = FileDialogState(root / "settings.json")
            old = root / "2026年现货价格分析（2026.8.14更新）-归湖.xlsx"
            current = root / "2027年现货价格分析-归湖.xlsx"
            key = "spot_price_guihu"
            options = dict(today=date(2027, 1, 1), directory=root, settings=settings)
            self.assertEqual(annual_workbook(key, **options), current)
            old.touch()
            self.assertEqual(annual_workbook(key, **options), old)
            current.touch()
            self.assertEqual(annual_workbook(key, **options), current)
            chosen = root / "用户另选.xlsx"
            settings.remember_file(key, chosen)
            self.assertEqual(annual_workbook(key, **options), chosen)

    def test_transaction_ignores_backups_and_prefers_current_year(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / "交易系统信息收集20261231.xlsx"
            current = root / "交易系统信息收集20270108.xlsx"
            for file in (old, current, root / "交易系统信息收集20270109.备份.xlsx"):
                file.touch()
            self.assertEqual(
                annual_workbook("transaction_info_workbook", today=date(2027, 1, 15), directory=root), current,
            )
