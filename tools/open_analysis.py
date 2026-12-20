#!/usr/bin/env python3
"""Open offline Analysis without starting the live receiver UI."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication
from offline_analysis.core import load_recording
from ui.analysis_window import AnalysisWindow
from ui.theme import apply_dark_theme


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv',type=Path,help='Optional NFMonitorCSV to open')
    args=parser.parse_args()
    app=QApplication(sys.argv[:1]);apply_dark_theme(app)
    window=AnalysisWindow()
    # A standalone close must exit; the embedded window instead hides itself.
    window.closeEvent=lambda event:event.accept()
    app.aboutToQuit.connect(window.shutdown)
    window.snapshot_button.hide()
    window.show()
    if args.csv:
        QTimer.singleShot(0,lambda:window._run(lambda:load_recording(args.csv),window.add_recording,'读取离线录制…'))
    return app.exec_()


if __name__=='__main__':sys.exit(main())
