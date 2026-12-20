from PyQt5.QtGui import QColor, QPen
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QCheckBox, QLabel, QSpinBox, QGridLayout, QMessageBox, QLineEdit, QComboBox, QFrame, QTabWidget, QGroupBox,
    QScrollArea, QColorDialog, QDoubleSpinBox, QFileDialog, QDialog, QDialogButtonBox, QFormLayout,
    QAbstractItemView, QAbstractSpinBox, QHeaderView, QSizePolicy, QTableWidget, QTableWidgetItem
)
from PyQt5.QtCore import QEvent, QPointF, QSettings, QTimer, Qt, pyqtSignal
from bisect import bisect_left
import math
import numpy as np
import pyqtgraph as pg
import time
from datetime import datetime
import os
import serial.tools.list_ports

from data_transporter import DataTransporter
from clock_alignment import AlignmentMode
from host_clock import alignment_clock_label
from ui.RelativeTimeAxis import RelativeTimeAxis
from ui.clock_offset_plot import ClockOffsetPlot
from data_model import DataModel
from data_receiver import DataReceiver
from data_transporter_thread import DataTransporterThread
from monitor_csv import (
    can_replay_on_device_clock,
    plottable_series,
    read_monitor_csv,
    write_monitor_csv,
)
from network_clock import ClockEstimatorStrategy
from timeline_controller import TimelineController, TimelineState
from ui.timeline_bar import TimelineBar
from ui.reorderable_section_container import ReorderableSectionContainer
from ui.task_variable_group import TaskVariableGroup, task_display_order
from ui.theme import (
    CURVE_OUTLINE,
    ERROR_HEX,
    PLOT_BG_HEX,
    curve_label_style,
    curve_needs_outline,
    set_section_kind,
    set_semantic_state,
)
from ui.variable_control import VariableControlItem
from ui.flight_visualization_window import FlightVisualizationWindow
from waveform_capture import WaveformCaptureWindow
from enum import Enum
from ui.curve_expression import (
    CurveExpressionError,
    CurveExpressionParser,
    clip_scalar,
    clip_series,
    expression_validation_errors,
    resolve_clip_bounds,
)
from derived.curves import FUNCTIONS, requests_in
from ui.derived_snapshots import DerivedSnapshots, add_offline_functions
from ui.curve_state import ActiveDataSource, expression_refs, resolve_derived_health
from ui.curve_data_engine import (
    UnwrappedSeries,
    hampel_filter,
    min_max_downsample,
    moving_average,
    moving_median,
)

'''
CURRENT STATE  |    start           stop            clear
IDLE           |    RUNNING         ----            ----                
RUNNING        |    ----            STOPPING        CLEARING
STOPPED        |    RUNNING         ----            CLEARING

STOPPING -> redraw current plot data -> STOPPED
CLEARING -> (clear all points) -> IDLE

Plot data pipeline:
DataModel source -> referenced-curve transform -> derived expression ->
derived-curve transform -> time-window clip -> PlotWidget.
AutoX controls the clip window rule. Pan/zoom controls the ViewBox and exits
AutoX, but does not rewrite t_now_line. Pause exits AutoX/AutoY and freezes
t_now_line; resume restores the Auto states from before pause.
'''


class PlotState(Enum):
    IDLE = 0  # 鍒濆鏈帴鏀?
    RUNNING = 1  # 姝ｅ湪鎺ユ敹
    STOPPING = 2  # 姝ｅ湪鏆傚仠
    STOPPED = 3  # 鎺ユ敹鏆傚仠
    CLEARING = 4  # 姝ｅ湪娓呴櫎鏁版嵁


class _ClickableLabel(QLabel):
    clicked = pyqtSignal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _CompactDoubleSpinBox(QDoubleSpinBox):
    def textFromValue(self, value):
        text = f"{value:.{self.decimals()}f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


class PlotWindow(QWidget):
    SECTION_ORDER_SETTINGS_KEY = "dataflow/section_order_v1"

    def __init__(self, persist_layout=True):
        super().__init__()
        self.setWindowTitle("Monitor v3.5.1")
        self._layout_settings = QSettings("NeuroFlap", "Monitor") if persist_layout else None
        self.timeline = TimelineController(parent=self)
        self._timeline_data_revision = -1
        self._timeline_playhead_ms = None
        self._history_alignment_active = True
        self._updating_playhead_line = False
        saved_section_order = (
            self._layout_settings.value(self.SECTION_ORDER_SETTINGS_KEY, [])
            if self._layout_settings is not None
            else []
        )
        if isinstance(saved_section_order, str):
            saved_section_order = [saved_section_order]
        self._custom_section_order = [str(section) for section in saved_section_order]
        self.tf_variables = ["F_X", "F_Y", "F_Z", "T_X", "T_Y", "T_Z"]
        self.mocap_variable_templates = [
            ("Mocap_pitch", True), ("Mocap_roll", True), ("Mocap_yaw", True),
            ("Mocap_X", True), ("Mocap_Y", True), ("Mocap_Z", True),
            ("Mocap_AVX", False), ("Mocap_AVY", False), ("Mocap_AVZ", False),
            ("Mocap_AAX", False), ("Mocap_AAY", False), ("Mocap_AAZ", False),
            ("Mocap_SpeedX", True), ("Mocap_SpeedY", True), ("Mocap_SpeedZ", True),
            ("Mocap_AccX", True), ("Mocap_AccY", True), ("Mocap_AccZ", True),
            ("Mocap_Speed", True), ("Mocap_Acc", True),
            ("Mocap_qx", False), ("Mocap_qy", False), ("Mocap_qz", False), ("Mocap_qw", False),
            ("Mocap_Quality", False),
            ("Wing1_pitch", True), ("Wing1_roll", True), ("Wing1_yaw", True),
            ("Wing1_X", True), ("Wing1_Y", True), ("Wing1_Z", True),
            ("Wing1_AVX", False), ("Wing1_AVY", False), ("Wing1_AVZ", False),
            ("Wing1_AAX", False), ("Wing1_AAY", False), ("Wing1_AAZ", False),
            ("Wing1_SpeedX", True), ("Wing1_SpeedY", True), ("Wing1_SpeedZ", True),
            ("Wing1_AccX", True), ("Wing1_AccY", True), ("Wing1_AccZ", True),
            ("Wing1_Speed", True), ("Wing1_Acc", True),
            ("Wing1_qx", False), ("Wing1_qy", False), ("Wing1_qz", False), ("Wing1_qw", False),
            ("Wing1_Quality", False),
            ("Wing2_pitch", True), ("Wing2_roll", True), ("Wing2_yaw", True),
            ("Wing2_X", True), ("Wing2_Y", True), ("Wing2_Z", True),
            ("Wing2_AVX", False), ("Wing2_AVY", False), ("Wing2_AVZ", False),
            ("Wing2_AAX", False), ("Wing2_AAY", False), ("Wing2_AAZ", False),
            ("Wing2_SpeedX", True), ("Wing2_SpeedY", True), ("Wing2_SpeedZ", True),
            ("Wing2_AccX", True), ("Wing2_AccY", True), ("Wing2_AccZ", True),
            ("Wing2_Speed", True), ("Wing2_Acc", True),
            ("Wing2_qx", False), ("Wing2_qy", False), ("Wing2_qz", False), ("Wing2_qw", False),
            ("Wing2_Quality", False),
            ("Marker_Id", False), ("Marker_Group", False),
            ("Marker_X", False), ("Marker_Y", False), ("Marker_Z", False),
        ]

        # All plotted variables: TF fixed + MoCap fixed + ESP32 dynamic.
        self.signal_variables = []
        self.dynamic_signal_variables = []
        self.default_visible_count = 8

        # 缁樺浘绐楀彛
        self.plot_widget = pg.PlotWidget()
        self.plot_widget.setBackground(PLOT_BG_HEX)
        self.plot_widget.showGrid(x=True, y=True)
        self.plot_widget.enableAutoRange(axis=1, enable=False)
        self.view_box = self.plot_widget.getViewBox()
        self.view_box.sigRangeChangedManually.connect(self.manual_scroll)
        self.curves = {}  # 鍙橀噺鍚?-> 鏇茬嚎
        self.colors = {}  # 褰撳墠棰滆壊
        self.default_colors = {}  # 榛樿棰滆壊
        self.curve_transforms = {}
        self.curve_specs = {}
        self.curve_visibility = {}
        self._curve_view_data = {}
        self._curve_cache = {}
        self._unwrap_cache = {}
        self._unwrap_cache_generation = None
        self._curve_render_signatures = {}
        self._curve_expression_revision = 0
        self.snapshots = DerivedSnapshots(self)
        self.active_data_source = ActiveDataSource.none()
        self.active_capture_metadata = {}
        self._analysis_imported_series = None
        self._analysis_imported_epoch = None
        self._analysis_imported_device_time = False
        self.replay_unmapped_sample_count = 0
        self.available_raw_variables = set()
        self.derived_health = {}
        self._live_activation_requested = False
        self.selected_var_name = None
        self.selected_curve_focus_active = False
        self.selected_hover_point = None
        self.hover_hit_px = 48.0
        self._plot_mouse_press_curve_selected = False
        self._updating_selected_controls = False
        self.fully_plotted = False
        self.auto_scroll_enabled = True
        self.auto_scroll_enabled_before_pause = True
        self.auto_y_enabled = True
        self.auto_y_enabled_before_pause = True

        # 鏃堕棿杞村彉閲?
        self.reception_start_time = time.time() * 1000  # ms
        self.window_start = time.time() * 1000  # ms 鍒濆涓虹▼搴忓惎鍔ㄦ椂
        self.window_now = time.time() * 1000
        # 鏁版嵁妯″瀷涓庢敹鍙戝櫒
        self.sdk_ip = "172.16.23.64"
        self.esp32_ip = "192.168.4.1"
        self.esp32_port = 28090
        self.rigid_id = "Rigid_Body"
        self.rigid_wing1_id = "Rigid_Wing_L"
        self.rigid_wing2_id = "Rigid_Wing_R"
        static_variables = self.tf_variables + [name for name, _ in self.mocap_variable_templates]
        self.static_variable_names = set(static_variables)
        self.available_raw_variables = set(self.static_variable_names)
        self.data_model = DataModel(static_variables)
        # self.data_transporter = None
        self.data_transporter = DataTransporter(self.esp32_ip, self.esp32_port)
        self.data_receiver = DataReceiver(
            self.data_model,
            self,
        )
        self.data_receiver.start()
        # 瀛愮獥鍙?
        self.waveform_capture_window = None
        self.flight_visualization_window = None

        # csv filename edit
        self.export_filename_edit = QLineEdit(self)
        self.export_filename_edit.setFixedWidth(130)  # 鍗曚綅鏄儚绱?
        self.export_filename_edit.setPlaceholderText("filename")

        # CSV export button
        self.export_button = QPushButton("Export CSV", self)
        self.export_button.clicked.connect(self.export_csv)

        self.import_button = QPushButton("Import CSV", self)
        self.import_button.clicked.connect(self.import_csv)

        self.window_spin = QSpinBox()
        self.window_spin.setRange(1, 60)
        self.fixed_window_seconds = 5
        self.window_spin.setValue(self.fixed_window_seconds)
        self.window_spin.setSuffix(" s")
        self.window_spin.valueChanged.connect(self.update_window_duration)

        self.auto_x = QCheckBox("AutoX")
        self.auto_x.setChecked(True)
        self.auto_x.stateChanged.connect(self.set_auto_scroll_enabled)

        self.auto_y = QCheckBox("AutoY")
        self.auto_y.setChecked(True)
        self.auto_y.stateChanged.connect(self.set_auto_y_enabled)

        # ===== 涓嬮儴鎺ユ敹鎺у埗鍖?=====

        self.toggle_reception_btn = QPushButton("Start Receive")
        set_semantic_state(self.toggle_reception_btn, "warning")
        self.toggle_reception_btn.clicked.connect(self.toggle_reception)

        self.clear_btn = QPushButton("Clear Plot")
        self.clear_btn.clicked.connect(self.clear_data)

        self.auto_scale_btn = QPushButton("Auto Scale")
        set_semantic_state(self.auto_scale_btn, "accent")
        self.auto_scale_btn.clicked.connect(self.auto_scale_all)

        self.open_capture_btn = QPushButton("Waveform Capture")
        self.open_capture_btn.clicked.connect(self.open_waveform_capture)
        self.open_flight_visualization_btn = QPushButton("Flight Visualization")
        self.open_flight_visualization_btn.clicked.connect(
            self.open_flight_visualization
        )

        self.nf_ip_input = QLineEdit(self.esp32_ip)
        self.nf_ip_input.setFixedWidth(140)
        self.nf_port_input = QLineEdit("28080")
        self.nf_port_input.setFixedWidth(80)
        self.nf_connect_btn = QPushButton("Connect")
        self.nf_connect_btn.clicked.connect(self.connect_nfv3)
        self.nf_disconnect_btn = QPushButton("Disconnect")
        self.nf_disconnect_btn.clicked.connect(self.disconnect_nfv3)
        self.nf_status_label = QLabel("● Disconnected")
        set_semantic_state(self.nf_status_label, "muted")
        self.nf_local_ip_label = QLabel("0.0.0.0")
        self.nf_busy_label = QLabel("")
        self.nf_busy_label.setVisible(False)
        self.active_source_label = QLabel(self.active_data_source.label)
        self.active_source_label.setToolTip(self.active_data_source.detail)
        self.active_source_label.setMinimumWidth(0)
        self.active_source_label.setSizePolicy(
            QSizePolicy.Ignored, QSizePolicy.Preferred
        )
        self.nf_clock_label = QLabel("Sync: --")
        set_semantic_state(self.nf_clock_label, "muted")
        self.nf_clock_settings_btn = QPushButton("Clock...")
        self.nf_clock_settings_btn.clicked.connect(self._show_clock_settings)
        self.alignment_mode_combo = QComboBox()
        self.alignment_mode_combo.addItem("Realtime", AlignmentMode.REALTIME.value)
        self.alignment_mode_combo.addItem(
            "Calibrated", AlignmentMode.CALIBRATED.value
        )
        self.alignment_mode_combo.currentIndexChanged.connect(
            self.set_alignment_mode
        )
        self.clock_align_btn = QPushButton("Align")
        self.clock_align_btn.clicked.connect(self.request_clock_alignment)
        self.clock_alignment_status_label = QLabel("No calibration")
        set_semantic_state(self.clock_alignment_status_label, "muted")
        self.clock_domain_combo = QComboBox()
        self.clock_domain_combo.addItem("NeuroFlap", "neuroflap")
        self.clock_domain_combo.addItem("FT", "ft")
        self.clock_domain_combo.currentIndexChanged.connect(
            lambda _index: self._refresh_clock_offset_plot(force=True)
        )
        self.clock_offset_plot = None
        self._clock_offset_plot_signature = None
        self.clock_settings_dialog = None
        self.nf_snapshot_contention_label = _ClickableLabel("Snapshot contention: 0")
        self.nf_snapshot_contention_label.setCursor(Qt.PointingHandCursor)
        self.nf_snapshot_contention_label.clicked.connect(
            self._show_snapshot_contention_details
        )
        set_semantic_state(self.nf_snapshot_contention_label, "muted")
        self._snapshot_contention_status = {"total": 0, "tasks": []}
        self.snapshot_contention_dialog = None
        self.snapshot_contention_table = None

        # ===== 鍙橀噺鍕鹃€夊尯鍩?=====
        self.var_controls = {}
        self.dataflow_export_grid = None
        self.dataflow_export_scroll = None
        self.dataflow_export_container = None
        self.dataflow_export_count = 0
        self.dataflow_export_sections = {}
        self.dataflow_export_section_order = []
        self.dynamic_signal_descriptors = {}
        self.task_variable_groups = {}
        self.task_latency_vars = {}
        self.tf_signal_grid = None
        self.tf_signal_count = 0
        self.mocap_signal_grid = None
        self.mocap_signal_count = 0
        self.dynamic_signal_sections = {}

        # Variable area: split by tabs.
        variable_layout = QHBoxLayout()

        # === 宸﹁竟 ESP32鍙橀噺===

        # === 鍙宠竟 鍏跺畠鍙橀噺===

        # 涓插彛閫夋嫨涓庤繛鎺ュ姏浼犳劅鍣ㄦ寜閽?
        port_label = QLabel("Bota Port:")

        self.serial_combo = QComboBox()
        self.serial_combo.setFixedWidth(130)
        self.refresh_serial_ports()

        self.toggle_bota_btn = QPushButton("Connect Sensor")
        set_semantic_state(self.toggle_bota_btn, "warning")
        self.toggle_bota_btn.setCheckable(True)
        self.toggle_bota_btn.clicked.connect(self.toggle_bota_connection)

        # Bias 璁剧疆鎸夐挳
        self.bias_button = QPushButton("Bias")
        set_semantic_state(self.bias_button, "accent")
        self.bias_button.clicked.connect(self.data_receiver.set_ft_bias)
        # self.bias_button.clicked.connect(self.data_receiver.set_ft_bias)  # 鍋囪浣犲湪 data_receiver 涓畾涔変簡 set_ft_bias 鏂规硶

        # 鍔涗紶鎰熷櫒鐘舵€佹樉绀?
        self.bota_status_label = QLabel("state:" + self.data_receiver.bota_state)
        self.bota_status_label.setFixedHeight(24)
        self.bota_status_label.setAlignment(Qt.AlignCenter)

        # TF fixed variables + ESP32 dynamic variables.
        tf_signal_grid = QGridLayout()
        self.tf_signal_grid = tf_signal_grid

        # Dynamic signal controls from ESP32 schema response.
        dataflow_export_scroll = QScrollArea()
        dataflow_export_scroll.setWidgetResizable(False)
        dataflow_export_scroll.setFrameShape(QFrame.NoFrame)
        dataflow_export_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        dataflow_export_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        dataflow_export_container = ReorderableSectionContainer()
        dataflow_export_container.order_changed.connect(self._set_custom_section_order)
        dataflow_export_grid = dataflow_export_container.grid
        dataflow_export_scroll.setWidget(dataflow_export_container)
        self.dataflow_export_scroll = dataflow_export_scroll
        self.dataflow_export_container = dataflow_export_container
        self.dataflow_export_grid = dataflow_export_grid

        # MoCap fixed variables.
        mocap_signal_grid = QGridLayout()
        self.mocap_signal_grid = mocap_signal_grid

        # 鎺ユ敹mocap琛?
        mocap_rx_layout = QHBoxLayout()
        mocap_rx_layout.addWidget(QLabel("MoCap SDK IP:"))

        # 娣诲姞 IP 杈撳叆妗嗭紝璁剧疆榛樿鍊?
        self.mocap_ip_input = QLineEdit()
        self.mocap_ip_input.setText(self.sdk_ip)
        self.mocap_ip_input.setFixedWidth(130)  # 鍙€夛細闄愬埗瀹藉害
        mocap_rx_layout.addWidget(self.mocap_ip_input)

        mocap_rx_layout.addWidget(QLabel("Rigid:"))
        self.mocap_rigid_input = QLineEdit()
        self.mocap_rigid_input.setText(self.rigid_id)
        self.mocap_rigid_input.setFixedWidth(130)  # 鍙€夛細闄愬埗瀹藉害
        mocap_rx_layout.addWidget(self.mocap_rigid_input)

        mocap_rx_layout.addWidget(QLabel("Wing1:"))
        self.mocap_rigid_wing1_input = QLineEdit()
        self.mocap_rigid_wing1_input.setText(self.rigid_wing1_id)
        self.mocap_rigid_wing1_input.setFixedWidth(130)  # 鍙€夛細闄愬埗瀹藉害
        mocap_rx_layout.addWidget(self.mocap_rigid_wing1_input)

        mocap_rx_layout.addWidget(QLabel("Wing2:"))
        self.mocap_rigid_wing2_input = QLineEdit()
        self.mocap_rigid_wing2_input.setText(self.rigid_wing2_id)
        self.mocap_rigid_wing2_input.setFixedWidth(130)  # 鍙€夛細闄愬埗瀹藉害
        mocap_rx_layout.addWidget(self.mocap_rigid_wing2_input)

        mocap_rx_layout.addStretch()

        self.R_MoCap_button = QPushButton("Receive from MoCap")
        set_semantic_state(self.R_MoCap_button, "warning")
        self.R_MoCap_button.setCheckable(True)
        self.R_MoCap_button.clicked.connect(self.toggle_mocap)
        mocap_rx_layout.addWidget(self.R_MoCap_button)

        # 鍥炰紶esp琛?
        mocap_tx_layout = QHBoxLayout()
        mocap_tx_layout.addWidget(QLabel("ESP32 UDP IP:"))

        # 娣诲姞 IP 杈撳叆妗嗭紝璁剧疆榛樿鍊?
        self.esp32_rx_ip_input = QLineEdit()
        self.esp32_rx_ip_input.setText("192.168.4.1")
        self.esp32_rx_ip_input.setFixedWidth(130)  # 鍙€夛細闄愬埗瀹藉害

        mocap_tx_layout.addWidget(self.esp32_rx_ip_input)

        mocap_tx_layout.addWidget(QLabel("PORT:"))

        self.esp32_rx_port_input = QLineEdit()
        self.esp32_rx_port_input.setText("28090")
        self.esp32_rx_port_input.setFixedWidth(100)  # 鍙€夛細闄愬埗瀹藉害
        mocap_tx_layout.addWidget(self.esp32_rx_port_input)

        mocap_tx_layout.addStretch()

        self.T_Esp32_button = QPushButton("Transport to ESP32")
        set_semantic_state(self.T_Esp32_button, "warning")
        self.T_Esp32_button.setCheckable(True)
        self.T_Esp32_button.clicked.connect(self.toggle_transport)
        mocap_tx_layout.addWidget(self.T_Esp32_button)

        for var_name in self.tf_variables:
            self._register_static_variable(
                var_name=var_name,
                checked=False,
                grid=self.tf_signal_grid,
                columns=3,
                count_attr="tf_signal_count",
                show_control=True,
            )

        for var_name, visible in self.mocap_variable_templates:
            self._register_static_variable(
                var_name=var_name,
                checked=False,
                grid=self.mocap_signal_grid,
                columns=6,
                count_attr="mocap_signal_count",
                show_control=visible,
            )

        port_layout = QHBoxLayout()
        port_layout.addWidget(port_label)
        port_layout.addWidget(self.serial_combo)
        port_layout.addWidget(self.toggle_bota_btn)
        port_layout.addWidget(self.bota_status_label)
        port_layout.addStretch()
        port_layout.addWidget(self.bias_button)

        neuroflap_page = QWidget()
        neuroflap_page_layout = QVBoxLayout(neuroflap_page)
        neuroflap_page_layout.setContentsMargins(4, 4, 4, 4)
        neuroflap_page_layout.setSpacing(3)
        nfv3_ctrl_layout = QHBoxLayout()
        nfv3_ctrl_layout.setContentsMargins(0, 0, 0, 0)
        nfv3_ctrl_layout.setSpacing(6)
        nfv3_ctrl_layout.addWidget(QLabel("Local IP:"))
        nfv3_ctrl_layout.addWidget(self.nf_local_ip_label)
        nfv3_ctrl_layout.addWidget(QLabel("ESP32 IP:"))
        nfv3_ctrl_layout.addWidget(self.nf_ip_input)
        nfv3_ctrl_layout.addWidget(QLabel("Port:"))
        nfv3_ctrl_layout.addWidget(self.nf_port_input)
        nfv3_ctrl_layout.addWidget(self.nf_connect_btn)
        nfv3_ctrl_layout.addWidget(self.nf_disconnect_btn)
        self.buffer_viewer = None
        self.buffer_btn = QPushButton("Buffers…")
        self.buffer_btn.setToolTip("Preview buffers independently of scalar telemetry (TCP 8091)")
        self.buffer_btn.clicked.connect(self.open_buffer_viewer)
        nfv3_ctrl_layout.addWidget(self.buffer_btn)
        nfv3_ctrl_layout.addWidget(self.nf_status_label)
        nfv3_ctrl_layout.addStretch()
        self.reset_section_layout_btn = QPushButton("Reset layout")
        self.reset_section_layout_btn.clicked.connect(self.reset_section_layout)
        nfv3_ctrl_layout.addWidget(self.reset_section_layout_btn)
        self.nfv3_ctrl_layout = nfv3_ctrl_layout

        nfv3_status_layout = QHBoxLayout()
        nfv3_status_layout.setContentsMargins(0, 0, 0, 0)
        nfv3_status_layout.setSpacing(10)
        nfv3_status_layout.addWidget(self.active_source_label, 1)
        nfv3_status_layout.addWidget(self.nf_clock_label)
        nfv3_status_layout.addWidget(self.nf_snapshot_contention_label)
        nfv3_status_layout.addWidget(self.nf_clock_settings_btn)
        self.nfv3_status_layout = nfv3_status_layout

        neuroflap_page_layout.addLayout(nfv3_ctrl_layout)
        neuroflap_page_layout.addLayout(nfv3_status_layout)
        neuroflap_page_layout.addWidget(self.nf_busy_label)
        neuroflap_page_layout.addWidget(dataflow_export_scroll, 1)

        bota_page = QWidget()
        bota_page_layout = QVBoxLayout(bota_page)
        bota_page_layout.addLayout(port_layout)
        bota_page_layout.addWidget(QLabel("Bota FT Variables (Fixed 6):"))
        bota_page_layout.addLayout(tf_signal_grid)
        bota_page_layout.addStretch()

        mocap_page = QWidget()
        mocap_page_layout = QVBoxLayout(mocap_page)
        mocap_page_layout.addLayout(mocap_rx_layout)
        mocap_page_layout.addLayout(mocap_tx_layout)
        mocap_page_layout.addWidget(QLabel("MoCap Variables:"))
        mocap_page_layout.addLayout(mocap_signal_grid)
        mocap_page_layout.addStretch()

        tab_widget = QTabWidget()
        tab_widget.setDocumentMode(False)
        tab_widget.tabBar().setDrawBase(True)
        tab_widget.tabBar().setExpanding(False)
        tab_widget.addTab(neuroflap_page, "NeuroFlap")
        tab_widget.addTab(bota_page, "Bota FT")
        tab_widget.addTab(mocap_page, "MoCap")

        # 浜岀骇甯冨眬
        setting_layout = QHBoxLayout()
        setting_layout.addWidget(QLabel("CSV Filename:"))
        setting_layout.addWidget(self.export_filename_edit)
        setting_layout.addWidget(self.export_button)
        setting_layout.addWidget(self.import_button)
        setting_layout.addStretch()
        setting_layout.addWidget(QLabel("Window Width:"))
        setting_layout.addWidget(self.window_spin)
        setting_layout.addWidget(self.auto_x)
        setting_layout.addWidget(self.auto_y)

        control_layout = QHBoxLayout()
        control_layout.addWidget(self.toggle_reception_btn)
        control_layout.addWidget(self.clear_btn)
        control_layout.addWidget(self.auto_scale_btn)
        control_layout.addStretch()
        control_layout.addWidget(self.snapshots.button)
        control_layout.addWidget(self.open_flight_visualization_btn)
        control_layout.addWidget(self.open_capture_btn)
        self.analysis_window = None
        self.open_analysis_btn = QPushButton("Analysis…")
        self.open_analysis_btn.clicked.connect(self.open_analysis)
        control_layout.addWidget(self.open_analysis_btn)

        selected_plot_layout = QHBoxLayout()
        selected_plot_layout.setContentsMargins(0, 0, 0, 0)
        selected_plot_layout.setSpacing(6)
        self.selected_plot_label = QLabel("Selected plot:")
        selected_plot_font = self.selected_plot_label.font()
        selected_plot_font.setBold(True)
        self.selected_plot_label.setFont(selected_plot_font)
        self.selected_plot_value = QLabel("-")
        self.selected_plot_value.setMinimumWidth(180)
        self.selected_plot_error = QLabel("!")
        selected_error_font = self.selected_plot_error.font()
        selected_error_font.setBold(True)
        self.selected_plot_error.setFont(selected_error_font)
        self.selected_plot_error.setStyleSheet(f"color: {ERROR_HEX};")
        self.selected_plot_error.setFixedWidth(8)
        error_size_policy = self.selected_plot_error.sizePolicy()
        error_size_policy.setRetainSizeWhenHidden(True)
        self.selected_plot_error.setSizePolicy(error_size_policy)
        self.selected_plot_error.setVisible(False)
        self.selected_coord_value = QLabel("")
        self.selected_coord_value.setMinimumWidth(150)

        self.selected_color_btn = QPushButton()
        self.selected_color_btn.setFixedSize(42, 22)
        self.selected_color_btn.clicked.connect(self.change_selected_curve_color)

        self.selected_visible_check = QCheckBox("Visible")
        self.selected_visible_check.setFocusPolicy(Qt.NoFocus)
        self.selected_visible_check.stateChanged.connect(self._selected_visibility_changed)

        self.selected_derived_btn = QPushButton("Derived...")
        self.selected_derived_btn.setFixedWidth(86)
        self.selected_derived_btn.setFocusPolicy(Qt.NoFocus)
        self.selected_derived_btn.clicked.connect(lambda: self.open_derived_curve_dialog())

        self.selected_derived_edit_btn = QPushButton("Edit")
        self.selected_derived_edit_btn.setFixedWidth(46)
        self.selected_derived_edit_btn.setFocusPolicy(Qt.NoFocus)
        self.selected_derived_edit_btn.clicked.connect(self.edit_selected_derived_curve)

        self.selected_derived_delete_btn = QPushButton("Delete")
        self.selected_derived_delete_btn.setFixedWidth(58)
        self.selected_derived_delete_btn.setFocusPolicy(Qt.NoFocus)
        self.selected_derived_delete_btn.clicked.connect(self.delete_selected_derived_curve)

        self.selected_phase_spin = QDoubleSpinBox()
        self.selected_phase_spin.setRange(-3600000.0, 3600000.0)
        self.selected_phase_spin.setDecimals(3)
        self.selected_phase_spin.setSingleStep(10.0)
        self.selected_phase_spin.setSuffix(" ms")
        self.selected_phase_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.selected_phase_spin.valueChanged.connect(self._selected_transform_changed)

        self.selected_offset_spin = _CompactDoubleSpinBox()
        self.selected_offset_spin.setRange(-1000000000000000.0, 1000000000000000.0)
        self.selected_offset_spin.setDecimals(6)
        self.selected_offset_spin.setSingleStep(1.0)
        self.selected_offset_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.selected_offset_spin.valueChanged.connect(self._selected_transform_changed)

        self.selected_scale_spin = _CompactDoubleSpinBox()
        self.selected_scale_spin.setRange(-1000000000.0, 1000000000.0)
        self.selected_scale_spin.setDecimals(6)
        self.selected_scale_spin.setSingleStep(0.1)
        self.selected_scale_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.selected_scale_spin.valueChanged.connect(self._selected_transform_changed)

        self.selected_reset_btn = QPushButton("Reset")
        self.selected_reset_btn.setFixedWidth(58)
        self.selected_reset_btn.setFocusPolicy(Qt.NoFocus)
        self.selected_reset_btn.clicked.connect(self.reset_selected_transform)

        selected_plot_layout.addWidget(self.selected_plot_label)
        selected_plot_layout.addWidget(self.selected_plot_value)
        selected_plot_layout.addWidget(self.selected_plot_error)
        selected_plot_layout.addWidget(self.selected_visible_check)
        selected_plot_layout.addWidget(self.selected_derived_btn)
        selected_plot_layout.addWidget(self.selected_derived_edit_btn)
        selected_plot_layout.addWidget(self.selected_derived_delete_btn)
        selected_plot_layout.addWidget(self.selected_coord_value)
        selected_plot_layout.addWidget(QLabel("color:"))
        selected_plot_layout.addWidget(self.selected_color_btn)
        selected_plot_layout.addWidget(QLabel("phase:"))
        selected_plot_layout.addWidget(self.selected_phase_spin)
        selected_plot_layout.addWidget(QLabel("offset:"))
        selected_plot_layout.addWidget(self.selected_offset_spin)
        selected_plot_layout.addWidget(QLabel("scale:"))
        selected_plot_layout.addWidget(self.selected_scale_spin)
        selected_plot_layout.addWidget(self.selected_reset_btn)
        selected_plot_layout.addStretch()
        self._update_selected_controls()

        hline_1 = QFrame()
        hline_1.setFrameShape(QFrame.HLine)
        hline_1.setFrameShadow(QFrame.Sunken)
        hline_1.setLineWidth(1)

        variable_layout.addWidget(tab_widget, 1)

        self.timeline_bar = TimelineBar(self.timeline, parent=self)

        # 涓€绾у竷灞€
        main_layout = QVBoxLayout()
        main_layout.addLayout(setting_layout)
        main_layout.addWidget(self.plot_widget, 1)
        main_layout.addWidget(self.timeline_bar)
        main_layout.addLayout(selected_plot_layout)
        main_layout.addLayout(control_layout)
        main_layout.addWidget(hline_1)  # 鈫?鎻掑叆姘村钩鍒嗛殧绾?
        main_layout.addLayout(variable_layout)
        self.setLayout(main_layout)
        self.setFocusPolicy(Qt.StrongFocus)
        self.plot_widget.setFocusPolicy(Qt.StrongFocus)
        self.plot_widget.setMouseTracking(True)
        self.plot_widget.viewport().setMouseTracking(True)
        self.plot_widget.installEventFilter(self)
        self.plot_widget.viewport().installEventFilter(self)

        # 鐢诲竷鍐呯敾鍏夋爣鏄剧ず鏁板瓧绛?
        self.now_line = pg.InfiniteLine(angle=90, movable=True,
                                        pen=pg.mkPen('y', width=2, style=Qt.CustomDashLine, dash=[5, 5, 1, 5]))
        self.begin_line = pg.InfiniteLine(angle=90, movable=False,
                                          pen=pg.mkPen((130, 135, 145), width=1, style=Qt.DashLine))
        self.plot_widget.addItem(self.now_line)
        self.plot_widget.addItem(self.begin_line)
        self.selected_hover_marker = pg.ScatterPlotItem(
            size=11,
            pen=pg.mkPen((255, 255, 255), width=2),
            brush=pg.mkBrush(255, 64, 64, 210),
        )
        self.selected_hover_marker.setVisible(False)
        self.plot_widget.addItem(self.selected_hover_marker)
        hover_pen = pg.mkPen((255, 0, 0, 235), width=1, style=Qt.DashLine)
        self.selected_hover_vline = pg.InfiniteLine(angle=90, movable=False, pen=hover_pen)
        self.selected_hover_hline = pg.InfiniteLine(angle=0, movable=False, pen=hover_pen)
        self.selected_hover_vline.setVisible(False)
        self.selected_hover_hline.setVisible(False)
        self.plot_widget.addItem(self.selected_hover_vline)
        self.plot_widget.addItem(self.selected_hover_hline)

        # self.plot_widget.showAxis('top', show=True)
        # self.x_axis = self.plot_widget.getAxis('top')
        self.x_axis = RelativeTimeAxis(orientation='top')
        self.plot_widget.getPlotItem().setAxisItems({'top': self.x_axis})
        self.x_axis.setStyle(showValues=True)
        self.x_axis.setTextPen(QPen(Qt.yellow))

        # 瀹氭椂鍣ㄧ敤浜庡埛鏂版洸绾?
        self.plot_timer = QTimer()
        self.plot_timer.timeout.connect(self.update_plot)
        self.plot_timer.start(20)

        self.viewport_refresh_timer = QTimer(self)
        self.viewport_refresh_timer.setSingleShot(True)
        self.viewport_refresh_timer.timeout.connect(
            lambda: self.refresh_all_curves(visible_only=True)
        )

        # 瀹氭椂鍣ㄧ敤浜庡埛鏂板厜鏍?
        self.axis_timer = QTimer()
        self.axis_timer.timeout.connect(self.update_cursor)
        self.axis_timer.start(20)

        # 瀹氭椂鍣ㄧ敤浜庡畾鏃跺鐞嗘暟鎹?
        self.data_timer = QTimer()
        self.data_timer.timeout.connect(self.data_receiver.process_data)
        self.data_timer.start(20)

        # 瀹氭椂鍣ㄧ敤浜庡畾鏃跺湪capture window鐢诲浘
        self.capture_timer = QTimer()
        self.capture_timer.timeout.connect(self.update_capture_plot)
        self.capture_timer.start(50)

        # 閫氱敤鍔熻兘瀹氭椂鍣?
        self.misc_timer = QTimer()
        self.misc_timer.timeout.connect(self.update_misc_tasks)
        self.misc_timer.start(200)  # 200ms 鎴栨牴鎹綘瀹為檯闇€姹傝皟鏁?

        self.plot_state = PlotState.IDLE
        self.last_plot_state = PlotState.IDLE
        self.now_line.sigPositionChanged.connect(self._playhead_line_changed)
        self.now_line.sigPositionChangeFinished.connect(
            self._playhead_line_drag_finished
        )
        self.timeline.changed.connect(self._timeline_changed)
        self._timeline_changed()
        self.update_nfv3_status()

    def open_analysis(self):
        from ui.analysis_window import AnalysisWindow
        if self.analysis_window is None:
            self.analysis_window = AnalysisWindow(self)
            self.analysis_window.fits = self.snapshots.fits
            self.analysis_window.follow_main_source(self._analysis_recording, self._analysis_source_state,self._analysis_comparison_curves)
        self.analysis_window.show()
        self.analysis_window.raise_()
        self.analysis_window.activateWindow()
        self.analysis_window.refresh_source()

    def _analysis_source_state(self):
        source = self.active_data_source
        has_data=any(len(bucket.value) for bucket in self.data_model.vars.values())
        if source.kind=='replay' and self._analysis_imported_epoch==self.data_model.epoch and self._analysis_imported_series:
            has_data=has_data or any(len(d['values']) for d in self._analysis_imported_series.values())
        kind=source.kind
        label=('录制：'+os.path.basename(source.detail) if kind=='replay' else
               '实时数据：'+source.detail if kind=='live' else '主界面当前数据')
        return dict(key=(kind,source.detail,self.data_model.epoch),
                    revision=(self.data_model.revision,self._curve_expression_revision),
                    label=label,detail=source.detail,kind=kind,has_data=has_data)

    def _analysis_recording(self, names=None):
        """Copy the actual current buffer; never reopen another capture file."""
        from monitor_recording import recording_from_series
        source = self.active_data_source
        series = {}
        imported = self._analysis_imported_series if (
            source.kind == "replay" and self._analysis_imported_epoch == self.data_model.epoch
        ) else None
        for name in (names if names is not None else list(self.data_model.vars)):
            if imported and name in imported:
                continue
            raw, sessions, values, clock_source = self.data_model.get_raw_series(name)
            if not values:
                continue
            aligned, _values, _sessions, _count = self.data_model.get_series_chunk(name)
            descriptor = dict(self.dynamic_signal_descriptors.get(name, {}))
            series[name] = dict(descriptor, timestamps=aligned, raw_timestamps=raw,
                                sessions=sessions, values=values,
                                clock_domain=clock_source,
                                unmapped_sessions=tuple(sorted({sid for sid,t in zip(sessions,aligned)
                                                               if not math.isfinite(t)})))
        # Main CSV import keeps malformed rows for Analysis alongside the same
        # filtered plot data. It is bound to the buffer epoch, so clearing or
        # switching live cannot resurrect the old file, even if it still exists.
        if imported:
            for name, original in imported.items():
                if names is not None and name not in names:
                    continue
                item=dict(original)
                raw=original.get('raw_timestamps',())
                if len(raw) and not self._analysis_imported_device_time:
                    storage=self.data_model._series_storage(name)
                    if storage is not None:
                        bucket=storage[1]
                        item['timestamps']=[self.data_model._map_timestamp(bucket,int(sid),t)
                            if math.isfinite(t) and int(sid) not in bucket.unmapped_sessions else math.nan
                            for sid,t in zip(original['sessions'],raw)]
                        item['unmapped_sessions']=tuple(sorted(bucket.unmapped_sessions))
                series[name]=item
        if not series:
            return None
        metadata = dict(self.active_capture_metadata, snapshot_revision=self.data_model.revision,
                        source_kind=source.kind,source_detail=source.detail,
                        device_time_replay=source.kind == 'replay' and self._analysis_imported_device_time,
                        snapshot_note="Snapshot of main-window original source channels; display transforms are not applied")
        if source.kind=='live':
            metadata['time_origin_unix_us']=int(round(self.reception_start_time*1000))
        return recording_from_series(self._analysis_source_state()['label'],series,metadata)

    def _analysis_comparison_curves(self,recording):
        """Freeze displayed curves for overlays, separately from raw model inputs."""
        from monitor_recording import Channel
        origin=recording.metadata.get('analysis_time_origin_s',0.)
        channels={}
        for name in self.curves:
            ts,values=self._curve_full_transformed_data(name)
            if not len(ts):continue
            original=recording.channels.get(name)
            if original is not None and original.domain.startswith('native:'):continue
            sessions=None
            if not self._is_derived_curve(name):
                _t,_v,sids,_count=self.data_model.get_series_chunk(name,align_history=self._history_alignment_enabled())
                if len(sids)==len(ts):sessions=sids
            desc=self.dynamic_signal_descriptors.get(name,{})
            channels[name]=Channel(name,[t/1000-origin for t in ts],values,
                sessions if sessions is not None else [],desc.get('unit',''),'aligned',
                dict(source='main displayed curve snapshot',transform=dict(self._get_curve_transform(name)),
                     expression=self.curve_specs.get(name,{}).get('expr'),
                     session_policy='source sessions' if sessions is not None else 'expression timestamps; not used for network input'))
        return channels

    def toggle_mocap(self):
        # HACK: multi rigid
        self.data_receiver.sdk_ip = self.mocap_ip_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 IP
        self.data_receiver.rigid_id = self.mocap_rigid_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 Rigid
        self.data_receiver.wing1_id = self.mocap_rigid_wing1_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 Rigid
        self.data_receiver.wing2_id = self.mocap_rigid_wing2_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 Rigid
        if self.R_MoCap_button.isChecked():
            # Start
            self.R_MoCap_button.setText("Receiving...")
            set_semantic_state(self.R_MoCap_button, "active")
            # 鍙戣捣杩炴帴骞跺湪杩炴帴鎴愬姛鍚庡惎鍔ㄦ帴鏀剁嚎绋?
            self.data_receiver.connect_mocap()
        else:
            # Stop
            self.R_MoCap_button.setText("Receive from MoCap")
            set_semantic_state(self.R_MoCap_button, "warning")
            self.data_receiver.disconnect_mocap()

    def toggle_transport(self):
        # try:
        #     ip = self.esp32_rx_ip_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 IP
        #     port = int(self.esp32_rx_port_input.text().strip())
        # except ValueError:
        #     QMessageBox.warning(self, "Input Error", "Port must be an integer")
        #     return
        #
        # if self.T_Esp32_button.isChecked():
        #     # Start Transport
        #     self.T_Esp32_button.setText("Transporting...")
        #     self.T_Esp32_button.setStyleSheet("background-color: lightgreen")
        #
        #     # 濡傛灉宸插瓨鍦ㄦ棫绾跨▼涓斿凡鍋滄锛屽垱寤烘柊绾跨▼瀹炰緥
        #     if self.data_transporter is None or not self.data_transporter.is_alive():
        #         self.data_transporter = DataTransporterThread(ip, port)
        #         self.data_transporter.start()
        #         print("Transport thread built ")
        #     # 寮€鍚彂閫佸紑鍏筹紙鐢?DataReceiver 浣跨敤锛?
        #     self.data_receiver.transport_enabled = True
        #     print("Transport enable ")
        # else:
        #     # Stop Transport
        #     self.T_Esp32_button.setText("Transport to ESP32")
        #     self.T_Esp32_button.setStyleSheet("background-color: orange")
        #     # 鍏抽棴鍙戦€佸紑鍏筹紝蹇呰鏃朵篃鍋滅嚎绋?
        #     self.data_receiver.transport_enabled = False
        #     print("Transport disenable ")
        #
        #     if self.data_transporter:
        #         self.data_transporter.stop()
        #         self.data_transporter.join(timeout=1.0)
        #         self.data_transporter = None  # 蹇呴』閲嶇疆浠ュ厑璁镐笅娆￠噸鏂板垱寤?
        try:
            self.data_transporter.ip = self.esp32_rx_ip_input.text().strip()  # 鑾峰彇鐢ㄦ埛杈撳叆 IP
            self.data_transporter.port = int(self.esp32_rx_port_input.text().strip())
        except ValueError:
            QMessageBox.warning(self, "Input Error", "Port must be an integer")
            return

        if self.T_Esp32_button.isChecked():
            # Start Transport
            self.T_Esp32_button.setText("Transporting...")
            set_semantic_state(self.T_Esp32_button, "active")

            # 寮€鍚彂閫佸紑鍏筹紙鐢?DataReceiver 浣跨敤锛?
            self.data_receiver.transport_enabled = True
            print("Transport enable ")
        else:
            # Stop Transport
            self.T_Esp32_button.setText("Transport to ESP32")
            set_semantic_state(self.T_Esp32_button, "warning")
            # 鍏抽棴鍙戦€佸紑鍏筹紝蹇呰鏃朵篃鍋滅嚎绋?
            self.data_receiver.transport_enabled = False
            print("Transport disenable ")

    def connect_nfv3(self):
        target_ip = self.nf_ip_input.text().strip()
        if not target_ip:
            QMessageBox.warning(self, "Input Error", "ESP32 IP cannot be empty.")
            return
        try:
            target_port = int(self.nf_port_input.text().strip())
        except ValueError:
            QMessageBox.warning(self, "Input Error", "Port must be an integer.")
            return
        self._live_activation_requested = True
        self.begin_live_schema_sync()
        self.data_receiver.connect_nfv3(target_ip, target_port)
        self.update_nfv3_status()

    def disconnect_nfv3(self):
        self._live_activation_requested = False
        self.data_receiver.disconnect_nfv3()
        self.update_nfv3_status()

    def begin_live_schema_sync(self):
        """A previous live catalogue is not evidence about the next device.

        Keep replay visible until the requested live source actually activates;
        derived expressions and display transforms remain reusable workspace.
        """
        if self.active_data_source.kind == 'live':
            self.register_dataflow_export_descriptors([])
            self._set_available_raw_variables(self._live_raw_variable_names([]))

    def _ensure_clock_settings_dialog(self):
        if self.clock_settings_dialog is not None:
            return

        dialog = QDialog(self, Qt.Tool)
        dialog.setWindowTitle("Time Alignment")

        form = QFormLayout()
        form.addRow("Mode:", self.alignment_mode_combo)
        form.addRow("Calibration:", self.clock_align_btn)
        form.addRow("Status:", self.clock_alignment_status_label)
        form.addRow("Domain:", self.clock_domain_combo)

        self.clock_offset_plot = ClockOffsetPlot(dialog)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.hide)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addLayout(form)
        layout.addWidget(self.clock_offset_plot, 1)
        layout.addWidget(buttons)

        self.clock_settings_dialog = dialog
        dialog.resize(840, 560)

    def _show_clock_settings(self):
        self._ensure_clock_settings_dialog()
        self._refresh_clock_offset_plot(force=True)
        self.clock_settings_dialog.show()
        self.clock_settings_dialog.raise_()
        self.clock_settings_dialog.activateWindow()

    def set_alignment_mode(self):
        mode = AlignmentMode.parse(self.alignment_mode_combo.currentData())
        self.data_receiver.set_alignment_mode(mode)
        self._timeline_data_revision = -1
        self._invalidate_curve_render_state()
        self._refresh_timeline_bounds(force=True)
        self.refresh_all_curves(visible_only=True)
        self._refresh_clock_alignment_dialog()

    def request_clock_alignment(self):
        if not self.data_receiver.request_clock_calibration():
            self._refresh_clock_alignment_dialog()
            return
        self.clock_align_btn.setText("Aligning...")
        self.clock_align_btn.setEnabled(False)
        set_semantic_state(self.clock_alignment_status_label, "warning")
        self.clock_alignment_status_label.setText("Fitting current session")

    def clock_calibration_updated(self):
        index = self.alignment_mode_combo.findData(
            AlignmentMode.CALIBRATED.value
        )
        self.alignment_mode_combo.blockSignals(True)
        self.alignment_mode_combo.setCurrentIndex(index)
        self.alignment_mode_combo.blockSignals(False)
        self._timeline_data_revision = -1
        self._invalidate_curve_render_state()
        self._refresh_timeline_bounds(force=True)
        self.refresh_all_curves(visible_only=True)
        self._refresh_clock_alignment_dialog()

    def _refresh_clock_alignment_dialog(self):
        status = self.data_receiver.get_clock_alignment_status()
        mode_index = self.alignment_mode_combo.findData(status["mode"])
        if mode_index >= 0 and mode_index != self.alignment_mode_combo.currentIndex():
            self.alignment_mode_combo.blockSignals(True)
            self.alignment_mode_combo.setCurrentIndex(mode_index)
            self.alignment_mode_combo.blockSignals(False)
        fitting = bool(status["fitting"])
        self.clock_align_btn.setEnabled(not fitting)
        self.clock_align_btn.setText("Aligning..." if fitting else "Update" if any(
            item["calibrated"] for item in status["domains"].values()
        ) else "Align")
        if status["error"]:
            self.clock_alignment_status_label.setText(status["error"])
            set_semantic_state(self.clock_alignment_status_label, "error")
            self._refresh_clock_offset_plot()
            return
        calibrated = []
        for domain, item in status["domains"].items():
            model = item.get("model")
            if model:
                calibrated.append(
                    f"{domain} {alignment_clock_label(model.get('host_clock'))} "
                    f"{model['rating']} "
                    f"{float(model['drift_ppm']):+.2f} ppm"
                )
        self.clock_alignment_status_label.setText(
            " | ".join(calibrated) if calibrated else "No calibration"
        )
        set_semantic_state(
            self.clock_alignment_status_label,
            "success" if calibrated else "muted",
        )
        self._refresh_clock_offset_plot()

    def _refresh_clock_offset_plot(self, force=False):
        if (
            self.clock_settings_dialog is None
            or self.clock_offset_plot is None
            or (not force and not self.clock_settings_dialog.isVisible())
        ):
            return
        domain = str(self.clock_domain_combo.currentData() or "neuroflap")
        signature = self.data_receiver.get_clock_offset_plot_signature(domain)
        if not force and signature == self._clock_offset_plot_signature:
            return
        self._clock_offset_plot_signature = signature
        self.clock_offset_plot.set_data(
            self.data_receiver.get_clock_offset_plot_data(domain)
        )

    @staticmethod
    def _snapshot_contention_tooltip(diagnostics):
        tasks = list(diagnostics.get("tasks", ()))
        if not tasks:
            return "No snapshot contention observed in this connection."
        lines = [f"Observed total: {int(diagnostics.get('total', 0))}"]
        for item in tasks[:5]:
            lines.append(
                f"{item.get('task_name', 'Unknown')}: "
                f"total {int(item.get('total', 0))}, "
                f"recent {int(item.get('recent_2s', 0))}"
            )
        return "\n".join(lines)

    def _update_snapshot_contention_ui(self, diagnostics):
        diagnostics = diagnostics or {"total": 0, "tasks": []}
        self._snapshot_contention_status = diagnostics
        total = int(diagnostics.get("total", 0))
        self.nf_snapshot_contention_label.setText(
            f"Snapshot contention: {total}"
        )
        self.nf_snapshot_contention_label.setToolTip(
            self._snapshot_contention_tooltip(diagnostics)
        )
        set_semantic_state(
            self.nf_snapshot_contention_label,
            "error" if total > 0 else "muted",
        )
        if (
            self.snapshot_contention_dialog is not None
            and self.snapshot_contention_dialog.isVisible()
        ):
            self._refresh_snapshot_contention_table()

    def _ensure_snapshot_contention_dialog(self):
        if self.snapshot_contention_dialog is not None:
            return
        dialog = QDialog(self, Qt.Tool)
        dialog.setWindowTitle("Snapshot Contention")
        dialog.setWindowOpacity(0.94)
        dialog.resize(650, 280)

        table = QTableWidget(0, 5, dialog)
        table.setHorizontalHeaderLabels(
            ["Task", "Total", "Recent 2s", "Last", "Status"]
        )
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, 5):
            table.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeToContents
            )

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(table)
        self.snapshot_contention_dialog = dialog
        self.snapshot_contention_table = table

    def _refresh_snapshot_contention_table(self):
        if self.snapshot_contention_table is None:
            return
        tasks = list(self._snapshot_contention_status.get("tasks", ()))
        self.snapshot_contention_table.setRowCount(len(tasks))
        for row, item in enumerate(tasks):
            recent = int(item.get("recent_2s", 0))
            last_seconds = item.get("last_seconds_ago")
            if item.get("likely_phase_lock") and recent > 0:
                state = "Likely phase lock"
            elif recent > 0:
                state = "Contended"
            else:
                state = "Historical"
            values = (
                str(item.get("task_name", "Unknown")),
                str(int(item.get("total", 0))),
                str(recent),
                "--" if last_seconds is None else f"{float(last_seconds):.1f} s",
                state,
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if column in (1, 2, 3):
                    cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.snapshot_contention_table.setItem(row, column, cell)

    def _show_snapshot_contention_details(self):
        self._ensure_snapshot_contention_dialog()
        self._refresh_snapshot_contention_table()
        anchor = self.nf_snapshot_contention_label.mapToGlobal(
            self.nf_snapshot_contention_label.rect().bottomLeft()
        )
        available = self.screen().availableGeometry()
        anchor.setX(
            max(
                available.left(),
                min(anchor.x(), available.right() - self.snapshot_contention_dialog.width()),
            )
        )
        anchor.setY(
            max(
                available.top(),
                min(anchor.y(), available.bottom() - self.snapshot_contention_dialog.height()),
            )
        )
        self.snapshot_contention_dialog.move(anchor)
        self.snapshot_contention_dialog.show()
        self.snapshot_contention_dialog.raise_()
        self.snapshot_contention_dialog.activateWindow()

    def update_nfv3_status(self):
        status = self.data_receiver.get_nfv3_status()
        self._update_snapshot_contention_ui(
            status.get("snapshot_contention", {})
        )
        state = status.get("state", "disconnected")
        local_ip = status.get("local_ip", "0.0.0.0")
        self.nf_local_ip_label.setText(f"{local_ip}")

        if state == "connected":
            protocol = status.get("protocol_version")
            self.nf_status_label.setText(
                f"● Connected · NFv{protocol}" if protocol else "● Connected"
            )
            set_semantic_state(self.nf_status_label, "success")
        elif state == "connecting":
            self.nf_status_label.setText("● Connecting")
            set_semantic_state(self.nf_status_label, "warning")
        elif state == "busy":
            self.nf_status_label.setText("● Busy")
            set_semantic_state(self.nf_status_label, "error")
        else:
            self.nf_status_label.setText("● Disconnected")
            set_semantic_state(self.nf_status_label, "muted")

        busy_ip = status.get("busy_owner_ip", "")
        busy_port = int(status.get("busy_owner_port", 0))
        if busy_ip:
            self.nf_busy_label.setText(f"Occupied by: {busy_ip}:{busy_port}")
            set_semantic_state(self.nf_busy_label, "error")
        else:
            last_error = status.get("last_error", "")
            self.nf_busy_label.setText(last_error if last_error else "")
            set_semantic_state(self.nf_busy_label, "muted")
        self.nf_busy_label.setVisible(bool(self.nf_busy_label.text()))

        self.nf_connect_btn.setEnabled(state != "connected")
        self.nf_disconnect_btn.setEnabled(state in ("connected", "connecting"))

        clock = status.get("clock", {})
        strategy = ClockEstimatorStrategy.parse(clock.get("strategy"))
        strategy_display = str(
            clock.get("strategy_display", strategy.display_name)
        )
        strategy_switch_pending = bool(
            clock.get("strategy_switch_pending", False)
        )
        strategy_holdover = bool(clock.get("strategy_holdover", False))
        clock_state = str(clock.get("state", "Acquiring"))
        offset_state = str(clock.get("offset_state", "Acquiring"))
        drift_state = str(clock.get("drift_state", "Unknown"))
        uncertainty_us = float(clock.get("uncertainty_us", math.inf))
        drift_ppb = float(clock.get("drift_ppb", 0.0))
        candidate_drift_ppb = float(clock.get("candidate_drift_ppb", 0.0))
        physical_candidate_drift_ppb = float(
            clock.get("physical_candidate_drift_ppb", math.nan)
        )
        statistical_candidate_drift_ppb = float(
            clock.get("statistical_candidate_drift_ppb", math.nan)
        )
        statistical_drift_uncertainty_ppb = float(
            clock.get("statistical_drift_uncertainty_ppb", math.inf)
        )
        representatives = int(clock.get("representative_count", 0))
        required_representatives = int(
            clock.get("lock_required_representatives", 8)
        )
        representative_span_s = float(clock.get("representative_span_us", 0.0)) / 1.0e6
        rejected = int(clock.get("rejected_count", 0))
        sample_count = int(clock.get("sample_count", 0))
        candidate_count = int(clock.get("candidate_count", 0))
        blocker = str(clock.get("blocker", "") or "")
        transport = clock.get("transport", {}) or {}
        requests_sent = int(transport.get("requests_sent", 0))
        responses_matched = int(transport.get("responses_matched", 0))
        if state != "connected":
            clock_text = "Sync: --"
            clock_semantic = "muted"
        elif strategy_switch_pending:
            clock_text = (
                f"Sync: Switching to {strategy_display}"
                f" | {'Holdover' if strategy_holdover else 'Acquiring'}"
            )
            clock_semantic = "warning"
        elif clock_state == "Locked":
            clock_text = (
                f"Sync: Locked +/-{uncertainty_us / 1000.0:.2f} ms"
                f" | {drift_ppb / 1000.0:+.1f} ppm"
            )
            clock_semantic = "success"
        elif clock_state == "Degraded":
            clock_text = (
                f"Sync: Degraded +/-{uncertainty_us / 1000.0:.2f} ms"
                f" | rejected {rejected}"
            )
            clock_semantic = "warning"
        elif clock_state == "Stale":
            clock_text = "Sync: Stale"
            clock_semantic = "error"
        elif clock_state == "Provisional":
            drift_value = (
                candidate_drift_ppb
                if drift_state in ("Unknown", "Candidate")
                else drift_ppb
            )
            clock_text = (
                f"Sync: Offset {offset_state}"
                f" | Drift {drift_state} {drift_value / 1000.0:+.1f} ppm"
                f" {representative_span_s:.0f} s"
            )
            clock_semantic = "warning"
        elif sample_count == 0:
            clock_text = (
                f"Sync: Acquiring | TX {requests_sent}"
                f" RX {responses_matched}"
            )
            clock_semantic = "warning" if requests_sent else "muted"
        else:
            clock_text = (
                f"Sync: Acquiring {representatives}/"
                f"{required_representatives}"
                f" | {representative_span_s:.0f} s"
            )
            clock_semantic = "muted"
        alignment = self.data_receiver.get_clock_alignment_status()
        calibrated = alignment["domains"]["neuroflap"].get("model")
        if state == "connected" and alignment["mode"] == "calibrated" and calibrated:
            clock_text = (
                f"Sync: Calibrated {calibrated['rating']}"
                f" | {float(calibrated['drift_ppm']):+.2f} ppm"
            )
            clock_semantic = "success"
        elif state == "connected" and sample_count:
            clock_text = (
                f"Sync: Realtime offset +/-{uncertainty_us / 1000.0:.2f} ms"
            )
            clock_semantic = "success" if sample_count else "warning"
        self.nf_clock_label.setText(clock_text)
        set_semantic_state(self.nf_clock_label, clock_semantic)

        def age_text(value):
            return "--" if value is None else f"{float(value):.0f} ms"

        def ppm_text(value):
            return (
                "--"
                if not math.isfinite(value)
                else f"{value / 1000.0:+.3f} ppm"
            )

        target_ip = str(transport.get("target_ip", "") or "--")
        target_port = int(transport.get("target_port", 0))
        local_ip = str(transport.get("local_ip", "") or "--")
        local_port = int(transport.get("local_port", 0))
        self.nf_clock_label.setToolTip(
            "\n".join(
                (
                    f"state: {clock_state}",
                    f"strategy: {strategy_display}",
                    f"model: {clock.get('model_name', '') or '--'}",
                    "strategy switch: "
                    f"{'pending' if strategy_switch_pending else 'settled'}",
                    f"offset state: {offset_state}",
                    f"drift state: {drift_state}",
                    f"blocked by: {blocker or '--'}",
                    "",
                    "transport",
                    f"service thread: {'running' if transport.get('service_thread_alive') else 'stopped'}",
                    f"UDP socket: {'ready' if transport.get('socket_ready') else 'unavailable'}",
                    f"service errors: {int(transport.get('service_error_count', 0))}",
                    f"last service error: {transport.get('service_last_error', '') or '--'}",
                    f"local: {local_ip}:{local_port}",
                    f"target: {target_ip}:{target_port}",
                    "requests: "
                    f"due {int(transport.get('requests_due', 0))}, "
                    f"sent {requests_sent}, "
                    f"failed {int(transport.get('request_send_failures', 0))}",
                    "responses: "
                    f"seen {int(transport.get('responses_seen', 0))}, "
                    f"matched {responses_matched}, "
                    f"pending {int(transport.get('outstanding', 0))}",
                    f"expired requests: {int(transport.get('requests_expired', 0))}",
                    "aux datagrams: "
                    f"received {int(transport.get('aux_datagrams_rx', 0))}, "
                    f"invalid {int(transport.get('aux_invalid_packets', 0))}, "
                    f"wrong peer {int(transport.get('aux_wrong_peer', 0))}, "
                    f"wrong session {int(transport.get('aux_wrong_session', 0))}",
                    "response errors: "
                    f"parse {int(transport.get('response_parse_failures', 0))}, "
                    f"session {int(transport.get('response_session_mismatches', 0))}, "
                    f"sequence {int(transport.get('response_unknown_sequences', 0))}, "
                    f"context {int(transport.get('response_context_mismatches', 0))}",
                    "baseline samples: "
                    f"accepted {int(transport.get('samples_accepted', 0))}, "
                    f"rejected {int(transport.get('samples_rejected', 0))}",
                    f"loaded-test responses: {int(transport.get('loaded_responses', 0))}",
                    f"last TX age: {age_text(transport.get('last_send_age_ms'))}",
                    f"last RX age: {age_text(transport.get('last_response_age_ms'))}",
                    f"last transport failure: {transport.get('last_failure', '') or '--'}",
                    "",
                    "estimator",
                    f"samples: {sample_count}",
                    f"clock candidates: {candidate_count}",
                    f"representatives: {representatives}",
                    f"window span: {float(clock.get('sample_span_us', 0.0)) / 1.0e6:.1f} s",
                    "strict intersection: "
                    f"{'yes' if clock.get('strict_intersection') else 'no'}",
                    "compatible intervals: "
                    f"{int(clock.get('compatible_count', 0))}/"
                    f"{int(clock.get('consensus_required_count', 0))} required",
                    f"drift interval: {'valid' if clock.get('drift_fit_valid') else 'invalid'}",
                    "lock confirmation: "
                    f"{int(clock.get('healthy_fit_streak', 0))}/"
                    f"{int(clock.get('lock_confirm_updates', 0))}",
                    f"applied drift: {drift_ppb / 1000.0:+.3f} ppm",
                    f"selected candidate: {ppm_text(candidate_drift_ppb)}",
                    "V4 physical candidate: "
                    f"{ppm_text(physical_candidate_drift_ppb)}",
                    "V3 statistical candidate: "
                    f"{ppm_text(statistical_candidate_drift_ppb)}",
                    "V3 statistical uncertainty: "
                    f"{ppm_text(statistical_drift_uncertainty_ppb)}",
                    "drift fit: "
                    f"{'pending' if clock.get('drift_fit_pending') else 'idle'}, "
                    f"last {float(clock.get('drift_fit_runtime_ms', 0.0)):.1f} ms",
                    f"drift fit error: {clock.get('drift_fit_error', '') or '--'}",
                    "drift bounds: "
                    f"{float(clock.get('drift_lower_ppb', -math.inf)) / 1000.0:+.3f} / "
                    f"{float(clock.get('drift_upper_ppb', math.inf)) / 1000.0:+.3f} ppm",
                    "drift uncertainty: "
                    f"{float(clock.get('drift_uncertainty_ppb', math.inf)) / 1000.0:.3f} ppm",
                    f"offset uncertainty: {uncertainty_us:.1f} us",
                    f"RTT latest: {float(clock.get('latest_rtt_us', math.inf)):.1f} us",
                    f"RTT P50/P95: {float(clock.get('rtt_p50_us', math.inf)):.1f} / "
                    f"{float(clock.get('rtt_p95_us', math.inf)):.1f} us",
                    f"minimum RTT: {float(clock.get('minimum_rtt_us', math.inf)):.1f} us",
                    f"delay floor: {float(clock.get('delay_floor_us', math.inf)):.1f} us",
                    f"model age: {float(clock.get('model_age_s', math.inf)):.1f} s",
                    f"holdover age: {float(clock.get('holdover_age_s', 0.0)):.1f} s",
                    f"clock epoch: {int(clock.get('epoch', 1))}",
                    f"rejected samples: {rejected}",
                    f"resets: {int(clock.get('reset_count', 0))}",
                    f"last reset: {clock.get('last_reset_reason', '') or '--'}",
                )
            )
        )

    def update_misc_tasks(self):
        self.update_bota_status_label()
        self.update_nfv3_status()
        self._refresh_clock_alignment_dialog()
        self.refresh_serial_ports()

    def update_bota_status_label(self):
        state = self.data_receiver.bota_state
        self.bota_status_label.setText("State: " + state)
        if state == "Disconnect":
            set_semantic_state(self.bota_status_label, "error")
        elif state == "Connecting...":
            set_semantic_state(self.bota_status_label, "warning")
        elif state == "Connected":
            set_semantic_state(self.bota_status_label, "success")

    def refresh_serial_ports(self):
        """Refresh available serial ports."""
        current = self.serial_combo.currentText()
        ports = [port.device for port in serial.tools.list_ports.comports()]
        existing = [self.serial_combo.itemText(i) for i in range(self.serial_combo.count())]
        if ports == existing:
            return
        self.serial_combo.blockSignals(True)
        self.serial_combo.clear()
        for port in ports:
            self.serial_combo.addItem(port)
        if current:
            idx = self.serial_combo.findText(current)
            if idx >= 0:
                self.serial_combo.setCurrentIndex(idx)
        self.serial_combo.blockSignals(False)

    def toggle_bota_connection(self):
        if self.toggle_bota_btn.isChecked():
            selected_port = self.serial_combo.currentText()
            if selected_port:
                self.data_receiver.connect_ft(selected_port)
                self.toggle_bota_btn.setText("Disconnect Sensor")
                set_semantic_state(self.toggle_bota_btn, "active")
            else:
                QMessageBox.warning(self, "No Port Selected", "Please select a serial port.")
                self.toggle_bota_btn.setChecked(False)
        else:
            self.data_receiver.disconnect_ft()
            self.toggle_bota_btn.setText("Connect Sensor")
            set_semantic_state(self.toggle_bota_btn, "warning")

    def export_csv(self):
        """Export raw source data to a monitor-importable CSV."""
        if self.plot_state == PlotState.RUNNING:
            self.toggle_reception()

        export_dir = "./csv_data"
        os.makedirs(export_dir, exist_ok=True)

        user_input = self.export_filename_edit.text().strip()
        if user_input:
            path = os.path.join(export_dir, user_input)
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(export_dir, f"{timestamp}_waveform.csv")

        # 4. 纭繚鎵╁睍鍚嶆纭?
        base, ext = os.path.splitext(path)
        if ext.lower() != ".csv":
            ext = ".csv"
            base = path
        final_path = base + ext

        counter = 1
        while os.path.exists(final_path):
            final_path = f"{base}_{counter}{ext}"
            counter += 1

        try:
            written = self._write_monitor_csv(final_path)
            QMessageBox.information(self, "Export successful", f"CSV file exported to:\n{final_path}\nvariables: {written}")
        except Exception as e:
            QMessageBox.critical(self, "Export failed", f"\n{str(e)}")

    def _csv_group_for_var(self, var_name):
        if var_name in self.dynamic_signal_sections:
            return self.dynamic_signal_sections.get(var_name) or "Ungrouped"
        if var_name in self.tf_variables:
            return "Bota FT"
        if any(var_name == name for name, _visible in self.mocap_variable_templates):
            return "MoCap"
        return "Ungrouped"

    def _write_monitor_csv(self, final_path):
        series = []
        for var_name in self.signal_variables:
            if self._is_derived_curve(var_name):
                continue
            raw_ts, sessions, vs, clock_source = self.data_model.get_raw_series(
                var_name
            )
            count = min(len(raw_ts), len(sessions), len(vs))
            if count <= 0:
                continue
            section = self._csv_group_for_var(var_name)
            desc = dict(self.dynamic_signal_descriptors.get(var_name, {}))
            desc.update({
                "name": var_name,
                "raw_timestamps": list(raw_ts)[:count],
                "sessions": list(sessions)[:count],
                "values": list(vs)[:count],
                "clock_domain": (
                    "neuroflap"
                    if clock_source == self.data_receiver.NF_CLOCK_SOURCE
                    else "ft" if clock_source == "ft" else "monitor"
                ),
                "section": section,
                "unit": desc.get("unit", ""),
                "category": desc.get("category", "external"),
                "descriptor_kind": desc.get("descriptor_kind", "external"),
                "owner": desc.get("owner", section),
                "display_name": desc.get("display_name", var_name),
            })
            series.append(desc)

        metadata = dict(self.active_capture_metadata)
        if self.active_data_source.kind == "live":
            protocol_version = int(getattr(self.data_receiver, "nf_protocol", 0) or 0)
            metadata["protocol"] = (
                f"NFv{protocol_version}" if protocol_version else "NeuroFlap"
            )
            generation = getattr(self.data_receiver, "nf_schema_generation", None)
            if generation is not None:
                metadata["schema_generation"] = generation
            # Export computes and serializes a fresh full-capture clock fit.
            # The online offset-only tracker is intentionally not exported as
            # a formal clock model.
        return write_monitor_csv(
            final_path,
            series,
            metadata,
            clock_data=self.data_receiver.get_clock_export_data(),
        )

    def import_csv(self):
        path, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Import CSV",
            os.path.abspath("./csv_data"),
            "CSV Files (*.csv);;All Files (*)",
        )
        if not path:
            return

        try:
            document = read_monitor_csv(path, preserve_invalid=True)
            series = plottable_series(document.series)
        except Exception as exc:
            QMessageBox.critical(self, "Import failed", str(exc))
            return

        if not series:
            QMessageBox.warning(self, "Import failed", "No plottable variable series found in CSV.")
            return

        relative_time = self._load_imported_series(
            path,
            series,
            document.metadata,
            document.clock_models,
            document.clock_observations,
            analysis_series=document.series,
        )
        details = f"CSV imported:\n{path}\nvariables: {len(series)}"
        if relative_time:
            details += "\nUsing device-relative time. Absolute clock alignment is unavailable."
        elif self.replay_unmapped_sample_count:
            details += (
                f"\n{self.replay_unmapped_sample_count} samples have no clock mapping."
                "\nTheir raw data is retained; they are excluded from the aligned plot."
            )
        QMessageBox.information(self, "Import successful", details)

    def _set_active_data_source(self, source):
        changed=source!=self.active_data_source
        self.active_data_source = source
        self.active_source_label.setText(source.label)
        self.active_source_label.setToolTip(source.detail)
        if changed and getattr(self,'analysis_window',None) is not None:
            self.analysis_window.source_changed()
        if source.kind!='replay':
            self._analysis_imported_series=None;self._analysis_imported_epoch=None

    def _set_available_raw_variables(self, names):
        self.available_raw_variables = {str(name) for name in names if str(name)}
        self._refresh_derived_health()

    def _live_raw_variable_names(self, descriptors):
        names = set(self.tf_variables)
        names.update(name for name, _visible in self.mocap_variable_templates)
        for desc in descriptors:
            name = (desc.get("var_name") or desc.get("name") or "").strip()
            if name:
                names.add(name)
        return names

    def _reset_live_time_window(self):
        now = time.time() * 1000.0
        self.reception_start_time = now
        self.window_now = now
        self.window_start = now - self.fixed_window_seconds * 1000.0
        self._timeline_data_revision = -1
        self.timeline.begin_live()
        self._invalidate_curve_render_state()
        for curve in self.curves.values():
            curve.setData([], [])

    def activate_live_dataflow_export_descriptors(self, descriptors, host, port):
        if self.active_data_source.kind != "live" and not self._live_activation_requested:
            return False

        source = ActiveDataSource.live(host, port)
        source_changed = source != self.active_data_source
        if source_changed:
            self.data_receiver.clear_clock_capture()
            self.data_model.clear()
            self._reset_live_time_window()

        self._set_active_data_source(source)
        protocol_version = int(getattr(self.data_receiver, "nf_protocol", 0) or 0)
        self.active_capture_metadata = {
            "protocol": (
                f"NFv{protocol_version}" if protocol_version else "NeuroFlap"
            ),
            "schema_generation": getattr(self.data_receiver, "nf_schema_generation", ""),
        }
        self._set_available_raw_variables(self._live_raw_variable_names(descriptors))
        self.register_dataflow_export_descriptors(descriptors)
        self._live_activation_requested = False
        self.refresh_all_curves(visible_only=True)
        return True

    def _load_imported_series(
        self,
        path,
        series,
        metadata=None,
        clock_models=(),
        clock_observations=(),
        analysis_series=None,
    ):
        if self.plot_state == PlotState.RUNNING:
            self.toggle_reception()

        self._live_activation_requested = False
        self.data_receiver.set_data_ingestion_enabled(False)
        self.data_receiver.clear_clock_capture()
        self.data_model.clear()
        self.timeline.reset()
        self._timeline_data_revision = -1
        self._invalidate_curve_render_state()
        self._hide_selected_hover_point()
        self._set_active_data_source(ActiveDataSource.replay(path))
        self.active_capture_metadata = dict(metadata or {})
        use_raw_device_time = (
            self.active_capture_metadata.get("version") == 4
            and not clock_models
            and not clock_observations
            and can_replay_on_device_clock(series)
        )
        relative_time = use_raw_device_time or (
            self.active_capture_metadata.get("timestamp_space") == "device_elapsed"
        )
        self._set_available_raw_variables(series.keys())

        descriptors = []
        for name, data in series.items():
            desc = {
                "var_name": name,
                "section": data.get("section") or "Ungrouped",
                "unit": data.get("unit", ""),
            }
            for key in (
                "category",
                "descriptor_kind",
                "task_id",
                "direction",
                "owner",
                "display_name",
                "task_order",
                "slot",
                "group_order",
                "hidden_control",
                "clock_domain",
            ):
                value = data.get(key)
                if value not in (None, ""):
                    desc[key] = value
            descriptors.append(desc)
        self.register_dataflow_export_descriptors(descriptors)

        self.replay_unmapped_sample_count = 0
        source_prefix = f"csv:{os.path.basename(path)}:"
        for var_name, data in series.items():
            timestamps = data["timestamps"]
            raw_timestamps = data.get("raw_timestamps", ())
            sessions = data.get("sessions", ())
            if raw_timestamps and sessions:
                unmapped_sessions = data.get("unmapped_sessions", ())
                if use_raw_device_time:
                    timestamps = raw_timestamps
                    unmapped_sessions = ()
                domain = data.get("clock_domain", "monitor")
                clock_source = (
                    self.data_receiver.NF_CLOCK_SOURCE
                    if domain == "neuroflap"
                    else "ft" if domain == "ft" else source_prefix + domain
                )
                self.data_model.add_raw_series(
                    var=var_name,
                    src=source_prefix + var_name,
                    raw_timestamps=raw_timestamps,
                    sessions=sessions,
                    values=data["values"],
                    clock_src=clock_source,
                    reconstructed_timestamps=timestamps,
                    unmapped_sessions=unmapped_sessions,
                )
                unmapped = set(unmapped_sessions)
                if unmapped:
                    self.replay_unmapped_sample_count += sum(
                        session in unmapped for session in sessions
                    )
            else:
                self.data_model.add_series(
                    var=var_name,
                    src=source_prefix + var_name,
                    timestamps=timestamps,
                    values=data["values"],
                )
            desc = self.dynamic_signal_descriptors.get(var_name, {})
            if desc.get("descriptor_kind") == "task_latency" and data["values"]:
                self.update_task_latency(desc["task_id"], data["values"][-1])

        if clock_models or clock_observations:
            self.data_receiver.load_clock_capture(
                self.active_capture_metadata,
                clock_models,
                clock_observations,
            )

        if relative_time:
            self.active_source_label.setText(
                f"{self.active_data_source.label} · Device-relative time"
            )
            self.active_source_label.setToolTip(
                f"{path}\nShowing elapsed time on the device clock."
            )
        elif self.replay_unmapped_sample_count:
            self.active_source_label.setText(
                f"{self.active_data_source.label} · "
                f"{self.replay_unmapped_sample_count} samples unaligned"
            )
            self.active_source_label.setToolTip(
                f"{path}\nSamples without a clock mapping are retained for export "
                "and excluded from the aligned plot."
            )

        import copy
        self._analysis_imported_series = copy.deepcopy(
            analysis_series if analysis_series is not None else series
        )
        self._analysis_imported_epoch = self.data_model.epoch
        self._analysis_imported_device_time = use_raw_device_time
        earliest_timestamp, latest_timestamp = self.data_model.get_time_bounds()
        if earliest_timestamp is not None and latest_timestamp is not None:
            self.reception_start_time = earliest_timestamp
            self.window_now = self.reception_start_time
            self.window_start = self.reception_start_time
            self._timeline_data_revision = self.data_model.revision
            self.timeline.begin_replay(
                self.reception_start_time,
                latest_timestamp,
            )
            self.plot_widget.setXRange(
                self.reception_start_time,
                latest_timestamp,
                padding=0,
            )
        else:
            self.reception_start_time = 0.0
            self.window_now = 0.0
            self.window_start = 0.0
            self.x_axis.set_start_time(0.0)
            self.plot_widget.setXRange(0, self.fixed_window_seconds * 1000.0, padding=0)

        self.auto_scroll_enabled = False
        self.auto_y_enabled = True
        self._set_auto_checkboxes_silent(False, True)
        self.plot_widget.enableAutoRange(axis=1, enable=False)
        self.refresh_all_curves(visible_only=True)
        if self.analysis_window is not None:
            QTimer.singleShot(0, self.analysis_window._poll_source)
        return relative_time

    def update_capture_plot(self):
        if self.waveform_capture_window:
            if self.waveform_capture_window.isVisible():
                self.waveform_capture_window.update_from_main()

    def open_waveform_capture(self):
        if not self.waveform_capture_window:
            self.waveform_capture_window = WaveformCaptureWindow(self)
        self.waveform_capture_window.show()

    def open_flight_visualization(self):
        if not self.flight_visualization_window:
            self.flight_visualization_window = FlightVisualizationWindow(
                self.data_model,
                available_variables=lambda: self.available_raw_variables,
                available_descriptors=lambda: self.dynamic_signal_descriptors,
                timeline=self.timeline,
                parent=self,
            )
        self.flight_visualization_window.show()
        self.flight_visualization_window.raise_()
        self.flight_visualization_window.activateWindow()

    def _refresh_timeline_bounds(self, force=False):
        revision = self.data_model.revision
        if not force and revision == self._timeline_data_revision:
            return
        self._timeline_data_revision = revision
        names = self.available_raw_variables or self.data_model.vars.keys()
        start_ms, latest_ms = self.data_model.get_time_bounds(
            names,
            align_history=self._history_alignment_enabled(),
        )
        self.timeline.update_bounds(start_ms, latest_ms)

    def _history_alignment_enabled(self):
        return True

    def _playhead_line_changed(self):
        if self._updating_playhead_line or not self.timeline.has_range:
            return
        self.timeline.seek(float(self.now_line.value()))

    def _playhead_line_drag_finished(self):
        self._refresh_playhead_view()

    def _refresh_playhead_view(self):
        if not self.timeline.has_range or not self.auto_scroll_enabled:
            return
        self.plot_widget.setXRange(
            self.window_start,
            self.window_now + self.fixed_window_seconds * 100.0,
            padding=0,
        )
        self.refresh_all_curves(visible_only=True)

    def _timeline_changed(self):
        has_range = self.timeline.has_range
        playhead = self.timeline.playhead_ms
        history_alignment = self._history_alignment_enabled()
        alignment_changed = history_alignment != self._history_alignment_active
        if alignment_changed:
            self._history_alignment_active = history_alignment
            self._timeline_data_revision = -1
            self._invalidate_curve_render_state()
        self.now_line.setMovable(
            has_range and self.timeline.state != TimelineState.FOLLOW_LIVE
        )
        if has_range:
            self.reception_start_time = self.timeline.start_ms
            self.window_now = playhead
            self.window_start = playhead - self.fixed_window_seconds * 1000.0
            self.begin_line.setValue(self.timeline.start_ms)
            self.x_axis.set_start_time(self.timeline.start_ms)
            self._updating_playhead_line = True
            self.now_line.setValue(playhead)
            self._updating_playhead_line = False

        if self.timeline.state == TimelineState.EMPTY:
            if self.plot_state != PlotState.CLEARING:
                self.plot_state = PlotState.IDLE
            self.toggle_reception_btn.setText("Start Receive")
            set_semantic_state(self.toggle_reception_btn, "warning")
        elif self.timeline.is_running:
            self.plot_state = PlotState.RUNNING
            self.toggle_reception_btn.setText("Pause")
            set_semantic_state(self.toggle_reception_btn, "accent")
        else:
            self.plot_state = PlotState.STOPPED
            if self.timeline.source_kind == "live":
                self.toggle_reception_btn.setText("Resume")
            else:
                self.toggle_reception_btn.setText("Play")
            set_semantic_state(self.toggle_reception_btn, "warning")

        if playhead == self._timeline_playhead_ms and not alignment_changed:
            return
        self._timeline_playhead_ms = playhead
        if not getattr(self.now_line, "moving", False):
            self._refresh_playhead_view()

    def update_window_duration(self, value):
        self.fixed_window_seconds = value
        self._invalidate_curve_render_state()
        if self.auto_scroll_enabled:
            self.refresh_all_curves(visible_only=True)

    def _set_auto_checkboxes_silent(self, auto_x, auto_y):
        self.auto_x.blockSignals(True)
        self.auto_y.blockSignals(True)
        self.auto_x.setChecked(bool(auto_x))
        self.auto_y.setChecked(bool(auto_y))
        self.auto_y.blockSignals(False)
        self.auto_x.blockSignals(False)

    def set_auto_scroll_enabled(self, state):
        enabled = (state == Qt.Checked)
        if self.auto_scroll_enabled == enabled:
            return
        self.auto_scroll_enabled = enabled
        self._invalidate_curve_render_state()
        self.refresh_all_curves(visible_only=True)

    def set_auto_y_enabled(self, state):
        self.auto_y_enabled = (state == Qt.Checked)
        self.plot_widget.enableAutoRange(axis=1, enable=False)
        if self.auto_y_enabled:
            self._apply_auto_y_range()

    def manual_scroll(self):
        auto_x_was_enabled = self.auto_scroll_enabled
        if self.auto_y_enabled:
            self.auto_y_enabled = False
            self.auto_y.setChecked(False)
        if self.auto_scroll_enabled:
            self.auto_scroll_enabled = False
            self.auto_x.setChecked(False)
        if auto_x_was_enabled:
            self._invalidate_curve_render_state()
        self.viewport_refresh_timer.start(40)

    def get_default_color(self, var_name):
        """Return the default curve color for a variable."""
        color_map = {
            # === PID ===
            "Target_posx": (100, 200, 100), "Target_posy": (200, 100, 100), "Target_posz": (100, 100, 200),
            "Target_pitch": (100, 200, 100), "Target_roll": (200, 100, 100),
            "RLS_posx": (0, 150, 0), "RLS_posy": (150, 0, 0), "RLS_posz": (0, 0, 150),
            "RLS_pitch": (0, 150, 0), "RLS_roll": (150, 0, 0),
            "Pitch_offset": (0, 200, 0), "Roll_offset": (200, 0, 0),
            "Pitch_p": (0, 180, 0), "Roll_p": (180, 0, 0),
            "Left_A": (100, 100, 100), "Right_A": (150, 150, 150),

            # === Attitude_ESP ===
            "pitch": (0, 200, 0), "roll": (200, 0, 0), "yaw": (0, 0, 200),
            "pitch_6": (0, 150, 0), "roll_6": (150, 0, 0), "yaw_6": (0, 0, 150),
            "pitch_Mocap": (0, 255, 0), "roll_Mocap": (255, 0, 0), "yaw_Mocap": (0, 0, 255),
            "alt": (128, 0, 128),

            # === Servo ===
            "pwm1": (0, 120, 0), "pwm2": (0, 180, 0),
            "ang1": (255, 140, 0), "ang2": (210, 105, 30),

            # === ADC ===
            "adc": (100, 149, 237), "freq": (65, 105, 225), "vol": (30, 144, 255),

            # === IMU ===
            "q0": (100, 100, 100), "q1": (130, 130, 130), "q2": (160, 160, 160), "q3": (190, 190, 190),
            "mx": (255, 102, 178), "my": (204, 0, 102), "mz": (153, 0, 76),
            "acc.x": (0, 200, 0), "acc.y": (200, 0, 0), "acc.z": (0, 0, 200),
            "gyro.x": (0, 180, 0), "gyro.y": (180, 0, 0), "gyro.z": (0, 0, 180),
            "vx": (0, 150, 0), "vy": (150, 0, 0), "vz": (0, 0, 150),

            # === Force ===
            "F_X": (0, 200, 0), "F_Y": (200, 0, 0), "F_Z": (0, 0, 200),
            "T_X": (0, 150, 0), "T_Y": (150, 0, 0), "T_Z": (0, 0, 150),

            # === Attitude_Mocap 涓讳綋 ===
            "Mocap_pitch": (0, 200, 0), "Mocap_roll": (200, 0, 0), "Mocap_yaw": (0, 0, 200),
            "Mocap_X": (0, 200, 0), "Mocap_Y": (200, 0, 0), "Mocap_Z": (0, 0, 200),
            "Mocap_SpeedX": (0, 180, 0), "Mocap_SpeedY": (180, 0, 0), "Mocap_SpeedZ": (0, 0, 180),
            "Mocap_AccX": (0, 150, 0), "Mocap_AccY": (150, 0, 0), "Mocap_AccZ": (0, 0, 150),
            "Mocap_Speed": (100, 100, 255), "Mocap_Acc": (255, 100, 0),
            "Mocap_qx": (160, 0, 160), "Mocap_qy": (190, 0, 190), "Mocap_qz": (220, 0, 220), "Mocap_qw": (250, 0, 250),
            "Mocap_Quality": (200, 150, 0),

            # === Wing1 ===
            "Wing1_pitch": (0, 150, 0), "Wing1_roll": (150, 0, 0), "Wing1_yaw": (0, 0, 150),
            "Wing1_X": (0, 150, 0), "Wing1_Y": (150, 0, 0), "Wing1_Z": (0, 0, 150),
            "Wing1_SpeedX": (0, 130, 0), "Wing1_SpeedY": (130, 0, 0), "Wing1_SpeedZ": (0, 0, 130),
            "Wing1_AccX": (0, 110, 0), "Wing1_AccY": (110, 0, 0), "Wing1_AccZ": (0, 0, 110),
            "Wing1_Speed": (80, 80, 255), "Wing1_Acc": (255, 80, 0),
            "Wing1_qx": (120, 0, 120), "Wing1_qy": (140, 0, 140), "Wing1_qz": (160, 0, 160), "Wing1_qw": (180, 0, 180),
            "Wing1_Quality": (160, 120, 0),

            # === Wing2 ===
            "Wing2_pitch": (0, 255, 100), "Wing2_roll": (255, 100, 100), "Wing2_yaw": (100, 100, 255),
            "Wing2_X": (0, 255, 100), "Wing2_Y": (255, 100, 100), "Wing2_Z": (100, 100, 255),
            "Wing2_SpeedX": (0, 220, 100), "Wing2_SpeedY": (220, 100, 100), "Wing2_SpeedZ": (100, 100, 220),
            "Wing2_AccX": (0, 180, 100), "Wing2_AccY": (180, 100, 100), "Wing2_AccZ": (100, 100, 180),
            "Wing2_Speed": (60, 60, 255), "Wing2_Acc": (255, 60, 0),
            "Wing2_qx": (200, 0, 200), "Wing2_qy": (220, 0, 220), "Wing2_qz": (240, 0, 240), "Wing2_qw": (255, 0, 255),
            "Wing2_Quality": (220, 180, 0),

            # === Marker ===
            "Marker_Id": (128, 128, 128), "Marker_Group": (100, 100, 100),
            "Marker_X": (0, 180, 0), "Marker_Y": (180, 0, 0), "Marker_Z": (0, 0, 180),
        }

        if var_name in color_map:
            return color_map[var_name]

        seed = 0
        for idx, ch in enumerate(var_name):
            seed += (idx + 1) * ord(ch)
        return (
            80 + (seed * 3) % 140,
            80 + (seed * 5) % 140,
            80 + (seed * 7) % 140,
        )

    def toggle_reception(self):
        if self.plot_state == PlotState.IDLE:
            self.data_receiver.first_ft_received_flag = False
            self.data_receiver.first_udp_received_flag = False
            self.data_receiver.clear_clock_capture()
            self.data_model.clear()
            self._invalidate_curve_render_state()
            self._timeline_data_revision = -1
            self.auto_x.setChecked(True)
            self.auto_y.setChecked(True)
            self.timeline.begin_live()
            return
        if (
            self.timeline.source_kind == "live"
            and self.timeline.state == TimelineState.PAUSED
        ):
            self.timeline.go_live()
            return
        self.timeline.toggle_playback()


    def auto_scale_all(self):
        self.auto_x.setChecked(True)
        self.auto_y.setChecked(True)

    @staticmethod
    def _default_curve_transform():
        return {"phase_ms": 0.0, "scale": 1.0, "offset": 0.0}

    def _get_curve_transform(self, var_name):
        return self.curve_transforms.get(var_name, self._default_curve_transform())

    @staticmethod
    def _is_default_curve_transform(transform):
        return (
            abs(float(transform.get("phase_ms", 0.0))) < 1e-9 and
            abs(float(transform.get("scale", 1.0)) - 1.0) < 1e-12 and
            abs(float(transform.get("offset", 0.0))) < 1e-12
        )

    def _is_derived_curve(self, var_name):
        return self.curve_specs.get(var_name, {}).get("kind") == "expr"

    def _invalidate_curve_render_state(self, var_name=None):
        if self.snapshots.epoch != self.data_model.epoch:
            self.snapshots.new_source()
            if self.analysis_window is not None:
                self.analysis_window.fits = self.snapshots.fits
            self._analysis_imported_series = None
            self._analysis_imported_epoch = None
        generation = (self.data_model.epoch, self._curve_expression_revision)
        if generation != self._unwrap_cache_generation:
            self._unwrap_cache.clear()
            self._unwrap_cache_generation = generation
        if var_name is None:
            self._curve_cache.clear()
            self._curve_view_data.clear()
            self._curve_render_signatures.clear()
            return
        self._curve_cache.pop(var_name, None)
        self._curve_view_data.pop(var_name, None)
        self._curve_render_signatures.pop(var_name, None)

    def _curve_transform_signature(self, var_name):
        transform = self._get_curve_transform(var_name)
        return (
            float(transform.get("phase_ms", 0.0)),
            float(transform.get("scale", 1.0)),
            float(transform.get("offset", 0.0)),
        )

    def _curve_revision_signature(self, var_name, stack=()):
        if var_name in stack:
            return ("cycle", var_name)
        transform = self._curve_transform_signature(var_name)
        spec = self.curve_specs.get(var_name)
        if not spec or spec.get("kind") != "expr":
            return (
                "raw",
                self.data_model.get_series_revision(
                    var_name,
                    align_history=self._history_alignment_enabled(),
                ),
                transform,
            )
        refs = sorted(expression_refs(spec.get("ast")))
        return (
            "expr",
            self._curve_expression_revision, self.snapshots.revision,
            spec.get("expr", ""),
            transform,
            tuple(
                (ref, self._curve_revision_signature(ref, stack + (var_name,)))
                for ref in refs
            ),
        )

    def _curve_context_ms(self, var_name, stack=()):
        if var_name in stack:
            return 0.0
        spec = self.curve_specs.get(var_name)
        if not spec or spec.get("kind") != "expr":
            return 0.0
        return self._expr_context_ms(spec.get("ast"), stack + (var_name,))

    @classmethod
    def _static_scalar_expr_value(cls, node):
        if node is None:
            return None
        kind = node[0]
        if kind == "num":
            return float(node[1])
        if kind == "unary":
            value = cls._static_scalar_expr_value(node[2])
            if value is None:
                return None
            return value if node[1] == "+" else -value
        if kind == "bin":
            left = cls._static_scalar_expr_value(node[2])
            right = cls._static_scalar_expr_value(node[3])
            if left is None or right is None:
                return None
            return cls._apply_binary_scalar(node[1], left, right)
        return None

    def _expr_context_ms(self, node, stack=()):
        if node is None:
            return 0.0
        kind = node[0]
        if kind == "ref":
            return self._curve_context_ms(node[1], stack)
        if kind == "unary":
            return self._expr_context_ms(node[2], stack)
        if kind == "bin":
            return max(
                self._expr_context_ms(node[2], stack),
                self._expr_context_ms(node[3], stack),
            )
        if kind != "call":
            return 0.0

        name = node[1].lower()
        if name == "soomth":
            name = "smooth"
        args = node[2]
        nested = max((self._expr_context_ms(arg, stack) for arg in args), default=0.0)
        window_arg = None
        if name in (
            "smooth",
            "moving_average",
            "moving_median",
            "hampel",
            "sg",
            "joint_tau",
        ) and len(args) > 1:
            window_arg = args[1]
        if window_arg is not None:
            try:
                window_ms = self._static_scalar_expr_value(window_arg)
                if window_ms is not None:
                    return nested + max(0.0, float(window_ms))
            except (TypeError, ValueError):
                pass
        return nested

    def _refresh_derived_health(self):
        self.snapshots.sync()
        self.derived_health = resolve_derived_health(
            self.curve_specs,
            self.available_raw_variables,
        )
        for name, health in self.derived_health.items():
            ctrl = self.var_controls.get(name)
            if ctrl is not None:
                ctrl.set_invalid_state("" if health.valid else health.message)
        self._update_selected_controls()

    def _curve_source_data(
        self,
        var_name,
        eval_stack=None,
        range_start=None,
        range_end=None,
    ):
        spec = self.curve_specs.get(var_name)
        if spec and spec.get("kind") == "expr":
            health = self.derived_health.get(var_name)
            if health is not None and not health.valid:
                return [], []
            value = self._eval_curve_expr(
                spec.get("ast"),
                eval_stack or (),
                range_start,
                range_end,
            )
            if value.get("kind") == "series":
                return value.get("ts", []), value.get("vs", [])
            return [], []
        if range_start is not None or range_end is not None:
            return self.data_model.get_series_between(
                var_name,
                range_start,
                range_end,
                before_samples=2,
                after_samples=2,
                align_history=self._history_alignment_enabled(),
            )
        return self.data_model.get_series(
            var_name,
            None,
            align_history=self._history_alignment_enabled(),
        )

    @staticmethod
    def _series_value(ts, vs):
        return {"kind": "series", "ts": ts, "vs": vs}

    @staticmethod
    def _scalar_value(value):
        return {"kind": "scalar", "value": float(value)}

    @staticmethod
    def _is_series_value(value):
        return value.get("kind") == "series"

    @staticmethod
    def _is_scalar_value(value):
        return value.get("kind") == "scalar"

    @staticmethod
    def _differentiate_curve_data(ts, vs):
        count = min(len(ts), len(vs))
        if count < 2:
            return [], []

        out_ts = []
        out_vs = []
        for i in range(1, count):
            try:
                t_prev = float(ts[i - 1])
                t_cur = float(ts[i])
                v_prev = float(vs[i - 1])
                v_cur = float(vs[i])
            except (TypeError, ValueError):
                continue

            if not (
                math.isfinite(t_prev) and math.isfinite(t_cur) and
                math.isfinite(v_prev) and math.isfinite(v_cur)
            ):
                continue

            dt_s = (t_cur - t_prev) / 1000.0
            if dt_s <= 0.0:
                continue
            out_ts.append(t_cur)
            out_vs.append((v_cur - v_prev) / dt_s)

        return out_ts, out_vs

    @staticmethod
    def _smooth_curve_data(ts, vs, window_ms):
        return moving_average(ts, vs, window_ms)

    @staticmethod
    def _savgol_curve_data(ts, vs, window_ms, order=3, derivative=0):
        count = min(len(ts), len(vs))
        if count == 0:
            return [], []

        try:
            window_ms = max(float(window_ms), 0.0)
            order = max(0, int(round(float(order))))
            derivative = max(0, int(round(float(derivative))))
        except (TypeError, ValueError):
            return [], []

        if derivative > order:
            return [], []
        if window_ms <= 0.0:
            if derivative == 0:
                return list(ts)[:count], list(vs)[:count]
            d_ts = list(ts)[:count]
            d_vs = list(vs)[:count]
            for _ in range(derivative):
                d_ts, d_vs = PlotWindow._differentiate_curve_data(d_ts, d_vs)
            return d_ts, d_vs

        times = []
        values = []
        for i in range(count):
            try:
                t = float(ts[i])
                v = float(vs[i])
            except (TypeError, ValueError):
                continue
            if math.isfinite(t) and math.isfinite(v):
                times.append(t)
                values.append(v)

        if len(times) < max(order + 2, 5):
            return [], []

        times_np = np.asarray(times, dtype=float)
        values_np = np.asarray(values, dtype=float)
        dt_ms_values = np.diff(times_np)
        dt_ms_values = dt_ms_values[np.isfinite(dt_ms_values) & (dt_ms_values > 0.0)]
        if dt_ms_values.size == 0:
            return [], []

        dt_ms = float(np.median(dt_ms_values))
        if not math.isfinite(dt_ms) or dt_ms <= 0.0:
            return [], []

        win = max(order + 2, int(round(window_ms / dt_ms)))
        if win % 2 == 0:
            win += 1
        if win > len(values_np):
            win = len(values_np) if len(values_np) % 2 == 1 else len(values_np) - 1
        if win < order + 2 or win < 3:
            return [], []

        half = win // 2
        dt_s = dt_ms * 1e-3
        x = (np.arange(-half, half + 1, dtype=float) * dt_s).reshape(-1, 1)
        powers = np.arange(order + 1, dtype=float).reshape(1, -1)
        design = x ** powers
        coeffs = np.linalg.pinv(design)

        kernel = math.factorial(derivative) * coeffs[derivative, :]

        filtered = np.convolve(values_np, kernel[::-1], mode="same")
        valid = slice(half, len(values_np) - half)
        out_times = times_np[valid].tolist()
        out_values = filtered[valid].tolist()
        return out_times, out_values

    @staticmethod
    def _interp_at(ts, vs, x_value):
        count = min(len(ts), len(vs))
        if count <= 0:
            return None
        if x_value < float(ts[0]) or x_value > float(ts[count - 1]):
            return None
        idx = bisect_left(ts, x_value)
        if idx < count and float(ts[idx]) == x_value:
            return float(vs[idx])
        if idx <= 0 or idx >= count:
            return None
        t0 = float(ts[idx - 1])
        t1 = float(ts[idx])
        v0 = float(vs[idx - 1])
        v1 = float(vs[idx])
        if not (math.isfinite(t0) and math.isfinite(t1) and math.isfinite(v0) and math.isfinite(v1)):
            return None
        if t1 <= t0:
            return None
        alpha = (x_value - t0) / (t1 - t0)
        return v0 + (v1 - v0) * alpha

    @staticmethod
    def _apply_binary_scalar(op, left, right):
        if op == "+":
            return left + right
        if op == "-":
            return left - right
        if op == "*":
            return left * right
        if op == "/":
            if abs(right) < 1e-12:
                return None
            return left / right
        return None

    def _apply_binary_series_scalar(self, op, ts, vs, scalar, scalar_on_left=False):
        out_ts = []
        out_vs = []
        count = min(len(ts), len(vs))
        for i in range(count):
            try:
                t = float(ts[i])
                v = float(vs[i])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(t) and math.isfinite(v) and math.isfinite(scalar)):
                continue
            result = (
                self._apply_binary_scalar(op, scalar, v)
                if scalar_on_left else
                self._apply_binary_scalar(op, v, scalar)
            )
            if result is None or not math.isfinite(result):
                continue
            out_ts.append(t)
            out_vs.append(result)
        return self._series_value(out_ts, out_vs)

    def _apply_binary_series_series(self, op, left, right):
        left_ts = left.get("ts", [])
        left_vs = left.get("vs", [])
        right_ts = right.get("ts", [])
        right_vs = right.get("vs", [])
        out_ts = []
        out_vs = []
        count = min(len(left_ts), len(left_vs))
        for i in range(count):
            try:
                t = float(left_ts[i])
                left_value = float(left_vs[i])
            except (TypeError, ValueError):
                continue
            right_value = self._interp_at(right_ts, right_vs, t)
            if right_value is None:
                continue
            result = self._apply_binary_scalar(op, left_value, right_value)
            if result is None or not math.isfinite(result):
                continue
            out_ts.append(t)
            out_vs.append(result)
        return self._series_value(out_ts, out_vs)

    def _apply_binary_value(self, op, left, right):
        if self._is_scalar_value(left) and self._is_scalar_value(right):
            result = self._apply_binary_scalar(op, left["value"], right["value"])
            if result is None or not math.isfinite(result):
                return self._series_value([], [])
            return self._scalar_value(result)
        if self._is_series_value(left) and self._is_scalar_value(right):
            return self._apply_binary_series_scalar(op, left["ts"], left["vs"], right["value"])
        if self._is_scalar_value(left) and self._is_series_value(right):
            return self._apply_binary_series_scalar(op, right["ts"], right["vs"], left["value"], scalar_on_left=True)
        if self._is_series_value(left) and self._is_series_value(right):
            return self._apply_binary_series_series(op, left, right)
        return self._series_value([], [])

    @staticmethod
    def _sign_scalar(value):
        if value > 0.0:
            return 1.0
        if value < 0.0:
            return -1.0
        return 0.0

    def _apply_unary_function_value(self, name, value):
        if name != "sign":
            return self._series_value([], [])

        if self._is_scalar_value(value):
            return self._scalar_value(self._sign_scalar(value["value"]))
        if self._is_series_value(value):
            out_ts = []
            out_vs = []
            for t, v in zip(value.get("ts", []), value.get("vs", [])):
                try:
                    t = float(t)
                    v = float(v)
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(t) and math.isfinite(v)):
                    continue
                out_ts.append(t)
                out_vs.append(self._sign_scalar(v))
            return self._series_value(out_ts, out_vs)
        return self._series_value([], [])

    def _joint_tau_curve_data(self, q_ts, q_vs, window_ms, order, J, b, Fc, v_deadband):
        q_t, q_deg = self._savgol_curve_data(q_ts, q_vs, window_ms, order, 0)
        qdot_t, qdot_deg_s = self._savgol_curve_data(q_ts, q_vs, window_ms, order, 1)
        qddot_t, qddot_deg_s2 = self._savgol_curve_data(q_ts, q_vs, window_ms, order, 2)

        if not q_t or not qdot_t or not qddot_t:
            return [], []

        qdot_by_t = {float(t): float(v) for t, v in zip(qdot_t, qdot_deg_s)}
        qddot_by_t = {float(t): float(v) for t, v in zip(qddot_t, qddot_deg_s2)}

        out_ts = []
        out_vs = []
        for t, q_deg_value in zip(q_t, q_deg):
            try:
                t = float(t)
                q_deg_value = float(q_deg_value)
            except (TypeError, ValueError):
                continue

            qdot_value = qdot_by_t.get(t)
            qddot_value = qddot_by_t.get(t)
            if qdot_value is None or qddot_value is None:
                continue
            if not (
                math.isfinite(t) and math.isfinite(q_deg_value) and
                math.isfinite(qdot_value) and math.isfinite(qddot_value)
            ):
                continue

            qdot_rad_s = math.radians(qdot_value)
            qddot_rad_s2 = math.radians(qddot_value)
            sign_qdot = 0.0 if abs(qdot_rad_s) < v_deadband else self._sign_scalar(qdot_rad_s)

            tau = J * qddot_rad_s2 + b * qdot_rad_s + Fc * sign_qdot
            if math.isfinite(tau):
                out_ts.append(t)
                out_vs.append(tau)

        return out_ts, out_vs

    def _eval_unwrap(self, node, eval_stack, range_start, range_end):
        args = node[2]
        if len(args) not in (1, 2):
            return self._series_value([], [])
        period = 360.0 if len(args) == 1 else self._static_scalar_expr_value(args[1])
        if period is None or not math.isfinite(period) or period <= 0.0:
            return self._series_value([], [])

        generation = (self.data_model.epoch, self._curve_expression_revision)
        if generation != self._unwrap_cache_generation:
            self._unwrap_cache.clear()
            self._unwrap_cache_generation = generation
        key = repr(node)
        signature = tuple(
            (ref, self._curve_revision_signature(ref, eval_stack))
            for ref in sorted(expression_refs(args[0]))
        )
        cached = self._unwrap_cache.get(key)
        if cached is None or cached["signature"] != signature:
            input_node = args[0]
            raw_ref = input_node[0] == "ref" and not self._is_derived_curve(input_node[1])
            reset_key = None
            if raw_ref:
                name = input_node[1]
                revision = self.data_model.get_series_revision(
                    name, align_history=self._history_alignment_enabled()
                )
                reset_key = (revision[0], revision[3], self._curve_transform_signature(name))
            if cached is None or not raw_ref or cached["reset_key"] != reset_key:
                cached = {"series": UnwrappedSeries(period), "cursor": 0, "reset_key": reset_key}
            if raw_ref:
                ts, vs, sessions, cursor = self.data_model.get_series_chunk(
                    name, cached["cursor"], align_history=self._history_alignment_enabled()
                )
                ts, vs = self._transform_curve_data(name, ts, vs)
                cached["series"].extend(ts, vs, sessions)
                cached["cursor"] = cursor
            else:
                # Composite inputs can revise older samples (e.g. centered
                # filters), so rebuild them when their dependencies change.
                value = self._eval_curve_expr(input_node, eval_stack)
                if self._is_series_value(value):
                    cached["series"].extend(value.get("ts", []), value.get("vs", []))
            cached["signature"] = signature
            self._unwrap_cache[key] = cached
        ts, vs = cached["series"].between(range_start, range_end)
        return self._series_value(ts, vs)

    def _eval_curve_expr(self, node, eval_stack, range_start=None, range_end=None):
        if node is None:
            return self._series_value([], [])
        kind = node[0]
        if kind == "num":
            return self._scalar_value(node[1])
        if kind == "ref":
            name = node[1]
            ts, vs = self._curve_full_transformed_data(
                name,
                eval_stack,
                range_start,
                range_end,
            )
            return self._series_value(ts, vs)
        if kind == "unary":
            op = node[1]
            value = self._eval_curve_expr(
                node[2],
                eval_stack,
                range_start,
                range_end,
            )
            if op == "+":
                return value
            if self._is_scalar_value(value):
                return self._scalar_value(-value["value"])
            return self._series_value(value.get("ts", []), [-float(v) for v in value.get("vs", [])])
        if kind == "bin":
            left = self._eval_curve_expr(
                node[2],
                eval_stack,
                range_start,
                range_end,
            )
            right = self._eval_curve_expr(
                node[3],
                eval_stack,
                range_start,
                range_end,
            )
            return self._apply_binary_value(node[1], left, right)
        if kind == "call":
            name = node[1].lower()
            args = node[2]
            if name == "soomth":
                name = "smooth"
            if name in FUNCTIONS:
                return self._series_value(*self.snapshots.value(node, range_start, range_end))
            if name == "unwrap":
                return self._eval_unwrap(node, eval_stack, range_start, range_end)
            if name == "d":
                if len(args) != 1:
                    return self._series_value([], [])
                value = self._eval_curve_expr(
                    args[0],
                    eval_stack,
                    range_start,
                    range_end,
                )
                if not self._is_series_value(value):
                    return self._series_value([], [])
                ts, vs = self._differentiate_curve_data(value.get("ts", []), value.get("vs", []))
                return self._series_value(ts, vs)
            if name == "smooth":
                if len(args) != 2:
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                window = self._eval_curve_expr(args[1], eval_stack, range_start, range_end)
                if not self._is_series_value(value) or not self._is_scalar_value(window):
                    return self._series_value([], [])
                ts, vs = self._smooth_curve_data(value.get("ts", []), value.get("vs", []), window["value"])
                return self._series_value(ts, vs)
            if name in ("moving_average", "moving_median"):
                if len(args) != 2:
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                window = self._eval_curve_expr(args[1], eval_stack, range_start, range_end)
                if not self._is_series_value(value) or not self._is_scalar_value(window):
                    return self._series_value([], [])
                filter_fn = moving_average if name == "moving_average" else moving_median
                ts, vs = filter_fn(
                    value.get("ts", []),
                    value.get("vs", []),
                    window["value"],
                )
                return self._series_value(ts, vs)
            if name == "hampel":
                if len(args) != 3:
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                window = self._eval_curve_expr(args[1], eval_stack, range_start, range_end)
                sigma = self._eval_curve_expr(args[2], eval_stack, range_start, range_end)
                if (
                    not self._is_series_value(value) or
                    not self._is_scalar_value(window) or
                    not self._is_scalar_value(sigma)
                ):
                    return self._series_value([], [])
                ts, vs = hampel_filter(
                    value.get("ts", []),
                    value.get("vs", []),
                    window["value"],
                    sigma["value"],
                )
                return self._series_value(ts, vs)
            if name == "sg":
                if len(args) != 4:
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                window = self._eval_curve_expr(args[1], eval_stack, range_start, range_end)
                order = self._eval_curve_expr(args[2], eval_stack, range_start, range_end)
                derivative = self._eval_curve_expr(args[3], eval_stack, range_start, range_end)
                if (
                    not self._is_series_value(value) or
                    not self._is_scalar_value(window) or
                    not self._is_scalar_value(order) or
                    not self._is_scalar_value(derivative)
                ):
                    return self._series_value([], [])
                ts, vs = self._savgol_curve_data(
                    value.get("ts", []),
                    value.get("vs", []),
                    window["value"],
                    order["value"],
                    derivative["value"],
                )
                return self._series_value(ts, vs)
            if name == "sign":
                if len(args) != 1:
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                return self._apply_unary_function_value(name, value)
            if name == "clip":
                if len(args) not in (2, 3):
                    return self._series_value([], [])
                value = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                lower_or_limit = self._eval_curve_expr(
                    args[1],
                    eval_stack,
                    range_start,
                    range_end,
                )
                upper = (
                    self._eval_curve_expr(args[2], eval_stack, range_start, range_end)
                    if len(args) == 3 else None
                )
                if not self._is_scalar_value(lower_or_limit):
                    return self._series_value([], [])
                if upper is not None and not self._is_scalar_value(upper):
                    return self._series_value([], [])
                bounds = resolve_clip_bounds(
                    lower_or_limit["value"],
                    upper["value"] if upper is not None else None,
                )
                if bounds is None:
                    return self._series_value([], [])
                lower, upper_value = bounds
                if self._is_scalar_value(value):
                    clipped = clip_scalar(value["value"], lower, upper_value)
                    return self._scalar_value(clipped) if clipped is not None else self._series_value([], [])
                if self._is_series_value(value):
                    ts, vs = clip_series(value.get("ts", []), value.get("vs", []), lower, upper_value)
                    return self._series_value(ts, vs)
                return self._series_value([], [])
            if name == "joint_tau":
                if len(args) != 7:
                    return self._series_value([], [])
                q = self._eval_curve_expr(args[0], eval_stack, range_start, range_end)
                scalars = [
                    self._eval_curve_expr(arg, eval_stack, range_start, range_end)
                    for arg in args[1:]
                ]
                if (
                    not self._is_series_value(q) or
                    any(not self._is_scalar_value(value) for value in scalars)
                ):
                    return self._series_value([], [])
                ts, vs = self._joint_tau_curve_data(
                    q.get("ts", []),
                    q.get("vs", []),
                    *(value["value"] for value in scalars),
                )
                return self._series_value(ts, vs)
            return self._series_value([], [])
        return self._series_value([], [])

    def _transform_curve_data(self, var_name, ts, vs):
        transform = self._get_curve_transform(var_name)
        if self._is_default_curve_transform(transform):
            return ts, vs

        phase_ms = float(transform.get("phase_ms", 0.0))
        scale = float(transform.get("scale", 1.0))
        offset = float(transform.get("offset", 0.0))

        ts_out = [float(t) + phase_ms for t in ts] if abs(phase_ms) >= 1e-9 else ts
        vs_out = [(float(v) * scale) + offset for v in vs]
        return ts_out, vs_out

    def _curve_full_transformed_data(
        self,
        var_name,
        eval_stack=None,
        range_start=None,
        range_end=None,
    ):
        if var_name not in self.curves:
            return [], []
        eval_stack = eval_stack or ()
        if var_name in eval_stack:
            return [], []
        phase_ms, _scale, _offset = self._curve_transform_signature(var_name)
        source_start = None if range_start is None else float(range_start) - phase_ms
        source_end = None if range_end is None else float(range_end) - phase_ms
        ts, vs = self._curve_source_data(
            var_name,
            eval_stack + (var_name,),
            source_start,
            source_end,
        )
        if not ts:
            return [], []
        return self._transform_curve_data(var_name, ts, vs)

    def _clip_window_range(self):
        if self.auto_scroll_enabled:
            clip_end = self.window_now
            return clip_end - self.fixed_window_seconds * 1000, clip_end
        x_range = self.view_box.viewRange()[0]
        if not x_range or len(x_range) < 2:
            return self.reception_start_time, self.window_now
        start = max(self.reception_start_time, float(x_range[0]))
        available_end = self.window_now
        if self.active_data_source.kind == "replay" and self.timeline.has_range:
            available_end = self.timeline.latest_ms
        end = min(available_end, float(x_range[1]))
        return (start, max(start, end))

    def _clip_curve_to_time_window(self, ts, vs):
        window_start, window_end = self._clip_window_range()
        clipped_ts = []
        clipped_vs = []
        for t, v in zip(ts, vs):
            if window_start <= t <= window_end:
                clipped_ts.append(t)
                clipped_vs.append(v)
        return clipped_ts, clipped_vs

    def _curve_plot_data(self, var_name):
        window_start, window_end = self._clip_window_range()
        context_ms = self._curve_context_ms(var_name)
        revision = self._curve_revision_signature(var_name)
        cache_key = (
            revision,
            round(float(window_start), 3),
            round(float(window_end), 3),
            round(float(context_ms), 3),
        )
        cached = self._curve_cache.get(var_name)
        if cached is not None and cached["key"] == cache_key:
            full_ts, full_vs = cached["data"]
        else:
            ts, vs = self._curve_full_transformed_data(
                var_name,
                range_start=window_start - context_ms,
                range_end=window_end + context_ms,
            )
            full_ts, full_vs = self._clip_curve_to_time_window(ts, vs)
            self._curve_cache[var_name] = {
                "key": cache_key,
                "data": (full_ts, full_vs),
            }

        self._curve_view_data[var_name] = (full_ts, full_vs)
        viewport_width = max(1, int(self.plot_widget.viewport().width()))
        return min_max_downsample(
            full_ts,
            full_vs,
            max(256, viewport_width * 2),
        )

    def refresh_curve(self, var_name, update_auto_y=True):
        curve = self.curves.get(var_name)
        if curve is None:
            return

        if self.plot_state == PlotState.IDLE:
            curve.setData([], [])
            self._hide_selected_hover_point()
            return

        ts_plot, vs_plot = self._curve_plot_data(var_name)
        curve.setData(ts_plot, vs_plot)
        self._curve_render_signatures[var_name] = self._curve_revision_signature(var_name)
        if var_name == self.selected_var_name:
            self._update_selected_hover_point()
        if update_auto_y:
            self._apply_auto_y_range()

    def refresh_all_curves(self, visible_only=False):
        for var_name in self.signal_variables:
            curve = self.curves.get(var_name)
            if curve is None or (visible_only and not curve.isVisible()):
                continue
            self.refresh_curve(var_name, update_auto_y=False)
        self._apply_auto_y_range()

    @staticmethod
    def _color_button_style(rgb):
        return f"background-color: rgb{rgb}; border: 1px solid #606060;"

    def _update_selected_color_button(self, rgb):
        self.selected_color_btn.setStyleSheet(self._color_button_style(rgb))

    @staticmethod
    def _value_style(is_active):
        return f"color: {ERROR_HEX};" if is_active else ""

    def _update_transform_control_styles(self, transform, has_selection):
        if not has_selection:
            self.selected_phase_spin.setStyleSheet("")
            self.selected_offset_spin.setStyleSheet("")
            self.selected_scale_spin.setStyleSheet("")
            return

        phase = float(transform.get("phase_ms", 0.0))
        offset = float(transform.get("offset", 0.0))
        scale = float(transform.get("scale", 1.0))
        self.selected_phase_spin.setStyleSheet(self._value_style(abs(phase) >= 1e-9))
        self.selected_offset_spin.setStyleSheet(self._value_style(abs(offset) >= 1e-12))
        self.selected_scale_spin.setStyleSheet(self._value_style(abs(scale - 1.0) >= 1e-12))

    def _update_selected_controls(self):
        var_name = self.selected_var_name
        has_selection = bool(var_name and var_name in self.curves)
        is_derived = bool(has_selection and self._is_derived_curve(var_name))
        transform = self._get_curve_transform(var_name) if has_selection else self._default_curve_transform()
        color = self.colors.get(var_name, (64, 64, 64)) if has_selection else (48, 48, 48)

        self._updating_selected_controls = True
        health = self.derived_health.get(var_name) if is_derived else None
        invalid_message = health.message if health is not None and not health.valid else ""
        self.selected_plot_value.setText(var_name if has_selection else "-")
        self.selected_plot_value.setToolTip(invalid_message)
        self.selected_plot_value.setStyleSheet(
            curve_label_style(color) if has_selection else ""
        )
        self.selected_plot_error.setToolTip(invalid_message)
        self.selected_plot_error.setVisible(bool(invalid_message))
        self._update_selected_color_button(color)
        self.selected_color_btn.setEnabled(has_selection)
        self.selected_visible_check.setEnabled(has_selection)
        self.selected_derived_btn.setEnabled(True)
        self.selected_derived_edit_btn.setVisible(is_derived)
        self.selected_derived_edit_btn.setEnabled(is_derived)
        self.selected_derived_delete_btn.setVisible(is_derived)
        self.selected_derived_delete_btn.setEnabled(is_derived)
        self.selected_phase_spin.setEnabled(has_selection)
        self.selected_offset_spin.setEnabled(has_selection)
        self.selected_scale_spin.setEnabled(has_selection)
        self.selected_reset_btn.setEnabled(has_selection)
        self.selected_visible_check.setChecked(bool(has_selection and self.curves[var_name].isVisible()))
        self.selected_phase_spin.setValue(float(transform.get("phase_ms", 0.0)))
        self.selected_offset_spin.setValue(float(transform.get("offset", 0.0)))
        self.selected_scale_spin.setValue(float(transform.get("scale", 1.0)))
        self._update_transform_control_styles(transform, has_selection)
        if not has_selection:
            self.selected_coord_value.setText("")
            self.selected_coord_value.setStyleSheet("")
        self._updating_selected_controls = False

    def _store_curve_transform(self, var_name, transform, update_controls=True):
        if var_name not in self.curves:
            return

        if self._is_default_curve_transform(transform):
            self.curve_transforms.pop(var_name, None)
        else:
            self.curve_transforms[var_name] = dict(transform)

        self._invalidate_curve_render_state()
        self.refresh_all_curves(visible_only=True)
        self._apply_auto_y_range()
        if update_controls and var_name == self.selected_var_name:
            self._update_selected_controls()

    def _selected_transform_changed(self, *_args):
        if self._updating_selected_controls:
            return

        var_name = self.selected_var_name
        if not var_name or var_name not in self.curves:
            return

        transform = {
            "phase_ms": float(self.selected_phase_spin.value()),
            "scale": float(self.selected_scale_spin.value()),
            "offset": float(self.selected_offset_spin.value()),
        }
        self._update_transform_control_styles(transform, True)
        self._store_curve_transform(var_name, transform, update_controls=False)

    def shift_curve_phase(self, var_name, delta_ms):
        transform = dict(self._get_curve_transform(var_name))
        transform["phase_ms"] = float(transform.get("phase_ms", 0.0)) + float(delta_ms)
        self._store_curve_transform(var_name, transform)

    def shift_curve_offset(self, var_name, delta):
        transform = dict(self._get_curve_transform(var_name))
        transform["offset"] = float(transform.get("offset", 0.0)) + float(delta)
        self._store_curve_transform(var_name, transform)

    def reset_curve_transform(self, var_name):
        self._store_curve_transform(var_name, self._default_curve_transform())

    def reset_selected_transform(self):
        var_name = self.selected_var_name
        if not var_name or var_name not in self.curves:
            return
        self._store_curve_transform(var_name, self._default_curve_transform())
        self._set_selected_curve_focus_active(True)
        self.plot_widget.setFocus()

    @staticmethod
    def _lighten_rgb(rgb):
        return tuple(min(255, int(c + (255 - c) * 0.35)) for c in rgb)

    def _next_derived_name(self, prefix="calc"):
        index = 1
        while True:
            name = f"{prefix}_{index}"
            if name not in self.curves:
                return name
            index += 1

    @staticmethod
    def _expr_refs(node):
        return expression_refs(node)

    @staticmethod
    def _expr_validation_errors(node):
        return expression_validation_errors(node)

    def _direct_derived_dependents(self, var_name):
        dependents = []
        for name, spec in self.curve_specs.items():
            if name == var_name or spec.get("kind") != "expr":
                continue
            if var_name in self._expr_refs(spec.get("ast")):
                dependents.append(name)
        return sorted(dependents)

    def _derived_dependents(self, var_name):
        dependents = []
        seen = set()
        stack = [var_name]
        while stack:
            current = stack.pop()
            for dependent in self._direct_derived_dependents(current):
                if dependent in seen:
                    continue
                seen.add(dependent)
                dependents.append(dependent)
                stack.append(dependent)
        return dependents

    def _expr_would_create_cycle(self, curve_name, ast):
        def reaches_target(ref_name, seen):
            if ref_name == curve_name:
                return True
            if ref_name in seen:
                return False
            seen.add(ref_name)

            spec = self.curve_specs.get(ref_name)
            if not spec or spec.get("kind") != "expr":
                return False
            return any(
                reaches_target(child_ref, seen)
                for child_ref in self._expr_refs(spec.get("ast"))
            )

        return any(
            reaches_target(ref_name, set())
            for ref_name in self._expr_refs(ast)
        )

    def _derive_name_from_expr(self, expr_text):
        try:
            ast = CurveExpressionParser(expr_text).parse()
        except CurveExpressionError:
            return self._next_derived_name()

        if ast[0] == "call" and ast[1].lower() == "d" and len(ast[2]) == 1 and ast[2][0][0] == "ref":
            return f"d_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() in ("smooth", "soomth") and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            return f"smooth_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() in ("moving_average", "moving_median", "hampel") and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            return f"{ast[1].lower()}_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() == "sg" and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            suffix = "sg"
            if len(ast[2]) >= 4 and ast[2][3][0] == "num":
                suffix = f"sg{int(ast[2][3][1])}"
            return f"{suffix}_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() == "sign" and len(ast[2]) == 1 and ast[2][0][0] == "ref":
            return f"sign_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() == "unwrap" and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            return f"unwrap_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() == "clip" and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            return f"clip_{ast[2][0][1]}"
        if ast[0] == "call" and ast[1].lower() == "joint_tau" and len(ast[2]) >= 1 and ast[2][0][0] == "ref":
            return f"joint_tau_{ast[2][0][1]}"
        return self._next_derived_name()

    @staticmethod
    def _insert_line_edit_text(line_edit, text):
        cursor = line_edit.cursorPosition()
        selected = line_edit.selectedText()
        current = line_edit.text()
        if selected:
            start = line_edit.selectionStart()
            end = start + len(selected)
            line_edit.setText(current[:start] + text + current[end:])
            line_edit.setCursorPosition(start + len(text))
            return
        line_edit.setText(current[:cursor] + text + current[cursor:])
        line_edit.setCursorPosition(cursor + len(text))

    @staticmethod
    def _delete_line_edit_text(line_edit):
        selected = line_edit.selectedText()
        current = line_edit.text()
        if selected:
            start = line_edit.selectionStart()
            end = start + len(selected)
            line_edit.setText(current[:start] + current[end:])
            line_edit.setCursorPosition(start)
            return
        cursor = line_edit.cursorPosition()

        def bracket_ref_span_at(index):
            if index < 0 or index >= len(current):
                return None
            left = current.rfind("[", 0, index + 1)
            right = current.find("]", index)
            if left < 0 or right < 0 or left > right:
                return None
            if "[" in current[left + 1:right] or "]" in current[left + 1:right]:
                return None
            name = current[left + 1:right].strip()
            if not name:
                return None
            return left, right + 1

        span = None
        for index in (cursor - 1, cursor):
            span = bracket_ref_span_at(index)
            if span is not None:
                break
        if span is not None:
            start, end = span
            line_edit.setText(current[:start] + current[end:])
            line_edit.setCursorPosition(start)
            return

        if cursor > 0:
            line_edit.setText(current[:cursor - 1] + current[cursor:])
            line_edit.setCursorPosition(cursor - 1)
        elif current:
            line_edit.setText(current[1:])
            line_edit.setCursorPosition(0)

    @staticmethod
    def _format_curve_ref(var_name):
        name = str(var_name or "")
        if "]" in name:
            return f"/{name}"
        return f"[{name}]"

    def _insert_expr_wrapped(self, expr_edit, template, default_inner):
        selected = expr_edit.selectedText()
        current = expr_edit.text().strip()
        inner = selected or current or default_inner
        if "{}" in template:
            text = template.format(inner)
        else:
            text = template
        if selected:
            self._insert_line_edit_text(expr_edit, text)
        else:
            expr_edit.setText(text)
            expr_edit.setCursorPosition(len(text))

    def open_derived_curve_dialog(self, edit_name=None):
        if not isinstance(edit_name, str):
            edit_name = None
        editing = bool(edit_name and self._is_derived_curve(edit_name))
        if edit_name and not editing:
            QMessageBox.warning(self, "Derived curve", f"Curve '{edit_name}' is not a derived curve.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Edit Derived Curve" if editing else "Create Derived Curve")
        layout = QVBoxLayout(dialog)

        selected_ref = self._format_curve_ref(self.selected_var_name) if self.selected_var_name else ""
        spec = self.curve_specs.get(edit_name, {}) if editing else {}
        initial_name = edit_name if editing else self._next_derived_name()
        initial_expr = spec.get("expr", "") if editing else selected_ref

        name_edit = QLineEdit(initial_name)
        name_edit.setReadOnly(editing)
        expr_edit = QLineEdit(initial_expr)

        form = QFormLayout()
        form.addRow("Name:", name_edit)
        form.addRow("Expr:", expr_edit)
        layout.addLayout(form)

        variable_combo = QComboBox()
        variable_combo.addItems(list(self.signal_variables))
        if self.selected_var_name:
            variable_combo.setCurrentText(self.selected_var_name)

        def current_variable_ref():
            return self._format_curve_ref(variable_combo.currentText()) if variable_combo.currentText() else ""

        variable_layout = QHBoxLayout()
        function_layout = QHBoxLayout()
        insert_variable_btn = QPushButton("Insert")
        d_btn = QPushButton("d()")
        smooth_btn = QPushButton("smooth()")
        moving_average_btn = QPushButton("moving_average()")
        moving_median_btn = QPushButton("moving_median()")
        hampel_btn = QPushButton("hampel()")
        sg0_btn = QPushButton("sg0()")
        sg1_btn = QPushButton("sg1()")
        sg2_btn = QPushButton("sg2()")
        sign_btn = QPushButton("sign()")
        unwrap_btn = QPushButton("unwrap()")
        unwrap_btn.setToolTip("Unwrap angle turns; default period 360 degrees. Optional second argument sets the period.")
        clip_btn = QPushButton("clip()")
        joint_tau_btn = QPushButton("joint_tau()")
        operator_buttons = []
        for label, token in (("+", " + "), ("-", " - "), ("*", " * "), ("/", " / "), ("(", "("), (")", ")")):
            btn = QPushButton(label)
            btn.setFixedWidth(28)
            btn.clicked.connect(lambda _checked=False, token=token: self._insert_line_edit_text(expr_edit, token))
            operator_buttons.append(btn)
        delete_btn = QPushButton("Delete")
        delete_btn.clicked.connect(lambda: self._delete_line_edit_text(expr_edit))

        insert_variable_btn.clicked.connect(
            lambda: self._insert_line_edit_text(expr_edit, current_variable_ref())
        )
        d_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "d({})", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        smooth_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "smooth({}, 100)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        moving_average_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "moving_average({}, 100)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        moving_median_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "moving_median({}, 100)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        hampel_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "hampel({}, 100, 3)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        sg0_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "sg({}, 150, 3, 0)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        sg1_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "sg({}, 150, 3, 1)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        sg2_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "sg({}, 150, 3, 2)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        sign_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "sign({})", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        unwrap_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "unwrap({})", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        clip_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(expr_edit, "clip({}, 100)", current_variable_ref() or selected_ref),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )
        joint_tau_btn.clicked.connect(
            lambda: (
                self._insert_expr_wrapped(
                    expr_edit,
                    "joint_tau({}, 150, 3, "
                    "0.000569600381, 0.00162242739, 0.0405081479, 0.05)",
                    current_variable_ref() or selected_ref or "[ServoRightDegOut]",
                ),
                None if editing else name_edit.setText(self._derive_name_from_expr(expr_edit.text()))
            )
        )

        variable_layout.addWidget(QLabel("Variable:"))
        variable_layout.addWidget(variable_combo, 1)
        variable_layout.addWidget(insert_variable_btn)
        for btn in operator_buttons:
            variable_layout.addWidget(btn)
        variable_layout.addWidget(delete_btn)
        variable_layout.addStretch(1)

        function_layout.addWidget(QLabel("Functions:"))
        function_layout.addWidget(d_btn)
        function_layout.addWidget(smooth_btn)
        function_layout.addWidget(moving_average_btn)
        function_layout.addWidget(moving_median_btn)
        function_layout.addWidget(hampel_btn)
        function_layout.addWidget(sg0_btn)
        function_layout.addWidget(sg1_btn)
        function_layout.addWidget(sg2_btn)
        function_layout.addWidget(sign_btn)
        function_layout.addWidget(unwrap_btn)
        function_layout.addWidget(clip_btn)
        function_layout.addWidget(joint_tau_btn)
        function_layout.addStretch(1)

        layout.addLayout(variable_layout)
        layout.addLayout(function_layout)
        add_offline_functions(layout, expr_edit, variable_combo, selected_ref, self.available_raw_variables)

        validated = {}

        def reject_with_message(message, focus_widget=None):
            QMessageBox.warning(dialog, "Derived curve", message)
            if focus_widget is not None:
                focus_widget.setFocus()

        def validate_and_accept():
            name = edit_name if editing else name_edit.text().strip()
            expr = expr_edit.text().strip()
            if not name or not expr:
                reject_with_message("Name and expression are required.", expr_edit if name else name_edit)
                return
            if name in self.curves and name != edit_name:
                reject_with_message(f"Curve '{name}' already exists.", name_edit)
                return

            try:
                ast = CurveExpressionParser(expr).parse()
            except CurveExpressionError as exc:
                reject_with_message(str(exc), expr_edit)
                return

            errors = self._expr_validation_errors(ast)
            if errors:
                reject_with_message("\n".join(errors), expr_edit)
                return

            for request in requests_in(ast):
                if any(self._is_derived_curve(ref) for ref in request.names):
                    reject_with_message("Offline functions require original sensor channels.", expr_edit)
                    return
            refs = self._expr_refs(ast)
            missing = sorted(ref for ref in refs if ref not in self.curves)
            if missing:
                reject_with_message(f"Unknown curve: {', '.join(missing)}", expr_edit)
                return
            if not refs:
                reject_with_message("Expression must reference at least one curve.", expr_edit)
                return
            if self._expr_would_create_cycle(name, ast):
                reject_with_message("Expression creates a derived-curve dependency cycle.", expr_edit)
                return

            validated["name"] = name
            validated["expr"] = expr
            validated["ast"] = ast
            dialog.accept()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(validate_and_accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec_() != QDialog.Accepted:
            return

        name = validated["name"]
        expr = validated["expr"]
        ast = validated["ast"]

        if editing:
            self.update_derived_curve(name, expr, ast)
        else:
            self.create_derived_curve(name, expr, ast)

    def edit_selected_derived_curve(self):
        var_name = self.selected_var_name
        if not var_name or not self._is_derived_curve(var_name):
            return
        self.open_derived_curve_dialog(edit_name=var_name)

    def create_derived_curve(self, name, expr, ast):
        if not self._register_variable(
            var_name=name,
            checked=True,
            grid=None,
            columns=1,
            count_attr="dataflow_export_count",
            create_control=True,
        ):
            return

        self.curve_specs[name] = {"kind": "expr", "expr": expr, "ast": ast}
        self._curve_expression_revision += 1
        self._invalidate_curve_render_state()
        self.dynamic_signal_sections[name] = "Derived"

        section_info = self._get_or_create_dataflow_export_section("Derived")
        if name not in section_info["items"]:
            section_info["items"].append(name)
        self._relayout_dataflow_export_section_items("Derived")
        self._relayout_dataflow_export_sections()

        base_color = self.colors.get(self.selected_var_name, self.get_default_color(name))
        derived_color = self._lighten_rgb(base_color)
        self.colors[name] = derived_color
        self.default_colors[name] = derived_color
        ctrl = self.var_controls.get(name)
        if ctrl is not None:
            ctrl.set_color(derived_color)

        self._refresh_derived_health()
        self._update_curve_pen(name)
        self.refresh_curve(name)
        self.select_curve(name)

    def update_derived_curve(self, name, expr, ast):
        if not self._is_derived_curve(name):
            return

        self.curve_specs[name] = {"kind": "expr", "expr": expr, "ast": ast}
        self._curve_expression_revision += 1
        self._invalidate_curve_render_state()
        self._refresh_derived_health()
        self.refresh_all_curves(visible_only=True)
        self._apply_auto_y_range()
        self._set_selected_curve_focus_active(True)
        self._update_selected_controls()

    def _remove_curve_objects(self, var_name):
        ctrl = self.var_controls.pop(var_name, None)
        if ctrl is not None:
            ctrl.setParent(None)
            ctrl.deleteLater()

        curve = self.curves.pop(var_name, None)
        if curve is not None:
            self.plot_widget.removeItem(curve)

        self.colors.pop(var_name, None)
        self.default_colors.pop(var_name, None)
        self.curve_transforms.pop(var_name, None)
        self.curve_specs.pop(var_name, None)
        self.curve_visibility.pop(var_name, None)
        self.dynamic_signal_sections.pop(var_name, None)
        self._invalidate_curve_render_state(var_name)

        if var_name in self.signal_variables:
            self.signal_variables.remove(var_name)
        if self.selected_var_name == var_name:
            self.selected_var_name = None
            self.selected_curve_focus_active = False
            self._hide_selected_hover_point()

    def _remove_names_from_signal_sections(self, names):
        names = set(names)
        for section in list(self.dataflow_export_section_order):
            info = self.dataflow_export_sections.get(section)
            if not info:
                continue

            info["items"] = [
                name for name in info.get("items", [])
                if name not in names
            ]
            if section == "Derived" and not info["items"]:
                box = info.get("box")
                if box is not None:
                    box.setParent(None)
                    box.deleteLater()
                self.dataflow_export_sections.pop(section, None)
                self.dataflow_export_section_order.remove(section)
            else:
                self._relayout_dataflow_export_section_items(section)

        self._relayout_dataflow_export_sections()

    def _delete_derived_curves(self, names):
        names = [
            name for name in names
            if self._is_derived_curve(name)
        ]
        if not names:
            return

        for var_name in names:
            self._remove_curve_objects(var_name)

        self._remove_names_from_signal_sections(names)
        self._refresh_derived_health()
        self._apply_auto_y_range()
        self._update_selected_controls()

    def delete_selected_derived_curve(self):
        var_name = self.selected_var_name
        if not var_name or not self._is_derived_curve(var_name):
            return

        dependents = self._derived_dependents(var_name)
        if dependents:
            dependent_text = "\n".join(f"- {name}" for name in dependents)
            message = (
                f"Derived curve '{var_name}' is used by:\n"
                f"{dependent_text}\n\n"
                "Force delete will also delete these dependent derived curves. Continue?"
            )
        else:
            message = f"Delete derived curve '{var_name}'?"

        reply = QMessageBox.question(
            self,
            "Delete derived curve",
            message,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._delete_derived_curves([var_name] + dependents)

    def _curve_pen_width(self, var_name):
        return 4 if var_name == self.selected_var_name and self.selected_curve_focus_active else 2

    def _update_curve_pen(self, var_name):
        curve = self.curves.get(var_name)
        if curve is None:
            return
        color = self.colors.get(var_name, self.get_default_color(var_name))
        style = Qt.DashLine if self._is_derived_curve(var_name) else Qt.SolidLine
        width = self._curve_pen_width(var_name)
        curve.setPen(pg.mkPen(color=color, width=width, style=style))
        if curve_needs_outline(color):
            curve.setShadowPen(pg.mkPen(color=CURVE_OUTLINE, width=width + 2, style=style))
        else:
            curve.setShadowPen(None)

    def _sync_variable_control_visibility(self, var_name, visible):
        ctrl = self.var_controls.get(var_name)
        if ctrl is None:
            return
        ctrl.checkbox.blockSignals(True)
        ctrl.checkbox.setChecked(bool(visible))
        ctrl.checkbox.blockSignals(False)

    def _selected_visibility_changed(self, state):
        if self._updating_selected_controls:
            return

        var_name = self.selected_var_name
        if not var_name or var_name not in self.curves:
            return

        self.set_curve_visibility(var_name, state == Qt.Checked)
        self._set_selected_curve_focus_active(True)
        self.plot_widget.setFocus()

    def _set_selected_curve_focus_active(self, active):
        if self.selected_curve_focus_active == active:
            return
        self.selected_curve_focus_active = active
        if self.selected_var_name in self.curves:
            self._update_curve_pen(self.selected_var_name)
        self._sync_task_latency_selection()
        if not active:
            self._hide_selected_hover_point()

    def _sync_task_latency_selection(self):
        for task_id, group in self.task_variable_groups.items():
            selected = (
                self.selected_curve_focus_active
                and self.selected_var_name == self.task_latency_vars.get(task_id)
            )
            group.set_latency_selected(selected)

    def update_task_latency(self, task_id, latency_us):
        group = self.task_variable_groups.get(int(task_id))
        if group is not None:
            group.update_latency(latency_us)

    def select_curve(self, var_name):
        if var_name not in self.curves:
            return

        self._plot_mouse_press_curve_selected = True
        previous = self.selected_var_name
        self.selected_var_name = var_name
        self.selected_curve_focus_active = True
        if previous and previous in self.curves and previous != var_name:
            self._update_curve_pen(previous)
            self._hide_selected_hover_point()
        self._update_curve_pen(var_name)
        self._sync_task_latency_selection()
        self._update_selected_controls()
        self._update_selected_hover_point()
        self.plot_widget.setFocus()

    def change_selected_curve_color(self):
        var_name = self.selected_var_name
        if not var_name or var_name not in self.curves:
            return

        current = self.colors.get(var_name, self.get_default_color(var_name))
        dialog = QColorDialog(QColor(*current), self.window())
        dialog.setOption(QColorDialog.DontUseNativeDialog, True)
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setWindowFlags(dialog.windowFlags() | Qt.WindowStaysOnTopHint)
        dialog.resize(420, 320)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

        if dialog.exec_() != QColorDialog.Accepted:
            return

        selected = dialog.selectedColor()
        if selected.isValid():
            self.set_curve_color(var_name, selected.getRgb()[:3])

    def _connect_curve_click(self, curve, var_name):
        if hasattr(curve, "setCurveClickable"):
            curve.setCurveClickable(True, width=24)
        if hasattr(curve, "sigClicked"):
            curve.sigClicked.connect(lambda *_args, name=var_name: self.select_curve(name))

    def _handle_curve_key_event(self, event):
        var_name = self.selected_var_name
        if not var_name or var_name not in self.curves or not self.selected_curve_focus_active:
            return False

        key = event.key()
        if key == Qt.Key_Left:
            self.shift_curve_phase(var_name, -10.0)
            return True
        if key == Qt.Key_Right:
            self.shift_curve_phase(var_name, 10.0)
            return True
        if key == Qt.Key_Up:
            self.shift_curve_offset(var_name, 1.0)
            return True
        if key == Qt.Key_Down:
            self.shift_curve_offset(var_name, -1.0)
            return True
        return False

    def _hide_selected_hover_point(self):
        self.selected_hover_point = None
        if hasattr(self, "selected_hover_marker"):
            self.selected_hover_marker.setVisible(False)
        if hasattr(self, "selected_hover_vline"):
            self.selected_hover_vline.setVisible(False)
        if hasattr(self, "selected_hover_hline"):
            self.selected_hover_hline.setVisible(False)
        self.selected_coord_value.setText("")
        self.selected_coord_value.setStyleSheet("")

    def _nearest_selected_point(self, x_value):
        var_name = self.selected_var_name
        curve = self.curves.get(var_name)
        if curve is None:
            return None

        if not self._is_derived_curve(var_name):
            phase_ms, scale, offset = self._curve_transform_signature(var_name)
            sample = self.data_model.get_nearest_sample(
                var_name,
                float(x_value) - phase_ms,
                align_history=self._history_alignment_enabled(),
            )
            if sample is not None:
                timestamp, value = sample
                return (
                    timestamp + phase_ms,
                    value * scale + offset,
                )

        xs, ys = self._curve_view_data.get(var_name, (None, None))
        if xs is None or ys is None:
            xs = curve.xData
            ys = curve.yData
        if xs is None or ys is None:
            return None
        xs = list(xs)
        ys = list(ys)
        count = min(len(xs), len(ys))
        if count == 0:
            return None

        idx = bisect_left(xs, x_value)
        candidates = []
        if 0 <= idx < count:
            candidates.append(idx)
        if 0 <= idx - 1 < count:
            candidates.append(idx - 1)
        if not candidates:
            return None

        best_idx = min(candidates, key=lambda i: abs(float(xs[i]) - float(x_value)))
        return float(xs[best_idx]), float(ys[best_idx])

    def _point_scene_distance_px(self, x_value, y_value, mouse_scene_pos):
        point_scene = self.view_box.mapViewToScene(QPointF(float(x_value), float(y_value)))
        dx = float(point_scene.x()) - float(mouse_scene_pos.x())
        dy = float(point_scene.y()) - float(mouse_scene_pos.y())
        return math.hypot(dx, dy)

    def _update_selected_coord_label(self, x_value, y_value):
        t_s = (float(x_value) - self.reception_start_time) / 1000.0
        self.selected_coord_value.setText(f"({t_s:.3f} s, {float(y_value):.3f})")
        self.selected_coord_value.setStyleSheet(f"color: {ERROR_HEX};")

    def _show_selected_hover_point(self, x_value, y_value):
        self.selected_hover_point = (x_value, y_value)
        self.selected_hover_marker.setData([x_value], [y_value])
        self.selected_hover_marker.setVisible(True)
        self.selected_hover_vline.setValue(x_value)
        self.selected_hover_hline.setValue(y_value)
        self.selected_hover_vline.setVisible(True)
        self.selected_hover_hline.setVisible(True)
        self._update_selected_coord_label(x_value, y_value)

    def _update_selected_hover_point(self, mouse_x=None, mouse_scene_pos=None):
        if not self.selected_curve_focus_active or not self.selected_var_name:
            self._hide_selected_hover_point()
            return
        curve = self.curves.get(self.selected_var_name)
        if curve is None or not curve.isVisible():
            self._hide_selected_hover_point()
            return

        if mouse_x is None and self.selected_hover_point is not None:
            mouse_x = self.selected_hover_point[0]
        if mouse_x is None:
            return

        point = self._nearest_selected_point(float(mouse_x))
        if point is None:
            self._hide_selected_hover_point()
            return

        x_value, y_value = point
        if mouse_scene_pos is not None:
            distance_px = self._point_scene_distance_px(x_value, y_value, mouse_scene_pos)
            if distance_px > self.hover_hit_px:
                self._hide_selected_hover_point()
                return

        self._show_selected_hover_point(x_value, y_value)

    def _handle_plot_mouse_press(self, event):
        if event.button() != Qt.LeftButton:
            return False
        self._plot_mouse_press_curve_selected = False
        QTimer.singleShot(0, self._deactivate_selected_curve_after_blank_click)
        return False

    def _deactivate_selected_curve_after_blank_click(self):
        if not self._plot_mouse_press_curve_selected:
            self._set_selected_curve_focus_active(False)

    def _handle_plot_mouse_move(self, event):
        if not self.selected_curve_focus_active or not self.selected_var_name:
            return False
        try:
            scene_pos = self.plot_widget.mapToScene(event.pos())
            view_pos = self.view_box.mapSceneToView(scene_pos)
        except Exception:
            return False
        self._update_selected_hover_point(mouse_x=float(view_pos.x()), mouse_scene_pos=scene_pos)
        return False

    def _visible_curve_y_bounds(self):
        y_min = None
        y_max = None
        for curve in self.curves.values():
            if curve is None or not curve.isVisible() or curve.yData is None:
                continue
            for value in curve.yData:
                try:
                    y = float(value)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(y):
                    continue
                y_min = y if y_min is None else min(y_min, y)
                y_max = y if y_max is None else max(y_max, y)
        if y_min is None or y_max is None:
            return None
        return y_min, y_max

    def _apply_auto_y_range(self):
        if not self.auto_y_enabled:
            return
        bounds = self._visible_curve_y_bounds()
        if bounds is None:
            return
        y_min, y_max = bounds
        if abs(y_max - y_min) < 1e-12:
            pad = max(abs(y_min) * 0.1, 1.0)
        else:
            pad = abs(y_max - y_min) * 0.05
        self.plot_widget.setYRange(y_min - pad, y_max + pad, padding=0)

    def eventFilter(self, obj, event):
        if obj in (self.plot_widget, self.plot_widget.viewport()):
            if event.type() == QEvent.Resize and hasattr(self, "viewport_refresh_timer"):
                self.viewport_refresh_timer.start(40)
            elif event.type() == QEvent.FocusIn:
                if self.selected_var_name:
                    self._set_selected_curve_focus_active(True)
            elif event.type() == QEvent.FocusOut:
                self._set_selected_curve_focus_active(False)
            elif event.type() == QEvent.Leave:
                self._hide_selected_hover_point()
            elif event.type() == QEvent.MouseButtonPress:
                self._handle_plot_mouse_press(event)
            elif event.type() == QEvent.MouseMove:
                self._handle_plot_mouse_move(event)
            elif event.type() == QEvent.KeyPress:
                if self._handle_curve_key_event(event):
                    return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        focus_widget = self.focusWidget()
        input_widgets = (QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox)
        if not isinstance(focus_widget, input_widgets) and self._handle_curve_key_event(event):
            return
        super().keyPressEvent(event)

    def update_plot(self):
        if self.plot_state == PlotState.IDLE or self.plot_state == PlotState.STOPPED:
            return

        if self.plot_state == PlotState.CLEARING:
            for var in self.signal_variables:
                self.curves[var].setData([], [])
            return

        # Pause freezes the time window; DataModel can still receive data.
        if self.plot_state == PlotState.STOPPING:
            self.refresh_all_curves(visible_only=True)
            return

        if self.plot_state == PlotState.RUNNING:
            # AutoX controls the viewport, not whether live curves are redrawn.
            # Keep processing changed revisions so samples that enter a fixed
            # viewport appear without requiring a manual pan or resize.
            for var in self.signal_variables:
                if not self.curves[var].isVisible():
                    continue  # 璺宠繃闅愯棌鏇茬嚎

                revision = self._curve_revision_signature(var)
                if self._curve_render_signatures.get(var) == revision:
                    continue

                ts_plot, vs_plot = self._curve_plot_data(var)
                if not ts_plot:
                    if self.curves[var].xData is not None and len(self.curves[var].xData) > 0:
                        self.curves[var].setData([], [])  # 鏈夋暟鎹?-> 鏃犳暟鎹墠闇€瑕佹竻闄?
                    if var == self.selected_var_name:
                        self._hide_selected_hover_point()
                    self._curve_render_signatures[var] = revision
                    continue

                self.curves[var].setData(ts_plot, vs_plot)
                self._curve_render_signatures[var] = revision
                if var == self.selected_var_name:
                    self._update_selected_hover_point()

            self._apply_auto_y_range()

    # plot window鏃堕棿鎴虫洿鏂?
    def update_cursor(self):
        self._refresh_timeline_bounds()
        self.timeline.tick()
        if not self.timeline.has_range:
            return
        relative_ms = self.timeline.playhead_ms - self.timeline.start_ms
        highlight_tick = [
            (self.timeline.playhead_ms, f"T = {int(relative_ms)} ms"),
            (self.timeline.playhead_ms - 1000.0, f"{int(relative_ms - 1000.0)} ms"),
        ]
        self.x_axis.setTicks([highlight_tick] if self.auto_scroll_enabled else None)

    def clear_data(self):
        """Clear all buffered data."""
        now = time.time() * 1000  # ms
        # CLEANING:
        self.plot_state = PlotState.CLEARING
        self.data_receiver.clear_clock_capture()
        self.data_model.clear()
        self.timeline.reset()
        self._timeline_data_revision = -1
        self._invalidate_curve_render_state()
        self.update_cursor()
        self.update_plot()

        # IDLE:
        self.plot_state = PlotState.IDLE
        for group in self.task_variable_groups.values():
            group.reset_latency()
        self.toggle_reception_btn.setText("Start Receive")
        set_semantic_state(self.toggle_reception_btn, "warning")

    def _connect_variable_control(self, ctrl):
        ctrl.selected.connect(self.select_curve)
        ctrl.visibility_changed.connect(self.set_curve_visibility)
        ctrl.color_changed.connect(self.set_curve_color)
        ctrl.transform_reset_requested.connect(self.reset_curve_transform)

    def _register_variable(
        self,
        var_name,
        checked,
        grid,
        columns,
        count_attr,
        create_control=True,
        display_name=None,
        unit="",
    ):
        if not var_name or var_name in self.curves:
            return False

        default_color = self.default_colors.get(var_name, self.get_default_color(var_name))
        color = self.colors.get(var_name, default_color)
        visible = self.curve_visibility.get(var_name, bool(checked))
        curve = self.plot_widget.plot(pen=pg.mkPen(color=color, width=2), name=var_name)
        curve.setClipToView(True)
        curve.setVisible(visible)
        self._connect_curve_click(curve, var_name)
        self.curves[var_name] = curve
        self.colors[var_name] = color
        self.default_colors[var_name] = default_color
        self.curve_visibility[var_name] = visible
        self._update_curve_pen(var_name)

        if create_control:
            ctrl = VariableControlItem(
                var_name,
                color,
                default_color,
                checked=visible,
                display_name=display_name,
                unit=unit,
            )
            self._connect_variable_control(ctrl)
            self.var_controls[var_name] = ctrl

            if grid is not None:
                idx = int(getattr(self, count_attr))
                row = idx // max(1, int(columns))
                col = idx % max(1, int(columns))
                grid.addWidget(ctrl, row, col)
                setattr(self, count_attr, idx + 1)

        self.signal_variables.append(var_name)
        return True

    def _register_static_variable(self, var_name, checked, grid, columns, count_attr, show_control=True):
        self._register_variable(
            var_name=var_name,
            checked=checked,
            grid=grid,
            columns=columns,
            count_attr=count_attr,
            create_control=show_control,
        )

    def _get_or_create_dataflow_export_section(self, section_name, category=None, order=0):
        section = (section_name or "Other").strip() or "Other"
        category = category or ("derived" if section == "Derived" else "dataflow")
        info = self.dataflow_export_sections.get(section)
        if info is not None:
            info["order"] = int(order)
            info["category"] = category
            set_section_kind(info["box"], category)
            return info

        category = category or ("derived" if section == "Derived" else "dataflow")
        box = QGroupBox(section)
        set_section_kind(box, category)
        grid = QGridLayout()
        grid.setContentsMargins(6, 6, 6, 6)
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(2)
        grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        box.setLayout(grid)
        info = {
            "box": box,
            "grid": grid,
            "items": [],
            "category": category,
            "order": int(order),
        }
        self.dataflow_export_sections[section] = info
        self.dataflow_export_section_order.append(section)
        self._relayout_dataflow_export_sections()
        return info

    def _get_or_create_task_export_section(self, desc):
        section = desc["section"]
        task_id = int(desc["task_id"])
        category = str(desc.get("category") or "unknown").lower()
        task_name = str(desc.get("owner") or f"Task{task_id}")
        latency_var_name = self.task_latency_vars.get(task_id, f"{task_name}.latency_us")
        info = self.dataflow_export_sections.get(section)
        if info is not None:
            info["order"] = int(desc.get("task_order", task_id))
            info["category"] = category
            set_section_kind(info["box"], category)
            info["box"].category = category
            info["box"].set_identity(task_name, latency_var_name)
            return info

        box = TaskVariableGroup(task_id, task_name, latency_var_name, category)
        box.latency_selected.connect(self.select_curve)
        info = {
            "box": box,
            "items": [],
            "category": category,
            "order": int(desc.get("task_order", task_id)),
            "task_id": task_id,
        }
        self.dataflow_export_sections[section] = info
        self.dataflow_export_section_order.append(section)
        self.task_variable_groups[task_id] = box
        self._relayout_dataflow_export_sections()
        return info

    @staticmethod
    def _detach_layout_items(layout):
        if layout is None:
            return
        while layout.count():
            layout.takeAt(0)

    def _relayout_dataflow_export_sections(self):
        if self.dataflow_export_grid is None:
            return
        category_order = {
            "derived": 0,
            "dataflow": 1,
            "business": 2,
            "device": 3,
            "system": 4,
            "function": 5,
            "unknown": 6,
        }

        def section_sort_key(section):
            info = self.dataflow_export_sections[section]
            category = info.get("category")
            if category in {"business", "device", "system", "function", "unknown"}:
                task_id = int(info.get("task_id", 0xFFFF))
                task_category, task_order = task_display_order(
                    task_id, category
                )
                return (category_order.get(category, 6), task_category, task_order, section)
            return (
                category_order.get(category, 1),
                int(info.get("order", 0)),
                0,
                section,
            )

        default_order = sorted(
            self.dataflow_export_sections,
            key=section_sort_key,
        )
        custom_order = [
            section for section in self._custom_section_order if section in self.dataflow_export_sections
        ]
        custom_order.extend(section for section in default_order if section not in custom_order)
        self.dataflow_export_section_order = custom_order

        widgets = {
            section: info["box"]
            for section, info in self.dataflow_export_sections.items()
            if info.get("box") is not None
        }
        self.dataflow_export_container.set_sections(self.dataflow_export_section_order, widgets)
        if self.dataflow_export_container is not None:
            self.dataflow_export_container.adjustSize()

    def _set_custom_section_order(self, order):
        known = [str(section) for section in order if section in self.dataflow_export_sections]
        self._custom_section_order = known
        if self._layout_settings is not None:
            self._layout_settings.setValue(self.SECTION_ORDER_SETTINGS_KEY, known)
            self._layout_settings.sync()
        self._relayout_dataflow_export_sections()

    def reset_section_layout(self):
        self._custom_section_order = []
        if self._layout_settings is not None:
            self._layout_settings.remove(self.SECTION_ORDER_SETTINGS_KEY)
            self._layout_settings.sync()
        self._relayout_dataflow_export_sections()

    def _relayout_dataflow_export_section_items(self, section_name):
        info = self.dataflow_export_sections.get(section_name)
        if not info:
            return
        if info.get("category") in {
            "business", "device", "system", "function", "unknown", "task"
        }:
            inputs = []
            outputs = []
            for var_name in info.get("items", []):
                desc = self.dynamic_signal_descriptors.get(var_name, {})
                if desc.get("descriptor_kind") != "task_port":
                    continue
                ctrl = self.var_controls.get(var_name)
                if ctrl is None:
                    continue
                target = inputs if int(desc.get("direction", 0)) == 0 else outputs
                target.append((int(desc.get("slot", 0)), ctrl))
            inputs.sort(key=lambda item: item[0])
            outputs.sort(key=lambda item: item[0])
            info["box"].set_port_controls(
                [control for _slot, control in inputs],
                [control for _slot, control in outputs],
            )
            if self.dataflow_export_container is not None:
                self.dataflow_export_container.adjustSize()
            return

        grid = info["grid"]
        self._detach_layout_items(grid)
        for idx, var_name in enumerate(info.get("items", [])):
            ctrl = self.var_controls.get(var_name)
            if ctrl is None:
                continue
            grid.addWidget(ctrl, idx, 0, alignment=Qt.AlignLeft)
        if self.dataflow_export_container is not None:
            self.dataflow_export_container.adjustSize()

    def _remove_empty_dataflow_export_section(self, section):
        info = self.dataflow_export_sections.get(section)
        if not info or info.get("items") or section == "Derived":
            return
        box = info.get("box")
        if box is not None:
            box.setParent(None)
            box.deleteLater()
        self.dataflow_export_sections.pop(section, None)
        if section in self.dataflow_export_section_order:
            self.dataflow_export_section_order.remove(section)
        if info.get("category") in {
            "business", "device", "system", "function", "unknown", "task"
        }:
            task_id = int(info.get("task_id", -1))
            self.task_variable_groups.pop(task_id, None)
            self.task_latency_vars.pop(task_id, None)

    def _remove_dynamic_raw_variable(self, var_name):
        ctrl = self.var_controls.pop(var_name, None)
        if ctrl is not None:
            ctrl.setParent(None)
            ctrl.deleteLater()

        curve = self.curves.pop(var_name, None)
        if curve is not None:
            self.plot_widget.removeItem(curve)

        if var_name in self.signal_variables:
            self.signal_variables.remove(var_name)
        if self.selected_var_name == var_name:
            self.selected_var_name = None
            self.selected_curve_focus_active = False
            self._hide_selected_hover_point()

        self.dynamic_signal_descriptors.pop(var_name, None)
        section = self.dynamic_signal_sections.pop(var_name, None)
        info = self.dataflow_export_sections.get(section)
        if info and var_name in info.get("items", []):
            info["items"].remove(var_name)
            self._relayout_dataflow_export_section_items(section)
            self._remove_empty_dataflow_export_section(section)

    def register_dataflow_export_descriptors(self, descriptors):
        normalized = []
        seen = set()
        for descriptor_order, desc in enumerate(descriptors):
            var_name = (desc.get("var_name") or desc.get("name") or "").strip()
            if not var_name or var_name in seen:
                continue
            seen.add(var_name)
            section = (desc.get("section") or "Other").strip() or "Other"
            normalized.append({
                **desc,
                "var_name": var_name,
                "section": section,
                "category": desc.get("category") or ("derived" if section == "Derived" else "dataflow"),
                "display_name": desc.get("display_name") or desc.get("name") or var_name,
                "group_order": int(desc.get("group_order", descriptor_order)),
            })

        dynamic_names = [
            desc["var_name"]
            for desc in normalized
            if (
                not self._is_derived_curve(desc["var_name"]) and
                desc["var_name"] not in self.static_variable_names
            )
        ]
        dynamic_name_set = set(dynamic_names)
        for var_name in list(self.dynamic_signal_variables):
            if var_name not in dynamic_name_set:
                self._remove_dynamic_raw_variable(var_name)

        for group in self.task_variable_groups.values():
            group.reset_latency()

        added = []
        changed_sections = set()
        for desc in normalized:
            var_name = desc["var_name"]
            if self._is_derived_curve(var_name) or var_name in self.static_variable_names:
                continue
            self.dynamic_signal_descriptors[var_name] = dict(desc)
            section = desc["section"]
            category = desc["category"]
            hidden_control = bool(desc.get("hidden_control", False))
            if desc.get("descriptor_kind") == "task_latency":
                self.task_latency_vars[int(desc["task_id"])] = var_name
            checked = False
            if var_name not in self.curves:
                if self._register_variable(
                    var_name=var_name,
                    checked=checked,
                    grid=None,
                    columns=1,
                    count_attr="dataflow_export_count",
                    create_control=not hidden_control,
                    display_name=desc["display_name"],
                    unit=desc.get("unit", ""),
                ):
                    added.append(var_name)
            elif hidden_control:
                ctrl = self.var_controls.pop(var_name, None)
                if ctrl is not None:
                    ctrl.setParent(None)
                    ctrl.deleteLater()
            elif var_name not in self.var_controls:
                color = self.colors.get(var_name, self.get_default_color(var_name))
                default_color = self.default_colors.get(var_name, color)
                visible = self.curve_visibility.get(var_name, self.curves[var_name].isVisible())
                ctrl = VariableControlItem(
                    var_name,
                    color,
                    default_color,
                    checked=visible,
                    display_name=desc["display_name"],
                    unit=desc.get("unit", ""),
                )
                self._connect_variable_control(ctrl)
                self.var_controls[var_name] = ctrl
            else:
                self.var_controls[var_name].set_display(desc["display_name"], desc.get("unit", ""))

            last_section = self.dynamic_signal_sections.get(var_name)
            if last_section and last_section != section:
                last_info = self.dataflow_export_sections.get(last_section)
                if last_info and var_name in last_info.get("items", []):
                    last_info["items"].remove(var_name)
                    changed_sections.add(last_section)
                    self._remove_empty_dataflow_export_section(last_section)
            self.dynamic_signal_sections[var_name] = section
            if category in {
                "business", "device", "system", "function", "unknown", "task"
            }:
                section_info = self._get_or_create_task_export_section(desc)
            else:
                section_info = self._get_or_create_dataflow_export_section(
                    section,
                    category=category,
                    order=desc.get("group_order", 0),
                )
            if var_name not in section_info["items"]:
                section_info["items"].append(var_name)
            changed_sections.add(section)

        self.dynamic_signal_variables = dynamic_names
        self.dataflow_export_count = len(dynamic_names)
        for section in changed_sections:
            self._relayout_dataflow_export_section_items(section)
        self._relayout_dataflow_export_sections()
        self._refresh_derived_health()
        self._sync_task_latency_selection()
        self._update_selected_controls()

        return added

    def register_dataflow_export_variables(self, names):
        descriptors = [{"var_name": name, "section": "Other"} for name in names]
        return self.register_dataflow_export_descriptors(descriptors)

    def set_curve_visibility(self, var_name, visible):
        if var_name in self.curves:
            self.curve_visibility[var_name] = bool(visible)
            self.curves[var_name].setVisible(visible)
            self._sync_variable_control_visibility(var_name, visible)
            if visible:
                self.refresh_curve(var_name)
            else:
                if var_name == self.selected_var_name:
                    self._hide_selected_hover_point()
                self._apply_auto_y_range()
            if var_name == self.selected_var_name:
                self._update_selected_controls()

    def set_curve_color(self, var_name, rgb):
        """Set the curve color for a variable."""
        if var_name in self.curves:
            self.colors[var_name] = rgb
            self._update_curve_pen(var_name)

            ctrl = self.var_controls.get(var_name)
            if ctrl is not None:
                ctrl.set_color(rgb)

            if var_name == self.selected_var_name:
                self._update_selected_controls()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout_dataflow_export_sections()
        for section in self.dataflow_export_section_order:
            self._relayout_dataflow_export_section_items(section)

    def open_buffer_viewer(self):
        from ui.buffer_viewer import BufferViewer
        host = self.nf_ip_input.text().strip()
        if not host:
            self.nf_ip_input.setFocus()
            return
        self.buffer_viewer = BufferViewer(host, self)
        self.buffer_btn.setEnabled(False)
        self.buffer_viewer.finished.connect(self._buffer_viewer_closed)
        self.buffer_viewer.show()

    def _buffer_viewer_closed(self):
        self.buffer_viewer = None
        self.buffer_btn.setEnabled(True)

    def closeEvent(self, event):
        if self.buffer_viewer is not None:
            self.buffer_viewer.close()
        self.snapshots.shutdown()
        sock = getattr(self.data_transporter, "udp_sock", None)
        if sock is not None:
            sock.close()
        if self.analysis_window:
            self.analysis_window.shutdown()
            self.analysis_window.hide()
        if self.flight_visualization_window:
            self.flight_visualization_window.close()
        try:
            self.data_receiver.disconnect_nfv3()
            self.data_receiver.stop()
        except Exception:
            pass
        event.accept()
