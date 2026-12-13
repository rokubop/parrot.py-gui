"""Home landing page. Re-orients a user returning after months away:
workflow steps with live state, expectations for new users, model status."""
import html
import os
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame,
    QScrollArea, QSizePolicy, QMessageBox
)

from config.config import BACKGROUND_LABEL
from gui import components, theme
from gui.formatters import trained_when
from gui.services import library_ops
from gui.widgets import help_dialog
from gui.content import program as program_content


def _trained_text(trained_at):
    """As the Models tab says it, mid-sentence: 'today', 'Oct 05, 2026',
    '~Feb 22, 2026 (file date)'."""
    when, source = trained_at
    if not when:
        return "at an unknown date"
    text = trained_when(when, source, datetime.now())
    text = {"Today": "today", "Yesterday": "yesterday"}.get(text, text)
    return f"{text} (file date)" if source == "mtime" else text


_recordings_since = library_ops.recordings_since


class _ModelSoundsWorker(QThread):
    """Reads model labels off-thread: the first checkpoint read imports torch."""
    loaded = pyqtSignal(str, object)   # model name, labels or None

    def __init__(self, app_state, name, parent=None):
        super().__init__(parent)
        self._app_state = app_state
        self._name = name

    def run(self):
        labels = self._app_state.get_model_details(self._name).labels
        self.loaded.emit(self._name, labels or None)


BUBBLE_SIZE = 36


class _StepCard(QFrame):
    """Title, status and one button. Numbered: a step, with a bubble that
    ticks when done. number=None: a plain card."""

    def __init__(self, number, title, action_text, parent=None):
        super().__init__(parent)
        self.setObjectName("stepCard")
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 18, 18, 16)
        v.setSpacing(6)

        bubble_row = QHBoxLayout()
        bubble_row.setSpacing(10)
        self.number = number
        self.bubble = None
        if number is not None:
            self.bubble = QLabel(str(number))
            self.bubble.setObjectName("stepBubble")
            self.bubble.setFixedSize(BUBBLE_SIZE, BUBBLE_SIZE)
            self.bubble.setAlignment(Qt.AlignmentFlag.AlignCenter)
            bubble_row.addWidget(self.bubble)
        self.title = QLabel(title)
        self.title.setWordWrap(True)
        # Status lines up across cards, bubble or not
        self.title.setMinimumHeight(BUBBLE_SIZE)
        bubble_row.addWidget(self.title, 1,
                             Qt.AlignmentFlag.AlignVCenter)
        self.help_btn = QPushButton("?  Help")
        self.help_btn.setFlat(True)
        self.help_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        bubble_row.addWidget(self.help_btn, 0, Qt.AlignmentFlag.AlignTop)
        v.addLayout(bubble_row)
        # No blurb; longer copy belongs behind ? Help.
        self.status = QLabel("")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        v.addStretch()

        self.action = QPushButton(action_text)
        self.action.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        v.addWidget(self.action)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def set_state(self, done, current, status_text):
        t = theme.colors()
        if self.bubble is not None:
            self._bubble_update(done, current)
        border = t["accent"] if current else t["border"]
        self.setStyleSheet(
            f"QFrame#stepCard {{ background-color: {t['card']}; "
            f"border: 1px solid {border}; "
            f"border-radius: {t['radius_card']}; }}")
        self.title.setStyleSheet(
            components.heading_style("card") + " border: none;")
        self.help_btn.setStyleSheet(
            f"QPushButton {{ color: {t['text_dim']}; background: transparent; "
            f"border: none; padding: 2px 6px; }} "
            f"QPushButton:hover {{ color: {t['text_bright']}; }} "
            f"QPushButton:focus {{ border: 2px solid {t['focus']}; "
            f"padding: 0px 4px; }}")
        self.status.setStyleSheet(
            f"color: {t['accent'] if done else t['text']}; border: none;")
        self.status.setText(status_text)
        # Screen readers skip the label, so the button carries the status
        self.action.setAccessibleDescription(status_text)
        self.action.setObjectName("primaryAction" if current else "")
        self.action.setStyleSheet(components.primary_button_style() if current else "")

    def _bubble_update(self, done, current):
        t = theme.colors()
        self.bubble.setText("✓" if done else str(self.number))
        bubble_bg = t["accent"] if done else (t["button"] if not current else t["panel"])
        bubble_fg = t["accent_text"] if done else t["text_bright"]
        bubble_border = t["accent"] if (done or current) else t["border"]
        self.bubble.setStyleSheet(
            f"QLabel#stepBubble {{ background-color: {bubble_bg}; color: {bubble_fg}; "
            f"border: 2px solid {bubble_border}; border-radius: {BUBBLE_SIZE // 2}px; "
            f"font-size: {theme.TYPE_SCALE['card']}px; font-weight: bold; }}")


class HomePage(QWidget):
    """
    ┌────────────────────────────────────────────────────────────────┐
    │ hero_title                                                     │
    │ hero_sub                                                       │
    │                                                                │
    │ ┌ step_record ─────┐ ┌ step_train ──────┐ ┌ use_model_card ──┐ │
    │ │ _StepCard        │ │ _StepCard        │ │ _StepCard        │ │
    │ └──────────────────┘ └──────────────────┘ └──────────────────┘ │
    └────────────────────────────────────────────────────────────────┘
    """
    navigate = pyqtSignal(str)   # tab name, handled by MainWindow

    def __init__(self, app_state, parent=None):
        super().__init__(parent)
        self.app_state = app_state
        self._sounds_worker = None
        self._loaded_sounds = {}   # model name -> labels ([] = unreadable)

        self._setup_ui()

        self.app_state.recordings_changed.connect(self._refresh)
        # retrained/renamed models may have different labels
        self.app_state.models_changed.connect(self._loaded_sounds.clear)
        self.app_state.models_changed.connect(self._refresh)

        # deferred so the window paints before the first scan of the data dir
        QTimer.singleShot(0, self._refresh)
        self.app_state.recordings_changed.connect(self._refresh)

    # ---- ui --------------------------------------------------------------

    def _setup_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setAccessibleName("Home")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # No focus for Home page scroll. Tab goes to its controls instead.
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        outer.addWidget(scroll)
        # Where keyboard navigation to this page lands
        self.setFocusProxy(scroll)

        wrapper = QWidget()
        wrap_layout = QHBoxLayout(wrapper)
        wrap_layout.setContentsMargins(32, 28, 32, 28)
        body = QWidget()
        body.setMaximumWidth(980)
        # heavy body stretch: side gutters absorb only the space past maxWidth,
        # and collapse to ~0 when the window narrows
        wrap_layout.addStretch(1)
        wrap_layout.addWidget(body, 1000)
        wrap_layout.addStretch(1)
        scroll.setWidget(wrapper)

        v = QVBoxLayout(body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(16)

        self.hero_title = QLabel("Parrot.py")
        v.addWidget(self.hero_title)
        self.hero_sub = QLabel(
            "Turn noises into instant actions on your computer.")
        self.hero_sub.setWordWrap(True)
        v.addWidget(self.hero_sub)

        self.steps_widget = QWidget()
        steps_row = QHBoxLayout(self.steps_widget)
        steps_row.setContentsMargins(0, 0, 0, 0)
        steps_row.setSpacing(12)
        # Title says the step, button says where it happens.
        self.step_record = _StepCard(1, "Record sounds", "Go to Sounds")
        self.step_train = _StepCard(2, "Train a model", "Go to Models")
        self.use_model_card = _StepCard(None, "Use a model", "Go to Integrations")
        self.step_record.action.clicked.connect(lambda: self.navigate.emit("Sounds"))
        self.step_train.action.clicked.connect(lambda: self.navigate.emit("Models"))
        self.use_model_card.action.clicked.connect(lambda: self.navigate.emit("Integrations"))
        self.use_model_card.action.setToolTip(
            "Where your model file is, and how to take it elsewhere")
        self.step_record.help_btn.clicked.connect(lambda: self._show_help("record"))
        self.step_train.help_btn.clicked.connect(lambda: self._show_help("train"))
        self.use_model_card.help_btn.clicked.connect(lambda: self._show_help("model_file"))
        for card in (self.step_record, self.step_train, self.use_model_card):
            steps_row.addWidget(card, 1)
        v.addWidget(self.steps_widget)

        guide_row = QHBoxLayout()
        self.guide_label = QLabel("New to this, or forgot how it works?")
        guide_row.addWidget(self.guide_label)
        self.guide_btn = QPushButton("Read the guide")
        self.guide_btn.setFlat(True)
        self.guide_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.guide_btn.clicked.connect(lambda: self.navigate.emit("About"))
        guide_row.addWidget(self.guide_btn)
        guide_row.addStretch()
        v.addLayout(guide_row)

        # On any empty data root, a fresh install or a profile just made;
        # gone for good once anything is recorded or trained here. Import
        # stays reachable via Manage profiles.
        from gui.services import profiles as profiles_service
        self.import_panel, self.import_title, self.import_body = self._make_panel(
            "Already used Parrot.py before?")
        self.import_body.setText(
            "Copy an existing install in here. "
            "The original folder is not changed.")
        import_row = QHBoxLayout()
        import_row.setContentsMargins(0, 10, 0, 0)
        find_setup_btn = QPushButton("Import my setup...")
        find_setup_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        find_setup_btn.clicked.connect(self._on_find_setup)
        import_row.addWidget(find_setup_btn)
        dismiss_btn = QPushButton("No thanks")
        dismiss_btn.setFlat(True)
        dismiss_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        dismiss_btn.clicked.connect(self._on_dismiss_import)
        import_row.addWidget(dismiss_btn)
        import_row.addStretch()
        self.import_panel.layout().addLayout(import_row)
        self.import_panel.setVisible(self._import_card_due())
        v.addWidget(self.import_panel)

        status_title_row = QHBoxLayout()
        self.status_title = QLabel("Where you're at")
        status_title_row.addWidget(self.status_title)
        status_title_row.addStretch()
        self.open_data_btn = QPushButton("Open data folder")
        self.open_data_btn.setFlat(True)
        self.open_data_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.open_data_btn.setToolTip(program_content.DATA_FOLDER_SHORT)
        self.open_data_btn.clicked.connect(self._on_open_data_folder)
        status_title_row.addWidget(self.open_data_btn)
        v.addLayout(status_title_row)
        self.status_row_widget = QWidget()
        status_row = QHBoxLayout(self.status_row_widget)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(12)
        self.model_panel, self.model_panel_title, self.model_panel_body = \
            self._make_panel("Active model")
        status_row.addWidget(self.model_panel, 1)
        v.addWidget(self.status_row_widget)

        # Non-zero factor: leftover height goes to the bottom of the page, not
        # into the step cards.
        v.addStretch(1)
        self._apply_theme_styles()

    def _import_card_due(self):
        from config.config import DATA_DIR
        from gui.services import profiles as profiles_service
        if profiles_service.import_card_dismissed():
            return False
        return profiles_service.stats(DATA_DIR) == (0, 0)

    def _on_find_setup(self):
        from gui.services import profiles as profiles_service
        from gui.pages.profiles import ImportSetupDialog
        dialog = ImportSetupDialog(self)
        dialog.exec()
        window = self.window()
        if hasattr(window, "_refresh_profile_chip"):
            window._refresh_profile_chip()
        if dialog.imported:
            profiles_service.dismiss_import_card()
            self.import_panel.setVisible(False)

    def _on_open_data_folder(self):
        from config.config import DATA_DIR
        try:
            library_ops.open_in_file_manager(os.path.abspath(DATA_DIR))
        except library_ops.LibraryOpError as exc:
            QMessageBox.warning(self, "Couldn't open folder", str(exc))

    def _on_dismiss_import(self):
        from gui.services import profiles as profiles_service
        profiles_service.dismiss_import_card()
        self.import_panel.setVisible(False)

    def _make_panel(self, title):
        panel = QFrame()
        panel.setObjectName("homePanel")
        pv = QVBoxLayout(panel)
        pv.setContentsMargins(16, 12, 16, 14)
        pv.setSpacing(4)
        title_label = QLabel(title)
        pv.addWidget(title_label)
        body = QLabel("")
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        pv.addWidget(body)
        pv.addStretch()
        # A word-wrapped rich-text label reports its height for a much narrower
        # width than it gets, which left the panel padded with dead space. Ask
        # the layout for height-for-width and cap the panel at what it needs.
        for w in (body, panel):
            sp = w.sizePolicy()
            sp.setHeightForWidth(True)
            w.setSizePolicy(sp)
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        return panel, title_label, body

    def _apply_theme_styles(self):
        t = theme.colors()
        self.hero_title.setStyleSheet(components.heading_style("hero"))
        self.hero_sub.setStyleSheet(
            f"font-size: {theme.TYPE_SCALE['card']}px; color: {t['text_dim']};")
        self.guide_label.setStyleSheet(f"color: {t['text_dim']};")
        self.guide_btn.setStyleSheet(
            f"QPushButton {{ color: {t['accent']}; background: transparent; "
            f"border: none; padding: 2px 4px; text-decoration: underline; }} "
            f"QPushButton:focus {{ border: 2px solid {t['focus']}; "
            f"padding: 0px 2px; }}")
        self.status_title.setStyleSheet(
            components.heading_style("section") + " margin-top: 8px;")
        for panel in (self.model_panel, self.import_panel):
            panel.setStyleSheet(
                f"QFrame#homePanel {{ background-color: {t['card']}; "
                f"border: 1px solid {t['border']}; "
                f"border-radius: {t['radius_card']}; }}")
        for label in (self.model_panel_title, self.import_title):
            label.setStyleSheet(
                components.heading_style("card") + " border: none;")

    def refresh_theme(self):
        self._apply_theme_styles()
        self._refresh()

    # ---- content ----------------------------------------------------------

    def _refresh(self):
        # A sound made with New sound has no recordings yet
        labels = [label for label in self.app_state.get_sound_labels()
                  if self.app_state.get_recordings_for_label(label)]
        model_names = self.app_state.get_model_names()
        t = theme.colors()
        self.import_panel.setVisible(self._import_card_due())

        first_run = not labels and not model_names

        step1_done = len(labels) >= 2
        if not labels:
            s1 = "No sounds yet."
        elif len(labels) == 1:
            s1 = "1 sound. A model needs 2."
        else:
            s1 = f"{len(labels)} sounds recorded."

        step2_done = bool(model_names)
        latest_name, latest_trained_at = (
            self.app_state.get_latest_model() or (None, (None, None)))
        if not model_names:
            s2 = "No models yet."
        else:
            noun = "model" if len(model_names) == 1 else "models"
            s2 = (f"{len(model_names)} {noun} · latest “{latest_name}” "
                  f"trained {_trained_text(latest_trained_at)}.")

        use_model_status = ("Copy a .pkl from the models folder into your integration."
                            if model_names else "Train a model first.")

        self.step_record.set_state(step1_done, not step1_done, s1)
        self.step_train.set_state(step2_done, step1_done and not step2_done, s2)
        # No tick: the app can't see where a model goes
        self.use_model_card.set_state(False, False, use_model_status)
        self.use_model_card.action.setEnabled(bool(model_names))

        self.status_title.setVisible(not first_run)
        self.status_row_widget.setVisible(not first_run)
        if not first_run:
            self._refresh_model_panel(labels, latest_name, latest_trained_at, t)

    def _show_help(self, key):
        help_dialog.show_help(self, key)

    def _refresh_model_panel(self, labels, latest_name, trained_at, t):
        """trained_at: (when, source)."""
        name = latest_name
        if name is None:
            self.model_panel_title.setText("Active model")
            self.model_panel_body.setText(
                f"<span style='color:{t['text_dim']};'>No models yet - train one "
                f"from your recorded sounds.</span>")
            return

        self.model_panel_title.setText("Latest model")

        lines = [f"<b style='color:{t['text_bright']}; "
                 f"font-size:{theme.TYPE_SCALE['card']}px;'>{html.escape(name)}</b>",
                 f"<span style='color:{t['text_dim']};'>Trained {_trained_text(trained_at)}</span>"]

        stale = [(l, n) for l in labels
                 if (n := _recordings_since(l, trained_at[0] or 0)[0])]
        if stale:
            takes = sum(n for _, n in stale)
            names = [l for l, _ in stale]
            shown = ", ".join(names[:4]) + ("…" if len(names) > 4 else "")
            noun = "recording" if takes == 1 else "recordings"
            lines.append(
                f"<span style='color:{t['text_dim']};'>{takes} new {noun} "
                f"since this model was trained: {shown}</span>")

        lines.append(self._model_sounds_html(name, labels, t))
        self.model_panel_body.setText("<br>".join(lines))

    def _model_sounds_html(self, name, labels, t):
        if name not in self._loaded_sounds:
            self._start_sounds_worker(name)
            return f"<span style='color:{t['text_dim']};'>Reading its sounds…</span>"
        model_labels = self._loaded_sounds[name]
        if not model_labels:
            return (f"<span style='color:{t['text_dim']};'>Couldn't read this "
                    f"model's sound list.</span>")
        # Silence is a class the trainer makes, not a sound anyone recorded
        sounds = [label for label in model_labels if label != BACKGROUND_LABEL]
        plus = f" + {BACKGROUND_LABEL}" if len(sounds) < len(model_labels) else ""
        listed = html.escape(", ".join(sounds))
        parts = [f"<span style='color:{t['text']};'>Knows {len(sounds)} sounds{plus}:</span> "
                 f"<span style='color:{t['text_dim']};'>{listed}</span>"]
        unused = [l for l in labels if l not in model_labels]
        if unused:
            shown = ", ".join(unused[:4]) + ("…" if len(unused) > 4 else "")
            parts.append(f"<br><span style='color:{t['text_dim']};'>Not in this model: "
                         f"{shown}</span>")
        return "".join(parts)

    def _start_sounds_worker(self, name):
        if self._sounds_worker is not None and self._sounds_worker.isRunning():
            return
        self._sounds_worker = _ModelSoundsWorker(self.app_state, name, self)
        self._sounds_worker.loaded.connect(self._on_sounds_loaded)
        self._sounds_worker.start()

    def _on_sounds_loaded(self, name, sounds):
        # [] = unreadable, prevents endless retry
        self._loaded_sounds[name] = sounds if sounds is not None else []
        self._refresh()
