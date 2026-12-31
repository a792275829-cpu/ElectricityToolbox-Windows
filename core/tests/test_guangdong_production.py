from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd
from openpyxl import load_workbook

PROJECT = Path(__file__).resolve().parents[2] / 'modules/analysis/guangdong_price'
TOOLBOX_TEST_TAGS = ()


class ProductionForecastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(PROJECT))

    @classmethod
    def tearDownClass(cls):
        if sys.path[0] == str(PROJECT):
            sys.path.pop(0)

    def sample(self):
        from gd_price_forecast.features import FORECAST_COLUMNS
        end = pd.Timestamp.now(tz='Asia/Shanghai').normalize().tz_localize(None)
        times = pd.date_range(end-pd.Timedelta(days=49), periods=50*96, freq='15min')
        frame = pd.DataFrame({'日期':times.normalize(), '时刻':times.strftime('%H:%M'),
                              '全省日前平均电价':300+20*np.sin(np.arange(len(times))/96)})
        for number, column in enumerate(FORECAST_COLUMNS):
            frame[column] = 10000.+number*100+np.arange(len(times))
        target = end+pd.Timedelta(days=1)
        snap = frame.iloc[-96:].copy(); snap['日期'] = target
        snap['全省日前平均电价'] = 999999.
        cutoff = pd.Timestamp.now(tz='Asia/Shanghai')-pd.Timedelta(minutes=1)
        receipt = dict(target_date=str(target.date()), cutoff=cutoff.isoformat(),
                       publications=[dict(field=c,published_at=(cutoff-pd.Timedelta(minutes=1)).isoformat())
                                     for c in FORECAST_COLUMNS])
        return frame, snap, receipt

    def run_forecast(self, frame, output, **kwargs):
        from train_d1_forecast import run_pipeline
        with mock.patch('train_d1_forecast.load_model_data',return_value=frame):
            return run_pipeline('unused.xlsx',output,
                configs=[dict(name='smoke',kind='hist_gradient_boosting',params=dict(max_iter=5))],
                **kwargs)

    def test_complete_snapshot_uses_supply_model_and_preserves_output_contract(self):
        frame, snap, receipt = self.sample()
        with tempfile.TemporaryDirectory() as folder:
            summary = self.run_forecast(frame,folder,future_snapshot=snap,snapshot_receipt=receipt)
            self.assertEqual('当日供需_12月',summary['strategy'])
            self.assertEqual(12,summary['training_months'])
            self.assertEqual(1.,summary['model_weight'])
            self.assertIsNone(summary['fallback_reason'])
            self.assertFalse(summary['historical_availability_verified'])
            self.assertEqual(receipt['cutoff'],summary['snapshot_cutoff'])
            book = load_workbook(Path(folder)/'D+1日前电价.xlsx',read_only=True,data_only=True)
            try:
                sheet = book.active
                self.assertEqual((97,3),(sheet.max_row,sheet.max_column))
                self.assertEqual(['日期','时刻','日前电价'],[c.value for c in sheet[1]])
                self.assertEqual(pd.Timestamp(receipt['target_date']),sheet['A2'].value)
                self.assertEqual('23:45',sheet['B97'].value)
                self.assertEqual('0.00',sheet['C2'].number_format)
                self.assertTrue(np.isfinite(sheet['C2'].value))
                self.assertLess(sheet['C2'].value,999999.)
            finally:
                book.close()

    def test_partial_snapshot_falls_back_without_training_on_missing_current_inputs(self):
        frame, snap, receipt = self.sample()
        snap.loc[snap.index[0],'日前统调负荷(MW)'] = np.nan
        with tempfile.TemporaryDirectory() as folder:
            summary = self.run_forecast(frame,folder,future_snapshot=snap,snapshot_receipt=receipt)
        self.assertEqual(3,summary['training_months'])
        self.assertEqual(.25,summary['model_weight'])
        self.assertIn('非有限值',summary['fallback_reason'])
        self.assertIn('[降级告警]',summary['fallback_warning'])
        self.assertIsNone(summary['snapshot_cutoff'])

    def test_operational_fetch_failure_falls_back(self):
        frame, _, _ = self.sample()
        for error in (TimeoutError('network timeout'), PermissionError('token expired')):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as folder, mock.patch(
                'train_d1_forecast.fetch_forecast_snapshot', side_effect=error
            ) as fetch:
                config = Path(folder) / 'configured.json'
                summary = self.run_forecast(frame, folder, config_path=config)
                fetch.assert_called_once()
                self.assertEqual(config, fetch.call_args.kwargs['config_path'])
                self.assertEqual(.25, summary['model_weight'])
                self.assertEqual(type(error).__name__, summary['snapshot_error_type'])
                self.assertTrue((Path(folder) / 'D+1日前电价.xlsx').is_file())

    def test_multiday_uses_published_then_lagged_model(self):
        frame, snap, receipt = self.sample()
        with tempfile.TemporaryDirectory() as folder:
            summary = self.run_forecast(frame, folder, forecast_days=3,
                                        future_snapshot=snap, snapshot_receipt=receipt)
            self.assertEqual(['published', 'lagged', 'lagged'], list(summary['forecast_modes'].values()))
            with (Path(folder) / 'D+1至D+3日前电价.xlsx').open('rb') as stream:
                book = load_workbook(stream, read_only=True, data_only=True)
                try:
                    self.assertEqual([f'D+{i}日前电价' for i in (1, 2, 3)], book.sheetnames)
                    for sheet in book:
                        rows = list(sheet.values)[1:]
                        self.assertEqual(96, len(rows))
                        self.assertTrue(all(np.isfinite(row[2]) for row in rows))
                finally:
                    book.close()

    def test_historical_only_never_calls_remote_api(self):
        frame, _, _ = self.sample()
        with tempfile.TemporaryDirectory() as folder, mock.patch('train_d1_forecast.fetch_forecast_snapshot') as fetch:
            summary = self.run_forecast(frame,folder,use_future_inputs=False)
            fetch.assert_not_called()
        self.assertEqual(.25,summary['model_weight'])

    def test_recursive_tail_matches_full_features_for_one_and_fifteen_days(self):
        from gd_price_forecast.data import TARGET
        from train_d1_forecast import _recursive_prediction, append_prediction_days, build_features

        frame, _, _ = self.sample()
        frame['日期'] += pd.Timestamp('2026-12-31') - frame['日期'].max()
        options = dict(exogenous_mode='lagged', holidays=True)

        def predict(_model, features):
            return (features['price_lag_1d'] * .3 + features['price_lag_14d'] * .2
                    + features['price_same_slot_mean_14d'] * .4
                    + features['price_same_slot_std_14d'] * .1).to_numpy()

        for backend in ('python', 'auto'):
            with mock.patch.dict('os.environ', TOOLBOX_FEATURE_BACKEND=backend, TOOLBOX_DOMAIN_BACKEND='rust'):
                for count in (1, 15):
                    with self.subTest(backend=backend, count=count):
                        input_frame = append_prediction_days(frame, count)
                        dates = list(pd.date_range('2027-01-01', periods=count))
                        features, _, identity = build_features(input_frame, **options)
                        working = input_frame.copy()
                        expected = []
                        for day in dates:
                            full, _, keys = build_features(working, **options)
                            rows = full.loc[keys['日期'].eq(day)]
                            blended = .25 * predict(None, rows) + .75 * rows['price_lag_1d'].to_numpy()
                            working.loc[working['日期'].eq(day), TARGET] = blended
                            expected.extend(blended)
                        with (mock.patch('train_d1_forecast.predict_model', side_effect=predict),
                              mock.patch('train_d1_forecast.build_features', wraps=build_features) as rebuild):
                            actual = _recursive_prediction(input_frame, None, .25, dates, options, (features, identity))
                        np.testing.assert_allclose(actual['预测日前电价'], expected, rtol=0, atol=1e-12)
                        self.assertEqual(rebuild.call_count, count - 1 if backend == 'python' else 0)
                        self.assertTrue(all(len(call.args[0]) <= 46 * 96 for call in rebuild.call_args_list))

    def test_snapshot_requires_publications_for_every_field_and_canonical_slots(self):
        from gd_price_forecast.future_inputs import validate_forecast_snapshot
        _, snap, receipt = self.sample()
        receipt['publications'].pop()
        with self.assertRaisesRegex(ValueError,'发布时间记录未齐全'):
            validate_forecast_snapshot(snap,receipt,receipt['target_date'])
        snap.loc[snap.index[0],'时刻'] = '00:07'
        with self.assertRaisesRegex(ValueError,'96个唯一时点'):
            validate_forecast_snapshot(snap,receipt,receipt['target_date'])

    def test_post_cutoff_publication_cannot_activate_supply_model(self):
        from gd_price_forecast.future_inputs import validate_forecast_snapshot
        _, snap, receipt = self.sample()
        receipt['publications'][0]['published_at'] = (pd.Timestamp(receipt['cutoff'])+pd.Timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError,'晚于快照截止时间'):
            validate_forecast_snapshot(snap,receipt,receipt['target_date'])

    def test_snapshot_captured_after_historical_target_day_is_rejected(self):
        from gd_price_forecast.future_inputs import validate_forecast_snapshot
        _, snap, receipt = self.sample()
        target = pd.Timestamp(receipt['target_date'])-pd.Timedelta(days=1)
        snap['日期'] = target
        receipt['target_date'] = str(target.date())
        with self.assertRaisesRegex(ValueError,'预测日开始之前'):
            validate_forecast_snapshot(snap,receipt,receipt['target_date'])


if __name__ == '__main__':
    unittest.main()
