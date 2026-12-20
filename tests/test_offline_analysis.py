import json
import tempfile
from pathlib import Path
import unittest

import numpy as np

from offline_analysis.core import (
    Channel, Recording, recording_from_series, load_recording, quality, inspect_recording,
    task_intervals, align_residual, noise_features, describe, export_analysis,
    load_paired_npz, paired_recording, digest, residual_covariance,
)


class OfflineAnalysisTest(unittest.TestCase):
    def test_reader_preserves_invalid_samples_only_in_analysis(self):
        from monitor_csv import read_monitor_csv
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'capture.csv'
            p.write_text('#NFMonitorCSV,3\n#meta,time_unit,us\n#meta,time_origin_unix_us,1000000\nA_time_us,A_value\n0,1\n10000,nan\ninvalid,3\n,\n20000,4\n')
            self.assertEqual(len(read_monitor_csv(p).series['A']['values']),2)
            recording=load_recording(p)
            c=recording.channels['A']
            self.assertEqual(len(c.time),4)
            self.assertTrue(np.isnan(c.values[1]));self.assertTrue(np.isnan(c.time[2]))
            r=quality(c)['summary']
            self.assertEqual(r['invalid_time'],1);self.assertEqual(r['invalid_value'],1)

    def test_v4_unmapped_sessions_never_mix_raw_and_aligned_time(self):
        series={'A':dict(timestamps=[1_000_000.,np.nan],raw_timestamps=[10.,20.],
            sessions=[1,2],values=[1,2],clock_domain='neuroflap',unmapped_sessions=(2,))}
        c=recording_from_series('test',series).channels['A']
        np.testing.assert_array_equal(c.time,[.01,.02])
        self.assertEqual(c.domain,'native:neuroflap')

    def test_v4_invalid_timestamp_is_not_a_missing_clock_mapping(self):
        import csv
        from monitor_csv import write_monitor_csv,read_monitor_csv
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'v4.csv'
            write_monitor_csv(p,[dict(name='A',timestamps=[1000.,1010.],values=[1.,2.])])
            with p.open() as f:rows=list(csv.reader(f))
            at=next(i for i,row in enumerate(rows) if row and row[0]=='A_time_raw_us')
            rows[at+1][0]='invalid'
            with p.open('w',newline='') as f:csv.writer(f).writerows(rows)
            document=read_monitor_csv(p,preserve_invalid=True)
            self.assertEqual(document.series['A']['unmapped_sessions'],())
            channel=load_recording(p).channels['A']
            self.assertEqual(channel.domain,'aligned')
            self.assertTrue(np.isnan(channel.time[0]))

    def test_quality_separates_sessions_and_detects_nonadjacent_conflicts(self):
        c=Channel('x',[0,.01,.1,.01,.02,0,.01],[1,2,3,4,np.nan,1,2],[1,1,1,1,1,2,2])
        r=quality(c,.05)['summary']
        self.assertEqual(r['gaps'],1);self.assertEqual(r['reversals'],1)
        self.assertEqual(r['duplicates'],1);self.assertEqual(r['duplicate_conflicts'],1)
        self.assertEqual(r['invalid_value'],1)
        self.assertEqual(r['sessions'],2)

    def test_adaptive_quality_does_not_flag_nominal_slow_sensor(self):
        c=Channel('slow',[0,.1,.2,.4],[1,2,3,4]);r=Recording('test',{'slow':c})
        fixed=inspect_recording(r,.05,False)['slow'];adaptive=inspect_recording(r,.05,True)['slow']
        self.assertEqual(fixed['summary']['gaps'],3)
        self.assertEqual(adaptive['summary']['gaps'],1)
        self.assertAlmostEqual(adaptive['config']['gap_s'],.15)

    def test_timeline_uses_explicit_anchor_and_real_elapsed_latency(self):
        recording=Recording('test',{'trigger':Channel('trigger',[0,.01,.02],[1,1,1]),
            'task':Channel('task',[.002,.012],[3000,1000])})
        start=task_intervals(recording,'trigger',[dict(channel='task',anchor='start')])['intervals']
        self.assertAlmostEqual(start[0]['start_s'],.002);self.assertAlmostEqual(start[0]['end_s'],.005)
        self.assertAlmostEqual(start[0]['start_delay_s'],.002)
        end=task_intervals(recording,'trigger',[dict(channel='task',anchor='end')])['intervals']
        # First task starts before the first trigger and must not be falsely associated.
        self.assertEqual(len(end),1)
        self.assertAlmostEqual(end[0]['start_s'],.011)

    def test_timeline_rejects_domain_mismatch_and_cannot_cross_sessions(self):
        r=Recording('test',{'t':Channel('t',[0,.01],[1,1],[1,1]),
            'a':Channel('a',[.002],[100],[2]),'b':Channel('b',[.002],[100],domain='other')})
        out=task_intervals(r,'t',[dict(channel='a'),dict(channel='b')])
        self.assertEqual(out['intervals'],[]);self.assertTrue(out['warnings'])

    def test_timeline_sort_and_crossing(self):
        r=Recording('test',{'t':Channel('t',[0,.01],[1,1]),'a':Channel('a',[.004],[8000]),'b':Channel('b',[.001],[100])})
        out=task_intervals(r,'t',[dict(channel='a'),dict(channel='b')])
        self.assertEqual(out['order'],['b','a'])
        self.assertTrue(next(x for x in out['intervals'] if x['task']=='a')['crosses_next_trigger'])

    def test_rising_trigger_does_not_invent_edge_at_start(self):
        r=Recording('test',{'t':Channel('t',[0,.01,.02,.03],[1,0,1,1]),'a':Channel('a',[.021],[100])})
        out=task_intervals(r,'t',[dict(channel='a')],rising=True)
        self.assertEqual(out['triggers'],[dict(session=1,time_s=.02)])

    def test_residual_interpolates_only_supported_reference(self):
        m=Channel('m',[-.01,0,.005,.01,.02,.1,.11],[3,3,3,3,3,3,3])
        r=Channel('r',[0,.01,.02,.1],[1,1,np.nan,1])
        b=Channel('b',[0,.01,.02,.1],[.5,.5,.5,.5])
        aligned=align_residual(m,r,b,max_gap_s=.02)
        np.testing.assert_array_equal(aligned['valid'],[False,True,True,True,False,True,False])
        np.testing.assert_allclose(aligned['residual'][aligned['valid']],1.5)

    def test_residual_duplicate_conflict_is_a_gap_not_average(self):
        m=Channel('m',[0,.01,.02],[2,2,2]);r=Channel('r',[0,.01,.01,.02],[1,1,3,1])
        aligned=align_residual(m,r)
        np.testing.assert_array_equal(aligned['valid'],[True,False,True])

    def test_residual_filters_time_and_applies_units(self):
        m=Channel('m',[0,.01,.02],[1000,2000,3000]);r=Channel('r',[0,.01,.02],[.5,1,1.5])
        a=align_residual(m,r,scale=.001,start=.01,end=.02)
        np.testing.assert_allclose(a['residual'],[1,1.5])

    def test_cannot_compare_different_clocks(self):
        with self.assertRaisesRegex(ValueError,'clock domains'):
            align_residual(Channel('a',[0,1],[1,1],domain='a'),Channel('b',[0,1],[1,1],domain='b'))

    def test_noise_moments_and_white_noise_psd_integral(self):
        n=10000;t=np.arange(n)*.01;r=np.random.default_rng(5).normal(2,3,n)
        a=dict(time=t,residual=r,valid=np.ones(n,bool),sessions=np.ones(n,int))
        out=noise_features(a)
        self.assertAlmostEqual(out['summary']['std'],3,delta=.05)
        self.assertAlmostEqual(out['summary']['mean'],2,delta=.07)
        block=out['temporal'][0]
        self.assertAlmostEqual(block['acf'][1],0,delta=.04)
        self.assertAlmostEqual(np.trapz(block['psd'],block['frequency_hz']),9,delta=.5)

    def test_temporal_does_not_bridge_gaps_or_invalid_rows(self):
        t=np.r_[np.arange(100)*.01,10+np.arange(100)*.01];r=np.sin(2*np.pi*5*t)
        good=np.ones(200,bool);good[50]=False
        out=noise_features(dict(time=t,residual=r,valid=good,sessions=np.ones(200,int)))
        self.assertEqual(out['continuous_blocks'],3)
        self.assertEqual(len(out['temporal']),3)
        for b in out['temporal']:self.assertLess(b['end_s']-b['start_s'],1.01)

    def test_temporal_psd_sine_peak(self):
        t=np.arange(500)*.01;r=np.sin(2*np.pi*5*t)
        out=noise_features(dict(time=t,residual=r,valid=np.ones(500,bool),sessions=np.ones(500,int)))
        b=out['temporal'][0];peak=b['frequency_hz'][np.argmax(b['psd'])]
        self.assertAlmostEqual(peak,5,delta=.4);self.assertGreater(b['acf'][20],.9)

    def test_model_ar1_has_requested_std_and_correlation(self):
        t=np.arange(10000)*.01;x=np.random.default_rng(1).normal(size=len(t))
        out=noise_features(dict(time=t,residual=x,valid=np.ones(len(t),bool),sessions=np.ones(len(t),int)),
            model=dict(kind='ar1',sigma=2,mean=.5,rho=.8))
        self.assertAlmostEqual(out['model']['summary']['std'],2,delta=.15)
        self.assertAlmostEqual(out['model']['expected_acf'][1],.8)

    def test_model_invalid_parameters_fail(self):
        t=np.arange(40)*.01;a=dict(time=t,residual=t,valid=np.ones(40,bool),sessions=np.ones(40,int))
        for model in [dict(kind='ar1',rho=1),dict(kind='student_t',df=2),dict(sigma=-1)]:
            with self.subTest(model=model),self.assertRaises(ValueError):noise_features(a,model=model)

    def test_near_constant_residual_histogram_has_finite_bins(self):
        t=np.arange(100)*.01;x=.1+np.sin(t)*1e-16
        out=noise_features(dict(time=t,residual=x,valid=np.ones(100,bool),sessions=np.ones(100,int)),model=dict(kind='gaussian',sigma=.1))
        self.assertTrue(np.isfinite(out['hist_density']).all())
        self.assertTrue(np.isfinite(out['model']['hist_density']).all())
        self.assertTrue(np.all(np.diff(out['hist_edges'])>0))

    def test_missing_nominal_sample_splits_temporal_blocks(self):
        t=np.delete(np.arange(201)*.01,100);x=np.sin(2*np.pi*5*t)
        out=noise_features(dict(time=t,residual=x,valid=np.ones(len(t),bool),sessions=np.ones(len(t),int)))
        self.assertEqual(len(out['temporal']),2)

    def test_covariance_uses_only_exact_common_timestamps(self):
        recording=Recording('test',{
            'x':Channel('x',[0,.01,.02,.03],[1,2,3,4]),'xr':Channel('xr',[0,.01,.02,.03],[0,0,0,0]),
            'y':Channel('y',[0,.015,.02,.03],[2,9,6,8]),'yr':Channel('yr',[0,.015,.02,.03],[0,0,0,0])})
        out=residual_covariance(recording,[dict(measured='x',reference='xr'),dict(measured='y',reference='yr')])
        self.assertEqual(out['n'],3)
        self.assertAlmostEqual(out['correlation'][0,1],1)
        self.assertAlmostEqual(out['covariance'][1,1]/out['covariance'][0,0],4)

    def test_paired_dataset_version_and_rows_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder);sensor=path/'s.npz';joint=path/'j.npz'
            keys=dict(sample_id=np.arange(3),recording_id=np.zeros(3,int),sensor_id=np.ones(3,int),axis_id=np.zeros(3,int),time_s=np.arange(3)*.01)
            meta=dict(schema='sensor_joint_native_v1',pair_id='a',recordings=['test'],sensors=['uwb','gyro','accel'],units=['m','rad/s','m/s^2'])
            np.savez(sensor,**keys,measurement_si=[1,2,3],valid_measurement=[True]*3,clock_quarantined=[False]*3,calibration_active_guard=[False]*3,metadata_json=json.dumps(meta))
            np.savez(joint,**keys,signal_si=[.5,1,1.5],bias_si=[.1]*3,covered=[True]*3,epoch=[1]*3,metadata_json=json.dumps(dict(pair_id='a',sensor_file_sha256=digest(sensor))))
            pair=load_paired_npz(sensor,joint);recording=paired_recording(pair,0)
            self.assertIn('gyro_x.measured',recording.channels)
            keys['time_s']=np.arange(3)*.02
            np.savez(joint,**keys,metadata_json=json.dumps(dict(pair_id='a',sensor_file_sha256=digest(sensor))))
            with self.assertRaisesRegex(ValueError,'row identity'):load_paired_npz(sensor,joint)

    def test_export_is_new_run_and_reproducible_config(self):
        recording=Recording('test',{'a':Channel('a',[0,.01],[1,2])})
        q={'a':quality(recording.channels['a'])}
        with tempfile.TemporaryDirectory() as folder:
            p1=export_analysis(folder,recording,q,config=dict(gap=.05))
            p2=export_analysis(folder,recording,q,config=dict(gap=.1))
            self.assertNotEqual(p1,p2)
            manifest=json.loads((p1/'manifest.json').read_text())
            self.assertEqual(manifest['config']['gap'],.05)
            self.assertEqual(manifest['files_sha256']['quality.json'],digest(p1/'quality.json'))


if __name__=='__main__':unittest.main()
