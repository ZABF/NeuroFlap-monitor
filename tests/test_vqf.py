import unittest
import numpy as np

from offline_analysis.core import Channel, Recording
from derived.vqf import offline_vqf


class OfflineVQFTest(unittest.TestCase):
    def recording(self,n=200,dt=.01):
        t=np.arange(n)*dt;g=np.zeros((n,3));a=np.tile([0.,0.,9.80665],(n,1))
        return Recording('synthetic',{**{f'gyro_{x}':Channel(f'gyro_{x}',t,g[:,i],[1]*n,unit='rad/s') for i,x in enumerate('xyz')},
            **{f'acc_{x}':Channel(f'acc_{x}',t,a[:,i],[1]*n,unit='m/s^2') for i,x in enumerate('xyz')}})

    def test_six_d_offline_vqf_returns_expected_shapes_and_metadata(self):
        r=offline_vqf(self.recording(),['gyro_x','gyro_y','gyro_z'],['acc_x','acc_y','acc_z'])
        self.assertEqual(r['sample_count'],200);self.assertEqual(r['quat6D'].shape,(200,4));self.assertEqual(r['euler_xyz'].shape,(200,3))
        self.assertEqual(r['mode'],'offline_acausal_bidirectional');self.assertTrue(r['future_samples_used']);self.assertFalse(r['magnetometer_used'])
        np.testing.assert_allclose(np.linalg.norm(r['quat6D'],axis=1),1,atol=1e-6)

    def test_blocks_are_split_at_sessions_and_large_gaps(self):
        a=self.recording(100);b=self.recording(100);b.channels={k:Channel(c.name,c.time+2,c.values,np.where(np.arange(100)<50,1,2),unit=c.unit) for k,c in b.channels.items()}
        merged=Recording('merged',{})
        for name,c in a.channels.items():
            d=b.channels[name];merged.channels[name]=Channel(name,np.r_[c.time,d.time],np.r_[c.values,d.values],np.r_[np.ones(100),d.sessions],unit=c.unit)
        r=offline_vqf(merged,['gyro_x','gyro_y','gyro_z'],['acc_x','acc_y','acc_z'])
        self.assertEqual(len(r['blocks']),3)

    def test_missing_data_does_not_bridge_and_short_blocks_are_rejected(self):
        r=self.recording(100)
        for c in r.channels.values():c.time[50:]+=1
        with self.assertRaisesRegex(ValueError,'No contiguous'):
            offline_vqf(r,['gyro_x','gyro_y','gyro_z'],['acc_x','acc_y','acc_z'],min_block_samples=60)

    def test_magnetometer_mode(self):
        r=self.recording();t=r.channels['gyro_x'].time
        for i,x in enumerate('xyz'):r.channels['mag_'+x]=Channel('mag_'+x,t,np.tile([1.,0.,0.],(len(t),1))[:,i],np.ones(len(t)),unit='uT')
        out=offline_vqf(r,['gyro_x','gyro_y','gyro_z'],['acc_x','acc_y','acc_z'],['mag_x','mag_y','mag_z'])
        self.assertTrue(out['magnetometer_used']);self.assertEqual(out['quat9D'].shape,(200,4));self.assertEqual(out['delta'].shape,(200,))

    def test_sensor_units_are_converted_before_vqf(self):
        r=self.recording()
        for name in ['gyro_x','gyro_y','gyro_z']:r.channels[name].unit='dps'
        for name in ['acc_x','acc_y','acc_z']:r.channels[name].unit='g'
        out=offline_vqf(r,['gyro_x','gyro_y','gyro_z'],['acc_x','acc_y','acc_z'])
        self.assertAlmostEqual(out['gyro_scale'],np.pi/180);self.assertAlmostEqual(out['acc_scale'],9.80665)


    def test_reset_session_clock_and_variable_rates(self):
        rec = self.recording(400)
        for c in rec.channels.values():
            c.sessions[200:] = 2
            c.time[200:] = .005 * np.arange(200)
        r = offline_vqf(rec, ['gyro_x','gyro_y','gyro_z'], ['acc_x','acc_y','acc_z'])
        np.testing.assert_equal(r['session'], np.repeat([1, 2], 200))
        np.testing.assert_allclose(r['block_periods_s'], [.01, .005])

    def test_different_clock_domains_and_axis_units_rejected(self):
        rec = self.recording()
        g, a = ['gyro_x','gyro_y','gyro_z'], ['acc_x','acc_y','acc_z']
        rec.channels['acc_x'].domain = 'native:other'
        with self.assertRaisesRegex(ValueError, 'clock domains'):
            offline_vqf(rec, g, a)
        rec.channels['acc_x'].domain = 'recording'
        rec.channels['gyro_z'].unit = 'us'
        with self.assertRaisesRegex(ValueError, 'units'):
            offline_vqf(rec, g, a)
        with self.assertRaisesRegex(ValueError, 'distinct'):
            offline_vqf(rec, ['gyro_x']*3, a)

    def test_missing_mag_splits_only_affected_block(self):
        rec = self.recording()
        for axis, value in zip('xyz', [1., 0., 0.]):
            name = 'mag_' + axis
            rec.channels[name] = Channel(name, rec.channels['gyro_x'].time, np.full(200, value), unit='uT')
        rec.channels['mag_y'].values[90] = np.nan
        r = offline_vqf(rec, ['gyro_x','gyro_y','gyro_z'], ['acc_x','acc_y','acc_z'],
                        ['mag_x','mag_y','mag_z'])
        self.assertEqual(r['sample_count'], 199)
        self.assertEqual(len(r['blocks']), 2)
        self.assertAlmostEqual(np.degrees(r['euler_xyz'][-1,2]), 90.)

if __name__=='__main__':unittest.main()
