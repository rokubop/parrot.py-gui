from PyQt6.QtWidgets import (QMainWindow, QToolBar, QStackedWidget, QApplication,
                             QStatusBar, QLabel, QSizePolicy, QWidget, QMessageBox)
from PyQt6.QtGui import QAction, QActionGroup
from PyQt6.QtCore import Qt
from gui import theme
from gui.state import AppState
from gui.pages.home import HomePage
from gui.pages.sounds import SoundsPage
from gui.pages.models import ModelsPage
from gui.widgets.audio_menu import AudioMenu


class MainWindow(QMainWindow):
    """
    ┌ toolbar ─────────────────────────────────────────────────┐
    │ [ Home ] [ Sounds ] ...    nav_actions       audio_menu  │
    ├ page_stack ──────────────────────────────────────────────┤
    │ individual page shown by _show_page()                    │
    │                                                          │
    │                                                          │
    │                                                          │
    │                                                          │
    ├ status_bar ──────────────────────────────────────────────┤
    │ keyboard shortcuts if applicable                         │
    └──────────────────────────────────────────────────────────┘
    """

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Parrot.py")
        self.resize(1200, 800)
        self.setMinimumSize(900, 600)

        self.app_state = AppState()

        self.page_stack = QStackedWidget()
        self.setCentralWidget(self.page_stack)

        self.home_page = HomePage(self.app_state, self)
        self.home_page.navigate.connect(self._go_to_page)
        self.sounds_page = SoundsPage(self.app_state, self)
        self.sounds_page.record_requested.connect(self._open_recording_view)
        self.pages = {
            "Home": self.home_page,
            "Sounds": self.sounds_page,
            "Models": ModelsPage(self.app_state, self),
        }
        for page in self.pages.values():
            self.page_stack.addWidget(page)
        # Built on first use
        self.recording_view = None
        self.page_stack.currentChanged.connect(self._on_page_changed)

        toolbar = QToolBar("Navigation")
        toolbar.setMovable(False)
        # Without this, right-clicking the toolbar opens a Qt menu with a
        # "Navigation" checkbox. Unticking it hides the tabs, with no way to
        # get them back short of restarting.
        toolbar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)
        group = QActionGroup(self)
        group.setExclusive(True)

        self.nav_actions = {}
        for name in self.pages:
            action = QAction(name, self)
            action.setCheckable(True)
            group.addAction(action)
            toolbar.addAction(action)
            button = toolbar.widgetForAction(action)
            # Qt default is NoFocus. TabFocus so a click doesn't leave a ring
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            action.triggered.connect(
                lambda _checked, n=name, b=button: self._show_page(n, focus_page=b.hasFocus()))
            self.nav_actions[name] = action
        self.nav_actions["Home"].setChecked(True)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        # Else the theme's QWidget rule paints it the window colour
        spacer.setStyleSheet("background: transparent;")
        toolbar.addWidget(spacer)
        self.audio_menu = AudioMenu(self.app_state)
        toolbar.addWidget(self.audio_menu)

        # Permanent widgets only: showMessage() would hide them
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.keys_label = QLabel("")
        self.keys_label.setStyleSheet(f"color: {theme.colors()['text_dim']}; padding-right: 8px;")
        # Clipped rather than holding the window wider than its minimum
        self.keys_label.setMinimumWidth(1)
        self.status_bar.addPermanentWidget(self.keys_label)
        self._refresh_keys_label()

    def _go_to_page(self, name):
        """Navigation from page buttons: keeps the toolbar checked state in sync."""
        self.nav_actions[name].setChecked(True)
        focused = QApplication.focusWidget()
        self._show_page(name, focus_page=focused is not None
                        and self.page_stack.currentWidget().isAncestorOf(focused))

    def _show_page(self, name, focus_page=False):
        """focus_page: navigated by keyboard. Focus follows into the page, so a
        screen reader announces where it landed instead of just "checked"."""
        page = self.pages[name]
        self.page_stack.setCurrentWidget(page)
        if focus_page and page.focusProxy():
            page.setFocus(Qt.FocusReason.TabFocusReason)

    def _refresh_keys_label(self):
        """The shown page's keys, from its keybinding_hint(), if it has one."""
        hint = getattr(self.page_stack.currentWidget(), "keybinding_hint", None)
        self.keys_label.setText(hint() if callable(hint) else "")

    def _open_recording_view(self, label):
        """A sub-view of Sounds: the Sounds tab stays checked."""
        # Or the mic records it
        self.sounds_page.stop_playback()
        view = self._recording_view_get()
        if view.is_saving():
            # Left mid stretch by switching tabs: it joins its own recording first
            QMessageBox.information(self, "Add recording",
                                    "Still saving the last recording. Try again in a moment.")
            return
        view.start_for(label)
        self.page_stack.setCurrentWidget(view)

    def _recording_view_get(self):
        if self.recording_view is None:
            from gui.pages.recording_view import RecordingView
            self.recording_view = RecordingView(self.app_state, self)
            self.recording_view.done.connect(self._close_recording_view)
            self.recording_view.keybindings_changed.connect(self._refresh_keys_label)
            self.page_stack.addWidget(self.recording_view)
            QApplication.instance().aboutToQuit.connect(self.recording_view.shutdown)
        return self.recording_view

    def _close_recording_view(self, label):
        self.sounds_page.select_sound(label)
        if self.page_stack.currentWidget() is self.recording_view:
            had_focus = self.recording_view.isAncestorOf(self.focusWidget())
            self.page_stack.setCurrentWidget(self.sounds_page)
            # Else it falls to the Home tab
            if had_focus:
                self.sounds_page.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_page_changed(self, _index):
        # Recording goes on only while it is on screen
        if self.recording_view is not None and self.page_stack.currentWidget() is not self.recording_view:
            self.recording_view.finish()
        self._refresh_keys_label()
