"""Regression für #7 mit echten Qt-Signalen und lokalen Antworten."""

import os
from threading import Event, get_ident

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import QApplication

from src.gui import main_window as mw, settings_dialog as sd


@pytest.fixture
def app(monkeypatch):
    """Keine gespeicherten Schlüssel, keine echten Clients."""
    instance = QApplication.instance() or QApplication([])
    monkeypatch.setattr(sd, "get_api_key", lambda _: None)
    monkeypatch.setattr(sd, "get_wp_app_password", lambda: None)
    monkeypatch.setattr(mw, "get_last_provider", lambda: "openai")
    monkeypatch.setattr(mw, "get_last_model", lambda _: "demo/saved")
    monkeypatch.setattr(mw, "has_api_key", lambda _: True)
    monkeypatch.setattr(mw, "get_api_key", lambda _: "demo")
    return instance


def drain(app):
    """Erst den Worker, dann die eingereihten Slots abwarten."""
    assert QThreadPool.globalInstance().waitForDone(3000)
    app.processEvents()


def test_models_in_background(app, monkeypatch):
    """Doppelte Initialisierung und Provider-Wechsel während des Ladens."""
    calls = []
    release = Event()

    def models(client):
        calls.append(get_ident())
        release.wait(1)
        return [{"id": "demo/other", "name": "A"}, {"id": "demo/saved", "name": "B"}]

    monkeypatch.setattr(mw.OpenRouterClient, "get_available_models", models)
    win = mw.MainWindow()
    combo = win.provider_combo
    combo.setCurrentIndex(combo.findData("openrouter"))
    win._on_provider_changed(combo.currentIndex())
    combo.setCurrentIndex(combo.findData("openai"))
    selected = win._get_active_model_id()
    release.set()
    drain(app)
    assert len(calls) == 1 and calls[0] != get_ident()
    assert win._get_active_model_id() == selected
    combo.setCurrentIndex(combo.findData("openrouter"))
    assert win._get_active_model_id() == "demo/saved"
    drain(app)
    assert len(calls) == 1
    win.close()


def test_key_changed_during_test(app, monkeypatch):
    """Ein altes positives Ergebnis darf einen geänderten Key nicht bestätigen."""
    calls = []

    def validate(client):
        calls.append(get_ident())
        return True

    monkeypatch.setattr(sd.OpenRouterClient, "validate_key", validate)
    dialog = sd.SettingsDialog()
    field = dialog._key_inputs["openrouter"]
    field.setText("demo")
    dialog._on_test_key("openrouter")
    dialog._on_test_key("openrouter")
    field.setText("neu")
    drain(app)
    assert len(calls) == 1 and calls[0] != get_ident()
    assert not dialog._status_labels["openrouter"].text()
    dialog._on_test_key("openrouter")
    drain(app)
    assert dialog._status_labels["openrouter"].text() == "Verbindung erfolgreich!"
    dialog.close()


def test_retry_after_fallback(app, monkeypatch):
    """Bei einem temporären Fehler nicht die Ersatzliste dauerhaft speichern."""
    responses = iter([
        mw.OpenRouterClient.FALLBACK_MODELS, [{"id": "demo/saved", "name": "B"}]
    ])
    monkeypatch.setattr(mw.OpenRouterClient, "get_available_models", lambda _: next(responses))
    win = mw.MainWindow()
    combo = win.provider_combo
    combo.setCurrentIndex(combo.findData("openrouter"))
    assert win._get_active_model_id() is None
    drain(app)
    assert win._get_active_model_id() == mw.OpenRouterClient.FALLBACK_MODELS[0]["id"]
    win._on_provider_changed(combo.currentIndex())
    drain(app)
    assert win._get_active_model_id() == "demo/saved"
    win.close()


def test_failed_validation(app, monkeypatch, caplog):
    """Ein Clientfehler gibt den Test-Button frei und loggt keinen Schlüssel."""
    def fail(client):
        raise RuntimeError("demo-example")

    monkeypatch.setattr(sd.OpenRouterClient, "validate_key", fail)
    dialog = sd.SettingsDialog()
    dialog._key_inputs["openrouter"].setText("demo-example")
    dialog._on_test_key("openrouter")
    drain(app)
    assert dialog._test_buttons["openrouter"].isEnabled()
    assert "fehlgeschlagen" in dialog._status_labels["openrouter"].text()
    assert "demo-example" not in caplog.text
    dialog.close()
