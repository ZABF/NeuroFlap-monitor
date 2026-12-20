import os
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
from PyQt5.QtWidgets import QApplication

from derived.curves import calculate
from derived.servo import fit_servo_angle
from ui.curve_expression import CurveExpressionParser, expression_validation_errors
from ui.main_window import PlotWindow


def imu(n=200):
    t = (1230 + 10 * np.arange(n)).tolist()
    return {
        group + "_" + axis: dict(timestamps=t, values=[value]*n, unit=unit)
        for group, values, unit in (
            ("gyro", [0., 0., 0.], "dps"), ("acc", [0., 0., 1.], "g"),
            ("mag", [1., 0., 0.], "uT"))
        for axis, value in zip("xyz", values)
    }


def servo(n=100):
    return {"angle": dict(timestamps=(1000 + np.arange(n)*10).tolist(),
                          values=(3. + np.arange(n)*.1).tolist(), unit="deg")}


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        with patch("data_receiver.DataReceiver.start"), patch("ui.main_window.DataTransporter"):
            self.w = PlotWindow(persist_layout=False)
        self.cache = self.w.snapshots

    def tearDown(self):
        self.w.close()
        self.app.processEvents()

    def wait(self):
        deadline = time.monotonic()+10
        while self.cache.pending and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertFalse(self.cache.pending)
        self.assertFalse(self.cache.errors, self.cache.errors)

    def add(self, name, text):
        node = CurveExpressionParser(text).parse()
        self.assertEqual(expression_validation_errors(node), [])
        self.w.create_derived_curve(name, text, node)

    def test_validate_raw_axis_lists(self):
        for expr in ["vqf_yaw([a])", "vqf_yaw([a],[b],[c],[d],[e],[a])",
                     "servo_angle([q]+2)", "servo_velocity([q], 60, 12, 0)"]:
            self.assertTrue(expression_validation_errors(CurveExpressionParser(expr).parse()))

    def test_9d_shared_solve_nested_expression_and_export(self):
        channels = imu()
        self.w._load_imported_series("imu.csv", channels)
        args = "(" + ",".join("[" + n + "]" for n in channels) + ")"
        with patch("ui.derived_snapshots.calculate", wraps=calculate) as solve:
            self.add("yaw", "vqf_yaw"+args)
            self.add("roll", "vqf_roll"+args)
            self.add("continuous", "unwrap(vqf_yaw"+args+")")
            self.wait()
            t, y = self.w._curve_full_transformed_data("yaw")
            self.assertAlmostEqual(t[0], 1230)
            self.assertAlmostEqual(y[-1], 90)
            self.assertAlmostEqual(self.w._curve_full_transformed_data("continuous")[1][-1], 90)
            self.w.refresh_all_curves()
            self.assertEqual(solve.call_count, 1)
        result = next(iter(self.cache.results.values()))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "test.csv"
            result.export(path)
            saved = np.genfromtxt(path, delimiter=",", names=True)
            self.assertAlmostEqual(saved["vqf_yaw"][-1], 90)
            self.assertEqual(len(saved), 200)
        self.w.clear_data()
        self.assertFalse(self.cache.results)
        self.assertIsNone(self.w._analysis_imported_series)

    def test_half_rate_magnetometer_and_custom_binding(self):
        channels = imu()
        for axis in "xyz":
            c = channels["mag_" + axis]
            c["timestamps"] = [t+3 for t in c["timestamps"][::2]]
            c["values"] = c["values"][::2]
        channels["other"] = dict(channels["gyro_x"])
        self.w._load_imported_series("multi.csv", channels)
        args = ["other"] + list(channels)[1:9]
        self.add("heading", "vqf_yaw(" + ",".join("[" + n + "]" for n in args) + ")")
        self.wait()
        self.assertEqual(len(self.w._curve_full_transformed_data("heading")[0]), 200)
        self.cache.refresh()
        self.wait()
        self.assertEqual(next(iter(self.cache.results)).names[0], "other")

    def test_servo_shared_with_diagnostics_and_raw_units(self):
        self.w._load_imported_series("fit.csv", servo())
        self.w.curve_transforms["angle"] = dict(scale=4., phase_ms=12., offset=15.)
        with patch("derived.servo.fit_servo_angle", wraps=fit_servo_angle) as fit:
            self.add("speed", "servo_velocity([angle])")
            self.add("position", "servo_angle([angle],60,12,100)")
            self.add("acceleration", "servo_acceleration([angle])")
            self.wait()
            t, v = self.w._curve_full_transformed_data("speed")
            self.assertAlmostEqual(t[0], 1000.)
            np.testing.assert_allclose(v, 10, atol=.002)
            self.w.open_analysis()
            a = self.w.analysis_window
            a.run_servo()
            limit = time.monotonic()+5
            while a._busy and time.monotonic()<limit:
                self.app.processEvents()
                time.sleep(.005)
            self.assertIsNotNone(a.servo_result)
            self.assertEqual(fit.call_count, 1)
            self.assertNotIn("离线 VQF", [a.tabs.tabText(i) for i in range(a.tabs.count())])

    def test_live_data_extends_only_after_refresh(self):
        from ui.curve_state import ActiveDataSource
        self.w._load_imported_series("fit.csv", servo())
        self.w._set_active_data_source(ActiveDataSource.live("127.0.0.1", 28080))
        self.add("speed", "servo_velocity([angle])")
        self.wait()
        self.assertEqual(len(self.w._curve_full_transformed_data("speed")[0]), 100)
        new = servo(150)["angle"]
        self.w.data_model.add_series("angle", "csv:fit.csv:angle", new["timestamps"], new["values"])
        self.w.refresh_all_curves()
        self.assertEqual(len(self.w._curve_full_transformed_data("speed")[0]), 100)
        self.cache.refresh()
        self.wait()
        self.assertEqual(len(self.w._curve_full_transformed_data("speed")[0]), 150)

    def test_manual_refresh_keeps_previous_snapshot_until_requested(self):
        self.w._load_imported_series("fit.csv", servo())
        self.add("speed", "servo_velocity([angle])")
        self.wait()
        old = next(iter(self.cache.results.values()))
        self.w.refresh_all_curves()
        self.assertIs(next(iter(self.cache.results.values())), old)
        self.cache.refresh()
        self.wait()
        self.assertIsNot(next(iter(self.cache.results.values())), old)
        self.w._delete_derived_curves(["speed"])
        self.assertFalse(self.cache.results)

    def test_replaced_recording_discards_pending_result(self):
        gate = Event()
        def delayed(*args):
            gate.wait(3)
            return calculate(*args)
        self.w._load_imported_series("fit.csv", servo())
        with patch("ui.derived_snapshots.calculate", side_effect=delayed):
            self.add("speed", "servo_velocity([angle])")
            self.w._load_imported_series("fit.csv", servo(50))
            gate.set()
            self.wait()
        self.assertEqual(len(self.w._curve_full_transformed_data("speed")[0]), 50)
