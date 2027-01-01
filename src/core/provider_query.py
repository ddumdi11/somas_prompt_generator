"""Kurze Provider-Abfragen ohne Zugriff auf Widgets."""

import logging
from typing import Callable

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal


class _Result(QObject):
    finished = pyqtSignal(str, object)


class ProviderQuery(QRunnable):
    """Der Qt-Pool hält die Abfrage auch nach dem Schließen des Dialogs am Leben."""

    def __init__(self, provider_id: str, query: Callable[[], object]) -> None:
        super().__init__()
        self.provider_id = provider_id
        self.query = query
        self.result = _Result()

    def run(self) -> None:
        """Auch im Fehlerfall den Empfänger freigeben, keine Keys protokollieren."""
        try:
            value = self.query()
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Abfrage für %s fehlgeschlagen (%s)", self.provider_id, type(exc).__name__
            )
            value = None
        self.result.finished.emit(self.provider_id, value)
