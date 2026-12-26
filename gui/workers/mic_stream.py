"""The record screen's one open mic, shared by the level meter and every
stretch. A Bluetooth headset delivers nothing for 1.4-3 s after each open, so
opening per stretch meant that wait at every Record and Resume.
"""
import threading
import time
import numpy as np
import sounddevice as sd
from PyQt6.QtCore import QThread, pyqtSignal
from config.config import RATE, CHANNELS, RECORD_SECONDS, SLIDING_WINDOW_AMOUNT
from lib.audio_input import open_input_stream
from lib.stream_warmup import StreamWarmup

_determine_dBFS = None


def _detection_load():
    global _determine_dBFS
    import lib.stream_recorder  # noqa: F401
    from lib.signal_processing import determine_dBFS
    _determine_dBFS = determine_dBFS


def preload_detection():
    """Detection pulls in scipy, a second or more the first time, so never on
    the UI thread. The mic delivers without it, only levels wait."""
    threading.Thread(target=_detection_load, daemon=True).start()


class MicStream(QThread):
    failed = pyqtSignal(str)    # the mic would not open

    # Blocks arrive every 15 ms
    LOST_SECONDS = 1.0

    def __init__(self, device_index, parent=None):
        super().__init__(parent)
        self.device_index = device_index
        self._last_block_at = None
        self._peak = None
        self._queue = None      # the recording stretch's, while there is one
        self._stop_requested = False

    def run(self):
        warmup = StreamWarmup()

        def callback(indata, frames, time_info, status):
            if warmup.hold():
                return
            self._last_block_at = time.monotonic()
            queue = self._queue
            if queue is not None:
                queue.put(indata.tobytes())
            if _determine_dBFS is not None:
                level = _determine_dBFS(np.ascontiguousarray(indata).reshape(-1))
                self._peak = level if self._peak is None else max(self._peak, level)

        stream = None
        try:
            stream = open_input_stream(
                self.device_index, rate=RATE, channels=CHANNELS,
                record_seconds=RECORD_SECONDS, sliding_window_amount=SLIDING_WINDOW_AMOUNT,
                callback=callback)
            stream.start()
        except Exception as exc:
            if stream is not None:
                stream.close()
            # PortAudio's reason, without "Error opening InputStream: ". An
            # output-only device gives "Invalid number of channels"
            reason = str(exc.args[0] if exc.args else exc).split(": ")[-1]
            self.failed.emit(f"Couldn't open {self._name()} ({reason}).")
            return
        while not self._stop_requested:
            self.msleep(20)
        try:
            stream.close()
        except Exception:
            pass

    def _name(self):
        try:
            return sd.query_devices(self.device_index)["name"]
        except Exception:
            return f"mic {self.device_index}"

    def lost(self):
        """Never opened, or stopped delivering, e.g. unplugged. Not a mic that
        is still waking up."""
        if not self.isRunning():
            return True
        return (self._last_block_at is not None
                and time.monotonic() - self._last_block_at > self.LOST_SECONDS)

    def take_peak(self):
        """Loudest block since the last call in dBFS, None if there were none."""
        peak, self._peak = self._peak, None
        return peak

    def attach(self, queue):
        self._queue = queue

    def detach(self):
        self._queue = None

    def close(self):
        """Waits, since PortAudio can't rescan or shut down under a stream."""
        self._stop_requested = True
        self.wait()


class SharedStream:
    """A MicStream as the stream a StreamRecorder starts and stops. The mic
    stays open for the next stretch."""

    def __init__(self, mic, queue):
        self._mic = mic
        self._queue = queue

    def start(self):
        self._mic.attach(self._queue)

    def stop(self):
        self._mic.detach()

    def close(self):
        self._mic.detach()
