import os
import math
import csv
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class _DummyBotaSerialSensor:
    def __init__(self, _port):
        pass

    def setup(self):
        return False

    def close(self):
        pass


class _DummyConfiguration:
    def __init__(self, *args, **kwargs):
        pass


class _DummyCalculator:
    def __init__(self, *args, **kwargs):
        pass

    def checksum(self, _data):
        return 0


class _DummyDataTransporter:
    def __init__(self, ip, port):
        self.ip = ip
        self.port = port


_bota_mod = types.ModuleType("bota_lite")
_bota_mod.BotaSerialSensor = _DummyBotaSerialSensor
sys.modules.setdefault("bota_lite", _bota_mod)

_mocap_pkg = types.ModuleType("MoCap")
_mocap_lumo_pkg = types.ModuleType("MoCap.LuMo")
_mocap_sdk_mod = types.ModuleType("MoCap.LuMo.LuMoSDKClient")
_mocap_sdk_mod.Init = lambda: None
_mocap_sdk_mod.Connnect = lambda _ip: None
_mocap_sdk_mod.ReceiveData = lambda _timeout: None
_mocap_sdk_mod.Close = lambda: None
sys.modules.setdefault("MoCap", _mocap_pkg)
sys.modules.setdefault("MoCap.LuMo", _mocap_lumo_pkg)
sys.modules.setdefault("MoCap.LuMo.LuMoSDKClient", _mocap_sdk_mod)

_crc_mod = types.ModuleType("crc")
_crc_mod.Calculator = _DummyCalculator
_crc_mod.Configuration = _DummyConfiguration
sys.modules.setdefault("crc", _crc_mod)

_data_transporter_mod = types.ModuleType("data_transporter")
_data_transporter_mod.DataTransporter = _DummyDataTransporter
sys.modules.setdefault("data_transporter", _data_transporter_mod)

from PyQt5.QtCore import QPoint, QSettings
from PyQt5.QtWidgets import QApplication, QLabel, QAbstractSpinBox, QScrollArea

from data_receiver import DataReceiver
from monitor_csv import read_monitor_csv, write_monitor_csv
from network_clock import ClockTransform
from timeline_controller import TimelineState
from ui.curve_expression import CurveExpressionParser
from ui.main_window import PlotWindow


def _series(var_name, values, section="Test"):
    return {
        var_name: {
            "timestamps": [1000.0 + 10.0 * i for i in range(len(values))],
            "values": list(values),
            "section": section,
            "unit": "",
        }
    }


def _task_descriptors():
    return [
        {
            "var_name": "Dataflow.armed",
            "section": "Dataflow/control",
            "category": "dataflow",
            "descriptor_kind": "dataflow_value",
            "display_name": "armed",
            "group_order": 0,
        },
        {
            "var_name": "MadgwickTask.latency_us",
            "section": "Task/5",
            "category": "task",
            "descriptor_kind": "task_latency",
            "task_id": 5,
            "task_order": 0,
            "owner": "MadgwickTask",
            "display_name": "latency_us",
            "hidden_control": True,
            "unit": "us",
        },
        {
            "var_name": "MadgwickTask.input.roll",
            "section": "Task/5",
            "category": "task",
            "descriptor_kind": "task_port",
            "task_id": 5,
            "task_order": 0,
            "direction": 0,
            "slot": 0,
            "owner": "MadgwickTask",
            "display_name": "roll",
            "unit": "deg",
        },
        {
            "var_name": "MadgwickTask.output.yaw",
            "section": "Task/5",
            "category": "task",
            "descriptor_kind": "task_port",
            "task_id": 5,
            "task_order": 0,
            "direction": 1,
            "slot": 0,
            "owner": "MadgwickTask",
            "display_name": "yaw",
            "unit": "deg",
        },
    ]


class PlotSourceSwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.original_start = DataReceiver.start
        DataReceiver.start = lambda _self: None
        self.window = PlotWindow(persist_layout=False)
        self.window.data_receiver.disconnect_nfv3 = lambda: None
        self.window.data_receiver.stop = lambda: None

    def tearDown(self):
        self.window.close()
        self.app.processEvents()
        DataReceiver.start = self.original_start

    def test_window_title_tracks_monitor_release(self):
        self.assertEqual(self.window.windowTitle(), "Monitor v3.5.1")

    def _wait_analysis(self):
        import time
        deadline=time.monotonic()+10
        while self.window.analysis_window._busy and time.monotonic()<deadline:
            self.app.processEvents();time.sleep(.01)
        self.assertFalse(self.window.analysis_window._busy)
        self.app.processEvents()

    def test_analysis_opens_on_current_replay_without_reopening_file(self):
        # A source loaded in memory remains the source even if no file exists.
        self.window._load_imported_series('/missing/current.csv',_series('Task.output.a',[1.,2.,3.]))
        self.window.open_analysis();analysis=self.window.analysis_window
        self.assertTrue(analysis.dataset_box.isHidden())
        self.assertTrue(analysis.load_button.isHidden())
        self.assertIn('current.csv',analysis.main_source_title.text())
        self.assertEqual(analysis.recording.channels['Task.output.a'].values.tolist(),[1.,2.,3.])
        analysis.run_quality();self._wait_analysis()
        self.assertEqual(analysis.quality_results['Task.output.a']['summary']['samples'],3)

    def test_analysis_follows_replay_switch_and_main_clear(self):
        self.window._load_imported_series('/missing/first.csv',_series('A',[1.,2.]))
        self.window.open_analysis();analysis=self.window.analysis_window
        analysis.run_quality();self._wait_analysis()
        self.window._load_imported_series('/missing/second.csv',_series('B',[4.,5.,6.]))
        self.app.processEvents();analysis._poll_source()
        self.assertIsNone(analysis.quality_results)
        self.assertEqual(set(analysis.recording.channels),{'B'})
        self.assertIn('second.csv',analysis.main_source_title.text())
        self.window.clear_data();analysis._poll_source()
        self.assertIsNone(analysis.recording)
        self.assertFalse(analysis.quality_button.isEnabled())

    def test_analysis_live_refresh_and_each_run_take_current_buffer(self):
        self.window._set_active_data_source(__import__('ui.curve_state',fromlist=['ActiveDataSource']).ActiveDataSource.live('127.0.0.1',28080))
        self.window.data_model.add_series(var='A',src='live:A',timestamps=[1000.,1010.],values=[1.,2.])
        self.window.open_analysis();analysis=self.window.analysis_window
        analysis.run_quality();self._wait_analysis()
        self.assertEqual(analysis.quality_results['A']['summary']['samples'],2)
        self.window.data_model.add_series(var='A',src='live:A',timestamps=[1000.,1010.,1020.],values=[1.,2.,3.])
        analysis._poll_source()
        self.assertIn('新数据',analysis.source_label.text())
        analysis.run_quality();self._wait_analysis()
        self.assertEqual(analysis.quality_results['A']['summary']['samples'],3)
        self.assertIn('实时数据',analysis.main_source_title.text())

    def test_analysis_invalid_import_rows_retained_without_affecting_plot(self):
        from monitor_csv import plottable_series
        original=_series('A',[1.,float('nan'),3.])
        plotted=plottable_series(original)
        self.window._load_imported_series('/missing/invalid.csv',plotted,analysis_series=original)
        self.assertEqual(len(self.window.data_model.get_raw_series('A')[2]),2)
        self.window.open_analysis();analysis=self.window.analysis_window
        self.assertEqual(len(analysis.recording.channels['A'].values),3)
        analysis.run_quality();self._wait_analysis()
        self.assertEqual(analysis.quality_results['A']['summary']['invalid_value'],1)

    def test_analysis_original_import_is_retained_after_file_changes(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            path=os.path.join(directory,'recording.csv')
            with open(path,'w') as f:
                f.write('#NFMonitorCSV,3\n#meta,time_unit,us\nA_time_us,A_value\n0,1\n10000,nan\n20000,3\n')
            with patch('ui.main_window.QFileDialog.getOpenFileName',return_value=(path,'')),patch('ui.main_window.QMessageBox.information'):
                self.window.import_csv()
            with open(path,'w') as f:f.write('different file contents')
            self.window.open_analysis();analysis=self.window.analysis_window
            self.assertEqual(analysis.recording.channels['A'].values[0],1.)
            self.assertTrue(math.isnan(analysis.recording.channels['A'].values[1]))

    def test_analysis_replay_to_live_does_not_restore_old_cached_capture(self):
        from ui.curve_state import ActiveDataSource
        self.window._load_imported_series('/missing/old.csv',_series('Old',[1.,2.]))
        self.window.open_analysis();analysis=self.window.analysis_window
        self.window.data_model.clear()
        self.window._set_active_data_source(ActiveDataSource.live('127.0.0.1',28080))
        self.window.data_model.add_series(var='New',src='live:New',timestamps=[5000.,5010.],values=[9.,10.])
        analysis._poll_source()
        self.assertEqual(set(analysis.recording.channels),{'New'})
        self.assertIsNone(self.window._analysis_imported_series)

    def test_window_minimum_width_fits_wide_desktop_viewport(self):
        self.assertLessEqual(self.window.minimumSizeHint().width(), 1600)

    def test_analysis_dynamics_comparisons_include_transformed_main_expressions(self):
        from ui.curve_expression import CurveExpressionParser
        series=_series('A',[1.,2.,3.])
        self.window._load_imported_series('/missing/fit.csv',series)
        self.window.create_derived_curve('calc','[A] * 2',CurveExpressionParser('[A] * 2').parse())
        self.window.curve_transforms['A']={'phase_ms':10.,'scale':3.,'offset':5.}
        self.window._invalidate_curve_render_state()
        recording=self.window._analysis_recording()
        references=self.window._analysis_comparison_curves(recording)
        self.assertEqual(recording.channels['A'].values.tolist(),[1.,2.,3.])
        self.assertEqual(references['A'].values.tolist(),[8.,11.,14.])
        self.assertAlmostEqual(references['A'].time[0]-recording.channels['A'].time[0],.01)
        self.assertEqual(references['calc'].values.tolist(),[16.,22.,28.])
        self.assertEqual(references['calc'].metadata['expression'],'[A] * 2')
        self.window.open_analysis()
        self.assertIn('calc',self.window.analysis_window.dynamics_page.references)

    def test_auto_x_off_refreshes_new_source_revisions(self):
        self.window.plot_state = self.window.plot_state.RUNNING
        self.window.auto_scroll_enabled = False
        visible_name = next(iter(self.window.curves))
        for name, curve in self.window.curves.items():
            curve.setVisible(name == visible_name)
        self.window._curve_render_signatures[visible_name] = ("old",)

        calls = []
        original = self.window._curve_plot_data
        self.window._curve_plot_data = lambda name: (
            calls.append(name) or ([1000.0, 1020.0], [1.0, 2.0])
        )
        try:
            self.window.update_plot()
        finally:
            self.window._curve_plot_data = original

        self.assertEqual(calls, [visible_name])
        self.assertEqual(self.window.curves[visible_name].xData.tolist(), [1000.0, 1020.0])

    def test_auto_x_on_skips_curves_without_new_source_revision(self):
        self.window.plot_state = self.window.plot_state.RUNNING
        self.window.auto_scroll_enabled = True
        for name, curve in self.window.curves.items():
            if curve.isVisible():
                self.window._curve_render_signatures[name] = (
                    self.window._curve_revision_signature(name)
                )
        original = self.window._curve_plot_data
        self.window._curve_plot_data = lambda _name: self.fail(
            "Unchanged curves must not be queried again"
        )
        try:
            self.window.update_plot()
        finally:
            self.window._curve_plot_data = original

    def test_auto_x_off_uses_current_view_box_range(self):
        self.window.reception_start_time = 0.0
        self.window.window_now = 10000.0
        self.window.auto_scroll_enabled = False
        self.window.plot_widget.setXRange(2000.0, 3000.0, padding=0)

        start, end = self.window._clip_window_range()

        self.assertAlmostEqual(start, 2000.0)
        self.assertAlmostEqual(end, 3000.0)

    def test_derived_curve_queries_only_viewport_and_context(self):
        timestamps = [float(index * 10) for index in range(10001)]
        values = [float(index) for index in range(10001)]
        self.window.data_model.add_series("F_X", "test", timestamps, values)
        ast = CurveExpressionParser("smooth([F_X], 100)").parse()
        self.window.create_derived_curve("smooth_test", "smooth([F_X], 100)", ast)
        self.window.reception_start_time = 0.0
        self.window.window_now = 100000.0
        self.window.auto_scroll_enabled = False
        self.window.plot_widget.setXRange(90000.0, 91000.0, padding=0)
        self.window._invalidate_curve_render_state()

        calls = []
        original = self.window.data_model.get_series_between

        def recording_query(var_name, start_ms, end_ms, **kwargs):
            calls.append((var_name, start_ms, end_ms, kwargs))
            return original(var_name, start_ms, end_ms, **kwargs)

        self.window.data_model.get_series_between = recording_query
        try:
            self.window._curve_plot_data("smooth_test")
            self.window._curve_plot_data("smooth_test")
        finally:
            self.window.data_model.get_series_between = original

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "F_X")
        self.assertGreaterEqual(calls[0][1], 89800.0)
        self.assertLessEqual(calls[0][2], 91200.0)
        full_ts, _full_vs = self.window._curve_view_data["smooth_test"]
        self.assertTrue(full_ts)
        self.assertGreaterEqual(full_ts[0], 90000.0)
        self.assertLessEqual(full_ts[-1], 91000.0)
        expected_ts, expected_vs = self.window._smooth_curve_data(
            timestamps,
            values,
            100.0,
        )
        expected = [
            (timestamp, value)
            for timestamp, value in zip(expected_ts, expected_vs)
            if 90000.0 <= timestamp <= 91000.0
        ]
        actual = list(zip(*self.window._curve_view_data["smooth_test"]))
        self.assertEqual(actual, expected)
        raw_ts, raw_vs = self.window._curve_source_data("F_X")
        self.assertEqual(len(raw_ts), 10001)
        self.assertEqual(len(raw_vs), 10001)

    def test_unwrap_uses_same_turn_count_when_replay_viewport_moves(self):
        continuous = [170.0 + index * 20.0 for index in range(100)]
        wrapped = [(value + 180.0) % 360.0 - 180.0 for value in continuous]
        self.window._load_imported_series("/tmp/yaw.csv", _series("yaw", wrapped))
        expression = "unwrap([yaw])"
        self.window.create_derived_curve("yaw_continuous", expression, CurveExpressionParser(expression).parse())
        for start, end in ((1200.0, 1300.0), (1700.0, 1800.0), (1000.0, 1100.0)):
            self.window.plot_widget.setXRange(start, end, padding=0)
            self.window._curve_plot_data("yaw_continuous")
            ts, vs = self.window._curve_view_data["yaw_continuous"]
            self.assertEqual(vs, [continuous[int(round((timestamp - 1000.0) / 10.0))] for timestamp in ts])
            self.assertTrue(ts)
        self.assertEqual(self.window.data_model.get_raw_series("yaw")[2], wrapped)

    def test_unwrap_live_appends_only_new_source_samples(self):
        self.window.data_model.add_series("F_X", "yaw", [0.0, 10.0], [170.0, -170.0])
        expression = "unwrap([F_X])"
        self.window.create_derived_curve("yaw_continuous", expression, CurveExpressionParser(expression).parse())
        calls = []
        original = self.window.data_model.get_series_chunk
        def recording_chunk(name, start_index=0, **kwargs):
            calls.append(start_index)
            return original(name, start_index, **kwargs)
        self.window.data_model.get_series_chunk = recording_chunk
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[1], [170.0, 190.0])
        self.window._curve_full_transformed_data("yaw_continuous", range_start=5.0, range_end=10.0)
        self.window.data_model.add_data("yaw", 20.0, 20.0, {"F_X": -160.0})
        self.window._invalidate_curve_render_state()
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[1], [170.0, 190.0, 200.0])
        self.assertEqual(calls, [0, 2])

    def test_unwrap_rebuilds_when_alignment_transform_or_source_changes(self):
        self.window.data_model.add_series("F_X", "yaw", [0.0, 10.0], [170.0, -170.0])
        expression = "unwrap([F_X])"
        self.window.create_derived_curve("yaw_continuous", expression, CurveExpressionParser(expression).parse())
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous"), ([0.0, 10.0], [170.0, 190.0]))
        self.window.curve_transforms["F_X"] = {"phase_ms": 0.0, "scale": -1.0, "offset": 0.0}
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[1], [-170.0, -190.0])
        self.window.data_model.set_clock_transform("yaw", ClockTransform(target_anchor_us=1_000_000, usable=True))
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[0], [1000.0, 1010.0])
        self.window.data_model.add_series("F_X", "yaw", [100.0], [-10.0])
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous"), ([100.0], [10.0]))
        self.window._load_imported_series("/tmp/replacement.csv", _series("F_X", [20.0, 30.0]))
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[1], [-20.0, -30.0])

    def test_unwrap_resets_at_clock_session_boundary(self):
        self.window.data_model.add_raw_series(
            "F_X", "yaw", [0.0, 10.0, 20.0, 30.0], [1, 1, 2, 2], [170.0, -170.0, -160.0, 170.0],
            clock_src="clock", reconstructed_timestamps=[0.0, 10.0, 20.0, 30.0],
        )
        expression = "unwrap([F_X])"
        self.window.create_derived_curve("yaw_continuous", expression, CurveExpressionParser(expression).parse())
        self.assertEqual(self.window._curve_full_transformed_data("yaw_continuous")[1], [170.0, 190.0, -160.0, -190.0])

    def test_unwrap_supports_period_composition_and_rejects_invalid_period(self):
        self.window._load_imported_series("/tmp/yaw.csv", _series("yaw", [170.0, 179.0, -179.0, -170.0]))
        for expression, expected in (
            ("unwrap([yaw], 360)", [170.0, 179.0, 181.0, 190.0]),
            ("unwrap(-[yaw])", [-170.0, -179.0, -181.0, -190.0]),
            ("d(unwrap([yaw]))", [900.0, 200.0, 900.0]),
            ("unwrap([yaw], 0)", []),
            ("unwrap([yaw], [yaw])", []),
        ):
            with self.subTest(expression=expression):
                value = self.window._eval_curve_expr(CurveExpressionParser(expression).parse(), ())
                self.assertEqual(value["vs"], expected)

    def test_windowed_derivatives_match_full_history_results(self):
        timestamps = [float(index * 10) for index in range(2001)]
        values = [math.sin(index * 0.02) for index in range(2001)]
        self.window.data_model.add_series("F_X", "test", timestamps, values)
        self.window.reception_start_time = 0.0
        self.window.window_now = 20000.0
        self.window.auto_scroll_enabled = False
        self.window.plot_widget.setXRange(8000.0, 10000.0, padding=0)

        cases = [
            (
                "d_test",
                "d([F_X])",
                lambda: self.window._differentiate_curve_data(timestamps, values),
            ),
            (
                "sg_test",
                "sg([F_X], 150, 3, 1)",
                lambda: self.window._savgol_curve_data(timestamps, values, 150, 3, 1),
            ),
            (
                "tau_test",
                "joint_tau([F_X], 150, 3, 1, 0.1, 0.2, 0.01)",
                lambda: self.window._joint_tau_curve_data(
                    timestamps,
                    values,
                    150,
                    3,
                    1,
                    0.1,
                    0.2,
                    0.01,
                ),
            ),
        ]

        for name, expression, full_evaluator in cases:
            ast = CurveExpressionParser(expression).parse()
            self.window.create_derived_curve(name, expression, ast)
            self.window._curve_plot_data(name)
            actual_ts, actual_vs = self.window._curve_view_data[name]
            expected_ts, expected_vs = full_evaluator()
            expected = [
                (timestamp, value)
                for timestamp, value in zip(expected_ts, expected_vs)
                if 8000.0 <= timestamp <= 10000.0
            ]
            self.assertEqual(actual_ts, [item[0] for item in expected])
            self.assertEqual(len(actual_vs), len(expected))
            for actual, (_timestamp, expected_value) in zip(actual_vs, expected):
                self.assertAlmostEqual(actual, expected_value, places=9)

    def test_replay_switch_preserves_workspace_and_auto_recovers_derived(self):
        self.window._load_imported_series("/tmp/first.csv", _series("a", [1.0, 2.0]))
        ast = CurveExpressionParser("[a] * 2").parse()
        self.window.create_derived_curve("twice", "[a] * 2", ast)
        self.window.curve_transforms["a"] = {"phase_ms": 25.0, "scale": 3.0, "offset": 4.0}
        self.window.set_curve_visibility("a", True)
        self.window.set_curve_color("a", (12, 34, 56))
        original_spec = self.window.curve_specs["twice"]

        self.window._load_imported_series("/tmp/second.csv", _series("a", [3.0, 4.0]))

        self.assertIs(self.window.curve_specs["twice"], original_spec)
        self.assertEqual(self.window.curve_transforms["a"]["phase_ms"], 25.0)
        self.assertEqual(self.window.colors["a"], (12, 34, 56))
        self.assertTrue(self.window.curves["a"].isVisible())
        self.assertTrue(self.window.derived_health["twice"].valid)
        self.assertEqual(self.window.active_source_label.text(), "Source: Replay second.csv")

        self.window._load_imported_series("/tmp/missing.csv", _series("b", [5.0, 6.0]))

        self.assertIn("twice", self.window.curve_specs)
        self.assertEqual(self.window.derived_health["twice"].missing_refs, ("a",))
        self.assertFalse(self.window.var_controls["twice"].health_indicator.isHidden())
        x_data = self.window.curves["twice"].xData
        self.assertEqual(0 if x_data is None else x_data.size, 0)

        self.window._load_imported_series("/tmp/restored.csv", _series("a", [7.0, 8.0]))

        self.assertTrue(self.window.derived_health["twice"].valid)
        self.assertTrue(self.window.var_controls["twice"].health_indicator.isHidden())
        self.assertEqual(self.window.curve_transforms["a"]["phase_ms"], 25.0)
        self.assertEqual(self.window.colors["a"], (12, 34, 56))
        self.assertTrue(self.window.curves["a"].isVisible())

    def test_imported_replay_starts_paused_at_first_sample(self):
        self.window._load_imported_series(
            "/tmp/replay.csv",
            _series("a", [1.0, 2.0, 3.0]),
        )

        self.assertEqual(self.window.timeline.state, TimelineState.PAUSED)
        self.assertEqual(self.window.timeline.playhead_ms, 1000.0)
        self.assertEqual(self.window.timeline.latest_ms, 1020.0)
        self.assertEqual(self.window.now_line.value(), 1000.0)
        self.assertEqual(self.window.toggle_reception_btn.text(), "Play")

        self.window.set_curve_visibility("a", True)
        self.assertEqual(self.window.curves["a"].xData.tolist(), [1000.0, 1010.0, 1020.0])

        self.window.now_line.setValue(1010.0)

        self.assertEqual(self.window.timeline.playhead_ms, 1010.0)

        self.window.timeline_bar.slider.setValue(750000)

        self.assertEqual(self.window.timeline.playhead_ms, 1015.0)

    def test_partial_clock_replay_keeps_raw_samples_and_uses_only_aligned_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "partial-clock.csv")
            raw_timestamps = [215829.057, 215838.705, 215848.831, 215860.791]
            sessions = [1, 2, 2, 3]
            values = [1.0, 2.0, 3.0, 4.0]
            write_monitor_csv(
                path,
                [{
                    "name": "RlPolicyTask.output.amp_l",
                    "raw_timestamps": raw_timestamps,
                    "sessions": sessions,
                    "values": values,
                    "clock_domain": "neuroflap",
                }],
                clock_data={
                    "active_mode": "calibrated",
                    "monitor_clock": "monotonic_raw",
                    "models": [{
                        "domain": "neuroflap",
                        "session": 2,
                        "mode": "calibrated",
                        "host_clock": "monotonic_raw",
                        "source_anchor_us": 215_838_705,
                        "target_anchor_unix_us": 1_794_923_467_265_781,
                        "drift_ppm": 0.0,
                    }],
                },
            )
            document = read_monitor_csv(path)
            self.window._load_imported_series(
                path, document.series, document.metadata, document.clock_models,
            )

            self.assertEqual(self.window.replay_unmapped_sample_count, 2)
            self.assertIn("2 samples unaligned", self.window.active_source_label.text())
            self.assertEqual(self.window.timeline.state, TimelineState.PAUSED)
            self.assertAlmostEqual(self.window.timeline.start_ms, 1_794_923_467_265.781)
            self.assertAlmostEqual(
                self.window.timeline.latest_ms - self.window.timeline.start_ms,
                10.126, places=3,
            )
            x_min, x_max = self.window.plot_widget.viewRange()[0]
            self.assertLess(x_max - x_min, 20.0)
            self.window.set_curve_visibility("RlPolicyTask.output.amp_l", True)
            self.assertEqual(
                self.window.curves["RlPolicyTask.output.amp_l"].yData.tolist(), [2.0, 3.0]
            )
            raw = self.window.data_model.get_raw_series("RlPolicyTask.output.amp_l")
            self.assertEqual(raw[:3], (raw_timestamps, sessions, values))

            exported_path = os.path.join(directory, "exported.csv")
            self.window._write_monitor_csv(exported_path)
            exported = read_monitor_csv(exported_path).series["RlPolicyTask.output.amp_l"]
            for field, expected in (
                ("raw_timestamps", raw_timestamps), ("sessions", sessions), ("values", values),
            ):
                self.assertEqual(exported[field], expected)

    def test_replay_without_usable_model_has_empty_timeline_and_finite_viewport(self):
        self.window._load_imported_series("/tmp/previous.csv", _series("a", [1.0, 2.0]))
        for drift in (None, -1_000_000.0, math.inf):
            with self.subTest(drift=drift):
                models = () if drift is None else ({
                    "domain": "neuroflap", "session": 1, "mode": "realtime",
                    "source_anchor_us": 0, "target_anchor_unix_us": 1_790_000_000_000_000,
                    "drift_ppm": drift,
                },)
                self.window._load_imported_series(
                    "/tmp/no-clock.csv",
                    {"a": {
                        "timestamps": [math.nan, math.nan],
                        "raw_timestamps": [100.0, 110.0],
                        "sessions": [1, 1], "values": [1.0, 2.0],
                        "clock_domain": "neuroflap", "unmapped_sessions": (1,),
                    }},
                    clock_models=models,
                )
                self.assertFalse(self.window.timeline.has_range)
                self.assertEqual(self.window.timeline.state, TimelineState.EMPTY)
                self.assertEqual(self.window.data_model.get_time_bounds(), (None, None))
                self.assertEqual(self.window.data_model.get_series("a"), ([], []))
                self.assertEqual(self.window.replay_unmapped_sample_count, 2)
                self.assertTrue(all(math.isfinite(value) for value in self.window.plot_widget.viewRange()[0]))

    def test_device_relative_replay_preserves_raw_source_on_export(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "legacy.csv")
            samples = {
                "name": "a", "clock_domain": "neuroflap",
                "raw_timestamps": [100.0, 110.0], "sessions": [7, 7],
                "values": [8.0, 9.0],
            }
            write_monitor_csv(path, [samples])
            document = read_monitor_csv(path)
            self.assertTrue(self.window._load_imported_series(
                path, document.series, document.metadata, document.clock_models,
            ))
            self.assertIn("Device-relative time", self.window.active_source_label.text())
            self.assertEqual(self.window.timeline.state, TimelineState.PAUSED)
            self.assertEqual(self.window.data_model.get_time_bounds(), (100.0, 110.0))
            self.assertEqual(self.window.data_model.get_series("a"), ([100.0, 110.0], [8.0, 9.0]))
            channel = self.window._analysis_recording().channels["a"]
            self.assertEqual(channel.domain, "native:neuroflap")
            self.assertEqual(channel.time.tolist(), [0.1, 0.11])

            output = os.path.join(directory, "reexport.csv")
            self.window._write_monitor_csv(output)
            saved = read_monitor_csv(output).series["a"]
            for field in ("clock_domain", "raw_timestamps", "sessions", "values"):
                self.assertEqual(saved[field], samples[field])
            self.assertEqual(saved["unmapped_sessions"], (7,))

    def test_device_relative_replay_requires_one_clock_and_one_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "legacy.csv")
            samples = {
                "name": "a", "clock_domain": "neuroflap",
                "raw_timestamps": [100.0, 110.0], "sessions": [7, 7],
                "values": [8.0, 9.0],
            }
            for second in ({"sessions": [8, 8]}, {"clock_domain": "ft"}):
                with self.subTest(second=second):
                    write_monitor_csv(path, [samples, {**samples, **second, "name": "b"}])
                    document = read_monitor_csv(path)
                    self.assertFalse(self.window._load_imported_series(
                        path, document.series, document.metadata, document.clock_models,
                    ))
                    self.assertEqual(self.window.timeline.state, TimelineState.EMPTY)
                    self.assertEqual(self.window.replay_unmapped_sample_count, 4)

    def test_live_pause_keeps_receiving_bounds_without_moving_playhead(self):
        self.window.timeline.begin_live()
        self.window.data_model.add_series(
            "a",
            "source-a",
            [1000.0, 1010.0],
            [1.0, 2.0],
        )
        self.window.available_raw_variables = {"a"}
        self.window._refresh_timeline_bounds(force=True)
        self.window.timeline.pause()

        self.window.data_model.add_data(
            "source-a",
            1020.0,
            1020.0,
            {"a": 3.0},
        )
        self.window._refresh_timeline_bounds(force=True)

        self.assertEqual(self.window.timeline.playhead_ms, 1010.0)
        self.assertEqual(self.window.timeline.latest_ms, 1020.0)
        self.assertEqual(self.window.timeline.state, TimelineState.PAUSED)
        self.assertEqual(self.window.toggle_reception_btn.text(), "Resume")
        self.assertEqual(self.window.timeline_bar.live_button.text(), "Live")

        self.window.toggle_reception()

        self.assertEqual(self.window.timeline.state, TimelineState.FOLLOW_LIVE)
        self.assertEqual(self.window.timeline.playhead_ms, 1020.0)

    def test_live_and_pause_use_the_selected_clock_model(self):
        self.window.timeline.begin_live()
        self.window.data_model.add_data(
            "source-a",
            2100.0,
            1000.0,
            {"a": 1.0},
            offset_src="clock",
            offset_timestamp=1000.0,
        )
        self.window.data_model.set_clock_transform(
            "clock",
            ClockTransform(
                source_anchor_us=1_000_000,
                target_anchor_us=3_000_000,
                uncertainty_us=100,
                usable=True,
                revision=1,
            ),
        )
        self.window.available_raw_variables = {"a"}
        self.window._refresh_timeline_bounds(force=True)

        self.assertEqual(self.window._curve_source_data("a"), ([3000.0], [1.0]))

        self.window.timeline.pause()

        self.assertEqual(self.window._curve_source_data("a"), ([3000.0], [1.0]))

    def open_test_visualization(self):
        # Opening this window immediately persists its automatic signal bindings.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = QSettings(os.path.join(directory.name, "flight.ini"), QSettings.IniFormat)
        with patch("ui.flight_visualization_window.QSettings", return_value=settings):
            self.window.open_flight_visualization()
        visualization = self.window.flight_visualization_window
        visualization.timer.stop()
        return visualization

    def test_main_and_flight_windows_share_playhead(self):
        self.window._load_imported_series(
            "/tmp/replay.csv",
            _series("MadgwickTask.output.roll", [1.0, 2.0, 3.0]),
        )
        visualization = self.open_test_visualization()

        self.window.timeline.seek(1010.0)

        self.assertIs(visualization.timeline, self.window.timeline)
        self.assertEqual(self.window.now_line.value(), 1010.0)
        self.assertEqual(visualization.timeline.playhead_ms, 1010.0)
        self.assertEqual(
            self.window.timeline_bar.slider.value(),
            visualization.timeline_bar.slider.value(),
        )
        visualization.close()

    def test_replay_changes_to_live_only_after_requested_schema_activation(self):
        self.window._load_imported_series("/tmp/replay.csv", _series("a", [1.0]))
        descriptors = [{"var_name": "a", "section": "Test"}]

        self.assertFalse(
            self.window.activate_live_dataflow_export_descriptors(descriptors, "192.168.4.1", 28080)
        )
        self.assertEqual(self.window.active_data_source.kind, "replay")

        self.window._live_activation_requested = True
        self.assertTrue(
            self.window.activate_live_dataflow_export_descriptors(descriptors, "192.168.4.1", 28080)
        )
        self.assertEqual(self.window.active_data_source.kind, "live")
        self.assertEqual(self.window.active_source_label.text(), "Source: Live 192.168.4.1:28080")

        self.assertTrue(
            self.window.activate_live_dataflow_export_descriptors(descriptors, "192.168.4.1", 28080)
        )

    def test_initial_live_activation_also_requires_explicit_connect(self):
        descriptors = [{"var_name": "a", "section": "Test"}]

        self.assertFalse(
            self.window.activate_live_dataflow_export_descriptors(descriptors, "192.168.4.1", 28080)
        )
        self.assertEqual(self.window.active_data_source.kind, "none")

    def test_live_reconnect_clears_previous_task_catalogue_preserves_workspace(self):
        self.window._live_activation_requested=True
        self.window.activate_live_dataflow_export_descriptors(_task_descriptors(),'10.88.2.100',28080)
        ast=CurveExpressionParser('[MadgwickTask.output.yaw] * 2').parse()
        self.window.create_derived_curve('my_yaw','[MadgwickTask.output.yaw] * 2',ast)
        self.window.nf_ip_input.setText('10.88.2.105')
        self.window.data_receiver.connect_nfv3=lambda *_:None
        self.window.connect_nfv3()
        self.assertNotIn('Task/5',self.window.dataflow_export_sections)
        self.assertNotIn('MadgwickTask.output.yaw',self.window.available_raw_variables)
        self.assertIn('my_yaw',self.window.curve_specs)
        self.assertFalse(self.window.derived_health['my_yaw'].valid)
        self.window.activate_live_dataflow_export_descriptors([{'var_name':'New.output.x','section':'New'}],'10.88.2.105',28080)
        self.assertIn('New.output.x',self.window.curves)
        self.assertNotIn('MadgwickTask.output.yaw',self.window.curves)

    def test_connecting_does_not_clear_replay_before_new_schema_arrives(self):
        self.window._load_imported_series('/missing/replay.csv',_series('A',[1.,2.]))
        self.window.begin_live_schema_sync()
        self.assertEqual(self.window.active_data_source.kind,'replay')
        self.assertIn('A',self.window.curves)

    def test_connection_and_status_controls_use_separate_rows(self):
        connection_widgets = [
            self.window.nfv3_ctrl_layout.itemAt(index).widget()
            for index in range(self.window.nfv3_ctrl_layout.count())
        ]
        status_widgets = [
            self.window.nfv3_status_layout.itemAt(index).widget()
            for index in range(self.window.nfv3_status_layout.count())
        ]

        self.assertIn(self.window.nf_status_label, connection_widgets)
        self.assertIs(connection_widgets[-1], self.window.reset_section_layout_btn)
        self.assertNotIn(self.window.active_source_label, connection_widgets)

        self.assertIn(self.window.active_source_label, status_widgets)
        self.assertIn(self.window.nf_clock_label, status_widgets)
        self.assertIn(self.window.nf_snapshot_contention_label, status_widgets)
        self.assertIn(self.window.nf_clock_settings_btn, status_widgets)
        self.assertNotIn(
            "ESP32 Dataflow Export (Dynamic):",
            [label.text() for label in self.window.findChildren(QLabel)],
        )

    def test_time_alignment_dialog_contains_offset_plot(self):
        self.window._show_clock_settings()

        self.assertEqual(
            self.window.clock_settings_dialog.windowTitle(), "Time Alignment"
        )
        self.assertIs(
            self.window.alignment_mode_combo.window(),
            self.window.clock_settings_dialog,
        )
        self.assertIs(
            self.window.clock_offset_plot.window(),
            self.window.clock_settings_dialog,
        )
        self.assertTrue(self.window.clock_settings_dialog.isVisible())

    def test_time_alignment_plot_shows_all_neuroflap_offsets(self):
        observations = self.window.data_receiver.clock_observations
        observations.add_neuroflap(1, 1, 1_000, 900, 910, 1_020)
        observations.add_neuroflap(1, 2, 2_000, 1_895, 1_905, 2_030)

        self.window._show_clock_settings()

        plot = self.window.clock_offset_plot
        self.assertEqual(len(plot.observed_curve.xData), 2)
        self.assertEqual(len(plot.lower_curve.xData), 2)
        self.assertEqual(len(plot.upper_curve.xData), 2)
        self.assertIn("2 observations", plot.summary_label.text())

    def test_clock_alignment_status_is_compact_and_has_detailed_tooltip(self):
        self.window.data_receiver.get_nfv3_status = lambda: {
            "state": "connected",
            "local_ip": "192.168.4.2",
            "clock": {
                "state": "Locked",
                "uncertainty_us": 180.0,
                "drift_ppb": 72_400.0,
                "drift_uncertainty_ppb": 350.0,
                "sample_count": 400,
                "representative_count": 10,
                "sample_span_us": 20_000_000.0,
                "representative_span_us": 18_000_000.0,
                "rejected_count": 0,
                "minimum_rtt_us": 900.0,
            },
        }

        self.window.update_nfv3_status()

        self.assertEqual(
            self.window.nf_clock_label.text(),
            "Sync: Realtime offset +/-0.18 ms",
        )
        self.assertIn("minimum RTT: 900.0 us", self.window.nf_clock_label.toolTip())

    def test_clock_candidate_status_shows_diagnostic_not_applied_drift(self):
        self.window.data_receiver.get_nfv3_status = lambda: {
            "state": "connected",
            "clock": {
                "state": "Provisional",
                "offset_state": "Usable",
                "drift_state": "Candidate",
                "uncertainty_us": 300.0,
                "drift_ppb": 0.0,
                "candidate_drift_ppb": 81_500.0,
                "sample_count": 70,
                "representative_count": 35,
                "representative_span_us": 69_000_000.0,
            },
        }

        self.window.update_nfv3_status()

        self.assertEqual(
            self.window.nf_clock_label.text(),
            "Sync: Realtime offset +/-0.30 ms",
        )
        tooltip = self.window.nf_clock_label.toolTip()
        self.assertIn("applied drift: +0.000 ppm", tooltip)
        self.assertIn("selected candidate: +81.500 ppm", tooltip)

    def test_realtime_estimator_is_fixed_to_offset_only(self):
        estimator = self.window.data_receiver.nf_clock_estimator

        self.assertFalse(estimator.switch_strategy("v3"))
        self.assertEqual(estimator.transform.drift_ppb, 0.0)

    def test_clock_acquiring_status_exposes_transport_progress(self):
        self.window.data_receiver.get_nfv3_status = lambda: {
            "state": "connected",
            "clock": {
                "state": "Acquiring",
                "sample_count": 0,
                "representative_count": 0,
                "lock_required_representatives": 8,
                "blocker": "no clock response from 192.168.0.119:28081",
                "transport": {
                    "active": True,
                    "service_thread_alive": True,
                    "socket_ready": True,
                    "service_error_count": 2,
                    "service_last_error": "diagnostic service stopped: socket failed",
                    "local_ip": "192.168.0.2",
                    "local_port": 41234,
                    "target_ip": "192.168.0.119",
                    "target_port": 28081,
                    "requests_due": 42,
                    "requests_sent": 42,
                    "request_send_failures": 0,
                    "responses_seen": 0,
                    "responses_matched": 0,
                    "outstanding": 42,
                    "samples_accepted": 0,
                    "samples_rejected": 0,
                    "last_send_age_ms": 25.0,
                    "last_response_age_ms": None,
                },
            },
        }

        self.window.update_nfv3_status()

        self.assertEqual(
            self.window.nf_clock_label.text(),
            "Sync: Acquiring | TX 42 RX 0",
        )
        tooltip = self.window.nf_clock_label.toolTip()
        self.assertIn(
            "blocked by: no clock response from 192.168.0.119:28081",
            tooltip,
        )
        self.assertIn("requests: due 42, sent 42, failed 0", tooltip)
        self.assertIn("target: 192.168.0.119:28081", tooltip)
        self.assertIn("service errors: 2", tooltip)
        self.assertIn("last service error: diagnostic service stopped: socket failed", tooltip)

    def test_dynamic_layout_orders_categories_and_groups_task_ports(self):
        ast = CurveExpressionParser("1").parse()
        self.window.create_derived_curve("calc", "1", ast)
        self.window.register_dataflow_export_descriptors(_task_descriptors())

        self.assertEqual(
            self.window.dataflow_export_section_order,
            ["Derived", "Dataflow/control", "Task/5"],
        )
        self.assertEqual(
            self.window.dataflow_export_sections["Derived"]["box"].property("sectionKind"),
            "derived",
        )
        self.assertEqual(
            self.window.dataflow_export_sections["Dataflow/control"]["box"].property("sectionKind"),
            "dataflow",
        )
        self.assertNotIn("MadgwickTask.latency_us", self.window.var_controls)
        self.assertFalse(self.window.curves["MadgwickTask.latency_us"].isVisible())
        self.assertEqual(self.window.var_controls["MadgwickTask.input.roll"].label.text(), "roll")
        self.assertEqual(self.window.var_controls["MadgwickTask.output.yaw"].label.text(), "yaw")

        group = self.window.task_variable_groups[5]
        self.assertIs(
            group.input_layout.itemAt(0).widget(),
            self.window.var_controls["MadgwickTask.input.roll"],
        )
        self.assertIs(
            group.output_layout.itemAt(0).widget(),
            self.window.var_controls["MadgwickTask.output.yaw"],
        )

    def test_task_groups_sort_business_then_device_then_system(self):
        descriptors = []
        for task_id, name, category in (
            (0x1001, "SystemTask", "system"),
            (0x3001, "DeviceTask", "device"),
            (0x2001, "BusinessTask", "business"),
        ):
            descriptors.append({
                "var_name": f"{name}.latency_us",
                "section": f"Task/{task_id}",
                "category": category,
                "descriptor_kind": "task_latency",
                "task_id": task_id,
                "task_order": 0,
                "owner": name,
                "display_name": "latency_us",
                "hidden_control": True,
                "unit": "us",
            })

        self.window.register_dataflow_export_descriptors(descriptors)

        self.assertEqual(
            self.window.dataflow_export_section_order,
            ["Task/8193", "Task/12289", "Task/4097"],
        )

    def test_custom_section_order_survives_schema_refresh_and_can_reset(self):
        descriptors = [_task_descriptors()[0]]
        for task_id, name, category in (
            (0x1001, "SystemTask", "system"),
            (0x3001, "DeviceTask", "device"),
            (0x2001, "BusinessTask", "business"),
        ):
            descriptors.append({
                "var_name": f"{name}.latency_us",
                "section": f"Task/{task_id}",
                "category": category,
                "descriptor_kind": "task_latency",
                "task_id": task_id,
                "owner": name,
                "display_name": "latency_us",
                "hidden_control": True,
                "unit": "us",
            })
        self.window.register_dataflow_export_descriptors(descriptors)

        custom = ["Task/4097", "Dataflow/control", "Task/8193", "Task/12289"]
        self.window._set_custom_section_order(custom)
        self.assertEqual(self.window.dataflow_export_section_order, custom)

        self.window.register_dataflow_export_descriptors(descriptors)
        self.assertEqual(self.window.dataflow_export_section_order, custom)

        self.window.reset_section_layout()
        self.assertEqual(
            self.window.dataflow_export_section_order,
            ["Dataflow/control", "Task/8193", "Task/12289", "Task/4097"],
        )

    def test_latency_selection_uses_header_and_keeps_theme_color_after_curve_change(self):
        self.window.register_dataflow_export_descriptors(_task_descriptors())
        group = self.window.task_variable_groups[5]

        self.window.update_task_latency(5, 86)
        self.assertEqual(group.latency_label.text(), "86 us")
        self.assertFalse(group.latency_label.font().bold())

        self.window.select_curve("MadgwickTask.latency_us")
        self.assertTrue(group.latency_label.font().bold())
        before = group.latency_label.styleSheet()
        self.window.set_curve_color("MadgwickTask.latency_us", (220, 10, 30))
        self.assertEqual(group.latency_label.styleSheet(), before)

        self.window._set_selected_curve_focus_active(False)
        self.assertFalse(group.latency_label.font().bold())

    def test_curve_outline_is_only_used_for_low_contrast_colors(self):
        self.window._load_imported_series("/tmp/contrast.csv", _series("a", [1.0, 2.0]))
        curve = self.window.curves["a"]

        self.window.set_curve_color("a", (5, 7, 9))
        self.assertIsNotNone(curve.opts["shadowPen"])

        self.window.set_curve_color("a", (255, 240, 0))
        self.assertIsNone(curve.opts["shadowPen"])

    def test_transform_inputs_use_compact_buttonless_spinboxes(self):
        self.assertEqual(
            self.window.selected_phase_spin.buttonSymbols(),
            QAbstractSpinBox.NoButtons,
        )
        self.assertEqual(
            self.window.selected_offset_spin.buttonSymbols(),
            QAbstractSpinBox.NoButtons,
        )
        self.assertEqual(
            self.window.selected_scale_spin.buttonSymbols(),
            QAbstractSpinBox.NoButtons,
        )

    def test_transform_inputs_trim_zeroes_and_accept_large_offsets(self):
        self.window.selected_offset_spin.setValue(0.0)
        self.window.selected_scale_spin.setValue(1.0)
        self.assertEqual(self.window.selected_offset_spin.text(), "0")
        self.assertEqual(self.window.selected_scale_spin.text(), "1")

        self.window.selected_offset_spin.setValue(-4294967295.0)
        self.window.selected_scale_spin.setValue(1.25)
        self.assertEqual(
            self.window.selected_offset_spin.value(),
            -4294967295.0,
        )
        self.assertEqual(self.window.selected_offset_spin.text(), "-4294967295")
        self.assertEqual(self.window.selected_scale_spin.text(), "1.25")

    def test_waveform_capture_uses_current_signal_registry(self):
        self.window.open_waveform_capture()
        capture = self.window.waveform_capture_window
        self.assertEqual(capture.signal_names, self.window.signal_variables)
        capture.close()

    def test_flight_visualization_uses_current_signal_registry(self):
        self.window.available_raw_variables.add("FlightTask.output.pos_x")
        visualization = self.open_test_visualization()
        visualization.refresh_variables(force=True)

        self.assertIs(visualization.data_model, self.window.data_model)
        self.assertGreaterEqual(
            visualization.binding_combos["position_x"].findData(
                "FlightTask.output.pos_x"
            ),
            0,
        )
        visualization.close()

    def test_csv_custom_group_can_bind_and_render_a_trajectory(self):
        names = (
            "Processed.UWB.pos_x_lowpass_zero",
            "Processed.UWB.pos_y_lowpass_zero",
            "Processed.Baro.height_lowpass_zero",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "trajectory.csv")
            with open(path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["#NFMonitorCSV", "3"])
                writer.writerow(["#meta", "time_unit", "us"])
                writer.writerow([
                    "#var_fields", "name", "category", "section", "unit",
                    "kind", "owner", "display_name",
                ])
                for index, name in enumerate(names):
                    writer.writerow([
                        "#var", name, "processed", "Processed/Trajectory", "m",
                        "processed_signal", "offline_tool", f"Axis {index}",
                    ])
                writer.writerow([
                    column
                    for name in names
                    for column in (name + "_time_us", name + "_value")
                ])
                for sample in range(3):
                    writer.writerow([
                        cell
                        for axis in range(3)
                        for cell in (sample * 10000, sample * (axis + 1))
                    ])
            document = read_monitor_csv(path)
            self.window._load_imported_series(path, document.series, document.metadata)

        visualization = self.open_test_visualization()
        for axis, name in zip("xyz", names):
            selector = visualization.binding_combos[f"position_{axis}"]
            selector.category_combo.setCurrentIndex(
                selector.category_combo.findData("processed")
            )
            selector.owner_combo.setCurrentIndex(
                selector.owner_combo.findData("Trajectory")
            )
            selector.signal_combo.setCurrentIndex(selector.signal_combo.findData(name))
            self.assertEqual(selector.category_combo.currentText(), "Processed")
            self.assertEqual(selector.owner_combo.currentText(), "Trajectory")
            self.assertEqual(selector.currentData(), name)
        self.window.timeline.seek(20.0)
        visualization.update_scene()

        self.assertEqual(visualization.canvas.sample.position, (2.0, 4.0, 6.0))
        self.assertEqual(len(visualization.canvas.trail), 3)
        for width, height in ((1180, 760), (1600, 1050)):
            visualization.resize(width, height)
            self.app.processEvents()
            viewport = visualization.findChild(QScrollArea).viewport()
            for selector in visualization.binding_combos.values():
                right = selector.signal_combo.mapTo(
                    viewport, QPoint(selector.signal_combo.width() - 1, 0)
                ).x()
                self.assertLess(right, viewport.width())
        visualization.close()

    def test_v3_export_round_trip_restores_task_port_and_latency_metadata(self):
        self.window.register_dataflow_export_descriptors(_task_descriptors())
        for index, desc in enumerate(_task_descriptors()):
            name = desc["var_name"]
            self.window.data_model.add_series(
                name,
                f"test:{index}",
                [1000.0 + index, 1010.0 + index],
                [10.0 + index, 20.0 + index],
            )

        handle = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
        handle.close()
        try:
            self.assertEqual(self.window._write_monitor_csv(handle.name), 4)
            document = read_monitor_csv(handle.name)
        finally:
            os.unlink(handle.name)

        input_desc = document.series["MadgwickTask.input.roll"]
        self.assertEqual(input_desc["descriptor_kind"], "task_port")
        self.assertEqual(input_desc["direction"], 0)
        self.assertEqual(input_desc["slot"], 0)
        latency_desc = document.series["MadgwickTask.latency_us"]
        self.assertEqual(latency_desc["descriptor_kind"], "task_latency")
        self.assertTrue(latency_desc["hidden_control"])
        self.assertEqual(latency_desc["unit"], "us")

    def test_live_export_does_not_serialize_online_clock_snapshot(self):
        self.window._live_activation_requested = True
        self.assertTrue(
            self.window.activate_live_dataflow_export_descriptors(
                [{"var_name": "DataNode1", "section": "Dataflow/Default"}],
                "192.168.4.1",
                28080,
            )
        )
        self.window.data_model.add_series(
            "DataNode1",
            "test:clock",
            [1000.0],
            [1.0],
        )
        handle = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
        handle.close()
        try:
            self.assertEqual(self.window._write_monitor_csv(handle.name), 1)
            document = read_monitor_csv(handle.name)
        finally:
            os.unlink(handle.name)

        self.assertEqual(document.metadata["clock_fit_scope"], "all_capture_observations")
        self.assertEqual(document.metadata["clock_fit_status"], "unavailable")
        self.assertEqual(document.metadata["clock_fit_model_count"], "0")
        self.assertEqual(document.metadata["clock_fit_error_count"], "0")
        self.assertNotIn("clock_model", document.metadata)

    def test_schema_change_removes_stale_task_group_and_latency_curve(self):
        self.window.register_dataflow_export_descriptors(_task_descriptors())
        self.window.register_dataflow_export_descriptors([_task_descriptors()[0]])

        self.assertNotIn("Task/5", self.window.dataflow_export_sections)
        self.assertNotIn(5, self.window.task_variable_groups)
        self.assertNotIn("MadgwickTask.latency_us", self.window.curves)


if __name__ == "__main__":
    unittest.main()
