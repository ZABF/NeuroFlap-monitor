"""Qt bridge for whole-recording functions in the Derived editor."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton,
)

from derived.servo import ServoFits
from derived.curves import SERVO, VQF, calculate, request_for, requests_in


def add_offline_functions(layout, edit, variables, selected, raw_names):
    """Insert explicit channel bindings so they survive refresh and can be edited."""
    row = QHBoxLayout()
    row.addWidget(QLabel("Offline"))
    output = QComboBox()
    for name in (*VQF, *SERVO):
        output.addItem(name + "()", name)
    output.setToolTip("VQF uses gyro XYZ, acc XYZ and optional mag XYZ. "
                      "Servo uses one measured angle. Edit the inserted channel names as needed.")
    row.addWidget(output)
    mode = QComboBox()
    mode.addItems(["6D", "9D"])
    row.addWidget(mode)
    insert = QPushButton("Insert function")
    row.addWidget(insert)
    note = QLabel("Whole snapshot · raw inputs · uses future samples")
    row.addWidget(note)
    row.addStretch()
    layout.addLayout(row)

    def update():
        mode.setVisible(output.currentData() in VQF)

    def add():
        fn = output.currentData()
        if fn in SERVO:
            raw = variables.currentText()
            names = [raw]
        else:
            groups = ("gyro", "acc", "mag") if mode.currentIndex() else ("gyro", "acc")
            names = []
            for group in groups:
                for axis in "xyz":
                    suffix = group + "_" + axis
                    candidates = [n for n in raw_names if n.lower().split(".")[-1] == suffix]
                    names.append(min(candidates, key=lambda n: (not n.startswith("SensorTask.output."), n),
                                     default=suffix))
        expr = fn + "(" + ", ".join(f"[{name}]" for name in names) + ")"
        if edit.text().strip() == selected:
            edit.selectAll()
        edit.insert(expr)
        edit.setFocus()

    output.currentIndexChanged.connect(update)
    insert.clicked.connect(add)
    update()


class DerivedSnapshots(QObject):
    """Keep expensive work off the repaint path. A job owns a frozen set of axes."""
    completed = pyqtSignal(object, object)

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Derived")
        self.completed.connect(self._finish, Qt.QueuedConnection)
        self.button = QPushButton("Snapshot", owner)
        self.menu = QMenu(self.button)
        self.button.setMenu(self.menu)
        self.menu.aboutToShow.connect(self._populate_menu)
        self.button.hide()
        self.pending = {}
        self.results = {}
        self.errors = {}
        self.requests = set()
        self.epoch = None
        self.revision = 0
        self.closed = False
        self.fits = ServoFits()

    def _populate_menu(self):
        self.menu.clear()
        self.menu.addAction("Refresh offline curves", self.refresh)
        for req, error in self.errors.items():
            self.menu.addAction(f"{req.label} — {error}").setEnabled(False)
        if self.results:
            self.menu.addSeparator()
        for req in self.results:
            name = req.label + " · " + str(req.parameters)
            self.menu.addAction(f"Export {name}…", partial(self._export, req))

    def _export(self, req):
        result = self.results.get(req)
        if result is None:
            return
        filename, _ = QFileDialog.getSaveFileName(self.owner, "Export derived snapshot", "derived.csv", "CSV (*.csv)")
        if filename:
            try:
                result.export(filename)
            except OSError as error:
                QMessageBox.warning(self.owner, "Derived", str(error))

    def _status(self):
        self.button.setVisible(bool(self.requests))
        self.button.setText("Computing…" if self.pending else "Snapshot !" if self.errors else "Snapshot")
        self.button.setToolTip("\n".join(self.errors.values()) or
                               "Offline results use future samples. Refresh to include new live samples.")

    def sync(self):
        active = {req for s in self.owner.curve_specs.values() if s.get("kind") == "expr"
                  for req in requests_in(s.get("ast"))}
        for req in self.requests - active:
            future = self.pending.pop(req, None)
            if future:
                future.cancel()
            self.results.pop(req, None)
            self.errors.pop(req, None)
        self.requests = active
        self._status()

    def reset(self):
        for job in self.pending.values():
            job.cancel()
        self.pending.clear()
        self.results.clear()
        self.errors.clear()
        self.menu.clear()
        self.epoch = self.owner.data_model.epoch
        self.revision += 1
        self._status()

    def new_source(self):
        self.reset()
        self.fits = ServoFits()

    def refresh(self):
        self.reset()
        for req in self.requests:
            self._start(req)
        self._redraw()

    def _redraw(self):
        self.owner._unwrap_cache.clear()
        self.owner._invalidate_curve_render_state()
        self.owner.refresh_all_curves(visible_only=True)

    def value(self, node, start, end):
        if self.closed:
            return [], []
        if self.owner.data_model.epoch != self.epoch:
            self.new_source()
        req = request_for(node)
        if req in self.results:
            return self.results[req].between(node[1].lower(), start, end)
        if req not in self.pending and req not in self.errors:
            self._start(req)
        return [], []

    def _start(self, req):
        if not all(name in self.owner.data_model.vars for name in req.names):
            return
        snapshot = self.owner._analysis_recording(req.names)
        if snapshot is None or len(snapshot.channels) != len(req.names):
            return
        job = self.executor.submit(calculate, req, snapshot, self.fits)
        self.pending[req] = job
        job.add_done_callback(lambda done: self.completed.emit(req, done))
        self._status()

    def _finish(self, req, job):
        if self.closed or self.pending.get(req) is not job or self.owner.data_model.epoch != self.epoch:
            return
        self.pending.pop(req)
        try:
            self.results[req] = job.result()
        except Exception as error:
            self.errors[req] = str(error)
        self.revision += 1
        self._status()
        self._redraw()

    def shutdown(self):
        self.closed = True
        self.reset()
        self.executor.shutdown(wait=True)
