import os
import time
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import numpy as np
from PyQt5.QtWidgets import QApplication

from offline_analysis.core import Channel,Recording,inspect_recording,task_intervals,align_residual,noise_features
from ui.analysis_window import AnalysisWindow


class AnalysisWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        t=np.arange(200)*.01
        self.recording=Recording('synthetic',{
            'trigger':Channel('trigger',t,np.ones(200)),
            'Task.latency_us':Channel('Task.latency_us',t+.002,np.full(200,1000.)),
            'gyro_x.measured':Channel('gyro_x.measured',t,np.sin(2*np.pi*5*t)+.1,unit='rad/s'),
            'gyro_x.joint':Channel('gyro_x.joint',t,np.sin(2*np.pi*5*t),unit='rad/s'),
            'gyro_x.bias':Channel('gyro_x.bias',t,np.zeros(200),unit='rad/s'),
        })
        self.window=AnalysisWindow();self.window.add_recording(self.recording)

    def tearDown(self):
        self.window.shutdown();self.window.hide();self.window.deleteLater();self.app.processEvents()

    def wait_job(self):
        deadline=time.time()+10
        while self.window._busy and time.time()<deadline:
            self.app.processEvents();time.sleep(.01)
        self.assertFalse(self.window._busy,'background worker did not finish')

    def test_pages_and_async_quality_selection(self):
        self.assertEqual(self.window.tabs.count(),5)
        self.window.run_quality();self.wait_job()
        self.assertEqual(self.window.quality_table.rowCount(),5)
        self.assertTrue(self.window.quality_results)
        self.assertEqual(self.window.quality_table.currentRow(),0)
        self.window.channel_search.setText('gyro_x.measured')
        row=self.window.quality_table.currentRow()
        self.assertEqual(self.window.quality_table.item(row,0).text(),'gyro_x.measured')
        self.assertIn('gyro_x.measured',self.window.quality_detail.text())
        self.window.channel_search.setText('no-such-channel')
        self.assertEqual(self.window.quality_table.currentRow(),-1)
        self.assertIn('没有匹配',self.window.quality_detail.text())
        self.window.channel_search.clear()
        self.assertEqual(self.window.quality_table.currentRow(),0)

    def test_timing_bars_and_navigation(self):
        self.window.trigger_box.setCurrentText('trigger')
        self.window.run_timing();self.wait_job()
        self.assertEqual(len(self.window.timing_result['intervals']),200)
        self.window.cycle_spin.setValue(100);self.app.processEvents()
        self.assertIn('1.000000000',self.window.timing_hover.text())
        items=[i for i in self.window.timing_plot.items() if hasattr(i,'toolTip') and 'Trigger:' in i.toolTip()]
        self.assertTrue(items)
        self.assertIn('执行时长',items[0].toolTip())

    def test_servo_fit_export_and_source_clear(self):
        t=np.arange(200)*.01
        name='PwmServoTask.output.left_deg'
        self.window.add_recording(Recording('servo',{name:Channel(name,t,10*np.sin(t),unit='deg')}))
        self.assertEqual(self.window.servo_channel.currentText(),name)
        self.window.run_servo();self.wait_job()
        self.assertIsNotNone(self.window.servo_result)
        self.assertTrue(self.window.export_button.isEnabled())
        self.assertIn(name,self.window.servo_summary.text())
        with tempfile.TemporaryDirectory() as folder:
            with patch('ui.analysis_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.window.export();self.wait_job()
            out=next(Path(folder).glob('analysis_*'))
            for file in ['servo_fit.csv','servo_native.csv','servo_splines.npz','servo_angle.png']:
                self.assertTrue((out/file).is_file(),file)
        self.window._clear_current_recording()
        self.assertIsNone(self.window.servo_result)
        self.assertFalse(self.window.export_button.isEnabled())
        self.assertFalse(self.window.servo_plots[0].listDataItems())

    def test_dynamics_runs_with_both_fits_compares_and_exports(self):
        from tests.test_dynamics import write_model
        t=np.arange(200)*.01
        left='PwmServoTask.output.left_deg';right='PwmServoTask.output.right_deg'
        self.window.add_recording(Recording('paired servo',{
            left:Channel(left,t,10*np.sin(t),unit='deg'),right:Channel(right,t,8*np.cos(t),unit='deg'),
            'measured_roll':Channel('measured_roll',t,np.zeros(len(t)),unit='deg')}))
        page=self.window.dynamics_page
        self.assertEqual(page.left.currentText(),left);self.assertEqual(page.right.currentText(),right)
        page.duration.setValue(.1)
        errors=[];self.window._failed=errors.append
        with tempfile.TemporaryDirectory() as folder:
            page.model_path.setText(str(write_model(folder)));page.run();self.wait_job()
            self.assertFalse(errors,errors);self.assertIsNotNone(page.result)
            self.assertEqual(set(f['channel'] for f in page.result['servo_fits'].values()),{left,right})
            self.assertEqual(page.result['states'].shape,(11,13))
            page.reference.setCurrentIndex(page.reference.findData('measured_roll'));page.add_comparison()
            self.assertEqual(len(page.result['comparisons']),1)
            self.assertEqual(len(page.plots[0].listDataItems()),2)
            with patch('ui.analysis_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.window.export();self.wait_job()
            out=next(Path(folder).glob('analysis_*'))
            self.assertTrue((out/'dynamics.csv').is_file());self.assertTrue((out/'dynamics_attitude_deg_0.png').is_file())
        self.window._clear_current_recording()
        self.assertIsNone(page.result)
        self.assertFalse(page.plots[0].listDataItems())

    def test_dynamics_live_refresh_keeps_servo_bindings_and_drops_old_fits(self):
        state,current=self.follow()
        page=self.window.dynamics_page
        page.left.setCurrentText('gyro_x.measured');page.right.setCurrentText('gyro_x.joint')
        self.window.servo_result={'channel':'stale'}
        state['revision']=2
        self.window._capture_main_source()
        self.assertEqual(page.left.currentText(),'gyro_x.measured')
        self.assertEqual(page.right.currentText(),'gyro_x.joint')
        self.assertIsNone(self.window.servo_result)

    def test_paired_binding_and_async_noise(self):
        self.window.measured_box.setCurrentText('gyro_x.measured')
        self.assertEqual(self.window.reference_box.currentText(),'gyro_x.joint')
        self.assertEqual(self.window.bias_box.currentText(),'gyro_x.bias')
        self.window.run_noise();self.wait_job()
        self.assertAlmostEqual(self.window.noise_result['features']['summary']['mean'],.1)
        self.assertEqual(self.window.stats_table.rowCount(),1)

    def test_model_overlay_and_switching_dataset_clear_stale_results(self):
        self.window.measured_box.setCurrentText('gyro_x.measured');self.window.model_box.setCurrentIndex(1)
        self.window.run_noise();self.wait_job()
        self.assertEqual(self.window.stats_table.rowCount(),2)
        self.window.model_sigma.setValue(.2)
        self.assertEqual(self.window.noise_button.text(),'更新分析')
        self.assertIn('上次结果',self.window.noise_context.text())
        self.window.add_recording(Recording('other',{'x':Channel('x',[0,1],[1,2])}))
        self.assertIsNone(self.window.noise_result)
        self.assertEqual(self.window.stats_table.rowCount(),0)

    def test_export_writes_png_and_numeric_manifest(self):
        self.window.measured_box.setCurrentText('gyro_x.measured');self.window.run_noise();self.wait_job()
        with tempfile.TemporaryDirectory() as folder:
            with patch('ui.analysis_window.QFileDialog.getExistingDirectory',return_value=folder):
                self.window.export();self.wait_job()
            runs=list(Path(folder).glob('analysis_*'))
            self.assertEqual(len(runs),1)
            for name in ['manifest.json','noise.json','residual.csv','distribution.png','source_snapshot.npz']:
                self.assertTrue((runs[0]/name).is_file(),name)

    def test_cancel_discards_pending_result(self):
        self.window._run(lambda:(time.sleep(.05),123)[1],lambda value:self.fail('cancelled job delivered'),'test')
        self.window._cancel_job();self.wait_job()
        self.assertIn('取消',self.window.status.text())

    def follow(self):
        state=dict(key=('live','test',0),revision=1,label='实时数据：test',kind='live',has_data=True)
        current=[self.recording]
        self.window.follow_main_source(lambda:current[0],lambda:dict(state))
        return state,current

    def test_follow_mode_has_no_independent_data_selector(self):
        state,_=self.follow()
        self.assertTrue(self.window.load_button.isHidden())
        self.assertTrue(self.window.dataset_box.isHidden())
        self.assertTrue(self.window.snapshot_button.isHidden())
        self.assertFalse(self.window.main_source_title.isHidden())
        self.assertEqual(self.window.recording,self.recording)
        self.assertEqual(self.window.main_source_title.text(),state['label'])

    def test_live_analysis_uses_latest_buffer_and_preserves_bindings(self):
        state,current=self.follow()
        self.window.measured_box.setCurrentText('gyro_x.measured');self.window.model_box.setCurrentIndex(1)
        self.window.run_noise();self.wait_job()
        self.assertEqual(self.window.noise_result['features']['summary']['n'],200)
        updated={}
        for name,channel in self.recording.channels.items():
            t=np.r_[channel.time,channel.time[-1]+.01]
            v=np.r_[channel.values,channel.values[-1]]
            updated[name]=Channel(name,t,v,unit=channel.unit)
        current[0]=Recording('newest',updated);state['revision']=2
        self.window._poll_source()
        self.assertIn('新数据',self.window.source_label.text())
        self.window.run_noise();self.wait_job()
        self.assertEqual(self.window.noise_result['features']['summary']['n'],201)
        self.assertEqual(self.window.measured_box.currentText(),'gyro_x.measured')
        self.assertEqual(self.window.reference_box.currentText(),'gyro_x.joint')
        self.assertEqual(self.window.model_box.currentIndex(),1)
        self.assertEqual(len(self.window.recordings),1)

    def test_source_switch_clears_results_and_rejects_old_worker(self):
        state,current=self.follow()
        self.window.run_quality();self.wait_job();self.assertIsNotNone(self.window.quality_results)
        delivered=[]
        self.window._run(lambda:(time.sleep(.1),123)[1],delivered.append,'old recording calculation')
        state.update(key=('replay','next',1),revision=3,label='录制：next',kind='replay')
        current[0]=Recording('next',{'new':Channel('new',[0,.01],[1,2])})
        self.window._poll_source()
        self.assertIsNone(self.window.quality_results)
        self.wait_job();self.app.processEvents()
        self.assertEqual(delivered,[])
        self.assertEqual(self.window.recording.label,'next')
        self.assertEqual(self.window.measured_box.currentText(),'new')

    def test_clear_main_buffer_cannot_reuse_old_recording(self):
        state,current=self.follow()
        self.window.run_quality();self.wait_job()
        state.update(key=('live','test',1),revision=4,has_data=False);current[0]=None
        self.window._poll_source()
        self.assertIsNone(self.window.recording)
        self.assertIsNone(self.window.quality_results)
        self.assertFalse(self.window.quality_button.isEnabled())
        self.assertEqual(self.window.quality_table.rowCount(),0)
        self.assertIn('暂无数据',self.window.source_label.text())

    def test_first_live_samples_arrive_without_manual_refresh(self):
        state,current=self.follow();state.update(key=('live','other',2),revision=5,has_data=False);current[0]=None
        self.window._poll_source();self.assertIsNone(self.window.recording)
        current[0]=self.recording;state.update(revision=6,has_data=True)
        self.window._poll_source()
        self.assertEqual(self.window.recording,self.recording)
        self.assertTrue(self.window.quality_button.isEnabled())


if __name__=='__main__':unittest.main()
