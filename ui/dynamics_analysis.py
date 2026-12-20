"""Compact Analysis page for fitted-servo driven offline body prediction."""
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt5.QtWidgets import (
    QWidget,QVBoxLayout,QHBoxLayout,QFormLayout,QGridLayout,QLabel,QPushButton,
    QLineEdit,QCheckBox,QFileDialog,
)

from offline_analysis.dynamics import GROUPS,load_model,rollout,initial_state
from offline_analysis.core import clean_points
from ui.analysis_window import _combo,_spin,_Fold,_hint,_plot,_primary


def default_model_folder():
    # Convenience discovery for a sibling checkout; users may load any copied package.
    for parent in Path(__file__).resolve().parents:
        base=parent/'NeuroFlap_Modeling/assets/models/dynamics_discrete/exp003_next_2s_quality'
        matches=sorted(base.glob('*/seed11/model_config.json'))
        if matches:return str(matches[0].parent)
    return ''


class DynamicsPage(QWidget):
    def __init__(self,owner):
        super().__init__();self.owner=owner;self.result=None;self.references={}
        layout=QVBoxLayout(self)
        layout.addWidget(_hint('拟合实测舵角 → 动力学网络 → 姿态 / 速度 / 位置。预测全程不回灌机身实测状态。'))
        modelrow=QHBoxLayout();modelrow.addWidget(QLabel('模型包'))
        self.model_path=QLineEdit(default_model_folder());self.model_path.setPlaceholderText('选择 exp003 的 seed 模型目录')
        modelrow.addWidget(self.model_path,1);browse=QPushButton('选择…');browse.clicked.connect(self.browse_model);modelrow.addWidget(browse)
        layout.addLayout(modelrow)
        sources=QHBoxLayout();sources.addWidget(QLabel('左舵拟合来源'));self.left=_combo();sources.addWidget(self.left,1)
        sources.addWidget(QLabel('右舵拟合来源'));self.right=_combo();sources.addWidget(self.right,1)
        self.run_button=QPushButton('开始递推');_primary(self.run_button);self.run_button.clicked.connect(self.run)
        sources.addWidget(self.run_button);layout.addLayout(sources)
        settings=_Fold('初始状态与递推设置');form=QFormLayout()
        self.auto_start=QCheckBox('从最长共同连续舵角区间的起点开始');self.auto_start.setChecked(True)
        self.start=_spin(0,-1e9,1e9);self.start.setEnabled(False);self.auto_start.toggled.connect(lambda checked:self.start.setEnabled(not checked))
        self.duration=_spin(10,.01,600,2)
        form.addRow('',self.auto_start);form.addRow('起始录制时间（秒）',self.start);form.addRow('递推时长（秒）',self.duration)
        settings.content.addLayout(form)
        grid=QGridLayout();self.initial={}
        for row,(key,label) in enumerate([('attitude_deg','姿态 roll / pitch / yaw（deg）'),('velocity_body','机体系速度 xyz（m/s）'),
                ('omega_body','机体系角速度 xyz（rad/s）'),('position_world','世界系位置 xyz（m）')]):
            grid.addWidget(QLabel(label),row,0);self.initial[key]=[_spin(0,-1e6,1e6) for _ in range(3)]
            for i,spin in enumerate(self.initial[key]):grid.addWidget(spin,row,i+1)
        settings.content.addLayout(grid)
        settings.content.addWidget(_hint('世界系 Z 向上。GRU 默认将初始完整输入重复预热50帧，属于近似初始化；开头误差可能受历史缺失影响。左右舵角沿用“舵角拟合质量”页的单位、缺口和平滑设置；缺少匹配结果时自动拟合。遇到支持区间终点停止。'))
        layout.addWidget(settings)
        self.summary=_hint('选择模型包、左右实测舵角与初始状态，然后递推。');layout.addWidget(self.summary)
        row=QHBoxLayout();row.addWidget(QLabel('查看量'));self.group=_combo()
        for key,(label,unit,axes) in GROUPS.items():self.group.addItem(label,key)
        self.group.currentIndexChanged.connect(self.draw);row.addWidget(self.group,1);layout.addLayout(row)
        comparison=_Fold('添加主页面曲线对比')
        row=QHBoxLayout();self.axis=_combo();row.addWidget(self.axis)
        self.reference=_combo();row.addWidget(self.reference,1)
        self.scale=_spin(1,-1e9,1e9);self.scale.setMaximumWidth(110)
        row.addWidget(QLabel('×'));row.addWidget(self.scale)
        self.offset=_spin(0,-1e9,1e9);self.offset.setMaximumWidth(110)
        row.addWidget(QLabel('+'));row.addWidget(self.offset)
        add=QPushButton('叠加');add.clicked.connect(self.add_comparison);row.addWidget(add)
        clear=QPushButton('清除对比');clear.clicked.connect(self.clear_comparisons);row.addWidget(clear)
        comparison.content.addLayout(row)
        self.compare_note=_hint('在当前查看量中选择分量，再选择主页面曲线叠加。请确认坐标系与单位；倍率和偏置只用于对比。')
        comparison.content.addWidget(self.compare_note);layout.addWidget(comparison)
        self.plots=[_plot('录制时间','s') for _ in range(3)]
        for plot in self.plots:plot.addLegend();layout.addWidget(plot,1)
        for plot in self.plots[1:]:plot.setXLink(self.plots[0])
        self.group.currentIndexChanged.connect(self.populate_axes);self.populate_axes()

    def browse_model(self):
        folder=QFileDialog.getExistingDirectory(self,'选择包含 model.npz、normalizer.json 和 model_config.json 的目录',self.model_path.text())
        if folder:self.model_path.setText(folder)

    def reset(self,recording):
        previous=(self.left.currentText(),self.right.currentText())
        self.result=None;self.references={}
        for plot in self.plots:plot.clear()
        for box in [self.left,self.right,self.reference]:box.clear()
        if recording is None:
            self.summary.setText('等待主界面数据。');return
        names=sorted(recording.channels)
        for box,old,side in zip([self.left,self.right],previous,['left','right']):
            box.addItems(names);preferred='PwmServoTask.output.'+side+'_deg'
            if old in names:box.setCurrentText(old)
            elif preferred in names:box.setCurrentText(preferred)
        provider=getattr(self.owner,'_comparison_provider',None)
        self.references=provider(recording) if provider else dict(recording.channels)
        for name,c in sorted(self.references.items()):self.reference.addItem(name+(f' [{c.unit}]' if c.unit else ''),name)
        self.summary.setText('左右舵角自动拟合后递推；默认初始状态为零，请按所选时段设置姿态。')
        self.compare_note.setText('可叠加当前数据源的主页面曲线；使用本次静态快照，坐标系和单位需一致。')

    def populate_axes(self,*_):
        self.axis.clear()
        key=self.group.currentData()
        if key:self.axis.addItems(GROUPS[key][2])

    def run(self):
        if not self.owner._prepare_source():return
        recording=self.owner.recording
        names=[self.left.currentText(),self.right.currentText()]
        if recording is None or any(name not in recording.channels for name in names):return
        if names[0]==names[1]:self.owner._failed('左右舵角必须选择不同的实测通道。');return
        folder=self.model_path.text().strip()
        options=dict(input_unit=['auto','deg','rad'][self.owner.servo_unit.currentIndex()],
            maximum_support_gap_s=self.owner.servo_gap.value(),smoothing_time_s=self.owner.servo_smoothing.value(),
            sample_rate_hz=self.owner.servo_rate.value())
        initial={k:[s.value() for s in spins] for k,spins in self.initial.items()}
        start=None if self.auto_start.isChecked() else self.start.value();duration=self.duration.value()
        channels=[recording.channels[name] for name in names]
        fits_cache = self.owner.fits
        def calculate():
            model = load_model(folder)
            fits = [fits_cache.get(c, **options) for c in channels]
            result=rollout(model,*fits,start_s=start,duration_s=duration,state=initial_state(**initial))
            result['source_hash']=recording.source_hash;result['recording']=recording.label
            result['servo_fits']=dict(zip(['left','right'],fits))
            return result
        self.owner._run(calculate,self.ready,'拟合左右舵角并运行16D动力学递推…')

    def ready(self,result):
        self.result=result
        c=result['config'];seed=result['model'].get('seed')
        clipped='；已在舵角有效区间边界停止' if result['clipped_at_support_boundary'] else ''
        self.summary.setText(f"seed{seed} · {c['start_s']:.3f}–{result['time_s'][-1]:.3f} s · 实际递推 {c['actual_duration_s']:.2f} s{clipped}。初态重复预热50帧（近似）；世界系Z向上。")
        self.summary.setToolTip(result['model']['folder'])
        self.draw();self.owner.status.setText('动力学递推完成；可选择状态量并添加主页面曲线对比。')
        self.owner._refresh_actions()

    def draw(self,*_):
        key=self.group.currentData()
        if not key:return
        label,unit,axes=GROUPS[key]
        for i,plot in enumerate(self.plots):
            plot.clear();plot.setVisible(i<len(axes))
            if i>=len(axes):continue
            plot.setLabel('left',axes[i],units=unit);plot.setTitle(label+' · '+axes[i])
            if self.result is None:continue
            plot.plot(self.result['time_s'],self.result['fields'][key][:,i],pen=pg.mkPen('#60a5fa',width=2),name='网络递推')
            for c in self.result['comparisons']:
                if c['group']!=key or c['axis']!=i:continue
                from offline_analysis.core import Channel
                channel=Channel(c['channel'],c['time_s'],c['values'],c['sessions'])
                first=True
                for sid,t,y in clean_points(channel):
                    inside=(t>=self.result['time_s'][0])&(t<=self.result['time_s'][-1])
                    t,y=t[inside],y[inside]
                    if not len(t):continue
                    dt=np.diff(t);positive=dt[dt>0]
                    gap=1.5*np.median(positive) if len(positive) else np.inf
                    cuts=np.r_[0,np.flatnonzero(dt>gap)+1,len(t)]
                    for lo,hi in zip(cuts[:-1],cuts[1:]):
                        plot.plot(t[lo:hi],y[lo:hi]*c['scale']+c['offset'],pen=pg.mkPen('#fbbf24',width=1.5),
                            connect='finite',name=c['channel'] if first else None)
                        first=False

    def add_comparison(self):
        if self.result is None:self.owner.status.setText('请先完成动力学递推。');return
        name=self.reference.currentData();channel=self.references.get(name)
        if channel is None:return
        fits=self.result['servo_fits']
        if channel.domain!=fits['left']['domain']:
            self.owner._failed('对比曲线与舵角不在相同时间域，请先对齐时钟。');return
        c=dict(group=self.group.currentData(),axis=self.axis.currentIndex(),channel=name,
            unit=channel.unit,domain=channel.domain,metadata=channel.metadata,
            scale=self.scale.value(),offset=self.offset.value(),time_s=channel.time.copy(),
            values=channel.values.copy(),sessions=channel.sessions.copy())
        if not np.any(np.isfinite(channel.values)&(channel.time>=self.result['time_s'][0])&(channel.time<=self.result['time_s'][-1])):
            self.owner.status.setText('该对比曲线在递推区间内没有有效点。');return
        self.result['comparisons'].append(c);self.draw()
        self.compare_note.setText(f"已叠加 {name} → {GROUPS[c['group']][2][c['axis']]}，共 {len(self.result['comparisons'])} 条对比。源单位 {channel.unit or '未声明'}，倍率 {c['scale']:g}，偏置 {c['offset']:g}。")

    def clear_comparisons(self):
        if self.result:self.result['comparisons']=[]
        self.compare_note.setText('已清除对比曲线。');self.draw()

    def shutdown(self):
        # PyQtGraph keeps linked ViewBox references across sibling widgets.
        # Release links explicitly before Qt destroys the analysis window.
        for plot in self.plots[1:]:plot.setXLink(None)
