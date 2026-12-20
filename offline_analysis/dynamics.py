"""Portable exp003 discrete dynamics inference; no training/JAX dependency.

Semantics match the released model's code/inference.py and code/model.py:
hidden(t) predicts the held output for [t,t+10ms], RK4 advances the physical
state, then the GRU consumes predicted state(t+10ms) and next measured servo.
"""
from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np
from scipy.special import expit, ndtr
from scipy.spatial.transform import Rotation
from scipy.interpolate import BSpline

from .core import digest

DT = .01
GRAVITY = np.array([0., 0., -9.80665])
INPUT_NAMES = ['theta_left_rad', 'theta_right_rad', 'theta_dot_left_rad_s',
               'theta_dot_right_rad_s', 'rotation6d_col1_xyz', 'rotation6d_col2_xyz',
               'velocity_body_xyz', 'omega_body_xyz']
STATE_LAYOUT = ['quaternion_wxyz_world_from_body', 'omega_body_xyz_rad_s',
                'velocity_world_xyz_m_s', 'position_world_xyz_m']
# Groups available in the UI; each component is also a separately named exported curve.
GROUPS = {
    'attitude_deg': ('姿态 · roll / pitch / yaw', 'deg', ['roll', 'pitch', 'yaw']),
    'omega_body': ('机体系角速度', 'rad/s', list('xyz')),
    'velocity_body': ('机体系速度', 'm/s', list('xyz')),
    'velocity_world': ('世界系速度', 'm/s', list('xyz')),
    'position_world': ('世界系位置', 'm', list('xyz')),
    'specific_force_body': ('网络输出 · 机体系比力', 'm/s²', list('xyz')),
    'alpha_body': ('网络输出 · 机体系角加速度', 'rad/s²', list('xyz')),
    'acceleration_world': ('世界系线加速度', 'm/s²', list('xyz')),
    'acceleration_body': ('机体系线加速度', 'm/s²', list('xyz')),
    'velocity_body_derivative': ('机体系速度分量的时间导数', 'm/s²', list('xyz')),
    'servo_angle_deg': ('拟合舵角 · 左 / 右', 'deg', ['left', 'right']),
    'servo_velocity_deg_s': ('拟合舵角速度 · 左 / 右', 'deg/s', ['left', 'right']),
}


@dataclass
class DynamicsModel:
    parameters: dict
    normalizer: dict
    config: dict
    provenance: dict


def load_model(folder):
    """Load numeric weights only. Never execute Python from a model package."""
    folder = Path(folder).expanduser().resolve()
    config = json.loads((folder/'model_config.json').read_text())
    if (config.get('family') != 'dynamics_discrete' or config.get('experiment_id') != 'exp003_next_2s_quality'
            or config.get('input_size') != 16 or config.get('hidden_size') != 64
            or config.get('head_hidden') != 32 or config.get('history_frames') != 50
            or config.get('tf_target_offset_frames') != 1 or config.get('dt_s') != DT
            or config.get('input_names') != INPUT_NAMES or config.get('state_layout') != STATE_LAYOUT
            or config.get('output_names') != ['specific_force_body_xyz_m_s2', 'angular_acceleration_body_xyz_rad_s2']
            or config.get('output_semantics') != 'hidden after x_t predicts y_(t+1), held over [t,t+1]; update hidden after advancing body'):
        raise ValueError('当前仅支持 exp003 最新16D离散动力学模型包（next语义、100 Hz、50帧历史）。')
    paths = ['model.npz', 'normalizer.json', 'model_config.json']
    hashes = {name: digest(folder/name) for name in paths}
    manifest_path = folder/'manifest.json'
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        expected = dict(manifest.get('files_sha256', {}))
        expected.setdefault('model.npz', manifest.get('model_sha256'))
        expected.setdefault('normalizer.json', manifest.get('normalizer_sha256'))
        for name, actual in hashes.items():
            if expected.get(name) and expected[name] != actual:
                raise ValueError('模型包哈希校验失败：'+name)
    with np.load(folder/'model.npz', allow_pickle=False) as f:
        p = {key[2:]: f[key].astype(float) for key in f.files if key.startswith('p_')}
    shapes = dict(wi=(192,16),wh=(192,64),bi=(192,),bh=(192,))
    for k in 'fa': shapes.update({k+'w': (32,64), k+'b': (32,), k+'o': (3,32), k+'c': (3,)})
    if any(k not in p or p[k].shape != shape or not np.isfinite(p[k]).all() for k,shape in shapes.items()):
        raise ValueError('动力学权重形状或数值无效')
    norm = {k: np.asarray(v,float) for k,v in json.loads((folder/'normalizer.json').read_text()).items()}
    for k,size in [('im',16),('is',16),('om',6),('os',6)]:
        if k not in norm or norm[k].shape != (size,) or not np.isfinite(norm[k]).all():
            raise ValueError('动力学归一化配置无效：'+k)
    if np.any(norm['is']<=0) or np.any(norm['os']<=0):
        raise ValueError('归一化尺度必须为正')
    return DynamicsModel(p,norm,config,dict(folder=str(folder),files_sha256=hashes,
        experiment_id=config['experiment_id'],seed=config.get('seed'),
        backend='NumPy float64; exact GELU; RK4 16 substeps per 10ms'))


def normalize_q(q):
    length = np.linalg.norm(q)
    if not np.isfinite(length) or length < 1e-12:
        raise FloatingPointError('无效四元数；递推已停止')
    return q/length


def rotate(q,v):
    q=normalize_q(q);c=2*np.cross(q[1:],v)
    return v+q[0]*c+np.cross(q[1:],c)


def inverse(q,v):
    return rotate(q*np.array([1,-1,-1,-1]),v)


def features(state,control,norm):
    w,x,y,z=normalize_q(state[:4])
    r6=np.array([1-2*(y*y+z*z),2*(x*y+w*z),2*(x*z-w*y),
                 2*(x*y-w*z),1-2*(x*x+z*z),2*(y*z+w*x)])
    raw=np.r_[control,r6,inverse(state[:4],state[7:10]),state[4:7]]
    return (raw-norm['im'])/norm['is']


def gates(p,h,x):
    ir,iz,inn=np.split(p['wi']@x+p['bi'],3)
    hr,hz,hn=np.split(p['wh']@h+p['bh'],3)
    n=np.tanh(inn+expit(ir+hr)*hn);z=expit(iz+hz)
    return z*h+(1-z)*n


def head(p,h,norm):
    def branch(k):
        x=p[k+'w']@h+p[k+'b']
        return p[k+'o']@(x*ndtr(x))+p[k+'c']
    return np.r_[branch('f'),branch('a')]*norm['os']+norm['om']


def physical(s,held):
    q,w,v=s[:4],s[4:7],s[7:10]
    dq=.5*np.r_[-np.dot(q[1:],w),q[0]*w+np.cross(q[1:],w)]
    return np.r_[dq,held[3:],rotate(q,held[:3])+GRAVITY,v]


def step(model,state,h,servo_next):
    held=head(model.parameters,h,model.normalizer)
    state=state.copy();dt=DT/16
    for _ in range(16):
        a=physical(state,held);b=physical(state+dt*a/2,held)
        c=physical(state+dt*b/2,held);d=physical(state+dt*c,held)
        state+=dt*(a+2*b+2*c+d)/6
        state[:4]=normalize_q(state[:4])
    h=gates(model.parameters,h,features(state,servo_next,model.normalizer))
    return state,h,held


def initial_state(attitude_deg=(0,0,0),velocity_body=(0,0,0),omega_body=(0,0,0),position_world=(0,0,0)):
    """XYZ roll,pitch,yaw; world-from-body rotation, world Z up."""
    values=np.asarray([attitude_deg,velocity_body,omega_body,position_world],float)
    if values.shape!=(4,3) or not np.isfinite(values).all():
        raise ValueError('初始姿态、速度、角速度、位置必须是有限三轴值')
    xyzw=Rotation.from_euler('xyz',attitude_deg,degrees=True).as_quat()
    q=xyzw[[3,0,1,2]]
    return np.r_[q,omega_body,rotate(q,velocity_body),position_world]


def common_intervals(left,right):
    if left['domain']!=right['domain'] or left['domain'].startswith('native:'):
        raise ValueError('左右舵角需要相同且已对齐的录制时钟')
    result=[]
    for a in left['blocks']:
        for b in right['blocks']:
            lo,hi=max(a['start_s'],b['start_s']),min(a['end_s'],b['end_s'])
            if hi-lo>=DT:
                # Source channels may maintain separate session counters. Their
                # aligned timestamp overlap, domain and individual spline blocks
                # determine whether a joint support interval exists.
                result.append(dict(start_s=lo,end_s=hi,left=a,right=b,session=(a['session'],b['session'])))
    # Overlapping clock epochs are ambiguous even if their session labels match.
    result.sort(key=lambda r:r['start_s'])
    if any(b['start_s']<a['end_s']-1e-9 for a,b in zip(result,result[1:])):
        raise ValueError('左右舵角存在时间回退或重叠时段，无法唯一匹配；请先选择单一录制时段')
    return result


def _servo_values(result,block,t):
    prefix=block['prefix'];arrays=result['spline_arrays']
    spline=BSpline(arrays[prefix+'_knots'],arrays[prefix+'_coefficients'],block['degree'],extrapolate=False)
    return np.column_stack([spline(t),spline(t,1)])


def rollout(model,left,right,*,start_s=None,duration_s=10.,state=None,history=None):
    """One continuous overlap only; hidden/state never jump a data gap.

    history=None repeats the initial full input 50 times (explicit approximation).
    An optional [50,16] physical-unit history ends at the chosen initial state.
    """
    if not np.isfinite(duration_s) or duration_s<DT or duration_s>600:
        raise ValueError('递推时长需在0.01至600秒之间')
    intervals=common_intervals(left,right)
    if not intervals:raise ValueError('左右拟合舵角没有共同连续有效区间')
    if start_s is None:
        interval=max(intervals,key=lambda r:r['end_s']-r['start_s'])
        start_s=interval['start_s']
    else:
        if not np.isfinite(start_s):raise ValueError('起始时间必须有限')
        matches=[r for r in intervals if r['start_s']-1e-9<=start_s<=r['end_s']-DT+1e-9]
        if len(matches)!=1:raise ValueError('起始时间不在唯一的左右舵角共同有效区间内')
        interval=matches[0];start_s=max(start_s,interval['start_s'])
    count=min(int(np.floor((duration_s+1e-9)/DT)),int(np.floor((interval['end_s']-start_s+1e-9)/DT)))
    if count<1:raise ValueError('所选舵角连续区间不足10ms')
    t=start_s+np.arange(count+1)*DT
    lv=_servo_values(left,interval['left'],t);rv=_servo_values(right,interval['right'],t)
    control=np.deg2rad(np.column_stack([lv[:,0],rv[:,0],lv[:,1],rv[:,1]]))
    if not np.isfinite(control).all():raise ValueError('递推输入包含未支持的舵角缺口')
    state=initial_state() if state is None else np.asarray(state,float).copy()
    if state.shape!=(13,) or not np.isfinite(state).all():raise ValueError('初始状态需要13个有限值')
    state[:4]=normalize_q(state[:4]);original_state=state.copy()
    h=np.zeros(64)
    if history is None:
        warm=np.tile(features(state,control[0],model.normalizer),(50,1))
        history_policy='initial full input repeated for 50 frames; approximate hidden initialization'
    else:
        history=np.asarray(history,float)
        if history.shape!=(50,16) or not np.isfinite(history).all():raise ValueError('历史输入需要[50,16]有限值')
        # The last input must represent the actual initial state/control.
        warm=(history-model.normalizer['im'])/model.normalizer['is']
        if not np.allclose(warm[-1],features(state,control[0],model.normalizer),atol=1e-4,rtol=1e-4):
            raise ValueError('历史最后一帧与递推初态/初始舵角不一致')
        history_policy='provided 50 physical-unit input frames ending at initial state'
    for x in warm:h=gates(model.parameters,h,x)
    states=[state.copy()];outputs=[np.full(6,np.nan)]
    for i in range(count):
        with np.errstate(over='raise',invalid='raise',divide='raise'):
            state,h,held=step(model,state,h,control[i+1])
        if not np.isfinite(np.r_[state,h,held]).all():
            raise FloatingPointError(f'递推在 {t[i+1]:.6f}s 产生非有限值，已停止')
        states.append(state.copy());outputs.append(held)
    states=np.asarray(states);outputs=np.asarray(outputs)
    q=states[:,:4];vbody=np.array([inverse(s[:4],s[7:10]) for s in states])
    aworld=np.array([rotate(qq,f)+GRAVITY for qq,f in zip(q,outputs[:,:3])])
    abody=np.array([f+inverse(qq,GRAVITY) for qq,f in zip(q,outputs[:,:3])])
    # Euler is a display representation only. Integration uses quaternions.
    angles=Rotation.from_quat(q[:,[1,2,3,0]]).as_euler('xyz',degrees=True)
    fields=dict(attitude_deg=angles,omega_body=states[:,4:7],velocity_body=vbody,
        velocity_world=states[:,7:10],position_world=states[:,10:13],
        specific_force_body=outputs[:,:3],alpha_body=outputs[:,3:],acceleration_world=aworld,
        acceleration_body=abody,velocity_body_derivative=abody-np.cross(states[:,4:7],vbody),
        servo_angle_deg=np.column_stack([lv[:,0],rv[:,0]]),servo_velocity_deg_s=np.column_stack([lv[:,1],rv[:,1]]))
    return dict(time_s=t,session=list(interval['session']),states=states,held_outputs=outputs,fields=fields,
        model=model.provenance,model_config=model.config,normalizer=model.normalizer,
        config=dict(start_s=float(start_s),requested_duration_s=duration_s,actual_duration_s=float(t[-1]-t[0]),
            dt_s=DT,initial_state=original_state,history_policy=history_policy,
            history_inputs=(history if history is not None else None),
            left_channel=left['channel'],right_channel=right['channel'],
            left_servo_config=left['config'],right_servo_config=right['config']),
        clipped_at_support_boundary=duration_s>interval['end_s']-start_s+1e-9,
        comparisons=[],limitations=[
            'Open-loop body prediction driven by fitted measured servo, not command prediction.',
            'Default repeated-initial-input GRU warmup approximates unavailable real history.',
            'World Z up; gravity [0,0,-9.80665]; quaternion wxyz world-from-body.',
            'Euler display wraps at +/-180deg and has gimbal-lock singularities.',
            'Held network output is stored at interval RIGHT endpoint; initial row is NaN.',
            'No restart/interpolation through unsupported servo gaps; long-horizon drift accumulates.'])


def export_dynamics(out,result):
    import csv
    from .core import jsonable
    from .servo_export import export_servo_fit
    metadata={k:v for k,v in result.items() if k not in ['time_s','states','held_outputs','fields','servo_fits','comparisons']}
    metadata['field_descriptors']={k:dict(label=label,unit=unit,components=axes) for k,(label,unit,axes) in GROUPS.items()}
    metadata['comparison_bindings']=[{k:v for k,v in c.items() if k not in ('time_s','values','sessions')} for c in result['comparisons']]
    (out/'dynamics.json').write_text(json.dumps(jsonable(metadata),ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    arrays=dict(time_s=result['time_s'],states=result['states'],held_outputs=result['held_outputs'],**result['fields'])
    for i,c in enumerate(result['comparisons']):
        arrays[f'comparison{i}_time_s']=c['time_s'];arrays[f'comparison{i}_values']=c['values'];arrays[f'comparison{i}_sessions']=c['sessions']
    np.savez_compressed(out/'dynamics.npz',**arrays)
    names=['time_s'];columns=[result['time_s']]
    for group,(_,unit,axes) in GROUPS.items():
        for j,axis in enumerate(axes):names.append(group+'_'+axis);columns.append(result['fields'][group][:,j])
    for j,axis in enumerate('wxyz'):names.append('quaternion_'+axis);columns.append(result['states'][:,j])
    with (out/'dynamics.csv').open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.writer(f);w.writerow(names);w.writerows(zip(*columns))
    for side,fit in result.get('servo_fits',{}).items():
        folder=out/('dynamics_servo_'+side);folder.mkdir()
        export_servo_fit(folder,fit)
