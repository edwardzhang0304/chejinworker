"""Handle a locked Worker database before the workbench or its logger exists."""
import sqlite3
import sys

from . import sqlite_contention


class StartupCancelled(Exception):
    """The operator closed the lock notice without starting the Worker."""


def _retry_requested():
    title = '车金 Worker 已停止接单'
    message = ('本机数据库仍被占用，Worker 已停止接单。\n\n'
               '请保留微信登录。可用桌面的「车金故障诊断」导出证据。'
               '占用解除后点击「重试」，环境检查通过后再手动点击「开始接单」。')
    widgets = sys.modules.get('PySide6.QtWidgets')
    application = widgets.QApplication.instance() if widgets is not None else None
    if application is None and sys.platform == 'win32':
        # Packaged launch validation can run before Qt is initialized.
        import ctypes
        return ctypes.windll.user32.MessageBoxW(None, message, title, 0x35) == 4
    from PySide6.QtWidgets import QApplication, QMessageBox
    application = application or QApplication(sys.argv)
    buttons = QMessageBox.StandardButton
    choice = QMessageBox.warning(application.activeWindow(), title, message,
                                 buttons.Retry | buttons.Cancel, buttons.Cancel)
    return choice == buttons.Retry


def read_for_startup(read):
    """Repeat just the startup read, and only after the operator selects Retry."""
    while True:
        try:
            return read()
        except sqlite3.OperationalError as exc:
            if not sqlite_contention.busy(exc):
                raise
        sqlite_contention.preserve_stop()
        if not _retry_requested():
            raise StartupCancelled()
