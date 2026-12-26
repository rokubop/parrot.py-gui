import os
import time
import numpy as np
from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget, QWIDGETSIZE_MAX
)
from config.config import MS_PER_FRAME
from gui import components, icons, keys, theme
from gui.formatters import duration_text
from gui.services import audio_devices, library_ops
from gui.widgets.audio_graph import GRAPH_DISPLAY_SPECTROGRAM, GRAPH_DISPLAY_WAVEFORM
from gui.widgets.audio_menu import DeviceCombo, RescanButton
from gui.widgets.confirm_dialog import confirm_destructive
from gui.widgets.level_meter import LevelMeter
from gui.widgets.recording_card import RecordingCard
from gui.widgets.view_options import ViewOptions
from gui.widgets.waveform import WaveformWidget
from gui.workers.append_worker import AppendWorker
from gui.workers.audio_worker import AudioWorker
from gui.workers.mic_stream import MicStream, preload_detection
from lib import recordings
from lib.print_status import get_quantity_rating, QUANTITIES
from lib.srt import get_label_ranges_in_srt
from lib.wav import read_wav, wav_duration, UnreadableWav, INT16_FULL_SCALE

# The recording's card, while paused
CARD_KEYS = (
    (keys.unmodified(Qt.Key.Key_Space),   RecordingCard.toggle_play),
    (keys.is_go_to_start,                 RecordingCard.go_to_start),
    (keys.unmodified(Qt.Key.Key_Left),    RecordingCard.seek_back),
    (keys.unmodified(Qt.Key.Key_Right),   RecordingCard.seek_forward),
    (keys.unmodified(Qt.Key.Key_Z),       RecordingCard.toggle_zoom),
    (keys.unmodified(Qt.Key.Key_Escape),  RecordingCard.deselect_or_go_to_start),
)
CARD_ACTIONS_THAT_REPEAT = (RecordingCard.seek_back, RecordingCard.seek_forward)

IDLE, RECORDING, REVIEW = "idle", "recording", "review"

# state -> (button, its fill, indicator, indicator colour, live trace colour).
# State colours, not text tiers, so literal. None is plain / dim text
STATES = {
    IDLE:      ("Record", "#c0463f", "● Ready",     None,      (90, 230, 150)),
    RECORDING: ("Pause",  None,      "● Recording", "#e0534f", (224, 83, 79)),
    # Red like Record: it records. Green is Finish
    REVIEW:    ("Resume", "#c0463f", "● Paused",    "#e0b020", (224, 176, 32)),
}


def _filled_button_style(fill):
    t = theme.colors()
    return (f"QPushButton {{ background-color: {fill}; color: #ffffff; font-weight: bold; "
            f"border: none; border-radius: {t['radius']}; padding: 6px 16px; }} "
            # Else the app-wide hover greys it out
            f"QPushButton:hover {{ background-color: {fill}; }} "
            f"QPushButton:focus {{ border: 2px solid {t['focus']}; padding: 4px 14px; }} "
            f"QPushButton:disabled {{ background-color: {t['disabled_bg']}; "
            f"color: {t['disabled_text']}; }}")


def _toward_next(quantity, percent):
    """The "40% → Good" line under a rating, nothing once it is Excellent."""
    names = list(QUANTITIES.values())
    if quantity == QUANTITIES["excellent"]:
        return ""
    return f"\n{round(percent)}% → {names[names.index(quantity) + 1]}"


class RecordingView(QWidget):
    """A new recording of a sound, recorded in stretches: Record, Pause to
    hear it, Resume to add more, Finish. A stretch is its own wav until it
    stops, then it is appended onto the recording. The recording is in the
    sound from its first stretch on, so leaving any time keeps it.

    ┌ header ──────────────────────────────────────────────────────────────┐
    │ back_btn  title                                         state_label  │
    ├ mic_row before recording, view_options while paused ─────────────────┤
    ├──────────────────────────────────────────────────────┬───────────────┤
    │ waveform while recording, recording_card while paused│ status_panel  │
    │                                                      │               │
    ├──────────────────────────────────────────────────────┴───────────────┤
    │ record_btn  start_over_btn                       hint     finish_btn │
    └──────────────────────────────────────────────────────────────────────┘
    """

    done = pyqtSignal(str)            # left the view, the sound recorded into
    keybindings_changed = pyqtSignal()

    # Status redraws at most this often. Frames arrive every 15 ms
    STATUS_REDRAW_SECONDS = 0.12

    # Most mics deliver in ~300 ms, too soon for words to be read, so the plot
    # is only veiled. A Bluetooth headset takes 1.4-3 s and gets the words.
    # Past MIC_SLOW_MS it is more likely off than slow: say so, keep waiting
    MIC_WORDS_MS = 700
    MIC_SLOW_MS = 5000

    METER_TICK_MS = 50
    METER_FALL_DB = 3.0     # per tick, so a pop stays long enough to see

    def __init__(self, app_state, parent=None):
        super().__init__(parent)
        self.app_state = app_state
        self.worker = None
        self._mic = None                # open while the view is
        self._mic_error = None
        self._append_worker = None
        self._label = None
        self._open = False              # between start_for and leaving
        self._recording_wav = None
        self._recording_card = None
        self._leave_when_saved = False
        self._saving = False            # a stretch is being written or appended
        self._state = IDLE
        self._stream_live = False
        self._recorded_seconds = 0.0
        self._detected_ms = 0
        self._sound_count = 0
        self._live_sound_count = 0
        self._was_detected = False
        self._meter_dbfs = None
        self._mic_wait_is_long = False
        self._graph_display = GRAPH_DISPLAY_WAVEFORM
        self._normalized = False
        self._regions_visible = True
        self._last_status_draw = 0.0

        self._mic_words_timer = QTimer(self)
        self._mic_words_timer.setSingleShot(True)
        self._mic_words_timer.timeout.connect(self._on_mic_words)
        self._mic_slow_timer = QTimer(self)
        self._mic_slow_timer.setSingleShot(True)
        self._mic_slow_timer.timeout.connect(self._on_mic_slow)
        self._meter_timer = QTimer(self)
        self._meter_timer.setInterval(self.METER_TICK_MS)
        self._meter_timer.timeout.connect(self._on_meter_tick)
        # A new Output, or a Rescan, stops the card's playback
        app_state.audio_devices_changed.connect(self._stop_playback)
        app_state.audio_devices_changed.connect(self._on_devices_changed)
        app_state.audio_rescan_starting.connect(self._mic_close)
        self._setup_ui()
        # Once shown, so the import doesn't slow the first paint
        QTimer.singleShot(0, preload_detection)

    def start_for(self, label):
        self._label = label
        self._open = True
        # Short, or a long name sets the window's minimum width
        short = label if len(label) <= 30 else label[:29] + "…"
        self.title.setText(f"Record:  {short}")
        self._reset()
        self._mic_open()
        self.record_btn.setFocus()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        back_btn = QPushButton("← Back to Sounds")
        back_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        back_btn.clicked.connect(self.finish)
        header.addWidget(back_btn)
        self.title = QLabel("")
        self.title.setStyleSheet(components.heading_style("title"))
        header.addWidget(self.title)
        header.addStretch()
        # Else Back reads as "and lose it"
        self.saved_label = QLabel("✓ Saved")
        self.saved_label.setStyleSheet(f"color: {theme.colors()['ok']};")
        self.saved_label.setToolTip("Back and Finish both keep the recording")
        header.addWidget(self.saved_label)
        header.addSpacing(12)
        self.state_label = QLabel("")
        header.addWidget(self.state_label)
        root.addLayout(header)
        root.addWidget(self._mic_row_build())
        self.view_options = ViewOptions()
        self.view_options.setAccessibleName("View options")
        self._add_view_options()
        root.addWidget(self.view_options, 0, Qt.AlignmentFlag.AlignRight)

        center = QHBoxLayout()
        left = QVBoxLayout()
        self.waveform = WaveformWidget()
        left.addWidget(self.waveform, 1)
        # Shown instead of the waveform while paused
        self.card_panel = QWidget()
        self.card_area = QVBoxLayout(self.card_panel)
        self.card_area.setContentsMargins(0, 0, 0, 0)
        left.addWidget(self.card_panel, 1)
        center.addLayout(left, 3)
        center.addWidget(self._status_panel_build(), 1)
        root.addLayout(center, 1)

        controls = QHBoxLayout()
        self.record_btn = QPushButton("")
        # Wide enough for every label, or Pause shoves Start over along
        self.record_btn.setMinimumWidth(150)
        self.record_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.record_btn.clicked.connect(self._on_record)
        controls.addWidget(self.record_btn)
        self.start_over_btn = QPushButton(icons.restart(), " Start over")
        self.start_over_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.start_over_btn.setToolTip("Delete this recording and record it again")
        self.start_over_btn.clicked.connect(self._on_start_over)
        controls.addWidget(self.start_over_btn)
        controls.addStretch()
        self.hint = QLabel("")
        self.hint.setStyleSheet(f"color: {theme.colors()['text_dim']};")
        controls.addWidget(self.hint)
        controls.addSpacing(16)
        self.finish_btn = QPushButton("Finish")
        self.finish_btn.setObjectName("primaryAction")
        self.finish_btn.setStyleSheet(components.primary_button_style())
        self.finish_btn.setIcon(icons.check(theme.colors()["accent_text"]))
        self.finish_btn.setMinimumWidth(130)
        self.finish_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.finish_btn.clicked.connect(self.finish)
        controls.addWidget(self.finish_btn)
        root.addLayout(controls)

    def _mic_row_build(self):
        """A wrong or muted mic shows here before the recording, not after."""
        self.mic_row = QWidget()
        grid = QGridLayout(self.mic_row)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        self.mic_combo = DeviceCombo(audio_devices.mic, "Microphone", self.app_state)
        # Else a long device name sets the window's minimum width
        self.mic_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.mic_combo.setMinimumContentsLength(44)
        self.rescan_btn = RescanButton(self.app_state)
        self.level_meter = LevelMeter()
        self.meter_value = QLabel("")
        level_caption = QLabel("Mic level")
        level_caption.setStyleSheet(f"color: {theme.colors()['text_dim']};")
        grid.addWidget(QLabel("Microphone"), 0, 0)
        grid.addWidget(self.mic_combo, 0, 1)
        grid.addWidget(self.rescan_btn, 0, 2, Qt.AlignmentFlag.AlignLeft)
        grid.addWidget(level_caption, 1, 0)
        grid.addWidget(self.level_meter, 1, 1)
        grid.addWidget(self.meter_value, 1, 2)
        grid.setColumnStretch(2, 1)
        return self.mic_row

    def _add_view_options(self):
        self.view_options.add_choice(
            [("Waveform", GRAPH_DISPLAY_WAVEFORM),
             ("Spectrogram", GRAPH_DISPLAY_SPECTROGRAM)],
            lambda: self._graph_display, self._set_graph_display)
        self.view_options.add_toggle(
            "Normalize", lambda: self._normalized, self._toggle_normalized,
            enabled=lambda: self._graph_display == GRAPH_DISPLAY_WAVEFORM)
        self.view_options.add_toggle(
            "Detection", lambda: self._regions_visible, self._toggle_regions_visible)

    def _set_graph_display(self, graph_display):
        self._graph_display = graph_display
        self._recording_card.set_graph_display(graph_display)

    def _toggle_normalized(self):
        self._normalized = not self._normalized
        self._recording_card.set_normalized(self._normalized)

    def _toggle_regions_visible(self):
        self._regions_visible = not self._regions_visible
        self._recording_card.set_regions_visible(self._regions_visible)

    def _status_panel_build(self):
        group = QGroupBox("Live status")
        form = QFormLayout(group)
        form.setSpacing(8)
        t = theme.colors()
        self.recorded_value = QLabel("")
        self.level_value = QLabel("")
        self.detected_value = QLabel("")
        self.sounds_value = QLabel("")
        self.quantity_value = QLabel("")
        for caption, value in (("Recorded", self.recorded_value),
                               ("Level", self.level_value),
                               ("Detected sound", self.detected_value),
                               ("Sounds", self.sounds_value),
                               ("Data quantity", self.quantity_value)):
            caption_label = QLabel(caption + ":")
            caption_label.setStyleSheet(f"color: {t['text_dim']};")
            value.setStyleSheet(f"color: {t['text_bright']}; font-weight: bold;")
            form.addRow(caption_label, value)
        group.setMaximumWidth(320)
        return group

    def _focus_record_before_hiding(self):
        """Before the focused control hides or is disabled: else Qt hands focus
        to the next widget, e.g. the Home tab, and Space leaves the view."""
        focus = self.window().focusWidget()
        if focus in (self.start_over_btn, self.finish_btn) or any(
                part.isAncestorOf(focus)
                for part in (self.card_panel, self.mic_row, self.view_options)):
            self.record_btn.setFocus()

    def _reset(self):
        self._focus_record_before_hiding()
        self._recording_card_drop()
        self._recording_wav = None
        self._mic_lock(False)
        self._leave_when_saved = False
        self._status_clear()
        self.waveform.clear_display()
        self._set_state(IDLE)
        self.hint.setText("")

    def _status_clear(self):
        self._recorded_seconds = 0.0
        self._detected_ms = 0
        self._sound_count = 0
        for value in (self.recorded_value, self.level_value, self.detected_value,
                      self.sounds_value, self.quantity_value):
            value.setText("-")

    def _mic_lock(self, locked):
        """Every stretch of a recording comes from one mic."""
        if audio_devices.mic_locked != locked:
            audio_devices.lock_mic(locked)
            self.app_state.audio_devices_changed.emit()

    def _mic_open(self):
        self._mic_close()
        self._mic_error = None
        if audio_devices.mic.index is None:
            self._level_show("No microphone")
            return
        self._level_show("Waiting for mic…")
        self._mic = MicStream(audio_devices.mic.index, self)
        self._mic.failed.connect(self._on_mic_failed)
        self._mic.start()
        self._meter_timer.start()

    def _mic_close(self):
        self._meter_timer.stop()
        self._meter_dbfs = None
        self.level_meter.set_level(None)
        if self._mic is not None:
            self._mic.close()
            self._mic.deleteLater()
            self._mic = None

    def _on_devices_changed(self):
        """Another mic picked, or a Rescan closed this one."""
        open_index = self._mic.device_index if self._mic is not None else None
        if self._open and self.worker is None and open_index != audio_devices.mic.index:
            self.hint.setText("")
            self._mic_open()

    def _on_mic_failed(self, message):
        """Record tries it again."""
        if self.sender() is not self._mic:
            # Queued before another mic was picked
            return
        self._meter_timer.stop()
        self._level_show("Not available")
        if self._recording_wav is not None:
            message += " Finish to pick another mic."
        self._mic_error = message
        if self.worker is None:
            self.hint.setText(message)
        else:
            self._pause()

    def _level_show(self, text):
        self.meter_value.setText(text)
        if self._state == RECORDING:
            self.level_value.setText(text)

    def _on_meter_tick(self):
        peak = self._mic.take_peak()
        if self._mic.lost():
            self._meter_dbfs = None
            self._level_show("Not available")
        elif peak is not None:
            fallen = peak if self._meter_dbfs is None else self._meter_dbfs - self.METER_FALL_DB
            self._meter_dbfs = max(peak, fallen)
            # A muted or digital-silent input reads as no level at all
            self._level_show("No signal, muted?" if self._meter_dbfs <= -100
                             else f"{round(self._meter_dbfs)} dBFS")
        self.level_meter.set_level(self._meter_dbfs)

    def _set_state(self, state):
        self._state = state
        recording = state == RECORDING
        waiting = recording and not self._stream_live
        has_recording = self._recording_wav is not None

        text, fill, indicator, colour, trace = STATES[state]
        icon = icons.pause() if recording else icons.record(colour="#ffffff")
        if waiting:
            indicator, colour = "● Starting…", None
            if self._mic_wait_is_long:
                # Nothing is kept yet, so Pause here would be a cancel
                text, icon, indicator = "Cancel", icons.stop(), "● Waiting for mic"
        self.record_btn.setText(" " + text)
        self.record_btn.setIcon(icon)
        self.record_btn.setStyleSheet(_filled_button_style(fill) if fill else "")
        self.state_label.setText(indicator)
        self.state_label.setStyleSheet(
            f"color: {colour or theme.colors()['text_dim']}; font-weight: bold;")
        self.waveform.set_trace_color(trace)
        # Leaving mid-recording would be a stop and an exit in one click
        self.finish_btn.setVisible(has_recording)
        self.finish_btn.setEnabled(not recording)
        self.finish_btn.setToolTip("Pause first" if recording
                                   else "The recording is already saved to the sound")
        self.saved_label.setVisible(state == REVIEW)
        self.mic_row.setVisible(state == IDLE)
        if state == IDLE:
            self.mic_combo.fill()
        self.view_options.setVisible(state == REVIEW)

        self.waveform.setVisible(state != REVIEW)
        self.card_panel.setVisible(state == REVIEW)
        self.start_over_btn.setVisible(has_recording)
        self.start_over_btn.setEnabled(state == REVIEW)
        self.keybindings_changed.emit()

    def _set_busy(self, busy, text=""):
        """Saving or appending a stretch. Buttons stay enabled, or focus would
        jump to Back: clicks are ignored instead, and Finish waits for it."""
        self._saving = busy
        if busy:
            self.hint.setText(text)

    def _busy(self):
        return self._saving

    def is_saving(self):
        return self.worker is not None or self._append_worker is not None

    def keybinding_hint(self):
        if self._state == RECORDING:
            return "Space  pause and review"
        if self._state == REVIEW:
            return (f"Space play  ·  ←→ seek  ·  {keys.go_to_start_key_name()} start"
                    "  ·  Z zoom  ·  Esc deselect/start")
        return ""

    def keyPressEvent(self, event):
        """Space and the card's keys. A focused button takes Space first."""
        if self._state == RECORDING and keys.unmodified(Qt.Key.Key_Space)(event):
            self._pause()
            return
        action = next((action for matches, action in CARD_KEYS if matches(event)), None)
        if self._state == REVIEW and self._recording_card is not None and action is not None:
            if not event.isAutoRepeat() or action in CARD_ACTIONS_THAT_REPEAT:
                action(self._recording_card)
            return
        super().keyPressEvent(event)

    def _on_record(self):
        if self._busy():
            return
        if self._state == RECORDING:
            self._pause()
        else:
            self._start_stretch()

    def _start_stretch(self):
        if audio_devices.mic.index is None:
            self.hint.setText("No microphone found. Plug one in, then Rescan in the Audio menu.")
            return
        self._mic_lock(True)
        self._focus_record_before_hiding()
        self._stop_playback()
        self._seed_waveform()
        self._live_sound_count = 0
        self._was_detected = False
        if self._mic is None or self._mic.lost():
            self._mic_open()
        self.worker = AudioWorker(self._label, self._mic,
                                  self.app_state.get_label_duration_ms(self._label), self)
        self.worker.frame_recorded.connect(self.waveform.append_live_data)
        self.worker.frame_recorded.connect(self._count_sound)
        self.worker.status_updated.connect(self._on_status)
        self.worker.stream_ready.connect(self._on_stream_ready)
        self.worker.recording_finished.connect(self._on_stretch_saved)
        self.worker.failed.connect(self._on_failed)
        self._stream_live = False
        self._mic_wait_is_long = False
        self._set_state(RECORDING)
        self.waveform.show_veil()
        self.hint.setText("")
        self._mic_words_timer.start(self.MIC_WORDS_MS)
        self._mic_slow_timer.start(self.MIC_SLOW_MS)
        self.worker.start()

    def _seed_waveform(self):
        """A resumed recording continues its trace rather than starting blank."""
        if self._recording_wav is None:
            self.waveform.clear_display()
            return
        try:
            samples, _rate = read_wav(self._recording_wav)
        except UnreadableWav:
            self.waveform.clear_display()
            return
        self.waveform.seed_live((samples * INT16_FULL_SCALE).astype(np.int16))

    def _on_stream_ready(self):
        if self._busy():
            # Queued before Pause
            return
        self._stop_wait_timers()
        self._stream_live = True
        self.waveform.clear_message()
        self._set_state(RECORDING)
        self.hint.setText("Recording… Space (or Pause) to stop and review.")

    def _on_mic_words(self):
        self._mic_wait_is_long = True
        self._set_state(RECORDING)
        self.waveform.show_message("Waiting for mic…")
        self.hint.setText("Waiting for mic…")

    def _on_mic_slow(self):
        self.waveform.show_message(
            "Still waiting for the mic\ncheck it is switched on and connected", STATES[RECORDING][3])

    def _stop_wait_timers(self):
        self._mic_words_timer.stop()
        self._mic_slow_timer.stop()

    def _pause(self):
        """The stretch saves on the worker's thread. _on_stretch_saved follows."""
        if self.worker is None or self._busy():
            return
        self._stop_wait_timers()
        self.waveform.clear_message()
        self._set_busy(True, "Saving…")
        self.worker.request_stop()

    def _on_stretch_saved(self, wav_path, _srt_path):
        self._worker_finish()
        if not os.path.isfile(wav_path):
            # Stopped before the mic delivered: the worker removed the empty files
            self._after_stretch(self._mic_error or "Nothing recorded.")
        elif self._recording_wav is None:
            self._recording_wav = wav_path
            self._after_stretch()
        else:
            self._set_busy(True, "Adding it to the recording…")
            self._append_worker = AppendWorker(self._recording_wav, wav_path, self._label, self)
            self._append_worker.appended.connect(self._on_appended)
            self._append_worker.failed.connect(self._on_append_failed)
            self._append_worker.start()

    def _on_appended(self, _srt_path):
        self._append_worker_finish()
        self._after_stretch()

    def _on_append_failed(self, message):
        self._append_worker_finish()
        QMessageBox.warning(self, "Couldn't add to the recording", message)
        self._after_stretch()

    def _on_failed(self, message):
        """Nothing was recorded."""
        self._worker_finish()
        self._stop_wait_timers()
        self.waveform.clear_message()
        self._after_stretch(message)

    def _after_stretch(self, message=None):
        self.app_state.recordings_changed.emit()
        self._set_busy(False)
        if self._leave_when_saved:
            self._leave()
            return
        if self._recording_wav is None:
            # Free to pick another mic
            self._mic_lock(False)
            self._status_clear()
            self._set_state(IDLE)
            self.hint.setText(message or "")
            return
        self._review()
        self.hint.setText(message or "Play to review, Resume to add more, Finish when done.")

    def _worker_finish(self):
        """Signals arrive as run() returns, so wait before dropping the thread."""
        if self.worker is not None:
            self.worker.wait()
            self.worker.deleteLater()
            self.worker = None

    def _append_worker_finish(self):
        self._append_worker.wait()
        self._append_worker.deleteLater()
        self._append_worker = None

    def _review(self):
        """The recording as Sounds shows it."""
        self._recording_card_drop()
        srt_path = next((r["srt_path"] for r in recordings.get_recordings(self._label)
                         if r["wav_path"] == self._recording_wav), None)
        name = os.path.splitext(os.path.basename(self._recording_wav))[0]
        self._recording_card = RecordingCard(name, self._label, self._recording_wav, srt_path)
        self._recording_card.set_graph_display(self._graph_display)
        self._recording_card.set_normalized(self._normalized)
        self._recording_card.set_regions_visible(self._regions_visible)
        # Start over deletes it here
        self._recording_card.menu_btn.setVisible(False)
        self._recording_card.playback_failed.connect(
            lambda message: QMessageBox.warning(self, "Playback", message))
        # Fills the view, as the live waveform did
        self._recording_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.card_area.addWidget(self._recording_card)
        self._recording_card.build_audio_graph()
        if self._recording_card.audio_graph is not None:
            self._recording_card.audio_graph.setMinimumHeight(RecordingCard.AUDIO_GRAPH_HEIGHT)
            self._recording_card.audio_graph.setMaximumHeight(QWIDGETSIZE_MAX)
        self._summary_show(srt_path)
        # Space plays: Resume, focused since Record, would take it. Or the
        # clicked waveform, which hides
        focus = self.window().focusWidget()
        give_play_focus = focus is self.record_btn or self.waveform.isAncestorOf(focus)
        self._set_state(REVIEW)
        if give_play_focus:
            self._recording_card.play_btn.setFocus()

    def _summary_show(self, srt_path):
        """The live counts, replaced by what is now in its srt."""
        ranges = []
        if srt_path and os.path.isfile(srt_path):
            ranges = get_label_ranges_in_srt(self._label, srt_path, MS_PER_FRAME)
        self._recorded_seconds = wav_duration(self._recording_wav)
        self._sound_count = len(ranges)
        self._detected_ms = sum(end - start for start, end in ranges)
        self.recorded_value.setText(duration_text(self._recorded_seconds))
        self.detected_value.setText(duration_text(self._detected_ms / 1000.0))
        self.sounds_value.setText(str(self._sound_count))
        self._quantity_show(self.app_state.get_label_duration_ms(self._label))

    def _recording_card_drop(self):
        if self._recording_card is not None:
            self._recording_card.cleanup()
            self._recording_card.setParent(None)
            self._recording_card.deleteLater()
            self._recording_card = None

    def _stop_playback(self):
        if self._recording_card is not None:
            self._recording_card.stop()

    def _on_start_over(self):
        if self._state != REVIEW or self._busy():
            return
        self._stop_playback()
        if not confirm_destructive(self, title="Start over?",
                                   body="This deletes the recording and everything "
                                        "recorded into it, so you can record it again.",
                                   confirm_label="Delete recording"):
            return
        try:
            self.app_state.delete_recording(self._recording_wav)
        except library_ops.LibraryOpError as exc:
            QMessageBox.warning(self, "Couldn't delete the recording", str(exc))
            return
        self._reset()
        self.hint.setText("Recording deleted. Record again when you're ready.")

    def _count_sound(self, _frame, detected):
        """Rising edges of the detection flag. Provisional: Pause re-detects."""
        if detected and not self._was_detected:
            self._live_sound_count += 1
            self.sounds_value.setText(str(self._sound_count + self._live_sound_count))
        self._was_detected = detected

    def _on_status(self, state):
        now = time.monotonic()
        if now - self._last_status_draw < self.STATUS_REDRAW_SECONDS:
            return
        self._last_status_draw = now
        self.recorded_value.setText(duration_text(self._recorded_seconds + state.ms_recorded / 1000.0))
        label = state.labels[0]
        self.detected_value.setText(
            duration_text((self._detected_ms + label.ms_detected) / 1000.0))
        # The sound's, this stretch included: what training will see
        self._quantity_show(label.ms_detected + label.previous_detected)

    def _quantity_show(self, detected_ms):
        quantity, percent = get_quantity_rating(detected_ms)
        self.quantity_value.setText(quantity + _toward_next(quantity, percent))
        self.quantity_value.setStyleSheet(
            f"color: {theme.QUANTITY_COLORS.get(quantity, theme.colors()['text_bright'])}; "
            f"font-weight: bold;")

    def finish(self):
        """Leave, keeping what was recorded. A stretch still recording or being
        saved joins the recording first. Also on switching tabs."""
        if not self._open:
            return
        self._stop_playback()
        if self._state == RECORDING or self._busy():
            self._leave_when_saved = True
            self._pause()
        else:
            self._leave()

    def _leave(self):
        self._open = False
        self._leave_when_saved = False
        self._recording_card_drop()
        self._mic_close()
        self._mic_lock(False)
        self.done.emit(self._label)

    def shutdown(self):
        """Before the app quits. A stretch mid-save would lose its srt, and
        one not yet appended would stay a recording of its own."""
        if self.worker is not None:
            self.worker.request_stop()
            self.worker.wait()
            stretch_wav = self.worker.wav_path
            if self._recording_wav and stretch_wav and os.path.isfile(stretch_wav):
                try:
                    recordings.append_recording(self._recording_wav, stretch_wav, self._label)
                except Exception:
                    pass
        self._mic_close()
        if self._append_worker is not None:
            self._append_worker.wait()
