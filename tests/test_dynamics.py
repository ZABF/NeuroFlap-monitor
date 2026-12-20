import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from offline_analysis.core import Channel,Recording,export_analysis
from derived.servo import fit_servo_angle
from offline_analysis.dynamics import (
    INPUT_NAMES,STATE_LAYOUT,DT,load_model,initial_state,rollout,features,gates,step,
)


def write_model(folder,force=(0,0,9.80665),alpha=(0,0,0)):
    folder=Path(folder)
    config=dict(family='dynamics_discrete',experiment_id='exp003_next_2s_quality',input_size=16,
        hidden_size=64,head_hidden=32,history_frames=50,tf_target_offset_frames=1,dt_s=.01,
        input_names=INPUT_NAMES,state_layout=STATE_LAYOUT,
        output_names=['specific_force_body_xyz_m_s2','angular_acceleration_body_xyz_rad_s2'],
        output_semantics='hidden after x_t predicts y_(t+1), held over [t,t+1]; update hidden after advancing body',seed=11)
    p=dict(wi=np.zeros((192,16)),wh=np.zeros((192,64)),bi=np.zeros(192),bh=np.zeros(192))
    for key,out in [('f',force),('a',alpha)]:
        p.update({key+'w':np.zeros((32,64)),key+'b':np.zeros(32),key+'o':np.zeros((3,32)),key+'c':np.asarray(out)})
    np.savez_compressed(folder/'model.npz',**{'p_'+k:v for k,v in p.items()})
    (folder/'model_config.json').write_text(json.dumps(config))
    (folder/'normalizer.json').write_text(json.dumps(dict(im=[0]*16,**{'is':[1]*16},om=[0]*6,os=[1]*6)))
    return folder


def fits():
    t=np.arange(151)*.01
    return [fit_servo_angle(Channel(side,t,np.sin(t+phase)*10,unit='deg')) for side,phase in [('left',0),('right',.2)]]


class DynamicsTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.folder=write_model(self.temp.name);self.model=load_model(self.folder)
        self.left,self.right=fits()

    def test_rest_and_known_world_acceleration(self):
        state=initial_state(position_world=[1,2,3])
        r=rollout(self.model,self.left,self.right,duration_s=1,state=state)
        np.testing.assert_allclose(r['fields']['position_world'],np.tile([1,2,3],(101,1)),atol=1e-12)
        np.testing.assert_allclose(r['fields']['velocity_body'],0,atol=1e-12)
        self.assertTrue(np.isnan(r['held_outputs'][0]).all())
        np.testing.assert_allclose(r['fields']['specific_force_body'][1:],[ [0,0,9.80665] ]*100)
        write_model(self.folder,force=[2,0,9.80665]);m=load_model(self.folder)
        r=rollout(m,self.left,self.right,duration_s=1,state=initial_state())
        np.testing.assert_allclose(r['fields']['velocity_world'][:,0],2*r['time_s'],atol=1e-11)
        np.testing.assert_allclose(r['fields']['position_world'][:,0],r['time_s']**2,atol=1e-11)

    def test_rotation_body_velocity_and_world_gravity(self):
        write_model(self.folder,force=[1,0,9.80665]);m=load_model(self.folder)
        r=rollout(m,self.left,self.right,duration_s=.1,state=initial_state([0,0,90],omega_body=[0,0,0]))
        np.testing.assert_allclose(r['fields']['acceleration_world'][1:],[[0,1,0]]*10,atol=1e-12)
        np.testing.assert_allclose(r['fields']['velocity_body'][-1],[.1,0,0],atol=1e-12)
        s=initial_state(omega_body=[0,0,1],velocity_body=[1,0,0])
        r=rollout(self.model,self.left,self.right,duration_s=.1,state=s)
        expected=-np.cross(r['fields']['omega_body'][1:],r['fields']['velocity_body'][1:])
        np.testing.assert_allclose(r['fields']['velocity_body_derivative'][1:],expected,atol=1e-12)
        np.testing.assert_allclose(np.linalg.norm(r['states'][:,:4],axis=1),1,atol=1e-14)

    def test_held_output_precedes_next_hidden_update(self):
        # A next-input-dependent force readout cannot affect the current interval.
        self.model.parameters['wi'][128,0]=1
        self.model.parameters['fw'][0,0]=1
        self.model.parameters['fo'][0,0]=1
        h=np.zeros(64);s=initial_state()
        a,ha,ya=step(self.model,s,h,[0,0,0,0])
        b,hb,yb=step(self.model,s,h,[1,0,0,0])
        np.testing.assert_array_equal(ya,yb);np.testing.assert_array_equal(a,b)
        self.assertGreater(np.linalg.norm(ha-hb),.1)

    def test_50_frame_history_validation_and_policy(self):
        state=initial_state();controls=np.deg2rad([0,10*np.sin(.2),10,10*np.cos(.2)])
        x=features(state,controls,self.model.normalizer)
        r=rollout(self.model,self.left,self.right,duration_s=.02,state=state,history=np.tile(x,(50,1)))
        self.assertIn('provided',r['config']['history_policy'])
        with self.assertRaisesRegex(ValueError,'不一致'):
            rollout(self.model,self.left,self.right,duration_s=.02,state=state,history=np.zeros((50,16)))

    def test_stop_at_support_gap_and_no_session_or_domain_mix(self):
        t=np.r_[np.arange(51)*.01,1+np.arange(51)*.01]
        left=fit_servo_angle(Channel('left',t,np.sin(t),unit='deg'))
        right=fit_servo_angle(Channel('right',t,np.cos(t),unit='deg'))
        r=rollout(self.model,left,right,start_s=0,duration_s=2)
        self.assertAlmostEqual(r['time_s'][-1],.5)
        self.assertTrue(r['clipped_at_support_boundary'])
        with self.assertRaises(ValueError):rollout(self.model,left,right,start_s=.8)
        right['domain']='native:other'
        with self.assertRaisesRegex(ValueError,'时钟'):rollout(self.model,left,right)
        right['domain']=left['domain']
        right['blocks'][0]['session']=9
        self.assertEqual(rollout(self.model,left,right,duration_s=.1)['config']['actual_duration_s'],.1)
        for block in right['blocks']:block['session']=2
        for block in right['blocks']:block['start_s']+=10;block['end_s']+=10
        with self.assertRaisesRegex(ValueError,'共同'):rollout(self.model,left,right)

    def test_unsupported_model_and_integrity_rejected(self):
        file=self.folder/'model_config.json';c=json.loads(file.read_text());c['tf_target_offset_frames']=0;file.write_text(json.dumps(c))
        with self.assertRaises(ValueError):load_model(self.folder)
        write_model(self.folder)
        (self.folder/'manifest.json').write_text(json.dumps(dict(files_sha256={'model.npz':'wrong'})))
        with self.assertRaisesRegex(ValueError,'哈希'):load_model(self.folder)

    def test_export_contains_states_units_source_fits_and_comparisons(self):
        r=rollout(self.model,self.left,self.right,duration_s=.1)
        r['servo_fits']=dict(left=self.left,right=self.right)
        r['comparisons']=[dict(group='attitude_deg',axis=0,channel='imu',unit='deg',domain='recording',metadata={},
            scale=1.,offset=0.,time_s=np.array([0,.1]),values=np.array([1,2]),sessions=np.ones(2))]
        with tempfile.TemporaryDirectory() as folder:
            out=export_analysis(folder,Recording('test',{}),dynamics=r)
            with np.load(out/'dynamics.npz',allow_pickle=False) as f:
                np.testing.assert_array_equal(f['states'],r['states']);self.assertIn('comparison0_values',f)
            meta=json.loads((out/'dynamics.json').read_text())
            self.assertEqual(meta['comparison_bindings'][0]['channel'],'imu')
            manifest=json.loads((out/'manifest.json').read_text())
            self.assertIn('dynamics.py',manifest['code_sha256'])
            self.assertIn('dynamics_servo_left/servo_splines.npz',manifest['files_sha256'])
            self.assertTrue((out/'dynamics.csv').is_file())
