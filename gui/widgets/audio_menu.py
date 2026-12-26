"""Audio button in the toolbar: where the microphone and playback are
picked. The record screen has the microphone and Rescan too, before recording.

Relists on every open. Only Rescan sees hardware plugged in since launch.
"""
from PyQt6.QtCore import QPoint, Qt, pyqtSignal
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import (QApplication, QComboBox, QFormLayout, QFrame,
                             QHBoxLayout, QLabel, QPushButton, QToolButton)

from gui import icons, theme
from gui.services import audio_devices


_SYSTEM_DEFAULT_ENTRY = -1


class DeviceCombo(QComboBox):
    """`device_pick`'s devices, headed by "System default (<device>)". A pick
    here shows in every other combo on the same device_pick."""

    def __init__(self, device_pick, accessible_name, app_state, parent=None):
        super().__init__(parent)
        self.device_pick = device_pick
        self.app_state = app_state
        self._own_change = False
        self.setAccessibleName(accessible_name)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.currentIndexChanged.connect(self._on_changed)
        app_state.audio_devices_changed.connect(self._on_devices_changed)

    def fill(self):
        pick = self.device_pick
        default_name = pick.device_name(pick.system_default_index())
        self.blockSignals(True)
        self.clear()
        self.addItem(f"System default ({default_name})" if default_name
                     else "System default", _SYSTEM_DEFAULT_ENTRY)
        for i, device_name in pick.devices():
            self.addItem(device_name, i)
        if not pick.following_system_default() and self.findData(pick.index) < 0:
            # On another host API, e.g. the CLI's config names a WASAPI mic
            self.addItem(pick.name(), pick.index)
        self.setCurrentIndex(0 if pick.following_system_default()
                             else self.findData(pick.index))
        self.setMaxVisibleItems(self.count())
        # Full names in the open list, however narrow the combo
        view = self.view()
        view.setMinimumWidth(view.sizeHintForColumn(0) + 2 * view.frameWidth() + 24)
        self.setToolTip(self.currentText())
        self.blockSignals(False)

    def _on_devices_changed(self):
        # Skips its own pick: no clearing a combo inside its currentIndexChanged
        if self.isVisible() and not self._own_change:
            self.fill()

    def _on_changed(self, _index):
        entry = self.currentData()
        if entry is None:
            return
        if entry == _SYSTEM_DEFAULT_ENTRY:
            self.device_pick.follow_system_default()
        else:
            self.device_pick.pick(entry)
        self.setToolTip(self.currentText())
        self._own_change = True
        try:
            self.app_state.audio_devices_changed.emit()
        finally:
            self._own_change = False


class RescanButton(QPushButton):

    rescanned = pyqtSignal()

    def __init__(self, app_state, parent=None):
        super().__init__(" Rescan devices", parent)   # space after the icon
        self.app_state = app_state
        self.setIcon(icons.restart())
        self.setToolTip("Find devices plugged in, or a new system default, since "
                        "Parrot.py started")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.clicked.connect(self._rescan)

    def _rescan(self):
        """Blocks the UI ~340 ms on Windows, so repaint the button first."""
        # Disabling drops focus; give it back only if Tab put it there
        had_focus = self.hasFocus()
        self.setText(" Rescanning...")
        self.setEnabled(False)
        self.repaint()
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.BusyCursor))
        try:
            self.app_state.audio_rescan_starting.emit()
            audio_devices.rescan()
        finally:
            QApplication.restoreOverrideCursor()
            self.setText(" Rescan devices")
            self.setEnabled(True)
        self.rescanned.emit()
        self.app_state.audio_devices_changed.emit()
        if had_focus:
            self.setFocus()


class AudioPanel(QFrame):
    """The dropdown. A Popup window: a click outside or Esc closes it."""

    def __init__(self, app_state, parent=None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.app_state = app_state
        self.setObjectName("audioPanel")
        t = theme.colors()
        self.setStyleSheet(
            f"QFrame#audioPanel {{ background-color: {t['panel']}; "
            f"border: 1px solid {t['border']}; "
            f"border-radius: {t['radius_card']}; }}")
        form = QFormLayout(self)
        form.setContentsMargins(18, 16, 18, 16)
        form.setSpacing(8)
        self.mic_combo = DeviceCombo(audio_devices.mic, "Microphone", app_state)
        form.addRow("Microphone", self.mic_combo)
        self.mic_lock_note = QLabel("Locked while recording. Finish to change it.")
        self.mic_lock_note.setStyleSheet(f"color: {t['text_dim']};")
        form.addRow("", self.mic_lock_note)
        self.output_combo = DeviceCombo(audio_devices.output, "Output", app_state)
        form.addRow("Output", self.output_combo)
        self.rescan_btn = RescanButton(app_state)
        self.rescan_btn.rescanned.connect(self._on_rescanned)
        rescan_row = QHBoxLayout()
        rescan_row.addWidget(self.rescan_btn)
        rescan_row.addStretch()
        form.addRow("", rescan_row)

    def keyPressEvent(self, event):
        """Esc puts focus back on the Audio button, like a menu button."""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            self.parentWidget().setFocus(Qt.FocusReason.PopupFocusReason)
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        """Qt replays the press that closes a popup, so clicking Audio to close
        the panel reopened it. Swallow it on the button only."""
        button = self.parentWidget()
        on_button = button.rect().contains(
            button.mapFromGlobal(event.globalPosition().toPoint()))
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay,
                          on_button and not self.rect().contains(
                              event.position().toPoint()))
        super().mousePressEvent(event)

    def open_below(self):
        self._fill()
        self._place()
        self.show()
        (self.output_combo if audio_devices.mic_locked else self.mic_combo).setFocus()

    def _place(self):
        """Fit to content, right-aligned under the button, on screen."""
        button = self.parentWidget()
        screen = button.screen().availableGeometry()
        self.layout().activate()
        self.resize(self.sizeHint())
        corner = button.mapToGlobal(QPoint(button.width(), button.height()))
        x = max(screen.left(), corner.x() - self.width())
        y = min(corner.y() + 2, screen.bottom() - self.height())
        self.move(x, y)

    def _fill(self):
        self.mic_combo.fill()
        self.output_combo.fill()
        # Rescan takes PortAudio down and back up: undefined with a mic open
        locked = audio_devices.mic_locked
        self.mic_combo.setEnabled(not locked)
        self.rescan_btn.setEnabled(not locked)
        self.mic_lock_note.setVisible(locked)

    def _on_rescanned(self):
        self._fill()
        self._place()


class AudioMenu(QToolButton):

    def __init__(self, app_state, parent=None):
        super().__init__(parent)
        self.setText("Audio")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName("Audio devices")
        self.setAccessibleDescription("Opens the microphone and playback panel")
        self.panel = AudioPanel(app_state, self)
        self.clicked.connect(self.panel.open_below)
        app_state.audio_devices_changed.connect(self.refresh_tooltip)
        self.refresh_tooltip()

    def refresh_tooltip(self):
        self.setToolTip(f"Microphone: {audio_devices.mic.name() or 'none'}\n"
                        f"Playback: {audio_devices.output.name() or 'none'}")
