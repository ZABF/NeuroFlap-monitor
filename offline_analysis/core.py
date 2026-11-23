"""Quality, causal task intervals and residual analysis, using NumPy only."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import csv
import hashlib
import json
from pathlib import Path
from statistics import NormalDist

import numpy as np


@dataclass
class Channel:
    name: str
    time: np.ndarray  # seconds on the explicit dataset time base
    values: np.ndarray
    sessions: np.ndarray = field(default_factory=lambda: np.array([], dtype=int))
    unit: str = ''
    domain: str = 'recording'
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        self.time = np.asarray(self.time, dtype=float).copy()
        self.values = np.asarray(self.values, dtype=float).copy()
        if not len(self.sessions):
            self.sessions = np.ones(len(self.time), dtype=int)
        else:
            self.sessions = np.asarray(self.sessions, dtype=int).copy()
        if not (len(self.time) == len(self.values) == len(self.sessions)):
            raise ValueError('Channel arrays differ in length: ' + self.name)


@dataclass
class Recording:
    label: str
    channels: dict
    metadata: dict = field(default_factory=dict)
    source: str = ''
    source_hash: str = ''


def digest(path):
    with Path(path).open('rb') as stream:
        h=hashlib.sha256()
        for block in iter(lambda:stream.read(1<<20),b''):h.update(block)
        return h.hexdigest()


def recording_from_series(label, series, metadata=None, source='', source_hash=''):
    """Monitor uses ms. Convert all aligned timestamps using one shared origin.

    A channel with any unmapped timestamp uses its *complete* native time axis;
    never mix mapped and native values into one trajectory.
    """
    metadata = dict(metadata or {})
    origin = float(metadata.get('time_origin_unix_us', 0) or 0) / 1e6
    if not origin:
        finite = [np.asarray(d.get('timestamps', []), float) for d in series.values()]
        finite = [a[np.isfinite(a)] for a in finite if len(a)]
        finite = [a for a in finite if len(a)]
        origin = min(a.min() for a in finite)/1000 if finite else 0.
    channels = {}
    for name, d in series.items():
        aligned = np.asarray(d.get('timestamps', []), float)/1000-origin
        raw = np.asarray(d.get('raw_timestamps', []), float)/1000
        unmapped = bool(d.get('unmapped_sessions', ()))
        use_raw = len(raw) == len(aligned) and unmapped
        time = raw if use_raw else aligned
        domain = ('native:' + d.get('clock_domain', 'unknown')) if use_raw else 'aligned'
        cm = {k: v for k, v in d.items() if k not in ['timestamps', 'values', 'raw_timestamps', 'sessions']}
        cm['time_basis'] = 'native source seconds (unmapped)' if use_raw else 'aligned seconds minus recording origin'
        channels[name] = Channel(name, time, d['values'], d.get('sessions', []), d.get('unit', ''), domain, cm)
    metadata['analysis_time_origin_s'] = origin
    if not source_hash:
        fingerprint=hashlib.sha256()
        for name,c in sorted(channels.items()):
            fingerprint.update(name.encode())
            for values in [c.time,c.values,c.sessions]:fingerprint.update(values.tobytes())
        source_hash=fingerprint.hexdigest()
    return Recording(label, channels, metadata, source, source_hash)


def load_recording(path):
    from monitor_csv import read_monitor_csv
    document = read_monitor_csv(path, preserve_invalid=True)
    if not document.series:
        raise ValueError('No sensor series in this NFMonitorCSV')
    return recording_from_series(Path(path).name, document.series, document.metadata, str(Path(path).resolve()), digest(path))


def quality(channel, gap_s=.05, lower=None, upper=None):
    t, v, session = channel.time, channel.values, channel.sessions
    finite_t, finite_v = np.isfinite(t), np.isfinite(v)
    same_session = session[1:] == session[:-1]
    adjacent = finite_t[1:] & finite_t[:-1] & same_session
    dt = np.diff(t)
    positive = dt[adjacent & (dt>0)]
    median = float(np.median(positive)) if len(positive) else None
    events = []
    def event(kind, i, end=None, detail=''):
        events.append(dict(kind=kind, index=int(i), session=int(session[i]),
            start_s=float(t[i]) if finite_t[i] else None,
            end_s=float(end) if end is not None and np.isfinite(end) else None, detail=detail))
    for i in np.flatnonzero(~finite_t): event('invalid_time', i)
    for i in np.flatnonzero(~finite_v): event('invalid_value', i)
    for i in np.flatnonzero(adjacent & (dt<0))+1: event('time_reversal', i, t[i-1])
    for i in np.flatnonzero(adjacent & (dt>gap_s))+1: event('gap', i, t[i-1], f'{dt[i-1]:.6g} s')
    for i in np.flatnonzero(~same_session)+1: event('session_boundary', i)
    duplicates = conflicts = 0
    for sid in np.unique(session):
        idx = np.flatnonzero(finite_t & (session==sid))
        seen = {}
        for i in idx:
            previous = seen.get(t[i])
            if previous is not None:
                duplicates += 1
                conflict = not ((np.isnan(v[i]) and np.isnan(v[previous])) or v[i] == v[previous])
                conflicts += int(conflict)
                event('duplicate_conflict' if conflict else 'duplicate', i)
            else:
                seen[t[i]] = i
    outside = finite_v & (((v<lower) if lower is not None else False) | ((v>upper) if upper is not None else False))
    for i in np.flatnonzero(outside): event('out_of_range', i)
    spans = [float(np.ptp(t[finite_t & (session==sid)])) for sid in np.unique(session) if np.any(finite_t & (session==sid))]
    summary = dict(channel=channel.name, unit=channel.unit, domain=channel.domain, samples=len(v),
        sessions=len(np.unique(session)), invalid_time=int((~finite_t).sum()), invalid_value=int((~finite_v).sum()),
        duplicates=duplicates, duplicate_conflicts=conflicts, reversals=int(np.sum(adjacent & (dt<0))),
        gaps=int(np.sum(adjacent & (dt>gap_s))), out_of_range=int(outside.sum()),
        span_s=sum(spans), median_dt_s=median, median_rate_hz=1/median if median and median>0 else None,
        max_dt_s=float(positive.max()) if len(positive) else None,
        p95_dt_s=float(np.quantile(positive,.95)) if len(positive) else None)
    return dict(summary=summary, events=events, positive_dt=positive,
                config=dict(gap_s=gap_s,lower=lower,upper=upper))


def inspect_recording(recording, gap_s=.05, adaptive=False):
    result={}
    for name,c in recording.channels.items():
        threshold=gap_s
        if adaptive:
            dt=np.diff(c.time);same=c.sessions[1:]==c.sessions[:-1]
            positive=dt[same & np.isfinite(dt) & (dt>0)]
            if len(positive):threshold=max(gap_s,1.5*float(np.median(positive)))
        result[name]=quality(c,threshold)
        result[name]['config'].update(adaptive=adaptive,minimum_gap_s=gap_s)
    return result


def clean_points(channel):
    """Exact duplicates may collapse; conflicting/invalid points remain gaps."""
    rows = []
    for sid in np.unique(channel.sessions):
        idx = np.flatnonzero((channel.sessions==sid) & np.isfinite(channel.time))
        idx = idx[np.argsort(channel.time[idx], kind='stable')]
        if not len(idx): continue
        times, start, count = np.unique(channel.time[idx], return_index=True, return_counts=True)
        values = channel.values[idx[start]].copy()
        for k in np.flatnonzero(count>1):
            group = channel.values[idx[start[k]:start[k]+count[k]]]
            if not np.isfinite(group).all() or np.any(group!=group[0]): values[k] = np.nan
        original=np.flatnonzero((channel.sessions==sid)&np.isfinite(channel.time))
        for k in np.flatnonzero(np.diff(channel.time[original])<0):
            low,high=channel.time[original[k+1]],channel.time[original[k]]
            values[(times>=low)&(times<=high)]=np.nan
        rows.append((int(sid), times, values))
    return rows


def trigger_events(channel, rising=False):
    events=[]
    for sid,t,v in clean_points(channel):
        good=np.isfinite(v)
        if rising:
            good &= np.r_[False, np.isfinite(v[:-1]) & (v[:-1]<=.5)] & (v>.5)
        events.extend((sid,float(x)) for x in t[good])
    return events


def task_intervals(recording, trigger_name, bindings, *, rising=False, max_trigger_age_s=.1):
    """Bindings explicitly declare timestamp anchor; latency timestamps in NF
    task-latency descriptors represent input capture/start, not receipt/end.
    """
    trigger=recording.channels[trigger_name]
    triggers=trigger_events(trigger,rising)
    results=[];warnings=[]
    for binding in bindings:
        channel=recording.channels[binding['channel']]
        if channel.domain!=trigger.domain:
            warnings.append(channel.name+': incompatible clock domain; excluded')
            continue
        scale=float(binding.get('duration_scale',1e-6))
        anchor=binding.get('anchor','start')
        if anchor not in ['start','end']: raise ValueError('Unknown timestamp anchor')
        for sid,t,v in clean_points(channel):
            clocks=np.array([time for session,time in triggers if session==sid])
            if not len(clocks):
                warnings.append(channel.name+f': no trigger in session {sid}')
                continue
            for time,value in zip(t,v):
                duration=value*scale
                if not np.isfinite(duration) or duration<0: continue
                start=time if anchor=='start' else time-duration
                end=start+duration
                k=int(np.searchsorted(clocks,start,side='right')-1)
                if k<0 or start-clocks[k]>max_trigger_age_s: continue
                results.append(dict(task=binding.get('task',channel.name), channel=channel.name,
                    session=sid,trigger_s=float(clocks[k]),start_s=float(start),end_s=float(end),
                    duration_s=float(duration),start_delay_s=float(start-clocks[k]),
                    finish_delay_s=float(end-clocks[k]),trigger_index=k,
                    crosses_next_trigger=bool(k+1<len(clocks) and end>clocks[k+1]),anchor=anchor))
    order=sorted(set(r['task'] for r in results),key=lambda name:np.median([r['start_delay_s'] for r in results if r['task']==name]))
    return dict(intervals=results,triggers=[dict(session=s,time_s=t) for s,t in triggers],order=order,warnings=warnings,
                config=dict(trigger_name=trigger_name,bindings=bindings,rising=rising,max_trigger_age_s=max_trigger_age_s))


def align_residual(measured, reference, bias=None, *, max_gap_s=.05, scale=1., reference_scale=1.,
                   start=None, end=None):
    if measured.domain!=reference.domain or (bias is not None and bias.domain!=measured.domain):
        raise ValueError('Channels use different clock domains; align their clocks before comparing')
    reference_rows={sid:(t,v) for sid,t,v in clean_points(reference)}
    bias_rows={sid:(t,v) for sid,t,v in clean_points(bias)} if bias is not None else {}
    times=[];measurements=[];references=[];biases=[];sessions=[]
    def interpolate(t,v,query):
        out=np.full(len(query),np.nan)
        if not len(t): return out
        at=np.searchsorted(t,query)
        clipped=np.minimum(at,len(t)-1)
        exact=(at<len(t)) & (t[clipped]==query)
        out[exact]=v[clipped[exact]]
        between=(at>0) & (at<len(t)) & ~exact
        ii=np.flatnonzero(between);left=at[ii]-1;right=at[ii]
        ok=np.isfinite(v[left]) & np.isfinite(v[right]) & (t[right]-t[left]<=max_gap_s)
        ii=ii[ok];left=left[ok];right=right[ok]
        weight=(query[ii]-t[left])/(t[right]-t[left])
        out[ii]=v[left]*(1-weight)+v[right]*weight
        return out
    for sid,t,v in clean_points(measured):
        if sid not in reference_rows: continue
        keep=np.ones(len(t),bool)
        if start is not None:keep &= t>=start
        if end is not None:keep &= t<=end
        t=t[keep];v=v[keep]
        r=interpolate(*reference_rows[sid],t)*reference_scale
        b=interpolate(*bias_rows.get(sid,(np.array([]),np.array([]))),t)*reference_scale if bias is not None else np.zeros(len(t))
        times.extend(t);measurements.extend(v*scale);references.extend(r);biases.extend(b);sessions.extend([sid]*len(t))
    t=np.asarray(times);v=np.asarray(measurements);r=np.asarray(references);b=np.asarray(biases);sid=np.asarray(sessions,int)
    good=np.isfinite(t)&np.isfinite(v)&np.isfinite(r)&np.isfinite(b)
    if good.sum()<2:raise ValueError('Fewer than two matched samples; check time base, sessions and maximum interpolation gap')
    return dict(time=t,measurement=v,reference=r,bias=b,residual=v-r-b,valid=good,sessions=sid,
                matching='Reference linearly queried at measurement timestamps; exact matches retained; no extrapolation or interpolation across invalid points/large gaps.')


def describe(values):
    x=np.asarray(values,float);x=x[np.isfinite(x)]
    if len(x)<2:raise ValueError('Need at least two finite residuals')
    mean=float(x.mean());std=float(x.std());center=x-mean;median=float(np.median(x))
    return dict(n=len(x),mean=mean,std=std,rmse=float(np.sqrt(np.mean(x*x))),median=median,
        mad_sigma=float(1.4826*np.median(abs(x-median))),p05=float(np.quantile(x,.05)),p95=float(np.quantile(x,.95)),
        p005=float(np.quantile(x,.005)),p995=float(np.quantile(x,.995)),
        skewness=float(np.mean(center**3)/std**3) if std>1e-20 else None,
        excess_kurtosis=float(np.mean(center**4)/std**4-3) if std>1e-20 else None,
        beyond_3sigma=float(np.mean(abs(center)>3*std)) if std>1e-20 else 0.)


def noise_features(aligned, max_gap_s=.05, model=None, seed=123):
    good=aligned['valid'];x=aligned['residual'][good];description=describe(x)
    hist_range=None
    if np.ptp(x)<max(1.,abs(description['mean']))*1e-10:
        width=max(1e-6,abs(description['mean'])*1e-6)
        hist_range=(description['mean']-width,description['mean']+width)
    hist,bins=np.histogram(x,bins=min(80,max(10,int(np.sqrt(len(x))))),range=hist_range,density=True)
    p=np.linspace(.005,.995,min(501,len(x)))
    qq_x=np.array([NormalDist().inv_cdf(float(q)) for q in p]);qq_y=np.quantile(x,p)
    blocks=[];run=[];t=aligned['time'];session=aligned['sessions'];r=aligned['residual']
    cadence={}
    for sid in np.unique(session):
        tt=t[session==sid];dd=np.diff(tt);dd=dd[(dd>0)&np.isfinite(dd)]
        cadence[sid]=float(np.median(dd)) if len(dd) else None
    for i in range(len(t)):
        nominal=cadence[session[i]]
        delta=t[i]-t[i-1] if i else 0.
        irregular=bool(i and nominal and (delta<.5*nominal or delta>1.5*nominal))
        boundary=(i>0 and (session[i]!=session[i-1] or t[i]<=t[i-1] or delta>max_gap_s or irregular))
        if boundary or not good[i]:
            if run:blocks.append(np.array(run,int));run=[]
        if good[i]:run.append(i)
    if run:blocks.append(np.array(run,int))
    temporal=[]
    for idx in blocks:
        if len(idx)<32:continue
        intervals=np.diff(t[idx]);dt=float(np.median(intervals))
        if dt<=0 or np.sqrt(np.mean((intervals-dt)**2))/dt>.05 or np.max(abs(intervals-dt))/dt>.2:continue
        z=r[idx]-r[idx].mean();den=float(z@z)
        if den<1e-25:continue
        nfft=1<<(2*len(z)-1).bit_length();ft=np.fft.rfft(z,n=nfft)
        acf=np.fft.irfft(ft*np.conjugate(ft),n=nfft)[:min(101,len(z))]/den
        nper=min(256,len(z));window=np.hanning(nper);spectra=[]
        for k in range(0,len(z)-nper+1,max(1,nper//2)):
            part=z[k:k+nper];part=part-part.mean()
            ps=abs(np.fft.rfft(part*window))**2/(np.sum(window**2)/dt)
            if nper%2==0:ps[1:-1]*=2
            else:ps[1:]*=2
            spectra.append(ps)
        temporal.append(dict(start_s=float(t[idx[0]]),end_s=float(t[idx[-1]]),session=int(session[idx[0]]),n=len(idx),dt_s=dt,
            lag_s=np.arange(len(acf))*dt,acf=acf,frequency_hz=np.fft.rfftfreq(nper,dt),psd=np.mean(spectra,axis=0)))
    model_data=None
    if model:
        kind=model.get('kind','gaussian');sigma=float(model.get('sigma',description['std']));mu=float(model.get('mean',0))
        if sigma<0:raise ValueError('Model sigma must be nonnegative')
        rng=np.random.default_rng(seed);n=len(x)
        if kind=='gaussian':generated=rng.normal(mu,sigma,n)
        elif kind=='student_t':
            df=float(model.get('df',4))
            if df<=2:raise ValueError('Student-t df must exceed 2 for specified finite standard deviation')
            generated=mu+sigma*np.sqrt((df-2)/df)*rng.standard_t(df,n)
        elif kind=='ar1':
            rho=float(model.get('rho',.8))
            if abs(rho)>=1:raise ValueError('AR(1) rho must be between -1 and 1')
            generated=np.empty(n);generated[0]=rng.normal(0,sigma)
            innovation=rng.normal(0,sigma*np.sqrt(1-rho*rho),n)
            for i in range(1,n):generated[i]=rho*generated[i-1]+innovation[i]
            generated+=mu
        else:raise ValueError('Unknown noise model')
        mh,_=np.histogram(generated,bins=bins,density=False)
        # Normalize against all generated samples, including outside displayed range.
        density=mh/(n*np.diff(bins))
        model_data=dict(config=dict(model),seed=seed,summary=describe(generated),hist_density=density,
            quantiles=np.quantile(generated,p),expected_acf=np.array([float(model.get('rho',.8))**k if kind=='ar1' else float(k==0) for k in range(101)]))
    return dict(summary=description,hist_density=hist,hist_edges=bins,qq_normal=qq_x,qq_sample=qq_y,
        quantile_p=p,temporal=temporal,continuous_blocks=len(blocks),model=model_data,
        temporal_note='Only >=32-point blocks, RMS dt jitter <=5% and max <=20%; each block demeaned; no gap/session bridging. PSD is one-sided Hann-window Welch density. Model comparison is descriptive, not a fitted or validated calibration.')


def _vqf_quat_to_euler(quat):
    """Return XYZ roll/pitch/yaw radians from scalar-first VQF quaternions."""
    q=np.asarray(quat,float);w,x,y,z=q.T
    sinr=2*(w*x+y*z);cosr=1-2*(x*x+y*y);roll=np.arctan2(sinr,cosr)
    sinp=np.clip(2*(w*y-z*x),-1.,1.);pitch=np.arcsin(sinp)
    siny=2*(w*z+x*y);cosy=1-2*(y*y+z*z);yaw=np.arctan2(siny,cosy)
    return np.column_stack((roll,pitch,yaw))


def _strict_vqf_vector(channels, max_match_gap_s=.002):
    """Align independently timestamped XYZ channels without fabricating samples."""
    if len(channels)!=3:raise ValueError('VQF needs exactly three channels per vector')
    base=channels[0];times=[];values=[];sessions=[]
    for i,t in enumerate(base.time):
        if not np.isfinite(t):continue
        row=[];ok=True;sid=int(base.sessions[i])
        for c in channels:
            at=int(np.searchsorted(c.time,t))
            candidates=[j for j in (at-1,at) if 0<=j<len(c.time)]
            if not candidates:ok=False;break
            j=min(candidates,key=lambda j:abs(c.time[j]-t))
            if (abs(c.time[j]-t)>max_match_gap_s or int(c.sessions[j])!=sid or not np.isfinite(c.values[j])):
                ok=False;break
            row.append(float(c.values[j]))
        if ok:times.append(float(t));values.append(row);sessions.append(sid)
    if len(times)<2:raise ValueError('VQF found fewer than two common finite XYZ samples')
    return np.asarray(times),np.asarray(values),np.asarray(sessions,int)


def offline_vqf(recording, gyro_names, acc_names, mag_names=None, *, max_match_gap_s=.002,
                min_block_samples=32, params=None, gyro_scale=None, acc_scale=None,
                mag_scale=None):
    """Run the published VQF acausal/offline implementation on contiguous blocks.

    VQF requires a contiguous, uniform-rate array. This adapter aligns XYZ
    channels on existing timestamps, splits sessions/gaps, and runs each block
    independently; it never interpolates or bridges missing data. The returned
    quaternions are scalar-first [w,x,y,z], body-to-world as defined by VQF.
    ``vqf==2.1.2`` is an explicit runtime dependency. Future samples are used,
    so this result is diagnostic/offline-only and cannot represent a real-time
    estimator.
    """
    try:
        import vqf
    except ImportError as error:
        raise RuntimeError('Offline VQF requires the vqf package (install vqf==2.1.2)') from error
    gyro=[recording.channels[n] for n in gyro_names];acc=[recording.channels[n] for n in acc_names]
    def infer_scale(channels,kind,explicit):
        if explicit is not None:return float(explicit)
        unit=' '.join(c.unit.lower() for c in channels)
        if kind=='gyro' and ('dps' in unit or 'deg' in unit):return np.pi/180.
        if kind=='acc' and (unit.strip()=='g g g' or unit.strip().endswith(' g') or unit.strip()=='g'):return 9.80665
        return 1.
    gyro_factor=infer_scale(gyro,'gyro',gyro_scale);acc_factor=infer_scale(acc,'acc',acc_scale)
    gt,g,s=_strict_vqf_vector(gyro,max_match_gap_s);at,a,sa=_strict_vqf_vector(acc,max_match_gap_s)
    # Use the gyro clock, matching acceleration by nearest timestamp/session.
    rows=[];acc_rows=[]
    for i,t in enumerate(gt):
        at_idx=int(np.searchsorted(at,t));cand=[j for j in (at_idx-1,at_idx) if 0<=j<len(at)]
        if not cand:continue
        j=min(cand,key=lambda j:abs(at[j]-t))
        if abs(at[j]-t)>max_match_gap_s or sa[j]!=s[i]:continue
        rows.append(i);acc_rows.append(j)
    if len(rows)<2:raise ValueError('VQF gyro/accel timestamps do not overlap')
    gt=gt[rows];g=g[rows]*gyro_factor;a=a[acc_rows]*acc_factor;s=s[rows]
    mag=None
    if mag_names:
        mag_channels=[recording.channels[n] for n in mag_names];mt,m,ms=_strict_vqf_vector(mag_channels,max_match_gap_s)
        m=m*infer_scale(mag_channels,'mag',mag_scale)
    dt=np.diff(gt);positive=dt[(dt>0)&np.isfinite(dt)]
    if not len(positive):raise ValueError('VQF has no positive sample interval')
    Ts=float(np.median(positive));blocks=[];start=0
    for i in range(1,len(gt)):
        if s[i]!=s[i-1] or gt[i]<=gt[i-1] or gt[i]-gt[i-1]>1.5*Ts:
            if i-start>=min_block_samples:blocks.append((start,i))
            start=i
    if len(gt)-start>=min_block_samples:blocks.append((start,len(gt)))
    if not blocks:raise ValueError(f'No contiguous VQF block has {min_block_samples} samples')
    fields=dict(time_s=[],session=[],quat6D=[],bias=[],biasSigma=[],restDetected=[],euler_xyz=[])
    if mag_names:fields.update(quat9D=[],delta=[],magDistDetected=[])
    for lo,hi in blocks:
        block_mag=None
        if mag_names:
            block_mag=np.empty((hi-lo,3),float);block_mag[:]=np.nan
            for k,t in enumerate(gt[lo:hi]):
                j=int(np.searchsorted(mt,t));cand=[q for q in (j-1,j) if 0<=q<len(mt)]
                if cand:
                    q=min(cand,key=lambda q:abs(mt[q]-t))
                    if abs(mt[q]-t)<=max_match_gap_s and ms[q]==s[lo+k]:block_mag[k]=m[q]
            if not np.isfinite(block_mag).all():block_mag=None
        out=vqf.offlineVQF(np.asarray(g[lo:hi],float),np.asarray(a[lo:hi],float),block_mag,Ts,params)
        q6=np.asarray(out['quat6D'],float)
        fields['time_s'].extend(gt[lo:hi]);fields['session'].extend(s[lo:hi]);fields['quat6D'].extend(q6)
        fields['bias'].extend(np.asarray(out['bias'],float));fields['biasSigma'].extend(np.asarray(out['biasSigma'],float));fields['restDetected'].extend(np.asarray(out['restDetected'],bool));fields['euler_xyz'].extend(_vqf_quat_to_euler(q6))
        if mag_names:
            if 'quat9D' not in out:raise ValueError('VQF did not return 9D output; check finite magnetometer alignment')
            fields['quat9D'].extend(np.asarray(out['quat9D'],float));fields['delta'].extend(np.asarray(out['delta'],float));fields['magDistDetected'].extend(np.asarray(out['magDistDetected'],bool))
    result={k:np.asarray(v) for k,v in fields.items()}
    result.update(dict(Ts=Ts,blocks=np.asarray(blocks,int),sample_count=len(result['time_s']),
        mode='offline_acausal_bidirectional',future_samples_used=True,magnetometer_used=bool(mag_names),
        gyro_channels=list(gyro_names),acc_channels=list(acc_names),mag_channels=list(mag_names or []),
        max_match_gap_s=max_match_gap_s,min_block_samples=min_block_samples,
        gyro_scale=gyro_factor,acc_scale=acc_factor,mag_scale=(infer_scale(mag_channels,'mag',mag_scale) if mag_names else None),
        limitations=['VQF is offline/acausal and uses future samples.',
                     'Blocks are run independently; no gap/session is bridged.',
                     'No absolute yaw reference exists in 6D mode; yaw remains an integrated heading.']))
    return result


def residual_covariance(recording,bindings,max_gap_s=.05):
    """Match residual axes at exact (session,timestamp); no invented covariance."""
    columns=[];names=[]
    for b in bindings:
        aligned=align_residual(recording.channels[b['measured']],recording.channels[b['reference']],
            recording.channels.get(b.get('bias')),max_gap_s=max_gap_s,
            scale=b.get('scale',1.),reference_scale=b.get('reference_scale',1.),
            start=b.get('start'),end=b.get('end'))
        columns.append({(int(s),float(t)):float(v) for s,t,v in zip(aligned['sessions'][aligned['valid']],
            aligned['time'][aligned['valid']],aligned['residual'][aligned['valid']])})
        names.append(b['measured'])
    keys=sorted(set.intersection(*(set(c) for c in columns))) if columns else []
    if len(keys)<2:raise ValueError('Axes have fewer than two exact simultaneous samples')
    x=np.array([[column[key] for column in columns] for key in keys])
    covariance=np.atleast_2d(np.cov(x,rowvar=False,ddof=0));std=np.sqrt(np.diag(covariance))
    denom=np.outer(std,std);correlation=np.divide(covariance,denom,out=np.full_like(covariance,np.nan),where=denom>0)
    return dict(channels=names,n=len(keys),mean=x.mean(0),covariance=covariance,correlation=correlation,
        matching='Exact same measurement timestamp and session across axes, no cross-axis interpolation; population ddof=0')


def load_paired_npz(sensor_path,joint_path):
    """Accept the standalone sensor/Joint handoff schema without project imports."""
    with np.load(sensor_path,allow_pickle=False) as f:s={k:f[k] for k in f.files}
    with np.load(joint_path,allow_pickle=False) as f:j={k:f[k] for k in f.files}
    sm=json.loads(str(s.pop('metadata_json')));jm=json.loads(str(j.pop('metadata_json')))
    if sm.get('schema')!='sensor_joint_native_v1' or sm['pair_id']!=jm['pair_id']:raise ValueError('Unsupported/mismatched paired dataset')
    if digest(sensor_path)!=jm['sensor_file_sha256']:raise ValueError('Sensor dataset fingerprint does not match Joint')
    for key in ['sample_id','recording_id','sensor_id','axis_id','time_s']:
        if not np.array_equal(s[key],j[key]):raise ValueError('Paired dataset row identity mismatch: '+key)
    n=len(s['sample_id'])
    if any(np.ndim(value)==0 or len(value)!=n for data in [s,j] for value in data.values()):
        raise ValueError('Paired dataset arrays differ in length')
    if not np.array_equal(s['sample_id'],np.arange(n)):
        raise ValueError('Paired sample IDs must be complete and consecutive')
    jm['joint_file_sha256']=digest(joint_path)
    return s,j,sm,jm


def paired_recording(pair,recording_id):
    s,j,sm,jm=pair;channels={}
    for sid,sensor in enumerate(sm['sensors']):
        for axis in range(2 if sensor=='uwb' else 3):
            take=(s['recording_id']==recording_id)&(s['sensor_id']==sid)&(s['axis_id']==axis)
            if not take.any():continue
            valid=s['valid_measurement'][take]&~s['clock_quarantined'][take]&~s['calibration_active_guard'][take]
            t=s['time_s'][take];epochs=j['epoch'][take]
            for suffix,values in [('measured',s['measurement_si'][take]),('joint',j['signal_si'][take]),('bias',j['bias_si'][take])]:
                values=values.astype(float,copy=True);values[~valid | ~j['covered'][take]]=np.nan
                name=sensor+'_'+'xyz'[axis]+'.'+suffix
                channels[name]=Channel(name,t,values,epochs,sm['units'][sid],metadata={'paired':True})
    return Recording(sm['recordings'][recording_id],channels,dict(pair_id=sm['pair_id'],reference='same-source Joint fit, not independent truth',
        sensor_file_sha256=jm['sensor_file_sha256'],joint_file_sha256=jm['joint_file_sha256']))


def jsonable(value):
    if isinstance(value,np.ndarray):return jsonable(value.tolist())
    if isinstance(value,np.generic):return jsonable(value.item())
    if isinstance(value,dict):return {str(k):jsonable(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):return [jsonable(v) for v in value]
    if isinstance(value,float) and not np.isfinite(value):return None
    return value


def export_analysis(parent,recording,quality_results=None,timing=None,noise=None,config=None,comparison=None):
    """New immutable run directory; no captures or previous attempts overwritten."""
    run_id=datetime.now(timezone.utc).strftime('analysis_%Y%m%dT%H%M%S_%fZ')
    out=Path(parent)/run_id;out.mkdir(parents=True,exist_ok=False)
    def save(name,value):
        (out/name).write_text(json.dumps(jsonable(value),ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    def table(name,rows):
        if not rows:return
        with (out/name).open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    if quality_results:
        save('quality.json',quality_results);table('quality_summary.csv',[r['summary'] for r in quality_results.values()])
        table('quality_events.csv',[dict(channel=name,**e) for name,r in quality_results.items() for e in r['events']])
    if timing:
        save('timing.json',timing);table('task_intervals.csv',timing['intervals'])
    if noise:
        save('noise.json',noise)
        a=noise['aligned'];table('residual.csv',[dict(time_s=float(a['time'][i]),session=int(a['sessions'][i]),
            measurement=float(a['measurement'][i]),reference=float(a['reference'][i]),bias=float(a['bias'][i]),
            residual=float(a['residual'][i]),valid=bool(a['valid'][i])) for i in range(len(a['time']))])
    if comparison:save('comparison.json',comparison)
    if not recording.source:
        snapshot={};descriptors={}
        for index,(name,c) in enumerate(recording.channels.items()):
            prefix=f'channel{index}'
            for key,value in [('time_s',c.time),('values',c.values),('sessions',c.sessions)]:snapshot[prefix+'_'+key]=value
            descriptors[prefix]=dict(name=name,unit=c.unit,domain=c.domain,metadata=c.metadata)
        snapshot['metadata_json']=np.array(json.dumps(jsonable(descriptors),ensure_ascii=False))
        np.savez_compressed(out/'source_snapshot.npz',**snapshot)
    effective_config=dict(config or {})
    if quality_results:effective_config['quality']={name:r['config'] for name,r in quality_results.items()}
    if timing:effective_config['timing']=timing['config']
    if noise:effective_config['noise']=noise['config']
    save('manifest.json',dict(analysis_id=run_id,recording=recording.label,source=recording.source,
        source_hash=recording.source_hash,metadata=recording.metadata,config=effective_config,
        code_sha256={p.name:digest(p) for p in [Path(__file__),Path(__file__).parents[1]/'monitor_csv.py',Path(__file__).parents[1]/'ui/analysis_window.py']},
        files_sha256={p.name:digest(p) for p in out.iterdir() if p.is_file()},
        limitations='Joint residuals are same-source fit differences, not independent sensor truth. Timeline order is time-based association, not proof of task dependency.'))
    return out
