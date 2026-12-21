"""Qt side of the updater: background check, prompt, download progress, restart."""

from __future__ import annotations

import os
import threading
import traceback

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QTextBrowser,
    QVBoxLayout,
)

from ios_label_printer import __version__, updater

DISABLE_ENV = "IOS_LABEL_PRINTER_NO_UPDATE_CHECK"


class UpdateDialog(QDialog):
    def __init__(self, release: updater.ReleaseInfo, frozen: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Update available")
        self.resize(520, 420)
        layout = QVBoxLayout(self)
        heading = QLabel(
            f"<b>iOS Label Printer {release.version}</b> is available.<br>"
            f"You have version {__version__}."
        )
        heading.setTextFormat(Qt.RichText)
        layout.addWidget(heading)
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(release.notes or "_No release notes._")
        layout.addWidget(notes, 1)
        if not frozen:
            hint = QLabel("Running from source: Update will explain how to pull the new version.")
            hint.setWordWrap(True)
            layout.addWidget(hint)
        buttons = QDialogButtonBox()
        update_button = buttons.addButton("Update", QDialogButtonBox.AcceptRole)
        update_button.setDefault(True)
        buttons.addButton("Later", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class _Signals(QObject):
    """Bridge from plain Python threads to the GUI thread (queued signals)."""

    check_done = Signal(object, bool)  # ReleaseInfo | None, manual
    check_failed = Signal(str, bool)
    progress = Signal(object, object)  # received, total (python ints; may exceed 2**31)
    download_done = Signal(object)  # PreparedUpdate
    download_failed = Signal(str)


class UpdateController(QObject):
    def __init__(self, window: QMainWindow) -> None:
        super().__init__(window)
        self.window = window
        self._signals = _Signals(self)
        self._signals.check_done.connect(self._on_check_done)
        self._signals.check_failed.connect(self._on_check_failed)
        self._signals.progress.connect(self._on_progress)
        self._signals.download_done.connect(self._on_download_done)
        self._signals.download_failed.connect(self._on_download_failed)
        self._checking = False
        self._downloading = False
        self._cancel_download = False
        self._progress: QProgressDialog | None = None

    # ------------------------------------------------------------------ check

    def schedule_startup_check(self, delay_ms: int = 2500) -> None:
        if os.environ.get(DISABLE_ENV):
            return
        QTimer.singleShot(delay_ms, lambda: self.check_for_updates(manual=False))

    def check_for_updates(self, manual: bool = True) -> None:
        if self._checking or self._downloading:
            if manual:
                self.window.statusBar().showMessage("Already checking for updates…", 4000)
            return
        self._checking = True
        if manual:
            self.window.statusBar().showMessage("Checking for updates…")

        def work() -> None:
            try:
                self._signals.check_done.emit(updater.fetch_latest_release(), manual)
            except updater.UpdateError as exc:
                self._signals.check_failed.emit(str(exc), manual)
            except Exception:
                self._signals.check_failed.emit(traceback.format_exc(limit=3), manual)

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_check_failed(self, message: str, manual: bool) -> None:
        self._checking = False
        if manual:
            self.window.statusBar().clearMessage()
            QMessageBox.warning(self.window, "Check for updates", message)

    def _on_check_done(self, release: updater.ReleaseInfo | None, manual: bool) -> None:
        self._checking = False
        if manual:
            self.window.statusBar().clearMessage()
        if release is None or not release.is_newer:
            if manual:
                QMessageBox.information(
                    self.window,
                    "Check for updates",
                    f"You're up to date (version {__version__}).",
                )
            return
        frozen = updater.is_frozen()
        if UpdateDialog(release, frozen, self.window).exec() != QDialog.Accepted:
            return
        if not frozen:
            self._explain_source_update(release)
            return
        self._start_download(release)

    def _explain_source_update(self, release: updater.ReleaseInfo) -> None:
        box = QMessageBox(self.window)
        box.setWindowTitle("Update from source")
        box.setIcon(QMessageBox.Information)
        box.setText(
            f"You're running from source, so the app can't replace itself.\n\n"
            f"To get {release.version}, run in the repo folder:\n\n"
            "    git pull\n    pip install -e .\n\nthen restart the app."
        )
        open_button = box.addButton("Open release page", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is open_button:
            QDesktopServices.openUrl(QUrl(release.page_url))

    # ------------------------------------------------------------------ download

    def _start_download(self, release: updater.ReleaseInfo) -> None:
        try:
            if not release.asset_url:
                raise updater.UpdateError(
                    f"Release {release.tag} has no {updater.ASSET_NAME} attached.\n\n"
                    f"Download it manually from {release.page_url}"
                )
            updater.check_install_writable(updater.install_dir())
        except updater.UpdateError as exc:
            QMessageBox.warning(self.window, "Update", str(exc))
            return

        self._downloading = True
        self._cancel_download = False
        progress = QProgressDialog(f"Downloading {release.version}…", "Cancel", 0, 100, self.window)
        progress.setWindowTitle("Updating iOS Label Printer")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.canceled.connect(self._request_cancel)
        progress.setValue(0)
        progress.show()
        self._progress = progress

        def work() -> None:
            try:
                prepared = updater.prepare_update(
                    release,
                    progress=self._signals.progress.emit,
                    cancelled=lambda: self._cancel_download,
                )
                self._signals.download_done.emit(prepared)
            except updater.DownloadCancelled:
                self._signals.download_failed.emit("")
            except updater.UpdateError as exc:
                self._signals.download_failed.emit(str(exc))
            except Exception:
                self._signals.download_failed.emit(traceback.format_exc(limit=3))

        threading.Thread(target=work, name="update-download", daemon=True).start()

    def _request_cancel(self) -> None:
        self._cancel_download = True
        if self._progress:
            self._progress.setLabelText("Cancelling…")

    def _on_progress(self, received: int, total: int) -> None:
        dialog = self._progress
        if dialog is None or self._cancel_download:
            return
        # setValue() on a modal progress dialog pumps events, which may deliver
        # download_done and close the dialog, so it goes last on a local reference.
        mb = 1024 * 1024
        if total:
            dialog.setLabelText(f"Downloading… {received / mb:.1f} of {total / mb:.1f} MB")
            dialog.setMaximum(100)
            dialog.setValue(min(100, int(received * 100 / total)))
        else:
            dialog.setLabelText(f"Downloading… {received / mb:.1f} MB")
            dialog.setMaximum(0)
            dialog.setValue(0)

    def _close_progress(self) -> None:
        self._downloading = False
        if self._progress:
            self._progress.canceled.disconnect(self._request_cancel)
            self._progress.close()
            self._progress.deleteLater()
            self._progress = None

    def _on_download_failed(self, message: str) -> None:
        self._close_progress()
        if not message:
            self.window.statusBar().showMessage("Update cancelled", 4000)
            return
        QMessageBox.warning(
            self.window, "Update failed", f"{message}\n\nYour current version was not changed."
        )

    def _on_download_done(self, prepared: updater.PreparedUpdate) -> None:
        self._close_progress()
        answer = QMessageBox.question(
            self.window,
            "Install update",
            f"Version {prepared.release.version} is ready.\n\n"
            "The app will close, install the update and reopen.",
            QMessageBox.Ok | QMessageBox.Cancel,
            QMessageBox.Ok,
        )
        if answer != QMessageBox.Ok:
            updater.discard(prepared)
            self.window.statusBar().showMessage("Update cancelled", 4000)
            return
        self._install_and_quit(prepared)

    def _install_and_quit(self, prepared: updater.PreparedUpdate) -> None:
        app = QApplication.instance()
        quit_on_close = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        try:
            # Gives the user the usual chance to save the template; they may cancel.
            if not self.window.close():
                updater.discard(prepared)
                self.window.statusBar().showMessage("Update cancelled", 4000)
                return
            try:
                updater.launch_installer(prepared)
            except updater.UpdateError as exc:
                updater.discard(prepared)
                self.window.show()
                QMessageBox.warning(
                    self.window, "Update failed", f"{exc}\n\nYour current version was not changed."
                )
                return
        finally:
            app.setQuitOnLastWindowClosed(quit_on_close)
        app.quit()
