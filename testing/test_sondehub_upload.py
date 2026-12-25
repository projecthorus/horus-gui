"""Offline regression tests for the SondeHub controls."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
with patch.object(sys, "argv", [sys.argv[0]]):
    from horusgui import gui


class SondeHubUploadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = gui.QApplication.instance() or gui.QApplication([])

    def open_window(self, enabled, callsign):
        def restore(widgets):
            widgets["sondehubUploadSelector"].setChecked(enabled)
            widgets["userCallEntry"].setText(callsign)
            widgets["audioDeviceSelector"].addItem("UDP Audio (127.0.0.1:7355)")
            widgets["horusUploadSelector"].setChecked(False)

        self.uploader = Mock(side_effect=lambda **settings: Mock(**settings))
        self.dialog = Mock()
        # Avoid network, hardware and saved settings while exercising the real buttons.
        stubs = patch.multiple(
            gui, read_config=restore, save_config=Mock(), init_audio=Mock(),
            QThreadPool=Mock(), HorusLib=Mock(), MacIdleSleepAssertion=Mock(), QTimer=Mock(),
            TelemetryLogger=Mock(), SondehubAmateurUploader=self.uploader, QMessageBox=self.dialog,
        )
        stubs.start()
        self.addCleanup(stubs.stop)
        with patch.object(gui.logging.getLogger(), "addHandler"):
            self.window = gui.MainWindow()
        self.addCleanup(self.window.cleanup)
        self.window.widgets["startDecodeButton"].setEnabled(True)
        return self.window.widgets

    def test_start_with_uploads_enabled_requires_callsign(self):
        widgets = self.open_window(True, "N0CALL")
        self.dialog.warning.assert_not_called()
        widgets["startDecodeButton"].click()
        self.assertFalse(self.window.running)
        self.dialog.warning.assert_called_once()
        self.uploader.assert_not_called()

        widgets["userCallEntry"].setText("Horus test station")
        widgets["startDecodeButton"].click()
        self.assertTrue(self.window.running)
        self.assertEqual(self.window.sondehub_uploader.user_callsign, "Horus test station")

    def test_toggle_uploads_while_decoding(self):
        widgets = self.open_window(False, "Saved station")
        upload = widgets["sondehubUploadSelector"]
        reupload = widgets["habitatUploadPosition"]
        self.assertFalse(reupload.isEnabled())
        self.uploader.assert_not_called()

        widgets["userCallEntry"].setText("N0CALL")
        widgets["startDecodeButton"].click()
        self.assertTrue(self.window.running)
        self.dialog.warning.assert_not_called()
        upload.click()
        self.assertFalse(upload.isChecked())
        self.dialog.warning.assert_called_once()
        self.uploader.assert_not_called()

        widgets["userCallEntry"].setText("Horus test station")
        upload.click()
        worker = self.window.sondehub_uploader
        self.assertEqual(worker.user_callsign, "Horus test station")
        self.assertTrue(reupload.isEnabled())
        widgets["userAntennaEntry"].setText("Vertical")
        reupload.click()
        self.assertIs(self.window.sondehub_uploader, worker)
        self.assertEqual(worker.user_antenna, "Vertical")

        widgets["snrPlotSNR"] = [10.0]
        frame = SimpleNamespace(data="$$HORUS,6,06:43:16,0.000000,0.000000,0,0,0,1801,20*1DA2", crc_pass=True)
        self.window.handle_new_packet((frame, False, None))
        worker.add.assert_called_once()
        upload.click()
        self.assertFalse(reupload.isEnabled())
        worker.close.assert_called_once()
        widgets["latestPacketCallsignValue"].clear()
        self.window.handle_new_packet((frame, False, None))
        self.assertEqual(widgets["latestPacketCallsignValue"].text(), "HORUS")
        worker.add.assert_called_once()
        self.assertTrue(self.window.running)

        upload.click()
        self.assertIsNot(worker, self.window.sondehub_uploader)
        self.window.sondehub_uploader.add.assert_not_called()
