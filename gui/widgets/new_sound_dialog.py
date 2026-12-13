from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout
)

from gui import components, theme
from gui.widgets import help_dialog


def prompt_new_sound_name(parent):
    """The name typed, or None if cancelled. With tips, not a bare
    QInputDialog: which noise is chosen decides how well a model can ever do,
    and this is the one moment the app can say so."""
    t = theme.colors()
    dlg = QDialog(parent)
    dlg.setWindowTitle("New sound")
    dlg.setMinimumWidth(760)   # the tips' diagram reads without a scrollbar
    v = QVBoxLayout(dlg)
    v.setContentsMargins(20, 16, 20, 16)
    v.setSpacing(8)

    prompt = QLabel("Name for the new sound")
    prompt.setStyleSheet(f"color: {t['text_bright']}; font-weight: bold;")
    v.addWidget(prompt)

    edit = QLineEdit()
    edit.setPlaceholderText("e.g. pop, cluck, hiss")
    edit.setAccessibleName("Name for the new sound")
    edit.setMinimumWidth(300)
    v.addWidget(edit)

    tips_title = QLabel("Choosing a sound")
    tips_title.setStyleSheet(f"color: {t['text_bright']}; font-weight: bold; margin-top: 6px;")
    v.addWidget(tips_title)
    v.addWidget(help_dialog.scrolled(help_dialog.topic_content("sounds"), max_height=520))

    row = QHBoxLayout()
    row.setContentsMargins(0, 6, 0, 0)
    row.addStretch()
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                               QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
    ok.setObjectName("primaryAction")
    # setDefault alone isn't enough: the box re-picks a default on show and
    # Cancel won, so Enter cancelled
    ok.setDefault(True)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setAutoDefault(False)
    row.addWidget(buttons)
    v.addLayout(row)

    def sync_ok():
        ready = bool(edit.text().strip())
        ok.setEnabled(ready)
        ok.setStyleSheet(components.primary_button_style() if ready else "")

    edit.textChanged.connect(sync_ok)
    edit.returnPressed.connect(lambda: dlg.accept() if ok.isEnabled() else None)
    sync_ok()
    edit.setFocus()
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return None
    return edit.text()
