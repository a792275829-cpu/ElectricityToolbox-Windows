from __future__ import annotations

import unittest
import time
from dataclasses import replace
from pathlib import Path
from unittest import mock

TOOLBOX_TEST_TAGS = ()

from toolbox.runtime import load_module


def load_writer():
    return load_module(
        "wps_api_recovery_test",
        Path(__file__).resolve().parents[2] / "modules/upload/wps_writer" / "wps_operations.py",
    )


class WpsOperationRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_writer()
        self.page = mock.Mock()
        self.ready = {"ready": True, "title": "Test document", "url": "about:blank"}

    def test_waits_again_when_api_disappears_before_evaluate(self) -> None:
        self.page.evaluate.side_effect = [
            RuntimeError("WPS_API_NOT_READY: document API changed"),
            {"saved": True},
        ]
        log = mock.Mock()
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value=self.ready) as wait:
            result = self.module.evaluate_wps_operation(self.page, "script", [1], log, 180)
        self.assertEqual(result, {"saved": True})
        self.assertEqual(wait.call_args_list, [
            mock.call(self.page, log, timeout_seconds=180),
            mock.call(self.page, log, timeout_seconds=60),
        ])
        self.assertEqual(self.page.evaluate.call_count, 2)
        log.assert_called_once()

    def test_failed_retry_readiness_blocks_second_write_and_preserves_first_error(self) -> None:
        first_error = RuntimeError("Execution context was destroyed during navigation")
        self.page.evaluate.side_effect = first_error
        with mock.patch.object(self.module, "wait_for_wps_ready", side_effect=[
            self.ready, {"ready": False, "title": "Login", "url": "about:blank"},
        ]):
            with self.assertRaisesRegex(RuntimeError, "首次操作失败原因：Execution context") as caught:
                self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 45)
        self.assertIs(caught.exception.__cause__, first_error)
        self.page.evaluate.assert_called_once()

    def test_initial_not_ready_never_evaluates_operation(self) -> None:
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value={"ready": False}):
            with self.assertRaisesRegex(RuntimeError, "确认已登录且能访问该表格"):
                self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 120)
        self.page.evaluate.assert_not_called()

    def test_unrelated_type_error_is_not_retried(self) -> None:
        error = RuntimeError("TypeError: Cannot read properties of undefined (reading 'Range')")
        self.page.evaluate.side_effect = error
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value=self.ready):
            with self.assertRaises(RuntimeError) as caught:
                self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 120)
        self.assertIs(caught.exception, error)
        self.page.evaluate.assert_called_once()
        self.page.wait_for_timeout.assert_not_called()

    def test_api_recovery_is_bounded_and_keeps_first_error(self) -> None:
        self.page.evaluate.side_effect = [
            RuntimeError("WPS_API_NOT_READY: first failure"),
            RuntimeError("WPS_API_NOT_READY: second failure"),
            RuntimeError("WPS_API_NOT_READY: third failure"),
        ]
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value=self.ready):
            with self.assertRaisesRegex(RuntimeError, "重试 3 次.*first failure"):
                self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 180)
        self.assertEqual(self.page.evaluate.call_count, 3)
        self.assertEqual(self.page.wait_for_timeout.call_count, 2)

    def test_null_source_cell_is_a_successful_read(self) -> None:
        self.page.evaluate.return_value = None
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value=self.ready):
            result = self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 120)
        self.assertIsNone(result)
        self.page.evaluate.assert_called_once()

    def test_navigation_after_write_submission_never_replays_the_write(self) -> None:
        self.page.evaluate.side_effect = RuntimeError("Execution context was destroyed during navigation")
        with mock.patch.object(self.module, "wait_for_wps_ready", return_value=self.ready):
            with self.assertRaisesRegex(RuntimeError, "结果待核对；未自动重试"):
                self.module.evaluate_wps_operation(self.page, "script", None, mock.Mock(), 180, may_write=True)
        self.page.evaluate.assert_called_once()


FIXTURE_HTML = """
<meta charset="utf-8">
<title>WPS regression fixture</title>
<script>
  window.cells = JSON.parse(sessionStorage.getItem('cells') || '{}');
  window.writes = 0;
  window.saves = 0;
  const worksheets = (name) => ({
    Name: '目标',
    Range: (address) => ({
      MergeCells: false,
      get Value() { return window.cells[address] ?? null; },
      set Value(value) {
        window.writes++;
        if (Array.isArray(value) && value.length === 1 && value[0].length === 1) {
          window.cells[address] = value[0][0];
        } else if (window.percentCell === address) {
          window.cells[address] = Number(value) / 100;
        } else {
          window.cells[address] = value;
        }
      },
      get Value2() { return this.Value; },
      get Text() { return this.Value; }
    })
  });
  worksheets.Count = 1;
  window.testApp = {Ready: Promise.resolve(true), Worksheets: worksheets};
  window.WPSOpenApi = {
    EtApplication: () => window.testApp,
    save: async () => {
      window.saves++;
      sessionStorage.setItem('cells', JSON.stringify(window.cells));
    }
  };
</script>
"""


class WpsBrowserRecoveryTests(unittest.TestCase):
    """Run the production JavaScript in a real browser against a local API fixture."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_writer()
        if cls.module.sync_playwright is None:
            raise unittest.SkipTest("Playwright is unavailable")
        cls.playwright = cls.module.sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self) -> None:
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.context.route(
            "https://wps-test.invalid/**",
            lambda route: route.fulfill(content_type="text/html", body=FIXTURE_HTML),
        )
        self.page.goto("https://wps-test.invalid/document")
        manager = mock.MagicMock()
        manager.__enter__.return_value = self.playwright
        self.patchers = [
            mock.patch.object(self.module, "sync_playwright", return_value=manager),
            mock.patch.object(self.module, "open_browser_context", return_value=(self.browser, self.context, False)),
            mock.patch.object(self.module, "find_or_open_page", return_value=self.page),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.context.close)

    def mappings(self):
        values = [[[0.125]], [["2026-09-27 08:30:00"]], [[""]], [[False]], [[0]], [[1, "文本"], [2, ""]]]
        return [
            self.module.PreparedMapping(
                index=index, kdocs_url=self.page.url, workbook_path="fixture.xlsx",
                source_sheet="来源", source_range="A1", target_sheet="目标",
                target_start=f"A{index * 3}", target_range=f"A{index * 3}" if index < 6 else "A18:B19",
                rows=len(value), cols=len(value[0]), values=value,
            )
            for index, value in enumerate(values, start=1)
        ]

    def test_single_percentage_preserves_raw_fraction_in_both_write_modes(self):
        item = self.mappings()[0]
        for overwrite, source in ((True, 0.125), (False, -0.25), (False, "0.125")):
            with self.subTest(overwrite=overwrite, source=source):
                self.page.evaluate("() => { window.cells = {}; window.percentCell = 'A3'; }")
                item.values = [[source]]
                result = self.module.write_to_wps(self.page.url, [item], lambda _: None, overwrite=overwrite)
                errors, _, confirmed = self.module._verify_write_result([item], result, overwrite)
                self.assertEqual((errors, confirmed), ([], 1))
                self.page.reload()
                self.assertEqual(float(self.page.evaluate("() => window.cells.A3")), float(source))

    def test_stuck_merge_status_in_ninth_region_does_not_block_writes(self) -> None:
        from dataclasses import replace

        self.page.evaluate("""() => {
          window.mergeProbes = 0;
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            Object.defineProperty(range, 'MergeCells', {get() {
              window.mergeProbes++;
              return address === 'A9' ? new Promise(() => {}) : false;
            }});
            return range;
          }});
        }""")
        item = self.mappings()[0]
        mappings = [replace(item, index=i, target_start=f'A{i}', target_range=f'A{i}', values=[[i]])
                    for i in range(1, 16)]
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=2):
            result = self.module.write_to_wps(self.page.url, mappings, lambda _: None, browser_mode='cdp', overwrite=False)
        self.assertTrue(result['saved'])
        self.assertEqual([row['value'] for row in result['results']], list(range(1, 16)))
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves, window.mergeProbes]'), [15, 1, 0])
        self.page.reload()
        self.assertEqual(self.page.evaluate('() => window.cells.A9'), 9)

    def test_stuck_save_times_out_without_repeating_assignments_or_save(self) -> None:
        self.page.evaluate("""() => {
          window.WPSOpenApi.save = () => {
            window.saves++;
            return new Promise(() => {});
          };
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=2):
            with self.assertRaisesRegex(RuntimeError, '单次接口连续无响应.*正在等待 WPS 保存完成.*结果待核对'):
                self.module.write_to_wps(self.page.url, self.mappings(), lambda _: None, browser_mode='cdp')
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [6, 1])

    def test_stuck_readback_times_out_without_rewriting_saved_cells(self) -> None:
        self.page.evaluate("""() => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            Object.defineProperty(range, 'Value2', {get: () => new Promise(() => {})});
            return range;
          }});
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=2):
            with self.assertRaisesRegex(RuntimeError, '单次接口连续无响应.*原始值.*结果待核对'):
                self.module.write_to_wps(self.page.url, self.mappings(), lambda _: None, browser_mode='cdp')
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [6, 1])

    def delay_empty_cell_value_reads(self, milliseconds):
        self.page.evaluate("""milliseconds => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            const getValue = Object.getOwnPropertyDescriptor(range, 'Value').get;
            Object.defineProperty(range, 'Value', {
              get() {
                const value = getValue.call(this);
                return value === null ? new Promise(resolve => setTimeout(() => resolve(value), milliseconds)) : value;
              }
            });
            return range;
          }});
        }""", milliseconds)

    def test_each_successful_response_gets_a_fresh_interface_deadline(self):
        self.delay_empty_cell_value_reads(60)
        started = time.monotonic()
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.25, WPS_OPERATION_TIMEOUT_SECONDS=3):
            result = self.module.write_to_wps(self.page.url, self.mappings()[:5], lambda _: None, browser_mode='cdp', overwrite=False)
        self.assertTrue(result['saved'])
        self.assertGreater(time.monotonic() - started, .25)
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [5, 1])

    def test_regular_responses_cannot_extend_the_batch_total_deadline(self):
        self.delay_empty_cell_value_reads(100)
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.4, WPS_OPERATION_TIMEOUT_SECONDS=.35):
            with self.assertRaisesRegex(RuntimeError, '整批操作超过总时限.*结果待核对'):
                self.module.write_to_wps(self.page.url, self.mappings()[:5], lambda _: None, browser_mode='cdp', overwrite=False)
        writes, saves = self.page.evaluate('() => [window.writes, window.saves]')
        self.assertGreater(writes, 0)
        self.assertLess(writes, 5)
        self.assertEqual(saves, 0)
        self.page.wait_for_timeout(200)
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [writes, 0])

    def test_source_read_also_uses_the_interface_timeout(self):
        self.page.evaluate("""() => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            Object.defineProperty(range, 'Value', {get: () => new Promise(() => {})});
            return range;
          }});
        }""")
        with mock.patch.object(self.module, 'WPS_INTERFACE_TIMEOUT_SECONDS', .1):
            with self.assertRaisesRegex(RuntimeError, 'WPS 读取超时.*单次接口连续无响应.*来源区域的值'):
                self.module.read_online_range_values(self.page.url, '来源', 'A1', 1, 1, 'cdp', '', lambda _: None)

    def test_six_regions_recover_from_missing_api_save_and_read_back_after_reload(self) -> None:
        original_evaluate = self.page.evaluate
        operations = []

        def disappearing_api(script, payload=None):
            if "const results = [];" in script:
                operations.append(script)
                if len(operations) == 1:
                    original_evaluate("""() => {
                      const savedApi = window.WPSOpenApi;
                      window.WPSOpenApi = undefined;
                      setTimeout(() => { window.WPSOpenApi = savedApi; }, 50);
                    }""")
            return original_evaluate(script, payload)

        prepared = self.mappings()
        log = mock.Mock()
        with mock.patch.object(self.page, "evaluate", side_effect=disappearing_api):
            warnings = self.module.run_prepared_writes(prepared, log, browser_mode="cdp", cdp_url="")
        self.assertEqual(warnings, [])
        self.assertEqual(len(operations), 2)
        self.assertEqual(self.page.evaluate("() => [window.writes, window.saves]"), [6, 1])
        self.assertTrue(any("第 2/3 次" in call.args[0] for call in log.call_args_list))
        self.page.reload()
        for item in prepared:
            actual = self.module.read_online_range_values(
                self.page.url, item.target_sheet, item.target_range, item.rows, item.cols,
                "cdp", "http://127.0.0.1:9222", lambda _: None,
            )
            self.assertEqual(actual, item.values)
        info = self.module.read_online_document_info(self.page.url, "cdp", "", lambda _: None)
        self.assertEqual(info, {"title": "WPS regression fixture", "sheets": ["目标"]})

    def test_explicit_save_failure_is_not_replayed(self):
        self.page.evaluate("() => { WPSOpenApi.save = async () => { window.saves++; return false; }; }")
        with self.assertRaisesRegex(RuntimeError, '已确认 0/1.*WPS 未确认保存成功'):
            self.module.run_prepared_writes(self.mappings()[:1], mock.Mock(), browser_mode="cdp", cdp_url="")
        self.assertEqual(self.page.evaluate("() => [window.writes, window.saves]"), [1, 1])

    def test_undefined_readback_cannot_confirm_blank_cell(self):
        self.page.evaluate("""() => {
            const saved = WPSOpenApi.save;
            WPSOpenApi.save = async () => {
                await saved();
                testApp.Worksheets = () => ({Range: () => ({Value2: null, Text: ''})});
            };
        }""")
        with self.assertRaisesRegex(RuntimeError, '已确认 0/1.*缺少完整回读值'):
            self.module.run_prepared_writes(self.mappings()[2:3], mock.Mock(), browser_mode="cdp", cdp_url="")
        self.assertEqual(self.page.evaluate("() => [window.writes, window.saves]"), [1, 1])

    def test_default_overwrite_does_not_wait_for_existing_values(self) -> None:
        item = self.mappings()[0]
        self.page.evaluate("""() => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            const value = Object.getOwnPropertyDescriptor(range, 'Value');
            Object.defineProperty(range, 'Value', {
              get() { return window.writes ? value.get.call(this) : new Promise(() => {}); },
              set: value.set,
            });
            return range;
          }});
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=2):
            result = self.module.write_to_wps(self.page.url, [item], lambda _: None)
        self.assertTrue(result['saved'])
        self.assertEqual(result['results'][0]['value'], item.values[0][0])
        self.page.reload()
        self.assertEqual(self.page.evaluate("(address) => window.cells[address]", item.target_range), item.values[0][0])

    def test_skip_existing_preserves_values_and_formulas_after_reload(self) -> None:
        self.page.evaluate("""() => {
          window.cells = {A3: 0, A6: false, A9: '已有', A12: '', A15: null};
          sessionStorage.setItem('cells', JSON.stringify(window.cells));
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = (name) => ({Range: (address) => {
            const range = original(name).Range(address);
            range.Formula = address === 'A12' ? '=IF(TRUE,"",1)' : '';
            return range;
          }});
        }""")
        prepared = self.mappings()[:5]
        result = self.module.write_to_wps(self.page.url, prepared, lambda _: None, overwrite=False)
        self.assertEqual([row['skipped'] for row in result['results']], [1, 1, 1, 1, 0])
        self.assertEqual(self.page.evaluate('() => window.writes'), 1)
        for item, entry in zip(prepared, result['results']):
            self.assertEqual(self.module.compare_matrix(entry['expected'], entry['value'], item.rows, item.cols), [])
        self.page.reload()
        self.assertEqual(self.page.evaluate('() => window.cells'),
                         {'A3': 0, 'A6': False, 'A9': '已有', 'A12': '', 'A15': 0})

    def test_partial_batch_does_not_wait_for_formula_of_an_already_filled_cell(self):
        self.page.evaluate("""() => {
          window.cells.A6 = 55;
          window.formulaReads = [];
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            Object.defineProperty(range, 'Formula', {get() {
              window.formulaReads.push(address);
              return address === 'A6' ? new Promise(() => {}) : '';
            }});
            return range;
          }});
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.15, WPS_OPERATION_TIMEOUT_SECONDS=3):
            result = self.module.write_to_wps(self.page.url, self.mappings()[:2], lambda _: None, overwrite=False)
        self.assertTrue(result['saved'])
        self.assertEqual([entry['skipped'] for entry in result['results']], [0, 1])
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves, window.formulaReads]'), [1, 1, ['A3']])
        self.page.reload()
        self.assertEqual(self.page.evaluate('() => window.cells'), {'A3': .125, 'A6': 55})

    def test_full_regions_read_values_in_batches_and_never_query_cell_formulas(self):
        self.page.evaluate("""() => {
          window.valueReads = 0;
          window.formulaReads = 0;
          window.testApp.Worksheets = name => ({Range: address => ({
            MergeCells: false,
            get Value() {
              window.valueReads++;
              if (!address.includes(':')) throw new Error('unexpected individual cell read');
              return Array.from({length: 96}, (_, i) => [i % 2 ? false : 0]);
            },
            get Value2() { return this.Value; }, get Text() { return this.Value; },
            get Formula() { window.formulaReads++; return new Promise(() => {}); },
            set Value(value) { window.writes++; }
          })});
        }""")
        items = [self.module.PreparedMapping(
            index=i + 1, kdocs_url=self.page.url, workbook_path='fixture.xlsx',
            source_sheet='来源', source_range='A1:A96', target_sheet='目标',
            target_start=f'A{i * 96 + 1}', target_range=f'A{i * 96 + 1}:A{(i + 1) * 96}',
            rows=96, cols=1, values=[[7] for _ in range(96)],
        ) for i in range(14)]
        result = self.module.write_to_wps(self.page.url, items, lambda _: None, overwrite=False)
        self.assertEqual([entry['skipped'] for entry in result['results']], [96] * 14)
        self.assertEqual(self.page.evaluate('() => [window.valueReads, window.formulaReads, window.writes, window.saves]'),
                         [56, 0, 0, 1])
        for entry in result['results']:
            self.assertEqual(entry['expected'], entry['value'])

    def test_formula_timeout_preflights_region_and_late_result_cannot_resume_writes(self):
        self.page.evaluate("""() => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            if (address === 'A18:B19') {
              Object.defineProperty(range, 'Value', {get: () => [[null, null], [null, null]]});
            }
            range.Formula = address === 'B18' ?
              new Promise(resolve => { window.finishFormula = resolve; }) : '';
            return range;
          }});
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=3):
            with self.assertRaisesRegex(RuntimeError, 'B18.*公式.*结果待核对'):
                self.module.write_to_wps(self.page.url, [self.mappings()[0], self.mappings()[-1]],
                                         lambda _: None, overwrite=False)
        # An earlier region was written, but this failing region was not.
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves, window.cells]'),
                         [1, 0, {'A3': .125}])
        self.page.evaluate("() => window.finishFormula('')")
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [1, 0])

    def test_incomplete_batch_values_fall_back_without_treating_missing_cells_as_empty(self):
        self.page.evaluate("""() => {
          window.cells = {A18: 77, B18: '', A19: null, B19: false};
          window.batchReads = 0;
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            if (address !== 'A18:B19') return original(name).Range(address);
            return {MergeCells: false,
              get Value() {
                if (window.batchReads++ === 0) return [[null]];
                return [[window.cells.A18, window.cells.B18], [window.cells.A19, window.cells.B19]];
              },
              get Value2() { return this.Value; }, get Text() { return this.Value; }
            };
          }});
        }""")
        result = self.module.write_to_wps(self.page.url, [self.mappings()[-1]], lambda _: None, overwrite=False)
        entry = result['results'][0]
        self.assertEqual(entry['skipped'], 2)
        self.assertEqual(entry['expected'], [[77, '文本'], [2, False]])
        self.assertEqual(entry['value'], entry['expected'])

    def test_region_value_timeout_does_not_write_into_unchecked_cells(self):
        self.page.evaluate("""() => {
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = name => ({Range: address => {
            const range = original(name).Range(address);
            if (address === 'A18:B19') {
              Object.defineProperty(range, 'Value', {
                get: () => new Promise(resolve => { window.finishValueRead = resolve; })
              });
            }
            return range;
          }});
        }""")
        with mock.patch.multiple(self.module, WPS_INTERFACE_TIMEOUT_SECONDS=.1, WPS_OPERATION_TIMEOUT_SECONDS=3):
            with self.assertRaisesRegex(RuntimeError, '已有值：A18:B19.*结果待核对'):
                self.module.write_to_wps(self.page.url, [self.mappings()[-1]], lambda _: None, overwrite=False)
        self.page.evaluate("() => window.finishValueRead([[null, null], [null, null]])")
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [0, 0])

    def test_skip_existing_fills_only_empty_cells_in_mixed_rectangle(self) -> None:
        self.page.evaluate("""() => {
          window.cells = {A18: 0, B18: '', A19: null, B19: false};
          const original = window.testApp.Worksheets;
          window.testApp.Worksheets = (name) => ({Range: (address) => {
            if (address !== 'A18:B19') return original(name).Range(address);
            return {MergeCells: false,
              get Value() { return [[window.cells.A18, window.cells.B18], [window.cells.A19, window.cells.B19]]; },
              get Value2() { return this.Value; }, get Text() { return this.Value; }
            };
          }});
        }""")
        item = self.mappings()[-1]
        result = self.module.write_to_wps(self.page.url, [item], lambda _: None, overwrite=False)
        entry = result['results'][0]
        self.assertEqual(entry['skipped'], 2)
        self.assertEqual(entry['value'], [[0, '文本'], [2, False]])
        self.assertEqual(entry['expected'], entry['value'])
        self.assertEqual(self.page.evaluate('() => [window.writes, window.saves]'), [2, 1])
        self.page.reload()
        self.assertEqual(self.page.evaluate('() => window.cells'),
                         {'A18': 0, 'B18': '文本', 'A19': 2, 'B19': False})

    def test_batch_reads_saved_regions_using_one_connection(self) -> None:
        prepared = self.mappings()
        self.module.write_to_wps(self.page.url, prepared, lambda _: None, browser_mode="cdp")
        self.page.reload()
        requests = [(self.page.url, item.target_sheet, item.target_range, item.rows, item.cols)
                    for item in prepared]
        with mock.patch.object(self.module, "open_browser_context", return_value=(self.browser, self.context, False)) as opened:
            actual = self.module.read_online_ranges(requests, "cdp", "", lambda _: None)
        opened.assert_called_once()
        self.assertEqual(actual, [item.values for item in prepared])
        self.assertEqual(self.page.evaluate("() => window.writes"), 0)

    def test_ready_probe_rejects_api_replaced_while_ready_is_awaited(self) -> None:
        self.page.evaluate("""() => {
          window.testApp.Ready = {then(resolve) {
            window.WPSOpenApi = undefined;
            resolve(true);
          }};
        }""")
        result = self.module.wait_for_wps_ready(self.page, lambda _: None, 1)
        self.assertFalse(result["ready"])

    def test_resolved_document_promise_does_not_hide_application_failure(self) -> None:
        self.page.evaluate("""() => {
          window.WPSOpenApi.EtApplication = () => { throw new Error('app unavailable'); };
          window.WPSOpenApi.documentReadyPromise = Promise.resolve(true);
        }""")
        result = self.module.wait_for_wps_ready(self.page, lambda _: None, 1)
        self.assertFalse(result["ready"])

    def test_missing_save_api_never_assigns_a_cell(self) -> None:
        self.page.evaluate("() => { delete window.WPSOpenApi.save; }")
        with self.assertRaisesRegex(RuntimeError, "表格保存功能尚未就绪"):
            self.module.write_to_wps(self.page.url, self.mappings(), lambda _: None, browser_mode="cdp")
        self.assertEqual(self.page.evaluate("() => [window.writes, window.saves]"), [0, 0])


class WpsOverwriteConfigTests(unittest.TestCase):
    def test_service_overwrites_even_with_legacy_skip_option(self):
        import json
        from types import SimpleNamespace
        from toolbox.workflows import execute_wps
        from modules.upload.wps_writer import wps_operations as module

        item = SimpleNamespace(index=1, kdocs_url='https://example.invalid/doc',
                               target_sheet='目标', target_range='A1', rows=1, cols=1, values=[[9]])
        config = {'overwrite': False, 'configs': [
            {'kdocs_url': item.kdocs_url, 'regions': [
                {'target_sheet': item.target_sheet, 'target_start': 'A1', 'target_end': 'A1'},
            ]},
        ]}
        result = {'saved': True, 'results': [{'index': 1, 'value': 9}]}
        with (mock.patch.object(module, 'prepare_mappings', return_value=[item]),
              mock.patch.object(module, 'write_to_wps', return_value=result) as write):
            execute_wps('run',
                        {'config': json.dumps(config), 'selected_indexes': '1'}, lambda _: None)
            self.assertIs(write.call_args.kwargs['overwrite'], True)
            result['results'][0]['value'] = 99
            with self.assertRaisesRegex(RuntimeError, '回读不一致'):
                execute_wps('run',
                            {'config': json.dumps(config), 'selected_indexes': '1'}, lambda _: None)

    def test_legacy_option_cannot_disable_overwrite(self):
        from shared.wps.config import normalize_runtime_config, build_config_export, runtime_config_from_export_payload
        self.assertTrue(normalize_runtime_config({})['overwrite'])
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                config = {'overwrite': overwrite, 'configs': [{'name': 'test', 'regions': []}]}
                restored = runtime_config_from_export_payload(build_config_export(config))
                self.assertTrue(restored['overwrite'])
                self.assertTrue(runtime_config_from_export_payload(
                    {**build_config_export(config), 'overwrite': overwrite}
                )['overwrite'])


class WpsWriteConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.module = load_writer()
        self.item = self.module.PreparedMapping(1, 'https://example.invalid/1', 'source.xlsx',
                                                '来源', 'A1', '目标', 'A1', 'A1', 1, 1, [['']])
        self.log = mock.Mock()

    def run_writes(self, prepared, responses):
        with mock.patch.object(self.module, 'write_to_wps', side_effect=responses) as write:
            self.write = write
            return self.module.run_prepared_writes(prepared, self.log, browser_mode='cdp', cdp_url='')

    def test_rejects_failed_save_and_malformed_results(self):
        entry = {'index': 1, 'value': None}
        cases = (
            (False, [entry], '未确认保存'),
            ('true', [entry], '未确认保存'),
            (True, {}, '未返回区域'),
            (True, [], '缺少回读结果'),
            (True, [{'index': 1}], '缺少完整回读值'),
            (True, [dict(entry, value=[])], '缺少完整回读值'),
            (True, [dict(entry, value=[['', 'extra']])], '缺少完整回读值'),
            (True, [entry, entry], '回读结果重复'),
            (True, [entry, dict(entry, index=2)], '未知区域编号'),
            (True, [dict(entry, index=True)], '未知区域编号'),
        )
        for saved, results, reason in cases:
            with self.subTest(saved=saved, results=results):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.run_writes([self.item], [{'saved': saved, 'results': results}])
                self.write.assert_called_once()

    def test_blank_and_complete_row_and_column_readbacks_are_valid(self):
        row = replace(self.item, index=2, cols=2, values=[[1, '']])
        column = replace(self.item, index=3, rows=2, values=[[False], [0]])
        entries = [{'index': 3, 'value': [False, 0]}, {'index': 1, 'value': None},
                   {'index': 2, 'value': [1, None]}]
        self.assertEqual(self.run_writes([self.item, row, column], [{'saved': True, 'results': entries}]), [])
        entries[0]['value'] = [0, 0]
        with self.assertRaisesRegex(RuntimeError, '已确认 2/3.*第 3 个区域.*回读不一致'):
            self.run_writes([self.item, row, column], [{'saved': True, 'results': entries}])
        entries[1]['expected'] = [['other']]
        entries[1]['value'] = 'other'
        with self.assertRaisesRegex(RuntimeError, '第 1 个区域.*回读不一致'):
            self.run_writes([self.item], [{'saved': True, 'results': entries[1:2]}])

    def test_partial_completion_reports_verified_regions_and_stops_next_document(self):
        second = replace(self.item, index=2, kdocs_url='https://example.invalid/2')
        last_in_second = replace(second, index=3)
        third = replace(self.item, index=4, kdocs_url='https://example.invalid/3')
        verified_first = {'saved': True, 'results': [{'index': 1, 'value': None}]}
        partial_second = {'saved': True, 'results': [{'index': 2, 'value': None}]}
        with self.assertRaisesRegex(RuntimeError, '第 2 份目标表格.*已确认 2/4.*第 3 个区域.*缺少回读'):
            self.run_writes([self.item, second, last_in_second, third], [verified_first, partial_second])
        self.assertEqual([call.args[0] for call in self.write.call_args_list], [self.item.kdocs_url, second.kdocs_url])
        self.log.assert_any_call('第 1/3 份目标表格已保存，1 个区域回读核对一致。')


if __name__ == "__main__":
    unittest.main()
