from PyQt6.QtCore import QThread, pyqtSignal
from lib.recordings import append_recording


class AppendWorker(QThread):
    """append_recording off the UI thread: re-detecting the whole recording
    takes seconds on a long one."""

    appended = pyqtSignal(str)   # the recording's srt
    failed = pyqtSignal(str)

    def __init__(self, wav_path, stretch_wav, label, parent=None):
        super().__init__(parent)
        self.wav_path = wav_path
        self.stretch_wav = stretch_wav
        self.label = label

    def run(self):
        try:
            self.appended.emit(append_recording(self.wav_path, self.stretch_wav, self.label))
        except Exception as exc:
            self.failed.emit(str(exc))
