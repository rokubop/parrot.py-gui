import os
import time
from queue import Queue
import sounddevice as sd
from PyQt6.QtCore import QThread, pyqtSignal
from config.config import (
    RATE, CHANNELS, RECORD_SECONDS, SLIDING_WINDOW_AMOUNT, MS_PER_FRAME,
    CURRENT_DETECTION_STRATEGY
)
from lib.audio_input import open_input_stream
from lib.recordings import create_recording_paths, delete_wav
from lib.typing import DetectionLabel, DetectionState
from lib.stream_recorder import StreamRecorder
from lib.stream_warmup import StreamWarmup

# Cut from the end of every stretch: the key or mouse click that stopped it
STOP_CLICK_SECONDS = 0.25


class AudioWorker(QThread):
    """Records one stretch of `label` from mic `mic_index`, as the CLI does: a
    wav and its srt, written by StreamRecorder when it stops."""

    frame_recorded = pyqtSignal(bytes, bool)    # raw frame, detected as sound
    frame_level = pyqtSignal(float)             # that frame's dBFS
    status_updated = pyqtSignal(object)         # DetectionState
    # Past the mic's warm-up: what it delivers from here is kept. Seconds
    # late on a Bluetooth headset, see lib/stream_warmup.py
    stream_ready = pyqtSignal()
    recording_finished = pyqtSignal(str, str)   # wav_path, srt_path
    failed = pyqtSignal(str)                    # the mic would not open

    def __init__(self, label, mic_index, previous_detected_ms=0, parent=None):
        super().__init__(parent)
        self.label = label
        self.mic_index = mic_index
        self.previous_detected_ms = previous_detected_ms
        self.wav_path = ""
        self._stop_requested = False

    def _free_recording_paths(self):
        """A Resume within a second of the last stretch would get its name"""
        seconds = int(time.time())
        while True:
            wav_path, srt_path = create_recording_paths(self.label, self.mic_index, str(seconds))
            if not os.path.exists(wav_path):
                return wav_path, srt_path
            seconds += 1

    def run(self):
        try:
            wav_path, srt_path = self._free_recording_paths()
        except OSError as exc:
            self.failed.emit(f"Couldn't create the recording ({exc.strerror or exc}).")
            return
        labels = [DetectionLabel(self.label, 0, self.previous_detected_ms, "", 0, 0, 0, 0, 0)]
        detection_state = DetectionState(
            CURRENT_DETECTION_STRATEGY, "recording", MS_PER_FRAME, 0, True,
            0, 0, 0, 0, labels, None, [])

        audio_queue = Queue()
        try:
            mic_name = sd.query_devices(self.mic_index).get("name", "")
        except Exception:
            mic_name = ""
        try:
            stream = open_input_stream(
                self.mic_index, rate=RATE, channels=CHANNELS,
                record_seconds=RECORD_SECONDS, sliding_window_amount=SLIDING_WINDOW_AMOUNT,
                callback=lambda indata, frames, time_info, status: audio_queue.put(indata.tobytes()))
        except Exception as exc:
            # PortAudio's reason, without "Error opening InputStream: ". An
            # output-only device gives "Invalid number of channels"
            reason = str(exc.args[0] if exc.args else exc).split(": ")[-1]
            self.failed.emit(f"Couldn't open {mic_name or f'mic {self.mic_index}'} ({reason}).")
            return
        try:
            recorder = StreamRecorder(stream, wav_path, srt_path, detection_state)
            stream.start()
        except Exception as exc:
            # Opened but won't run, e.g. unplugged in between
            stream.close()
            try:
                delete_wav(wav_path)
            except OSError:
                pass
            self.failed.emit(f"Couldn't start {mic_name or f'mic {self.mic_index}'} ({exc}).")
            return
        self.wav_path = wav_path
        warmup = StreamWarmup()
        try:
            ready = False
            while not self._stop_requested:
                while not audio_queue.empty() and not self._stop_requested:
                    frame = audio_queue.get()
                    if warmup.hold():
                        continue
                    if not ready:
                        ready = True
                        self.stream_ready.emit()
                    recorder.add_audio_frame(frame)
                    frames = recorder.detection_frames
                    self.frame_recorded.emit(frame, bool(frames and frames[-1].positive))
                    # The first frame has no window behind it
                    if len(frames) > 1:
                        self.frame_level.emit(float(frames[-1].dBFS))
                    self.status_updated.emit(recorder.get_detection_state())
                time.sleep(0.001)
        except Exception as exc:
            # e.g. disk full on a write. Raising out of run() aborts the app
            print(f"AudioWorker: recording {wav_path} stopped: {exc}")
        finally:
            try:
                # Else stop() drops 0-14 unwritten frames: an end that varies by
                # up to 210 ms
                recorder.persist_total_wav_file()
                recorder.clear(STOP_CLICK_SECONDS)
                recorder.stop()
            except Exception as exc:
                # The view waits on recording_finished. Without an srt the
                # card says not segmented
                print(f"AudioWorker: saving {wav_path} failed: {exc}")
            try:
                stream.close()
            except Exception:
                pass
            if not os.path.exists(wav_path):
                # Nothing recorded: the recorder drops the wav but still writes
                # its srt and thresholds, which would be orphans
                try:
                    delete_wav(wav_path)
                except OSError:
                    pass
            self.recording_finished.emit(wav_path, srt_path)

    def request_stop(self):
        self._stop_requested = True
