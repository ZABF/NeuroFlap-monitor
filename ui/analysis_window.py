"""Offline Analysis workspace; snapshots never mutate live plots or captures."""
import json
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import Qt, QObject, QThread, pyqtSignal, QTimer
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QPushButton, QComboBox,
    QDoubleSpinBox, QSpinBox, QCheckBox, QTabWidget, QTableWidget, QTableWidgetItem,
    QHeaderView, QSplitter, QFileDialog, QMessageBox, QInputDialog, QGroupBox,
    QAbstractItemView, QGraphicsRectItem, QProgressBar, QToolButton, QMenu,
    QScrollArea, QLineEdit, QSizePolicy,
)

from offline_analysis.core import (
    Recording, Channel, load_recording, inspect_recording, task_intervals,
    align_residual, noise_features, load_paired_npz, paired_recording, export_analysis,
    quality, residual_covariance,
)
from ui.theme import PLOT_BG_HEX


class _Worker(QObject):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, function):
        super().__init__()
        self.function = function

    def run(self):
        try:
            self.done.emit(self.function())
        except Exception as error:
            self.failed.emit(str(error))
        finally:
            self.finished.emit()


def _plot(label, unit=''):
    plot = pg.PlotWidget()
    plot.setBackground(PLOT_BG_HEX)
    plot.showGrid(x=True, y=True, alpha=.2)
    plot.setLabel('bottom', label, units=unit or None)
    return plot


def _spin(value, minimum=0., maximum=1e9, decimals=6):
    spin = QDoubleSpinBox()
    spin.setDecimals(decimals); spin.setRange(minimum, maximum); spin.setValue(value)
    return spin


def _combo(values=()):
    box = QComboBox(); box.setMinimumWidth(130)
    box.setMaximumWidth(400)
    box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    for value in values: box.addItem(value)
    return box


def _fill(table, headers, rows):
    table.setSortingEnabled(False)
    table.setColumnCount(len(headers)); table.setHorizontalHeaderLabels(headers)
    table.setRowCount(len(rows))
    for i,row in enumerate(rows):
        for k,value in enumerate(row):
            if value is None: text = '—'
            elif isinstance(value,(float,np.floating)): text = f'{value:.6g}'
            else: text = str(value)
            item = QTableWidgetItem(text); item.setToolTip(text)
            table.setItem(i,k,item)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)


def _table():
    table=QTableWidget(); table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    return table


class _Fold(QWidget):
    """A named, initially closed settings/detail section."""
    def __init__(self,title,parent=None):
        super().__init__(parent)
        layout=QVBoxLayout(self);layout.setContentsMargins(0,0,0,0);layout.setSpacing(6)
        self.button=QToolButton();self.button.setText(title);self.button.setCheckable(True)
        self.button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon);self.button.setArrowType(Qt.RightArrow)
        self.button.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        self.body=QWidget();self.content=QVBoxLayout(self.body);self.content.setContentsMargins(8,4,8,8)
        layout.addWidget(self.button);layout.addWidget(self.body);self.body.hide()
        self.button.toggled.connect(self.set_expanded)

    def set_expanded(self,expanded):
        self.button.setChecked(expanded)
        self.button.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.body.setVisible(expanded)


def _hint(text):
    label=QLabel(text);label.setWordWrap(True)
    label.setStyleSheet('color: #9ca3af; font-weight: normal;')
    return label


def _primary(button):
    button.setStyleSheet('QPushButton {background: #245787; border: 1px solid #4e86b5; padding: 7px 16px;} QPushButton:disabled {background: #293440; color: #74808c;}')


class AnalysisWindow(QWidget):
    """Read-only offline analysis UI, usable without a running receiver."""
    snapshotRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Window)
        from derived.servo import ServoFits
        self.fits = ServoFits()
        self.setWindowTitle('Analysis · 离线数据分析')
        self.resize(1280, 850)
        self.recordings=[]; self.quality_results=None; self.timing_result=None; self.noise_result=None
        self.comparison_result=None; self.run_config={}; self._thread=None; self._worker=None
        self._busy=False; self._quality_channel_names=[]
        self._discard_job=False
        self._noise_dirty=False
        self.servo_result=None
        self._comparison_provider=None
        self._source_provider=None;self._source_state=None;self._source_key=None
        self._source_generation=0;self._snapshot_revision=None
        self._source_sync_pending=False;self._refresh_after_job=False
        layout=QVBoxLayout(self)
        source_row=QHBoxLayout()
        self.snapshot_button=QPushButton('使用当前数据')
        self.snapshot_button.clicked.connect(self.snapshotRequested)
        self.open_button=QPushButton(self);self.open_button.hide();self.open_button.clicked.connect(self.open_csv)
        self.pair_button=QPushButton(self);self.pair_button.hide();self.pair_button.clicked.connect(self.open_pair)
        self.load_button=QPushButton('打开数据…')
        menu=QMenu(self.load_button)
        menu.addAction('原始录制 CSV…',self.open_csv)
        menu.addAction('传感器与 Joint 数据对…',self.open_pair)
        self.load_button.setMenu(menu)
        self.load_button.setFixedWidth(120);self.snapshot_button.setFixedWidth(140)
        self.dataset_box=_combo();self.dataset_box.currentIndexChanged.connect(self._dataset_changed)
        self.dataset_box.setMaximumWidth(16777215)
        self.export_button=QPushButton('导出结果…');self.export_button.clicked.connect(self.export)
        self.export_button.setFixedWidth(120)
        self.dataset_caption=QLabel('当前录制')
        self.main_source_title=QLabel();self.main_source_title.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred);self.main_source_title.hide()
        self.refresh_source_button=QPushButton('刷新数据');self.refresh_source_button.setFixedWidth(110)
        self.refresh_source_button.clicked.connect(self.refresh_source);self.refresh_source_button.hide()
        for w in [self.load_button,self.snapshot_button,self.dataset_caption,self.dataset_box,self.main_source_title,self.refresh_source_button,self.export_button]:source_row.addWidget(w)
        source_row.setStretchFactor(self.dataset_box,1);layout.addLayout(source_row)
        self.source_label=_hint('先打开数据，再选择下方的一项分析。')
        self.source_label.setWordWrap(True);layout.addWidget(self.source_label)
        self.tabs=QTabWidget();layout.addWidget(self.tabs,1)
        self._build_quality();self._build_timing();self._build_noise()
        self._build_servo()
        from ui.dynamics_analysis import DynamicsPage
        self.dynamics_page=DynamicsPage(self);self.tabs.addTab(self.dynamics_page,'动力学递推')
        self._refresh_actions()
        self.status=QLabel('就绪');self.status.setWordWrap(True)
        self.progress=QProgressBar();self.progress.setRange(0,0);self.progress.hide()
        self.cancel_button=QPushButton('取消本次结果');self.cancel_button.hide();self.cancel_button.clicked.connect(self._cancel_job)
        progress_row=QHBoxLayout();progress_row.addWidget(self.progress,1);progress_row.addWidget(self.cancel_button)
        layout.addLayout(progress_row);layout.addWidget(self.status)
        self.source_timer=QTimer(self);self.source_timer.setInterval(500)
        self.source_timer.timeout.connect(self._poll_source)

    def follow_main_source(self,provider,state,curve_provider=None):
        """Main window owns the source. Embedded Analysis has no source picker."""
        self._source_provider=provider;self._source_state=state
        self._comparison_provider=curve_provider
        for w in [self.load_button,self.snapshot_button,self.dataset_caption,self.dataset_box]:w.hide()
        self.main_source_title.show();self.refresh_source_button.show()
        self.layout().itemAt(0).layout().setStretchFactor(self.main_source_title,1)
        self.source_timer.start();self.refresh_source()

    def source_changed(self):
        """Called immediately before the main window replaces a data source."""
        if self._source_provider is None:return
        self._source_generation+=1;self._source_key=None;self._snapshot_revision=None
        self._source_sync_pending=True
        self._clear_current_recording()
        if hasattr(self,'status'):self.status.setText('主界面数据已切换，正在同步…')
        QTimer.singleShot(0,self._poll_source)

    def _clear_current_recording(self):
        self.recordings=[];self.dataset_box.blockSignals(True);self.dataset_box.clear();self.dataset_box.blockSignals(False)
        self._dataset_changed()

    def _poll_source(self):
        if self._source_state is None:return
        state=self._source_state()
        key=state['key']
        if key!=self._source_key:
            self._source_generation+=1;self._source_key=key
            self._snapshot_revision=None;self._source_sync_pending=True
            self._clear_current_recording()
        self.main_source_title.setText(state['label'])
        self.main_source_title.setToolTip(state.get('detail',''))
        if self._source_sync_pending and not self._busy:
            self._capture_main_source()
        elif self.recording is None and state['has_data'] and not self._busy:
            self._capture_main_source()
        elif not state['has_data'] and self.recording is not None:
            self._source_generation+=1;self._snapshot_revision=None
            self._clear_current_recording()
        self._update_source_note(state)

    def _update_source_note(self,state):
        if not state['has_data']:
            self.source_label.setText('主界面暂无数据。请在主界面导入录制或接收实时数据。')
        elif self.recording is not None:
            count=len(self.recording.channels)
            if self._snapshot_revision!=state['revision']:
                self.source_label.setText(f'{count} 个通道 · 主界面有新数据；下次分析自动使用最新数据。')
            else:
                self.source_label.setText(f'{count} 个通道 · 跟随主界面'+('实时缓冲' if state['kind']=='live' else '录制数据'))
            self.source_label.setToolTip(state.get('detail','')+'\n分析使用一次静态采样快照；接收不会因分析暂停。')

    def _capture_main_source(self):
        if self._source_provider is None:return True
        state=self._source_state()
        if self.recording is not None and self._snapshot_revision==state['revision']:
            self._source_sync_pending=False;self._update_source_note(state);return True
        recording=self._source_provider()
        self._source_sync_pending=False
        if recording is None:
            self._clear_current_recording();self._snapshot_revision=state['revision']
            self._update_source_note(state);return False
        previous=self.recording
        # Same-source refresh preserves configured channel/task bindings.
        reuse=previous is not None and set(previous.channels)==set(recording.channels)
        saved=None
        if reuse:
            saved=dict(servo=self.servo_channel.currentText(),dynamics_left=self.dynamics_page.left.currentText(),
                dynamics_right=self.dynamics_page.right.currentText(),trigger=self.trigger_box.currentText(),measured=self.measured_box.currentText(),
                reference=self.reference_box.currentText(),bias=self.bias_box.currentText(),search=self.channel_search.text(),
                tasks=[dict(checked=self.timing_bindings.cellWidget(row,0).isChecked(),
                    name=self.timing_bindings.item(row,1).text(),channel=self.timing_bindings.cellWidget(row,2).currentText(),
                    anchor=self.timing_bindings.cellWidget(row,3).currentIndex(),unit=self.timing_bindings.cellWidget(row,4).currentText())
                    for row in range(self.timing_bindings.rowCount())])
        self.recordings=[recording];self.dataset_box.blockSignals(True);self.dataset_box.clear();self.dataset_box.addItem(recording.label);self.dataset_box.setCurrentIndex(0);self.dataset_box.blockSignals(False)
        self._dataset_changed()
        if saved:
            self.servo_channel.setCurrentText(saved['servo'])
            self.dynamics_page.left.setCurrentText(saved['dynamics_left']);self.dynamics_page.right.setCurrentText(saved['dynamics_right'])
            self.trigger_box.setCurrentText(saved['trigger']);self.measured_box.setCurrentText(saved['measured'])
            self.reference_box.setCurrentText(saved['reference']);self.bias_box.setCurrentText(saved['bias'])
            self.channel_search.setText(saved['search']);self.timing_bindings.setRowCount(0)
            for row,b in enumerate(saved['tasks']):
                self.add_timing_binding(b['channel']);self.timing_bindings.cellWidget(row,0).setChecked(b['checked'])
                self.timing_bindings.item(row,1).setText(b['name']);self.timing_bindings.cellWidget(row,3).setCurrentIndex(b['anchor']);self.timing_bindings.cellWidget(row,4).setCurrentText(b['unit'])
        self._snapshot_revision=state['revision'];self._update_source_note(state)
        return True

    def refresh_source(self):
        if self._source_provider is None:
            self.snapshotRequested.emit();return
        self._poll_source()
        if self._busy:
            self._refresh_after_job=True;return
        self._capture_main_source()

    def _prepare_source(self):
        if self._source_provider is None:return self.recording is not None
        self._poll_source()
        return not self._busy and self._capture_main_source()

    @property
    def recording(self):
        index=self.dataset_box.currentIndex()
        return self.recordings[index] if 0<=index<len(self.recordings) else None

    def _set_busy(self,busy):
        self._busy=busy;self.progress.setVisible(busy)
        self.cancel_button.setVisible(busy)
        for w in [self.snapshot_button,self.open_button,self.pair_button,self.load_button,self.dataset_box,self.refresh_source_button,self.export_button,self.tabs]:w.setEnabled(not busy)
        if not busy:self._refresh_actions()

    def _refresh_actions(self):
        has_data=self.recording is not None
        for button in [self.quality_button,self.timing_button,self.noise_button,self.servo_run,self.dynamics_page.run_button]:button.setEnabled(has_data and not self._busy)
        self.export_button.setEnabled(has_data and any([self.quality_results,self.timing_result,self.noise_result,self.servo_result,self.dynamics_page.result]) and not self._busy)

    def _run(self,function,success,label):
        if self._busy:return
        self._discard_job=False
        self.status.setText(label);self._set_busy(True)
        thread=QThread(self);worker=_Worker(function)
        self._thread=thread;self._worker=worker;worker.moveToThread(thread)
        thread.started.connect(worker.run)
        generation=self._source_generation
        worker.done.connect(lambda result:self._deliver_result(success,result,generation))
        worker.failed.connect(lambda message:self._failed(message) if not self._discard_job and generation==self._source_generation else None)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._job_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def _deliver_result(self,success,result,generation=None):
        if self._source_provider is not None:self._poll_source()
        if self._discard_job or (generation is not None and generation!=self._source_generation):return
        try:success(result)
        except Exception as error:self._failed(str(error))

    def _cancel_job(self):
        self._discard_job=True
        self.status.setText('本次结果已取消；等待当前只读计算结束后可启动下一项。已开始的文件导出可能仍会完成。')

    def _failed(self,message):
        self.status.setText('分析失败：'+message)
        QMessageBox.warning(self,'Analysis',message)

    def _job_finished(self):
        self._thread=None;self._worker=None;self._set_busy(False)
        if self._source_provider is not None:
            QTimer.singleShot(0,self.refresh_source if self._refresh_after_job else self._poll_source)
            self._refresh_after_job=False

    def closeEvent(self,event):
        # Closing a top-level tool hides it; parent retains ownership while its
        # read-only job completes. Never destroy a running QThread.
        event.ignore();self.hide()

    def shutdown(self):
        self.source_timer.stop()
        if hasattr(self,'dynamics_page'):self.dynamics_page.shutdown()
        if self._thread is not None:
            self._thread.quit();self._thread.wait()

    def add_recording(self,recording):
        if self._source_provider is not None:
            raise ValueError('Analysis数据由主界面管理，请在主界面切换数据源。')
        self.recordings.append(recording)
        self.dataset_box.addItem(recording.label)
        self.dataset_box.setCurrentIndex(len(self.recordings)-1)
        self.status.setText('已加载 '+recording.label)

    def open_csv(self):
        if self._source_provider is not None:return
        paths,_=QFileDialog.getOpenFileNames(self,'加载原始 NFMonitorCSV','','CSV (*.csv);;All files (*)')
        if not paths:return
        self._run(lambda:[load_recording(p) for p in paths],
                  lambda recordings:[self.add_recording(r) for r in recordings], '读取原始通道与时间戳…')

    def open_pair(self):
        if self._source_provider is not None:return
        sensors,_=QFileDialog.getOpenFileName(self,'选择 sensor_samples.npz','','NumPy (*.npz)')
        if not sensors:return
        joint,_=QFileDialog.getOpenFileName(self,'选择 joint_reference.npz',str(Path(sensors).parent),'NumPy (*.npz)')
        if not joint:return
        def loaded(pair):
            names=pair[2]['recordings']
            name,ok=QInputDialog.getItem(self,'选择录制','传感器 / Joint 数据已通过配对校验',names,0,False)
            if ok:
                recording=paired_recording(pair,names.index(name))
                recording.source=str(Path(sensors).resolve())+' | '+str(Path(joint).resolve())
                recording.source_hash=pair[3]['sensor_file_sha256']
                self.add_recording(recording)
                self.run_config['paired_source']=dict(sensor=sensors,joint=joint,pair_id=pair[2]['pair_id'])
        self._run(lambda:load_paired_npz(sensors,joint),loaded,'校验传感器 / Joint 数据对…')

    def _dataset_changed(self,*_):
        recording=self.recording
        self.quality_results=None;self.timing_result=None;self.noise_result=None;self.comparison_result=None;self.run_config={}
        self._noise_dirty=False
        self.servo_result=None
        self.dynamics_page.reset(recording)
        self.servo_channel.clear()
        for plot in self.servo_plots:plot.clear()
        self.servo_summary.setText('选择实测舵角通道，运行离线拟合。')
        if recording is None:
            for box in [self.trigger_box,self.measured_box,self.reference_box,self.bias_box]:box.clear()
            self._quality_channel_names=[];self.quality_table.setRowCount(0);self.issue_table.setRowCount(0);self.timing_bindings.setRowCount(0);self.stats_table.setRowCount(0)
            for plot in [self.quality_plot,self.interval_plot,self.timing_plot,*self.noise_plots]:plot.clear()
            for value in self.metric_values.values():value.setText('—')
            self.quality_overview.setText('等待主界面数据。');self.quality_detail.setText('暂无通道。')
            self.noise_context.setText('等待主界面数据。');self.issue_fold.button.setText('问题明细')
            self.timing_config.button.setText('任务与时间设置');self.timing_hover.setText('等待主界面数据。');self.noise_temporal.setText('等待主界面数据。')
            self._refresh_actions();return
        self.source_label.setText(f'{len(recording.channels)} 个通道 · '+('传感器与 Joint 参考已配对' if recording.metadata.get('pair_id') else '原始录制数据'))
        self.source_label.setToolTip((recording.source or 'Monitor静态快照')+'\n'+json.dumps(recording.metadata,ensure_ascii=False,indent=2,default=str))
        names=sorted(recording.channels)
        self.servo_channel.addItems(names)
        for name in ['PwmServoTask.output.left_deg','PwmServoTask.output.right_deg']:
            if name in names:self.servo_channel.setCurrentText(name);break
        self.trigger_box.clear();self.trigger_box.addItems(names)
        self.measured_box.clear();self.measured_box.addItems(names)
        for box in [self.reference_box,self.bias_box]:box.clear();box.addItem('（不使用）');box.addItems(names)
        self._quality_channel_names=[];self.channel_search.clear()
        self.quality_table.setRowCount(0);self.issue_table.setRowCount(0)
        self.quality_plot.clear();self.interval_plot.clear();self.timing_plot.clear()
        for plot in self.noise_plots:plot.clear()
        self.quality_plot.setTitle('检查数据后，在左侧选择一个通道')
        self.timing_plot.setTitle('选择触发参考，点击“显示时间线”')
        self.stats_table.setRowCount(0);self.timing_bindings.setRowCount(0)
        self.quality_overview.setText('点击“检查数据”，查看各通道是否存在缺口或异常。')
        self.quality_detail.setText('选择一个通道查看波形。')
        self.issue_fold.button.setText('问题明细')
        self.timing_config.button.setText('任务与时间设置')
        for value in self.metric_values.values():value.setText('—')
        self.noise_context.setText('选择测量值和参考值，然后点击“分析误差”。')
        self.covariance_label.setText('同组各轴将在相同时刻配对。')
        for name in names:
            c=recording.channels[name]
            if c.metadata.get('descriptor_kind')=='task_latency' or name.endswith('.latency_us'):
                self.add_timing_binding(name)
        candidates=[n for n in names if 'trigger' in n.lower()]
        if not candidates:candidates=[n for n in names if n=='SensorTask.output.acc_x']
        if candidates:self.trigger_box.setCurrentText(candidates[0])
        measured=[n for n in names if n.endswith('.measured')]
        if measured:self.measured_box.setCurrentText('gyro_x.measured' if 'gyro_x.measured' in measured else measured[0])
        self._measured_changed()
        self._refresh_actions()
        self.noise_button.setText('分析误差')

    def _build_quality(self):
        page=QWidget();layout=QVBoxLayout(page);row=QHBoxLayout()
        row.addWidget(_hint('检查采样是否连续，再选一个通道查看具体问题。'),1)
        self.quality_button=QPushButton('检查数据');_primary(self.quality_button)
        self.quality_button.clicked.connect(self.run_quality);row.addWidget(self.quality_button)
        layout.addLayout(row)
        self.quality_settings=_Fold('检查设置')
        self.gap_spin=_spin(.05,.000001,1000);self.gap_spin.setSuffix(' s')
        self.adaptive_gap=QCheckBox('阈值至少为通道采样间隔的1.5倍');self.adaptive_gap.setChecked(True)
        threshold=QHBoxLayout();threshold.addWidget(QLabel('缺口阈值'));threshold.addWidget(self.gap_spin)
        threshold.addWidget(self.adaptive_gap);threshold.addStretch();self.quality_settings.content.addLayout(threshold)
        range_row=QHBoxLayout()
        self.range_check=QCheckBox('所选通道数值范围')
        self.lower_spin=_spin(-100.,-1e15,1e15);self.upper_spin=_spin(100.,-1e15,1e15)
        range_button=QPushButton('检查所选范围');range_button.clicked.connect(self.run_quality_range)
        for w in [self.range_check,self.lower_spin,self.upper_spin,range_button]:range_row.addWidget(w)
        range_row.addStretch();self.quality_settings.content.addLayout(range_row)
        layout.addWidget(self.quality_settings)
        self.quality_overview=QLabel('点击“检查数据”，查看各通道是否存在缺口或异常。')
        layout.addWidget(self.quality_overview)
        left=QWidget();left_layout=QVBoxLayout(left);left_layout.setContentsMargins(0,0,0,0)
        self.channel_search=QLineEdit();self.channel_search.setPlaceholderText('查找通道，例如 acc_x、UwbTask')
        self.channel_search.textChanged.connect(self._filter_quality)
        left_layout.addWidget(self.channel_search)
        self.quality_table=_table();self.quality_table.itemSelectionChanged.connect(self._quality_selection)
        left_layout.addWidget(self.quality_table,1)
        right=QWidget();right_layout=QVBoxLayout(right);right_layout.setContentsMargins(0,0,0,0)
        self.quality_detail=_hint('选择一个通道查看波形。');right_layout.addWidget(self.quality_detail)
        self.quality_plot=_plot('录制时间','s');self.interval_plot=_plot('采样间隔','s')
        self.quality_views=QTabWidget();self.quality_views.addTab(self.quality_plot,'原始波形');self.quality_views.addTab(self.interval_plot,'采样间隔')
        right_layout.addWidget(self.quality_views,1)
        self.issue_table=_table();self.issue_table.itemSelectionChanged.connect(self._issue_selection)
        self.issue_table.setMaximumHeight(180)
        self.issue_fold=_Fold('问题明细');self.issue_fold.content.addWidget(self.issue_table)
        right_layout.addWidget(self.issue_fold)
        split=QSplitter(Qt.Horizontal);split.addWidget(left);split.addWidget(right)
        split.setSizes([420,820]);split.setStretchFactor(1,1);layout.addWidget(split,1)
        self.tabs.addTab(page,'数据质量')

    def _filter_quality(self,*_):
        text=self.channel_search.text().casefold()
        first=None
        for row,name in enumerate(self._quality_channel_names):
            visible=text in name.casefold();self.quality_table.setRowHidden(row,not visible)
            if visible and first is None:first=row
        current=self.quality_table.currentRow()
        if first is not None and (current<0 or self.quality_table.isRowHidden(current)):self.quality_table.selectRow(first)
        elif first is None and self.quality_results:
            self.quality_table.setCurrentCell(-1,-1)
            self.quality_detail.setText('没有匹配的通道。')
            self.quality_plot.clear();self.interval_plot.clear();self.issue_table.setRowCount(0)
            self.issue_fold.button.setText('问题明细')

    def run_quality(self):
        if not self._prepare_source():return
        recording=self.recording
        if recording is None:return
        gap=self.gap_spin.value();self.run_config['quality_gap_s']=gap
        adaptive=self.adaptive_gap.isChecked()
        self._run(lambda:inspect_recording(recording,gap,adaptive),self._quality_ready,'检查时间轴、缺口与重复冲突…')

    def _quality_ready(self,result):
        self.quality_results=result;self._quality_channel_names=list(result)
        rows=[]
        for name,r in result.items():
            s=r['summary'];problems=sum(e['kind']!='session_boundary' for e in r['events'])
            rows.append([name,s['median_rate_hz'],problems])
        _fill(self.quality_table,['通道','采样Hz','问题'],rows)
        self.quality_table.horizontalHeader().setStretchLastSection(False)
        self.quality_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        problem_channels=sum(any(e['kind']!='session_boundary' for e in r['events']) for r in result.values())
        self.quality_overview.setText(f'{len(result)} 个通道 · {problem_channels} 个通道有待检查项')
        self.quality_overview.setToolTip('问题包括缺口、重复冲突、时间倒退、无效值、无效时间和数值越界。会话切换另记在明细中，不计为异常。悬停通道名查看完整指标。')
        for row,r in enumerate(result.values()):
            self.quality_table.item(row,0).setToolTip(json.dumps(r['summary'],ensure_ascii=False,indent=2))
        if result:self.quality_table.selectRow(0)
        self._filter_quality();self._refresh_actions()
        self.status.setText(f'质量检查完成：{len(result)} 通道，{sum(len(r["events"]) for r in result.values())} 个事件。')

    def run_quality_range(self):
        row=self.quality_table.currentRow()
        if not self.quality_results or row<0:return
        name=self._quality_channel_names[row]
        lower=self.lower_spin.value() if self.range_check.isChecked() else None
        upper=self.upper_spin.value() if self.range_check.isChecked() else None
        if lower is not None and lower>=upper:
            self._failed('数值范围下限必须小于上限。');return
        updated=dict(self.quality_results);previous_config=self.quality_results[name]['config']
        updated[name]=quality(self.recording.channels[name],previous_config['gap_s'],lower,upper)
        updated[name]['config'].update({k:v for k,v in previous_config.items() if k not in ['lower','upper']})
        self.run_config.setdefault('quality_ranges',{})[name]=dict(lower=lower,upper=upper)
        self._quality_ready(updated);self.quality_table.selectRow(row)

    def _quality_selection(self):
        row=self.quality_table.currentRow()
        if not self.quality_results or not 0<=row<len(self._quality_channel_names):return
        name=self._quality_channel_names[row];channel=self.recording.channels[name];result=self.quality_results[name]
        s=result['summary']
        self.quality_detail.setText(f'{name} · {s["samples"]:,} 点 · '+(channel.unit or '未声明单位'))
        self.quality_detail.setToolTip(json.dumps(dict(summary=s,settings=result['config']),ensure_ascii=False,indent=2))
        self.quality_plot.clear();self.interval_plot.clear()
        self.quality_plot.setTitle('');self.quality_plot.setLabel('left','测量值',units=channel.unit or None)
        for session in np.unique(channel.sessions):
            idx=np.flatnonzero(channel.sessions==session)
            self.quality_plot.plot(channel.time[idx],channel.values[idx],pen=pg.mkPen('#64a8ff'),connect='finite')
        dt=result['positive_dt']
        if len(dt):
            counts,edges=np.histogram(dt,bins=min(80,max(10,int(np.sqrt(len(dt))))))
            self.interval_plot.plot(edges,counts,stepMode='center',fillLevel=0,brush=(78,161,255,100))
        _fill(self.issue_table,['原因','原始索引','Session','时间s','另一端时间s','说明'],
              [[{'time_reversal':'时间倒退','gap':'数据缺口','duplicate':'重复采样','duplicate_conflict':'重复值冲突','invalid_time':'无效时间','invalid_value':'无效测量','out_of_range':'数值越界','session_boundary':'会话切换'}.get(e['kind'],e['kind'])]+[e[k] for k in ['index','session','start_s','end_s','detail']] for e in result['events']])
        self.issue_fold.button.setText(f'问题明细（{len(result["events"])}）')

    def _issue_selection(self):
        row=self.issue_table.currentRow();channel_row=self.quality_table.currentRow()
        if row<0 or channel_row<0 or not self.quality_results:return
        events=self.quality_results[self._quality_channel_names[channel_row]]['events']
        if row>=len(events):return
        event=events[row];t=event['start_s']
        if t is not None:
            end=event['end_s'] if event['end_s'] is not None else t
            self.quality_plot.setXRange(min(t,end)-.05,max(t,end)+.05,padding=.05)
            self.quality_views.setCurrentIndex(0)

    def _build_timing(self):
        page=QWidget();layout=QVBoxLayout(page)
        layout.addWidget(_hint('看一次触发之后，各任务何时开始、执行多久。悬停条带可查看时间。'))
        row=QHBoxLayout();self.trigger_box=_combo();self.trigger_box.setMinimumWidth(340)
        self.trigger_box.currentTextChanged.connect(self.trigger_box.setToolTip)
        self.rising_check=QCheckBox('仅使用上升沿')
        self.age_spin=_spin(.1,.000001,1000);self.age_spin.setSuffix(' s')
        self.timing_button=QPushButton('显示时间线');_primary(self.timing_button);self.timing_button.clicked.connect(self.run_timing)
        for w in [QLabel('触发参考'),self.trigger_box]:row.addWidget(w)
        row.addStretch();row.addWidget(self.timing_button)
        layout.addLayout(row)
        self.timing_config=_Fold('任务与时间设置')
        settings=QHBoxLayout();settings.addWidget(self.rising_check);settings.addWidget(QLabel('最大触发关联间隔'));settings.addWidget(self.age_spin);settings.addStretch()
        self.timing_config.content.addLayout(settings)
        self.timing_note=_hint('已自动识别任务耗时通道。默认按输入捕获时刻作为开始；自定义通道请确认时间戳语义与单位。')
        self.timing_note.setToolTip('每个有限样本可作为参考触发，也可仅取上升沿。按时间关联不证明任务因果依赖；输入到输出耗时不等于CPU调度占用。')
        self.timing_config.content.addWidget(self.timing_note)
        self.timing_bindings=QTableWidget(0,5);self.timing_bindings.setHorizontalHeaderLabels(['使用','任务名称','时长通道','时间戳语义','时长单位'])
        self.timing_bindings.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.timing_bindings.setMaximumHeight(190);self.timing_config.content.addWidget(self.timing_bindings)
        bindings_row=QHBoxLayout();add=QPushButton('添加任务');add.clicked.connect(lambda:self.add_timing_binding())
        remove=QPushButton('删除所选任务');remove.clicked.connect(self._remove_timing_binding)
        bindings_row.addWidget(add);bindings_row.addWidget(remove);bindings_row.addStretch();self.timing_config.content.addLayout(bindings_row)
        layout.addWidget(self.timing_config)
        controls=QHBoxLayout()
        self.cycle_spin=QSpinBox();self.cycle_spin.setRange(0,0);self.cycle_spin.valueChanged.connect(self._draw_timing)
        prev=QPushButton('上一周期');prev.clicked.connect(lambda:self.cycle_spin.setValue(self.cycle_spin.value()-1))
        nxt=QPushButton('下一周期');nxt.clicked.connect(lambda:self.cycle_spin.setValue(self.cycle_spin.value()+1))
        self.cycles_count=QSpinBox();self.cycles_count.setRange(1,100);self.cycles_count.setValue(5);self.cycles_count.valueChanged.connect(self._draw_timing)
        self.relative_check=QCheckBox('相对触发时间');self.relative_check.setChecked(True);self.relative_check.toggled.connect(self._draw_timing)
        for w in [prev,QLabel('起始周期'),self.cycle_spin,nxt]:controls.addWidget(w)
        controls.addStretch()
        for w in [QLabel('显示周期数'),self.cycles_count,self.relative_check]:controls.addWidget(w)
        layout.addLayout(controls)
        self.timing_plot=_plot('相对Trigger时间','ms')
        self.timing_plot.getPlotItem().getAxis('left').setWidth(180)
        self.timing_plot.getPlotItem().getAxis('left').setStyle(hideOverlappingLabels=False)
        self.timing_plot.setTitle('选择触发参考，点击“显示时间线”')
        layout.addWidget(self.timing_plot,1)
        self.timing_hover=_hint('拖动平移，滚轮缩放；黄色条带表示跨越了下一次触发。')
        self.timing_hover.setWordWrap(True);layout.addWidget(self.timing_hover)
        self.tabs.addTab(page,'任务时序')

    def _remove_timing_binding(self):
        self.timing_bindings.removeRow(self.timing_bindings.currentRow())
        self.timing_config.button.setText(f'任务与时间设置（{self.timing_bindings.rowCount()} 个任务）')

    def add_timing_binding(self,channel_name=None):
        if not self.recording:return
        names=sorted(self.recording.channels);row=self.timing_bindings.rowCount();self.timing_bindings.insertRow(row)
        enabled=QCheckBox();enabled.setChecked(True);self.timing_bindings.setCellWidget(row,0,enabled)
        name=channel_name or names[0]
        self.timing_bindings.setItem(row,1,QTableWidgetItem(name.removesuffix('.latency_us')))
        channels=_combo(names);channels.setCurrentText(name);self.timing_bindings.setCellWidget(row,2,channels)
        anchor=_combo(['开始','结束']);self.timing_bindings.setCellWidget(row,3,anchor)
        unit=_combo(['us','ms','s']);self.timing_bindings.setCellWidget(row,4,unit)
        self.timing_config.button.setText(f'任务与时间设置（{self.timing_bindings.rowCount()} 个任务）')

    def run_timing(self):
        if not self._prepare_source():return
        recording=self.recording;trigger=self.trigger_box.currentText()
        if not recording or not trigger:return
        bindings=[]
        for row in range(self.timing_bindings.rowCount()):
            if not self.timing_bindings.cellWidget(row,0).isChecked():continue
            label=self.timing_bindings.item(row,1)
            unit=self.timing_bindings.cellWidget(row,4).currentText()
            bindings.append(dict(task=label.text() if label else 'Task',channel=self.timing_bindings.cellWidget(row,2).currentText(),
                anchor='start' if self.timing_bindings.cellWidget(row,3).currentIndex()==0 else 'end',duration_scale={'us':1e-6,'ms':1e-3,'s':1.}[unit]))
        if not bindings:
            self.timing_config.set_expanded(True)
            self.status.setText('尚未选择任务。请在“任务与时间设置”中添加执行耗时通道。');return
        config=dict(trigger_name=trigger,bindings=bindings,rising=self.rising_check.isChecked(),max_trigger_age_s=self.age_spin.value())
        self.run_config['timing']=config
        self._run(lambda:task_intervals(recording,**config),self._timing_ready,'按触发事件构建任务执行区间…')

    def _timing_ready(self,result):
        self.timing_result=result;self.cycle_spin.setRange(0,max(0,len(result['triggers'])-1));self.cycle_spin.setValue(0);self._draw_timing()
        self.timing_plot.setTitle('任务执行时间线')
        self._refresh_actions()
        self.status.setText(f'时间线：{len(result["triggers"])} 个trigger，{len(result["intervals"])} 次执行。'+'；'.join(result['warnings']))

    def _draw_timing(self,*_):
        result=self.timing_result
        if not result or not result['triggers']:return
        plot=self.timing_plot;plot.clear()
        at=min(self.cycle_spin.value(),len(result['triggers'])-1)
        current=result['triggers'][at];session=current['session']
        selected=[r for r in result['triggers'][at:at+self.cycles_count.value()] if r['session']==session]
        if not selected:return
        origin=current['time_s'] if self.relative_check.isChecked() else 0.
        clocks={r['time_s'] for r in selected};order=result['order'];ticks=[]
        for i,name in enumerate(order):ticks.append((len(order)-i,name))
        plot.getPlotItem().getAxis('left').setTicks([ticks])
        for trigger in selected:
            plot.addItem(pg.InfiniteLine((trigger['time_s']-origin)*1000,angle=90,pen=pg.mkPen('#c4cbd4',style=Qt.DashLine)))
        min_x=(selected[0]['time_s']-origin)*1000;max_x=(selected[-1]['time_s']-origin)*1000
        for row in result['intervals']:
            if row['session']!=session or row['trigger_s'] not in clocks:continue
            y=len(order)-order.index(row['task']);x=(row['start_s']-origin)*1000;width=max(row['duration_s']*1000,.000001)
            rect=QGraphicsRectItem(x,y-.28,width,.56)
            color='#f5b942' if row['crosses_next_trigger'] else '#4ea1ff'
            rect.setPen(pg.mkPen(color));rect.setBrush(pg.mkBrush(color))
            rect.setToolTip(f"{row['task']} · session {session}\nTrigger: {row['trigger_s']:.9f} s\n开始: {row['start_s']:.9f} s\n结束: {row['end_s']:.9f} s\n执行时长: {row['duration_s']*1e6:.3f} us\n启动延迟: {row['start_delay_s']*1e6:.3f} us\n完成延迟: {row['finish_delay_s']*1e6:.3f} us\n跨下一周期: {row['crosses_next_trigger']}")
            plot.addItem(rect);max_x=max(max_x,x+width)
        plot.setXRange(min_x-.05,max_x+max(.1,(max_x-min_x)*.03),padding=.01)
        plot.setYRange(.3,len(order)+.7,padding=.03)
        plot.setLabel('bottom','相对当前Trigger时间' if self.relative_check.isChecked() else '录制时间',units='ms')
        self.timing_hover.setText(f'触发时刻 {current["time_s"]:.9f} s · {len(selected)} 个周期 · 会话 {session} · 悬停查看详情')
        self.timing_hover.setToolTip('黄色条带跨越下一次参考触发，不一定代表任务超期。拖动平移，滚轮缩放。')

    def _build_noise(self):
        page=QWidget();layout=QVBoxLayout(page)
        layout.addWidget(_hint('将传感器测量与参考值对齐，查看误差有多大、怎样分布，以及是否随时间相关。'))
        sidebar=QWidget();side=QVBoxLayout(sidebar);side.setContentsMargins(0,0,10,0);side.setSpacing(12)
        self.measured_box=_combo();self.reference_box=_combo();self.bias_box=_combo()
        self.measured_box.currentTextChanged.connect(self._measured_changed)
        side.addWidget(QLabel('测量值'));side.addWidget(self.measured_box)
        side.addWidget(QLabel('参考值'));side.addWidget(self.reference_box)
        self.noise_button=QPushButton('分析误差');_primary(self.noise_button)
        self.noise_button.clicked.connect(self.run_noise);side.addWidget(self.noise_button)
        self.noise_settings=_Fold('时间范围与高级设置')
        side.addWidget(self.noise_settings)
        self.measure_scale=_spin(1.,-1e9,1e9);self.reference_scale=_spin(1.,-1e9,1e9)
        self.noise_gap=_spin(.05,.000001,1000);self.filter_time=QCheckBox('限定时间范围（秒）')
        self.start_spin=_spin(0.,-1e12,1e12);self.end_spin=_spin(10.,-1e12,1e12)
        self.noise_settings.content.addWidget(self.filter_time)
        time_form=QFormLayout();time_form.addRow('开始',self.start_spin);time_form.addRow('结束',self.end_spin)
        self.noise_settings.content.addLayout(time_form)
        self.start_spin.setEnabled(False);self.end_spin.setEnabled(False)
        self.filter_time.toggled.connect(self.start_spin.setEnabled);self.filter_time.toggled.connect(self.end_spin.setEnabled)
        advanced_form=QFormLayout();advanced_form.setRowWrapPolicy(QFormLayout.WrapAllRows)
        advanced_form.addRow('扣除参考零偏',self.bias_box)
        advanced_form.addRow('测量单位倍率',self.measure_scale)
        advanced_form.addRow('参考 / 零偏单位倍率',self.reference_scale)
        advanced_form.addRow('最大插值间隔（秒）',self.noise_gap)
        self.noise_settings.content.addLayout(advanced_form)
        self.noise_settings.content.addWidget(_hint('误差 = 测量 − 参考 − 可选零偏。比较前请确认坐标系和单位一致。'))
        self.model_section=_Fold('对比噪声模型（可选）');side.addWidget(self.model_section)
        self.model_box=_combo(['不叠加模型','高斯白噪声','Student-t重尾','AR(1)有色噪声'])
        self.model_section.content.addWidget(self.model_box)
        self.model_mean=_spin(0.,-1e9,1e9);self.model_sigma=_spin(.1,0,1e9)
        self.model_rho=_spin(.8,-.999,.999,3);self.model_df=_spin(4.,2.001,1000,3)
        self.model_fields={}
        for key,label,widget in [('mean','均值',self.model_mean),('sigma','标准差',self.model_sigma),('rho','相邻采样相关系数 ρ',self.model_rho),('df','自由度',self.model_df)]:
            field=QWidget();form=QVBoxLayout(field);form.setContentsMargins(0,0,0,0)
            form.addWidget(QLabel(label));form.addWidget(widget)
            self.model_section.content.addWidget(field);self.model_fields[key]=field
        self.model_box.currentIndexChanged.connect(self._model_visibility);self._model_visibility()
        model_load=QPushButton('载入模型…');model_load.clicked.connect(self.load_noise_model)
        model_save=QPushButton('保存模型…');model_save.clicked.connect(self.save_noise_model)
        model_files=QHBoxLayout();model_files.addWidget(model_load);model_files.addWidget(model_save)
        self.model_section.content.addLayout(model_files)
        self.compare_button=QPushButton('对比另一份分析结果…');self.compare_button.clicked.connect(self.open_noise_comparison)
        self.compare_button.setToolTip('先对另一份录制使用相同配置分析并导出，再加载它的 noise.json。')
        side.addWidget(self.compare_button)
        side.addStretch()
        side.addWidget(_hint('Joint 是拟合参考，误差中也包含拟合影响。'))
        scroll=QScrollArea();scroll.setWidgetResizable(True);scroll.setWidget(sidebar);scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setMinimumWidth(245)
        results=QWidget();results_layout=QVBoxLayout(results);results_layout.setContentsMargins(8,0,0,0)
        self.noise_context=_hint('选择测量值和参考值，然后点击“分析误差”。');results_layout.addWidget(self.noise_context)
        cards=QHBoxLayout();self.metric_values={}
        for key,label in [('n','有效样本'),('mean','平均偏差'),('std','波动标准差'),('rmse','均方根误差')]:
            card=QGroupBox();box=QVBoxLayout(card)
            box.addWidget(_hint(label));value=QLabel('—');value.setStyleSheet('font-size: 20px; font-weight: normal;')
            box.addWidget(value);self.metric_values[key]=value;cards.addWidget(card)
        results_layout.addLayout(cards)
        self.noise_plot_tabs=QTabWidget();self.noise_plots=[]
        labels=[('测量对比','录制时间','s'),('误差曲线','录制时间','s'),('误差分布','残差',''),('正态对照','标准正态分位数',''),('时间相关','滞后','s'),('频率分布','频率','Hz')]
        for title,xlabel,unit in labels:
            plot=_plot(xlabel,unit);plot.addLegend();self.noise_plots.append(plot);self.noise_plot_tabs.addTab(plot,title)
        results_layout.addWidget(self.noise_plot_tabs,1)
        self.noise_temporal=_hint('选择一种图表查看结果。');results_layout.addWidget(self.noise_temporal)
        self.noise_plot_tabs.currentChanged.connect(self._noise_view_changed)
        self.stats_section=_Fold('详细统计与轴间关系')
        self.stats_table=_table();self.stats_table.setMaximumHeight(110)
        self.stats_section.content.addWidget(self.stats_table)
        covariance_row=QHBoxLayout();self.covariance_button=QPushButton('计算各轴协方差');self.covariance_button.clicked.connect(self.run_covariance)
        self.covariance_label=_hint('同组各轴将在相同时刻配对。')
        covariance_row.addWidget(self.covariance_button);covariance_row.addWidget(self.covariance_label,1)
        self.stats_section.content.addLayout(covariance_row)
        results_layout.addWidget(self.stats_section)
        splitter=QSplitter(Qt.Horizontal);splitter.addWidget(scroll);splitter.addWidget(results)
        splitter.setSizes([270,950]);splitter.setStretchFactor(1,1);layout.addWidget(splitter,1)
        self.tabs.addTab(page,'传感器噪声')
        for box in [self.measured_box,self.reference_box,self.bias_box,self.model_box]:box.currentIndexChanged.connect(self._noise_inputs_changed)
        for spin in [self.measure_scale,self.reference_scale,self.noise_gap,self.start_spin,self.end_spin,self.model_mean,self.model_sigma,self.model_rho,self.model_df]:spin.valueChanged.connect(self._noise_inputs_changed)
        self.filter_time.toggled.connect(self._noise_inputs_changed)

    def _noise_inputs_changed(self,*_):
        if self.noise_result is not None:
            self._noise_dirty=True;self.noise_button.setText('更新分析')
            self.noise_context.setText('设置已修改 · 图表仍为上次结果，请点击“更新分析”。')

    def _model_visibility(self,*_):
        index=self.model_box.currentIndex()
        self.model_section.button.setText('对比噪声模型（可选）' if not index else '对比模型：'+self.model_box.currentText())
        for key,field in self.model_fields.items():
            field.setVisible(index>0 and (key in ['mean','sigma'] or (key=='rho' and index==3) or (key=='df' and index==2)))

    def _build_servo(self):
        page=QWidget();layout=QVBoxLayout(page)
        layout.addWidget(_hint('检查 Derived 舵角样条的残差、剔除点和支持区间。主图叠加角度、角速度或角加速度请用 Derived… 。'))
        row=QHBoxLayout();row.addWidget(QLabel('实测舵角'));self.servo_channel=_combo();self.servo_channel.setMaximumWidth(16777215)
        row.addWidget(self.servo_channel,1)
        self.servo_run=QPushButton('检查拟合');_primary(self.servo_run);self.servo_run.clicked.connect(self.run_servo)
        row.addWidget(self.servo_run);layout.addLayout(row)
        settings=_Fold('单位与拟合设置');form=QFormLayout()
        self.servo_unit=_combo(['自动（通道单位）','deg','rad'])
        self.servo_gap=_spin(.06,.001,.065);self.servo_smoothing=_spin(.012,.001,.1)
        self.servo_rate=_spin(100,1,1000,1)
        for label,widget in [('输入单位',self.servo_unit),('普通支持缺口（秒）',self.servo_gap),
                ('平滑时间（秒）',self.servo_smoothing),('显示 / 导出采样率（Hz）',self.servo_rate)]:form.addRow(label,widget)
        settings.content.addLayout(form)
        settings.content.addWidget(_hint('默认沿用数据预处理参数：60 ms 支持缺口、12 ms 平滑；拟合在原始时间戳上进行。输出采样率只影响显示与导出。'))
        layout.addWidget(settings)
        self.servo_summary=_hint('选择实测舵角通道，运行离线拟合。');layout.addWidget(self.servo_summary)
        tabs=QTabWidget();self.servo_plots=[]
        for title,unit in [('舵角','deg'),('角速度','deg/s'),('角加速度','deg/s²')]:
            plot=_plot('录制时间','s');plot.setLabel('left',title,units=unit);plot.addLegend()
            self.servo_plots.append(plot);tabs.addTab(plot,title)
        layout.addWidget(tabs,1);self.tabs.addTab(page,'舵角拟合质量')

    def run_servo(self):
        if not self._prepare_source():return
        recording=self.recording;name=self.servo_channel.currentText()
        if recording is None or name not in recording.channels:return
        config=dict(input_unit=['auto','deg','rad'][self.servo_unit.currentIndex()],
            maximum_support_gap_s=self.servo_gap.value(),smoothing_time_s=self.servo_smoothing.value(),
            sample_rate_hz=self.servo_rate.value())
        channel=recording.channels[name]
        fits = self.fits
        self._run(lambda:fits.get(channel,**config),self._servo_ready,'检测异常测量并拟合连续舵角…')

    def _servo_ready(self,result):
        self.servo_result=result
        for plot in self.servo_plots:plot.clear()
        raw_t=[];raw_y=[];bad_t=[];bad_y=[]
        for native in result['native']:
            raw_t.extend(native['time']);raw_y.extend(native['raw'])
            rejected=native['rejected'] & np.isfinite(native['raw'])
            bad_t.extend(native['time'][rejected]);bad_y.extend(native['raw'][rejected])
        self.servo_plots[0].plot(raw_t,raw_y,pen=None,symbol='o',symbolSize=3,
            symbolBrush='#8995a4',symbolPen=None,name='原始测量')
        self.servo_plots[0].plot(bad_t,bad_y,pen=None,symbol='x',symbolSize=9,
            symbolPen='#f87171',name='剔除点')
        for block in range(len(result['blocks'])):
            mask=result['block']==block
            for plot,key in zip(self.servo_plots,['angle_deg','velocity_deg_s','acceleration_deg_s2']):
                plot.plot(result['time_s'][mask],result[key][mask],pen=pg.mkPen('#60a5fa',width=2),
                    name='连续拟合' if block==0 else None)
        repaired=result['sample_kind']==2
        self.servo_plots[0].plot(result['time_s'][repaired],result['angle_deg'][repaired],pen=None,
            symbol='o',symbolSize=4,symbolBrush='#fbbf24',symbolPen=None,name='重建支持区')
        s=result['summary']
        self.servo_summary.setText(f"{result['channel']}：{s['native_points']:,} 个原始时间点，剔除 {s['rejected_points']:,} 点；"
            f"{s['blocks']} 个连续块，覆盖 {s['supported_duration_s']:.2f} s；保留测量拟合 RMSE {s['fit_rmse_deg']:.3f}°。灰：测量；红：剔除；蓝：拟合；黄：重建。")
        self.servo_summary.setToolTip('使用未来测量的离线拟合；RMSE只表示对保留测量的贴合度。缺口外不外推。角速度与角加速度由样条解析求导，块边界附近需谨慎解释。')
        self.status.setText('舵角拟合完成，可切换角速度 / 角加速度查看，或导出曲线与样条。')
        self._refresh_actions()

    def _noise_view_changed(self,*_):
        messages=[
            '灰色为传感器测量，蓝色为参考值加估计零偏。',
            '误差为测量与预期测量之差；查看尖峰和持续偏移。',
            '横轴是误差，纵轴是概率密度。可展开左侧的“对比噪声模型”。',
            '点越接近参考直线，分布越接近正态。此图仅作分布对照。',
            '正相关表示误差持续，负相关表示正负交替；接近零表示线性关联较弱。',
            '峰值表示误差中较强的频率成分，不直接代表传感器或机械共振。',
        ]
        index=self.noise_plot_tabs.currentIndex()
        text=messages[index]
        if self.noise_result and index in [4,5]:
            temporal=self.noise_result['features']['temporal']
            if temporal:
                block=max(temporal,key=lambda b:b['n'])
                text+=f' 当前显示 {block["start_s"]:.3f}–{block["end_s"]:.3f} s。'
            else:text='当前没有足够长且采样均匀的时间段，无法生成此图。'
        self.noise_temporal.setText(text)

    def _measured_changed(self,*_):
        name=self.measured_box.currentText()
        if not name:return
        if name.endswith('.measured'):
            prefix=name.removesuffix('.measured')
            self.reference_box.setCurrentText(prefix+'.joint');self.bias_box.setCurrentText(prefix+'.bias')

    def run_noise(self):
        if not self._prepare_source():return
        recording=self.recording
        if recording is None:return
        name=self.measured_box.currentText();reference=self.reference_box.currentText();bias=self.bias_box.currentText()
        if reference not in recording.channels:
            self._failed('请选择参考通道；参考可以是Joint、派生函数结果或明确的已知参考。');return
        config=dict(measured=name,reference=reference,bias=bias if bias in recording.channels else None,
            max_gap_s=self.noise_gap.value(),scale=self.measure_scale.value(),reference_scale=self.reference_scale.value(),
            start=self.start_spin.value() if self.filter_time.isChecked() else None,
            end=self.end_spin.value() if self.filter_time.isChecked() else None)
        if config['start'] is not None and config['start']>=config['end']:
            self._failed('时间范围必须开始早于结束。');return
        model=None
        if self.model_box.currentIndex():
            model=dict(kind=['','gaussian','student_t','ar1'][self.model_box.currentIndex()],
                mean=self.model_mean.value(),sigma=self.model_sigma.value(),rho=self.model_rho.value(),df=self.model_df.value())
        self.run_config['noise']=dict(config,model=model)
        def calculate():
            aligned=align_residual(recording.channels[name],recording.channels[reference],recording.channels.get(config['bias']),
                **{k:config[k] for k in ['max_gap_s','scale','reference_scale','start','end']})
            result=noise_features(aligned,config['max_gap_s'],model)
            return dict(aligned=aligned,features=result,config=dict(config,model=model),recording=recording.label,
                        units=dict(measurement=recording.channels[name].unit,reference=recording.channels[reference].unit))
        self._run(calculate,self._noise_ready,'对齐参考并计算分布、自相关与频谱…')

    def model_config(self):
        if not self.model_box.currentIndex():return None
        return dict(kind=['','gaussian','student_t','ar1'][self.model_box.currentIndex()],
                    mean=self.model_mean.value(),sigma=self.model_sigma.value(),rho=self.model_rho.value(),df=self.model_df.value())

    def load_noise_model(self):
        path,_=QFileDialog.getOpenFileName(self,'加载噪声模型配置','','JSON (*.json)')
        if not path:return
        try:
            config=json.loads(Path(path).read_text())
            if config['kind'] not in ['gaussian','student_t','ar1']:raise ValueError('支持 gaussian / student_t / ar1')
            if not np.isfinite(float(config['sigma'])) or float(config['sigma'])<0:raise ValueError('sigma必须有限且非负')
            if not np.isfinite(float(config.get('mean',0))):raise ValueError('mean必须有限')
            if config['kind']=='ar1' and not abs(float(config.get('rho',.8)))<1:raise ValueError('rho必须在(-1,1)内')
            if config['kind']=='student_t' and not 2<float(config.get('df',4))<=1000:raise ValueError('df必须在(2,1000]内')
            self.model_box.setCurrentIndex(['','gaussian','student_t','ar1'].index(config['kind']))
            for widget,key,default in [(self.model_mean,'mean',0),(self.model_sigma,'sigma',.1),(self.model_rho,'rho',.8),(self.model_df,'df',4)]:widget.setValue(float(config.get(key,default)))
            self.status.setText('已加载模型；点击计算残差与特征以比较。模型标准差使用当前比较后的单位。')
        except Exception as error:self._failed(str(error))

    def save_noise_model(self):
        config=self.model_config()
        if config is None:
            self._failed('先选择一个噪声模型。');return
        path,_=QFileDialog.getSaveFileName(self,'保存噪声模型配置','noise_model.json','JSON (*.json)')
        if path:Path(path).write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n')

    def run_covariance(self):
        if not self.noise_result:
            self._failed('请先计算一个轴的残差。');return
        config=self.noise_result['config'];name=config['measured']
        # Paired handoff names encode axis unambiguously; other names require
        # explicit single-axis analysis rather than guessing arbitrary mappings.
        if not name.endswith(('_x.measured','_y.measured','_z.measured')):
            self._failed('自动同组协方差用于已配对的 *_x/y/z.measured 和 .joint/.bias 通道。可加载传感器/Joint数据对使用。');return
        prefix=name.rsplit('_',1)[0];bindings=[]
        for axis in 'xyz':
            measured=prefix+'_'+axis+'.measured';reference=prefix+'_'+axis+'.joint';bias=prefix+'_'+axis+'.bias'
            if measured not in self.recording.channels or reference not in self.recording.channels:continue
            bindings.append(dict(measured=measured,reference=reference,bias=bias if config['bias'] else None,
                **{k:config[k] for k in ['scale','reference_scale','start','end']}))
        recording=self.recording
        def ready(result):
            self.noise_result['covariance']=result
            text=np.array2string(result['covariance'],precision=5)
            self.covariance_label.setText(f'{result["n"]} 个同步样本 · 协方差已计算（悬停查看）')
            self.covariance_label.setToolTip('通道：'+str(result['channels'])+'\n协方差（单位平方）：\n'+text+'\n相关系数：\n'+np.array2string(result['correlation'],precision=4))
            self.status.setText('同组残差协方差：'+text)
        self._run(lambda:residual_covariance(recording,bindings,config['max_gap_s']),ready,'按严格相同时刻计算轴间协方差…')

    def _noise_ready(self,result):
        self._noise_dirty=False;self.noise_button.setText('重新分析')
        self.noise_result=result;self.comparison_result=None;self._draw_noise()
        self._refresh_actions()
        summary=result['features']['summary']
        self.status.setText(f'残差分析完成：{summary["n"]} 点，标准差 {summary["std"]:.6g}，RMSE {summary["rmse"]:.6g}。')

    def _draw_noise(self):
        result=self.noise_result
        if not result:return
        for plot in self.noise_plots:plot.clear()
        a=result['aligned'];f=result['features'];valid=np.asarray(a['valid'],bool)
        t=np.asarray(a['time']);r=np.asarray(a['residual']);expected=np.asarray(a['reference'])+np.asarray(a['bias'])
        sessions=np.asarray(a['sessions'])
        for sid in np.unique(sessions):
            idx=np.flatnonzero((sessions==sid)&valid)
            if not len(idx):continue
            # NaN-separated view prevents bridging missing reference intervals.
            for cuts in np.split(idx,np.flatnonzero((np.diff(idx)>1)|(np.diff(t[idx])>result['config']['max_gap_s']))+1):
                self.noise_plots[0].plot(t[cuts],np.asarray(a['measurement'])[cuts],pen='#9ca3af')
                self.noise_plots[0].plot(t[cuts],expected[cuts],pen='#4ea1ff')
                self.noise_plots[1].plot(t[cuts],r[cuts],pen='#4ea1ff')
        self.noise_plots[0].setTitle('灰：原始测量；蓝：参考＋估计零偏（已应用倍率）')
        self.noise_plots[2].plot(f['hist_edges'],f['hist_density'],stepMode='center',fillLevel=0,brush=(78,161,255,80),pen='#4ea1ff',name='当前录制')
        self.noise_plots[3].plot(f['qq_normal'],f['qq_sample'],pen=None,symbol='o',symbolSize=3,name='当前录制')
        summary=f['summary'];qx=np.asarray(f['qq_normal'])
        for key,value in self.metric_values.items():
            value.setText(f'{summary[key]:,}' if key=='n' else f'{summary[key]:.4g}')
        unit=result.get('units',{}).get('measurement','')
        self.noise_context.setText(f'{result["config"]["measured"]}  →  {result["config"]["reference"]}'+(' · '+unit if unit else ''))
        if self._noise_dirty:self.noise_context.setText('设置已修改 · 图表仍为上次结果，请点击“更新分析”。')
        self.noise_context.setToolTip(json.dumps(result['config'],ensure_ascii=False,indent=2))
        for key in ['mean','std','rmse']:self.metric_values[key].setToolTip('已应用倍率后的测量单位：'+(unit or '未声明'))
        self.noise_plots[3].plot(qx,summary['mean']+summary['std']*qx,pen=pg.mkPen('#9ca3af',style=Qt.DashLine),name='矩匹配正态参考')
        temporal=f['temporal']
        # Plot the longest eligible block, and say which block was selected.
        if temporal:
            block=max(temporal,key=lambda b:b['n'])
            self.noise_plots[4].plot(block['lag_s'],block['acf'],pen='#4ea1ff',name='最长合格时间块')
            self.noise_plots[5].plot(block['frequency_hz'],block['psd'],pen='#4ea1ff',name='最长合格时间块')
            self.noise_temporal.setToolTip(f'{len(temporal)} 个合格时间块。显示最长块：Session {block["session"]}，{block["start_s"]:.6f}–{block["end_s"]:.6f} s，{block["n"]}点。导出保留全部块。')
        else:self.noise_temporal.setToolTip('至少32点，间隔RMS抖动≤5%、最大≤20%。不跨缺口或会话拼接数据。')
        rows=[['当前录制']+[summary[k] for k in ['n','mean','std','rmse','mad_sigma','p05','p95','skewness','excess_kurtosis']]]
        model=f['model']
        if model:
            ms=model['summary'];rows.append(['预设模型']+[ms[k] for k in ['n','mean','std','rmse','mad_sigma','p05','p95','skewness','excess_kurtosis']])
            self.noise_plots[2].plot(f['hist_edges'],model['hist_density'],stepMode='center',pen='#f5b942',name='预设模型')
            self.noise_plots[3].plot(f['qq_normal'],model['quantiles'],pen='#f5b942',name='预设模型')
            if temporal:
                lag=np.asarray(block['lag_s']);expected_ac=np.asarray(model['expected_acf'])[:len(lag)]
                self.noise_plots[4].plot(lag,expected_ac,pen='#f5b942',name='预设模型期望ACF')
        if self.comparison_result:
            other=self.comparison_result;of=other['features'];os=of['summary']
            rows.append(['对比：'+other.get('recording','外部结果')]+[os[k] for k in ['n','mean','std','rmse','mad_sigma','p05','p95','skewness','excess_kurtosis']])
            self.noise_plots[2].plot(of['hist_edges'],of['hist_density'],stepMode='center',pen='#58d68d',name='外部录制')
            self.noise_plots[3].plot(of['qq_normal'],of['qq_sample'],pen='#58d68d',name='外部录制')
            if of['temporal']:
                ob=max(of['temporal'],key=lambda b:b['n'])
                self.noise_plots[4].plot(ob['lag_s'],ob['acf'],pen='#58d68d',name='外部录制最长合格块')
                self.noise_plots[5].plot(ob['frequency_hz'],ob['psd'],pen='#58d68d',name='外部录制最长合格块')
        _fill(self.stats_table,['对象','样本','均值','标准差','RMSE','MAD尺度','P05','P95','偏度','超额峰度'],rows)
        self._noise_view_changed()

    def open_noise_comparison(self):
        if not self.noise_result:
            self._failed('请先完成当前录制的残差分析。');return
        path,_=QFileDialog.getOpenFileName(self,'选择另一录制导出的 noise.json','','JSON (*.json)')
        if not path:return
        try:
            other=json.loads(Path(path).read_text(encoding='utf-8'))
            current=self.noise_result
            for key in ['scale','reference_scale','max_gap_s']:
                if other['config'][key]!=current['config'][key]:raise ValueError('两份分析的单位倍率/缺口配置不同，请用相同配置重新分析。')
            if other.get('units')!=current.get('units'):raise ValueError('两份分析的通道单位声明不同，不能直接叠加。')
            if bool(other['config']['bias'])!=bool(current['config']['bias']):raise ValueError('两份分析扣除零偏的口径不同。')
            if other['features']['summary']['n']<2:raise ValueError('对比结果样本不足。')
            self.comparison_result=other;self._draw_noise()
            self.status.setText('已加载对比结果：'+path+'。请确认参考物理量、坐标系与工况一致。')
        except Exception as error:self._failed(str(error))

    def export(self):
        recording=self.recording
        if recording is None:return
        if not any([self.quality_results,self.timing_result,self.noise_result,self.servo_result,self.dynamics_page.result]):
            self._failed('请先运行至少一项分析。');return
        parent=QFileDialog.getExistingDirectory(self,'选择分析结果父目录，每次创建新的analysis目录')
        if not parent:return
        quality=self.quality_results;timing=self.timing_result;noise=self.noise_result;config=dict(self.run_config);comparison=self.comparison_result
        servo=self.servo_result
        dynamics=self.dynamics_page.result
        def done(path):
            # Save visible plots next to numerical output, then refresh file hashes.
            import pyqtgraph.exporters
            plots=[]
            if quality:plots.extend([('quality_waveform',self.quality_plot),('quality_intervals',self.interval_plot)])
            if timing:plots.append(('task_timeline',self.timing_plot))
            if noise:plots.extend(zip(['measurement_reference','residual','distribution','qq','acf','psd'],self.noise_plots))
            if servo:plots.extend(zip(['servo_angle','servo_velocity','servo_acceleration'],self.servo_plots))
            if dynamics:plots.extend((f'dynamics_{self.dynamics_page.group.currentData()}_{i}',plot) for i,plot in enumerate(self.dynamics_page.plots) if not plot.isHidden())
            for name,plot in plots:
                exporter=pg.exporters.ImageExporter(plot.plotItem);exporter.parameters()['width']=1400;exporter.export(str(path/(name+'.png')))
            from offline_analysis.core import digest
            manifest_path=path/'manifest.json';manifest=json.loads(manifest_path.read_text());manifest['files_sha256']={str(p.relative_to(path)):digest(p) for p in path.rglob('*') if p.is_file() and p!=path/'manifest.json'}
            manifest['rendered_quality_channel']=self.quality_table.item(self.quality_table.currentRow(),0).text() if quality and self.quality_table.currentRow()>=0 else None
            if dynamics:manifest['rendered_dynamics_group']=self.dynamics_page.group.currentData()
            manifest_path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
            self.status.setText('已导出：'+str(path))
        self._run(lambda:export_analysis(parent,recording,quality,timing,noise,config,comparison,servo=servo,dynamics=dynamics),done,'导出本次分析与来源记录…')
