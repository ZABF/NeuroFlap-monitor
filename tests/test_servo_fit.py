import json
import tempfile
import unittest

import numpy as np
from scipy.interpolate import BSpline

from offline_analysis.core import Channel, Recording, export_analysis
from derived.servo import fit_servo_angle


class ServoFitTest(unittest.TestCase):
    def channel(self, t, y, **kwargs):
        return Channel('measured', t, y, unit='deg', **kwargs)

    def test_linear_angle_analytic_derivatives_and_rad_conversion(self):
        t = np.arange(201)*.01
        c = self.channel(t, 5 + 12*t)
        r = fit_servo_angle(c)
        np.testing.assert_allclose(r['angle_deg'], 5+12*r['time_s'], atol=2e-5)
        np.testing.assert_allclose(r['velocity_deg_s'], 12, atol=.002)
        np.testing.assert_allclose(r['acceleration_deg_s2'], 0, atol=.02)
        rad = Channel('rad_angle', t, np.deg2rad(c.values), unit='rad')
        rr = fit_servo_angle(rad)
        np.testing.assert_allclose(rr['angle_deg'], r['angle_deg'], atol=1e-6)
        self.assertEqual(r['summary']['blocks'], 1)

    def test_rejected_spike_short_gap_long_gap_and_no_extrapolation(self):
        t = np.arange(301)*.01
        y = 10*np.sin(2*np.pi*t)
        y[30] = 160
        keep = ~(((t>.7)&(t<.74)) | ((t>1.3)&(t<1.5)))
        r = fit_servo_angle(self.channel(t[keep], y[keep]))
        self.assertTrue(r['native'][0]['hard_rejected'][30])
        self.assertEqual(len(r['blocks']), 2)
        self.assertFalse(np.any((r['time_s']>1.3)&(r['time_s']<1.5)))
        self.assertTrue(np.any(r['sample_kind']==2))
        self.assertGreaterEqual(r['time_s'].min(), t.min())
        self.assertLessEqual(r['time_s'].max(), t.max())
        self.assertLess(np.sqrt(np.mean((r['angle_deg']-10*np.sin(2*np.pi*r['time_s']))**2)), .2)

    def test_sessions_reversals_invalid_times_and_duplicate_conflict(self):
        t = np.arange(51)*.01
        times = np.r_[t[:20], t[19], t[20:], np.nan, t, t]
        y = np.r_[np.ones(20), 50, np.ones(31), 5, np.ones(51)*2, np.ones(51)*3]
        sessions = np.r_[np.ones(53), np.ones(51), np.ones(51)*2]
        r = fit_servo_angle(self.channel(times, y, sessions=sessions))
        self.assertEqual(r['summary']['runs'], 3)
        self.assertEqual(r['summary']['invalid_time_rows'], 1)
        self.assertEqual(r['summary']['duplicate_rows'], 1)
        self.assertTrue(r['native'][0]['conflict'][19])
        # A bare clock reversal must also split, even without a session marker.
        reversed_clock = fit_servo_angle(self.channel(np.r_[t,t], np.r_[t,t+10]))
        self.assertEqual(reversed_clock['summary']['runs'], 2)
        self.assertEqual(len(reversed_clock['blocks']), 2)

    def test_units_and_no_valid_support_fail_clearly(self):
        with self.assertRaises(ValueError):
            fit_servo_angle(Channel('rate',[0,.01],[1,2],unit='rad/s'))
        with self.assertRaises(ValueError):
            fit_servo_angle(self.channel([0,.01],[1,2]))
        with self.assertRaises(ValueError):
            fit_servo_angle(self.channel([0,.01],[1,2]),smoothing_time_s=np.nan)

    def test_portable_splines_export_reproduce_samples_and_provenance(self):
        t = np.arange(101)*.01
        c = self.channel(t, 10*np.sin(t))
        r = fit_servo_angle(c)
        with tempfile.TemporaryDirectory() as folder:
            out = export_analysis(folder, Recording('test', {'measured': c}), servo=r)
            with np.load(out/'servo_splines.npz',allow_pickle=False) as f:
                for i, block in enumerate(json.loads(str(f['description_json']))):
                    s = BSpline(f[block['prefix']+'_knots'], f[block['prefix']+'_coefficients'],block['degree'],extrapolate=False)
                    use = r['block']==i
                    for key, derivative in [('angle_deg',0),('velocity_deg_s',1),('acceleration_deg_s2',2)]:
                        np.testing.assert_allclose(s(r['time_s'][use],derivative),r[key][use])
                    self.assertTrue(np.isnan(s(-1)))
            manifest = json.loads((out/'manifest.json').read_text())
            self.assertEqual(manifest['config']['servo']['maximum_support_gap_s'],.06)
            self.assertIn('servo_trajectory.py',manifest['code_sha256'])
            for name in ['servo_fit.csv','servo_native.csv','servo_fit.json','servo_splines.npz']:
                self.assertIn(name,manifest['files_sha256'])
