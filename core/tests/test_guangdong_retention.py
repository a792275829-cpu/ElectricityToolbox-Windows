"""Rolling-year bounds for the persistent forecast master, including API gaps."""
from datetime import date
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pandas as pd
from openpyxl import load_workbook
from pandas.testing import assert_frame_equal

from toolbox.runtime import load_module

ROOT = Path(__file__).resolve().parents[2]


class MasterRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_module('forecast_retention', ROOT / 'modules/analysis/guangdong_price/update_gdfire_data.py')

    def curve(self, start, end):
        frame = self.module.empty_time_frame(start, end).drop(columns=['时点序号'])
        frame['全省日前平均电价'] = 300.
        frame['日前统调负荷(MW)'] = 60000.
        return frame

    def test_request_retries_transient_failures_only(self):
        client = self.module.GDFireClient()
        unavailable = HTTPError("https://example.invalid", 503, "unavailable", None, None)
        client.opener = Mock()
        client.opener.open.side_effect = [TimeoutError(), unavailable, ConnectionResetError(),
                                          BytesIO(b'{"retCode": "T200", "data": []}')]
        elapsed = 0.0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        with patch.object(self.module.time, "monotonic", side_effect=lambda: elapsed), \
             patch.object(self.module.time, "sleep", side_effect=sleep):
            self.assertEqual(client._json_request("/test")["data"], [])
        self.assertEqual(client.opener.open.call_count, 4)
        self.assertAlmostEqual(elapsed, 3.5)
        client.opener.reset_mock()
        client.opener.open.side_effect = HTTPError("https://example.invalid", 401, "unauthorized", None, None)
        with self.assertRaises(HTTPError):
            client._json_request("/test")
        client.opener.open.assert_called_once()

    def test_calendar_year_includes_d_and_handles_leap_day(self):
        for end, start, days in (
            ('2026-11-04', '2025-11-05', 365),
            ('2024-03-01', '2023-03-02', 366),
            ('2024-02-29', '2023-03-01', 366),
            ('2025-02-28', '2024-02-29', 366),
        ):
            with self.subTest(end=end):
                actual_start, actual_end = self.module.master_date_window(end)
                self.assertEqual(str(actual_start.date()), start)
                self.assertEqual(str(actual_end.date()), end)
                self.assertEqual((actual_end - actual_start).days + 1, days)

    def test_cropped_master_backup_and_conflict_check(self):
        module = self.module
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'master.xlsx'
            original = self.curve('2026-11-03', '2026-11-04')
            module.write_large_xlsx(original, path, '总表')
            before = path.read_bytes()
            fingerprint = module.workbook_fingerprint(path)
            cropped = original.tail(96)
            module.write_large_xlsx(cropped, path, '总表', expected_source=fingerprint)
            [backup] = list(path.parent.glob('*.备份-*.xlsx'))
            self.assertEqual(backup.read_bytes(), before)
            book = load_workbook(path, read_only=True)
            try:
                rows = list(book['总表'].iter_rows())
                self.assertEqual(len(rows), 97)
                self.assertEqual(rows[1][0].value.date(), date(2026, 11, 4))
                price = list(cropped.columns).index('全省日前平均电价')
                self.assertEqual(rows[1][price].value, 300)
            finally:
                book.close()
            after = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, '工作簿被修改'):
                module.write_large_xlsx(original, path, '总表', expected_source=fingerprint)
            self.assertEqual(path.read_bytes(), after)
            self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def run_update(self, current, *, config=None, increment=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        master = Path(temporary.name) / 'master.xlsx'
        if current is not None:
            master.write_bytes(b'original master')
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        settings = dict(username='test', password='test', refreshDays=0)
        settings.update(config or {})
        with (
            patch.object(self.module, 'load_config', return_value=settings),
            patch.object(self.module, 'resolve_paths', return_value={
                'masterWorkbook': master, 'initialWorkbook': master.parent / 'absent.xlsx'}),
            patch.object(self.module, 'read_data_workbook', return_value=current),
            patch.object(self.module, 'write_large_xlsx') as writer,
            patch.object(self.module, 'GDFireClient', return_value=client) as factory,
            patch.object(self.module, 'fetch_increment', return_value=increment) as builder,
        ):
            result = self.module.update_master_workbook(run_date='2026-11-04')
        return result, writer, factory, client, builder

    def test_complete_master_is_truncated_without_network_even_with_future_rows(self):
        current = self.curve('2025-11-04', '2026-11-05')
        result, writer, factory, _, _ = self.run_update(current)
        factory.assert_not_called()
        expected = self.curve('2025-11-05', '2026-11-04')
        assert_frame_equal(writer.call_args.args[0].reset_index(drop=True), expected)
        self.assertTrue(result['updated'])
        self.assertEqual(result['requested_dates'], [])

    def test_complete_bounded_master_is_not_rewritten(self):
        result, writer, factory, _, _ = self.run_update(self.curve('2025-11-05', '2026-11-04'))
        writer.assert_not_called()
        factory.assert_not_called()
        self.assertFalse(result['updated'])

    def test_leading_gaps_fetch_from_window_start_and_exclude_api_outliers(self):
        current = self.curve('2026-11-04', '2026-11-05')
        increment = self.curve('2025-11-04', '2026-11-05')
        result, writer, _, client, builder = self.run_update(current, increment=increment)
        self.assertEqual(builder.call_args.args, (client, '2025-11-05', '2026-11-03'))
        self.assertEqual(result['requested_dates'][0], '2025-11-05')
        self.assertEqual(result['requested_dates'][-1], '2026-11-03')
        self.assertEqual(result['remaining_missing_dates'], [])
        assert_frame_equal(writer.call_args.args[0].reset_index(drop=True), self.curve('2025-11-05', '2026-11-04'))

    def test_cold_start_ignores_legacy_initial_date(self):
        result, writer, _, _, builder = self.run_update(
            None, config={'initialDate': '1900-01-01'},
            increment=self.curve('2025-11-05', '2026-11-04'),
        )
        self.assertEqual(builder.call_args.args[1:], ('2025-11-05', '2026-11-04'))
        self.assertEqual(len(result['requested_dates']), 365)
        self.assertEqual(len(writer.call_args.args[0]), 365 * 96)

    def test_all_old_rows_still_fetch_the_whole_window(self):
        result, writer, _, _, builder = self.run_update(
            self.curve('2020-01-01', '2020-01-01'),
            increment=self.curve('2025-11-05', '2026-11-04'),
        )
        self.assertEqual(builder.call_args.args[1:], ('2025-11-05', '2026-11-04'))
        self.assertEqual(result['remaining_missing_dates'], [])
        self.assertEqual(writer.call_args.args[0]['日期'].min().date(), date(2025, 11, 5))

    def test_refresh_cannot_expand_beyond_one_year(self):
        frame = self.curve('2025-11-05', '2026-11-04')
        result, _, _, _, builder = self.run_update(
            frame, config={'refreshDays': 999}, increment=frame,
        )
        self.assertEqual(builder.call_args.args[1:], ('2025-11-05', '2026-11-04'))
        self.assertEqual(len(result['requested_dates']), 365)

    def test_fetch_batches_cover_leap_month_without_gaps_or_duplicate_slots(self):
        client = Mock()
        def get(path, params):
            days = pd.date_range(params['startDate'], params['endDate'])
            self.assertLessEqual(len(days), 31)
            if path.endswith('/load'):
                return {'data': {'dataNetLoadDTOList': [{
                    'loadType': '1', 'forecastPeriodList': [
                        {'date': str(day.date()), 'loadVal': [60000.] * 96} for day in days],
                }]}}
            return {'data': {'preAvgNodePriceDTOList': [
                {'date': str(day.date()), 'avgNodePrice': [300.] * 96} for day in days],
            }}
        client.get.side_effect = get
        actual = self.module.fetch_increment(client, '2024-01-01', '2024-03-03')
        self.assertEqual(client.get.call_count, 6)
        self.assertEqual(len(actual), 63 * 96)
        self.assertFalse(actual.duplicated(['日期', '时刻']).any())
        self.assertEqual(self.module.missing_dates(actual, '2024-03-03'), [])
        self.assertEqual(actual['全省日前平均电价'].tolist(), [300.] * (63 * 96))

    def test_batch_failure_does_not_return_partial_data(self):
        client = Mock()
        client.get.side_effect = [{'data': {}}, {'data': {}}, RuntimeError('second batch failed')]
        with self.assertRaisesRegex(RuntimeError, 'second batch failed'):
            self.module.fetch_increment(client, '2026-01-01', '2026-03-01')
