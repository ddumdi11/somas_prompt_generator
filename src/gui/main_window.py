"""Hauptfenster der SOMAS Prompt Generator App."""

import logging
import re
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QTextEdit, QMessageBox,
    QFrame, QApplication, QComboBox, QCheckBox, QTabWidget,
    QScrollArea, QMenu, QInputDialog, QSpinBox,
)
from PyQt6.QtCore import Qt, pyqtSlot, QEvent, QPoint, QThreadPool
from PyQt6.QtGui import QFont

from src.config.defaults import VideoInfo, SomasConfig, TimeRange
from src.core.youtube_client import resolve_video_info
from src.core.prompt_builder import (
    build_prompt, build_prompt_from_transcript,
    load_presets, get_preset_by_name, get_preset_by_id, PromptPreset,
    get_anti_monotony_hint,
    extract_claims_from_faktencheck, cap_claims, extract_core_thesis,
)
from src.core.linkedin_formatter import format_for_linkedin
from src.core.export import (
    export_to_markdown, get_suggested_filename, save_markdown, get_default_save_dir,
)
from src.core.api_client import (
    APIResponse, APIStatus, is_empty_content_error, is_truncated_finish_reason,
)
from src.core.api_worker import APIWorker
from src.core.debug_logger import DebugLogger, APP_VERSION
from src.core.rating_store import RatingStore, AnalysisRecord
from src.gui.rating_widget import RatingWidget
from src.gui.channel_dialog import ChannelRatingDialog
from src.core.perplexity_client import PerplexityClient
from src.core.openrouter_client import OpenRouterClient
from src.core.provider_query import ProviderQuery
from src.gui.collapsible_section import CollapsibleSection
from src.gui.model_selector import FilterableModelSelector, ModelData, extract_provider
from src.gui.transcript_widget import TranscriptInputWidget
from src.gui.provider_model_picker import ProviderModelPicker
from src.core.comparison_item import ComparisonConfig, ModelChoice
from src.core.comparison_worker import ComparisonWorker
from src.core.verification_item import VerificationConfig, VerificationResult
from src.core.verification_worker import VerificationWorker
from src.core.factcheck_plus_item import FactcheckPlusConfig, FactcheckPlusResult
from src.core.factcheck_plus_worker import FactcheckPlusWorker
from src.config.api_config import (
    load_providers, get_api_key, has_api_key,
    get_last_provider, get_last_model, save_last_selection,
    load_preferences, save_preferences,
)


logger = logging.getLogger(__name__)

# v0.13.0: Die SpinBox der Verifikations-Sektion bedeutet je nach Modus etwas
# anderes — Classic kappt die Behauptungsliste, Plus vergibt ein
# Deep-Research-Budget (die Auswahl trifft dort der PolicyScorer).
CLASSIC_SPIN_LABEL = "Max. zu prüfende Behauptungen:"
CLASSIC_SPIN_TOOLTIP = "0 = unbegrenzt (alle Behauptungen prüfen)."
PLUS_SPIN_LABEL = "Deep-Research-Budget:"
PLUS_SPIN_TOOLTIP = (
    "Wie viele Behauptungen maximal recherchiert werden. Die Auswahl trifft eine "
    "versionierte Policy nach argumentativem Gewicht — nicht die Reihenfolge der "
    "Liste. Jede ausgewählte Behauptung kostet einen eigenen API-Call."
)
DEFAULT_PLUS_BUDGET = 8
# Untergrenze 1: Ein Budget von 0 hieße „nichts recherchieren" — im Classic-Modus
# bedeutet die 0 dagegen „unbegrenzt". Zwei Bedeutungen, eine Box: die Grenzen
# wechseln daher mit dem Modus.
PLUS_BUDGET_RANGE = (1, 50)


def _is_truncated_finish_reason(finish_reason: str) -> bool:
    """Prüft, ob ein finish_reason eine abgeschnittene Antwort anzeigt.

    Dünner Delegat auf :func:`api_client.is_truncated_finish_reason` — die
    Trunkierungs-Werte leben seit v0.13.1 zentral dort, damit der GUI-Analysepfad
    und die Faktencheck-Plus-Stufen (``llm_stage``) nicht auseinanderdriften.

    Args:
        finish_reason: Der von der API gemeldete Stopp-Grund (kann leer sein).

    Returns:
        True, wenn die Antwort bei der Token-Grenze trunkiert wurde.
    """
    return is_truncated_finish_reason(finish_reason)


# Kürzungs-Prompt für Ergebnis-Nachbearbeitung (Teil 3: Zeichenlimit-Reihe)
REWORK_PROMPT_TEMPLATE = """Kürze die folgende SOMAS-Analyse auf EXAKT unter {max_chars} Zeichen.

REGELN:
1. Behalte ALLE Abschnitte (FRAMING, KERNTHESE, ELABORATION, IMPLIKATION, Modul)
2. Behalte die ### Überschriften exakt bei
3. Kürze innerhalb der Absätze: Streiche Füllwörter, vereinfache Sätze, entferne Redundanzen
4. Opfere lieber Detail-Tiefe als Struktur
5. Das Ergebnis MUSS unter {max_chars} Zeichen bleiben
6. Gib NUR die gekürzte Analyse aus — keinen Kommentar, keine Erklärung

AKTUELLE ZEICHENZAHL: {current_chars}
ZIEL: unter {max_chars} Zeichen ({over_chars} zu viel)

ANALYSE ZUM KÜRZEN:

{result_text}

\u26A0 ERINNERUNG: Maximale Ausgabelänge = {max_chars} Zeichen. Kürze dich lieber als zu überschreiten."""


# Status-Farben und Labels für API-Anzeige
STATUS_DISPLAY = {
    "idle": ("", "#808080", "Bereit"),
    "sending": ("", "#2196F3", "Sende..."),
    "processing": ("", "#FFC107", "Verarbeite..."),
    "received": ("", "#4CAF50", "Empfangen"),
    "error": ("", "#F44336", "Fehler"),
}


def parse_time_input(time_str: str) -> str | None:
    """Konvertiert MM:SS oder HH:MM:SS zu normalisiertem HH:MM:SS.

    Args:
        time_str: Zeiteingabe im Format MM:SS oder HH:MM:SS.

    Returns:
        Normalisiertes HH:MM:SS oder None bei ungültigem Format.
    """
    time_str = time_str.strip()

    # HH:MM:SS
    if re.match(r'^\d{1,2}:\d{2}:\d{2}$', time_str):
        parts = time_str.split(':')
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
        if m > 59 or s > 59:
            return None
        return f"{h:02d}:{m:02d}:{s:02d}"

    # MM:SS → 00:MM:SS
    if re.match(r'^\d{1,2}:\d{2}$', time_str):
        parts = time_str.split(':')
        m, s = int(parts[0]), int(parts[1])
        if m > 59 or s > 59:
            return None
        return f"00:{m:02d}:{s:02d}"

    return None


def time_to_seconds(time_str: str) -> int:
    """Konvertiert HH:MM:SS zu Gesamtsekunden.

    Args:
        time_str: Zeitangabe im Format HH:MM:SS.

    Returns:
        Gesamtsekunden.
    """
    parts = time_str.split(':')
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])


class MainWindow(QMainWindow):
    """Hauptfenster der SOMAS Prompt Generator Anwendung."""

    def __init__(self):
        super().__init__()
        self.video_info: VideoInfo | None = None
        self.video_info_source: str | None = None  # "youtube" | "transcript"
        self.config = SomasConfig()
        self.current_preset: PromptPreset | None = None

        # API-State
        self._api_worker: APIWorker | None = None
        self._api_providers = load_providers()
        self._last_api_response: APIResponse | None = None
        self._openrouter_raw_models: list[dict] = []
        self._models_loading = False

        # Modellvergleich-State (v0.9.0)
        self._comparison_worker: ComparisonWorker | None = None
        self._comparison_config: ComparisonConfig | None = None
        self._is_comparison_result: bool = False

        # Rating-System (SQLite)
        self._rating_store = RatingStore()
        self._current_analysis_id: int | None = None
        self._is_rework: bool = False

        # v0.11.0 (B2): Retry-Eskalation für ungültige/trunkierte Analysen.
        # Merkt sich den zuletzt gesendeten Analyse-Prompt + Kontext, um bei
        # Leak/Trunkierung genau EINMAL automatisch neu anzufordern.
        self._analysis_prompt: str = ""
        self._analysis_requires_faktencheck: bool = False
        self._analysis_retry_count: int = 0
        # Lauf-ID gegen verspätete/abgebrochene Antworten: cancel() stoppt nur
        # künftige Emits, ein bereits gequeuedes Signal darf aber nicht mehr
        # verarbeitet werden. Nur die Antwort mit aktueller ID gilt (0 = keiner aktiv).
        self._api_request_seq: int = 0
        self._api_active_request_id: int = 0

        # Custom Prompt Overrides (gesetzt durch PromptEditDialog)
        self._custom_system_prompt: str | None = None
        self._custom_module: str | None = None

        # User-Preset-Verwaltung
        from src.core.user_preset_store import UserPresetStore
        self._user_preset_store = UserPresetStore()
        self._show_user_presets: bool = False

        # Debug-Logger (Preference-gesteuert)
        prefs = load_preferences()
        self._debug_logger = DebugLogger(enabled=prefs.get("debug_logging", False))

        # Faktencheck-Verifikation-State (v0.10.0)
        self._verification_worker: VerificationWorker | None = None
        self._verification_max_claims: int = prefs.get("verification_max_claims", 10)
        # Analyse-Text OHNE Verifikationsabschnitt (Basis für Retry, v0.10.1)
        self._verification_base_text: str = ""

        # Faktencheck-Plus-State (v0.13.0). Eigener Worker und eigener
        # Budget-Wert: Die SpinBox zeigt je nach Modus das eine ODER das andere,
        # aber beide Werte bleiben erhalten und werden getrennt persistiert.
        self._factcheck_plus_worker: FactcheckPlusWorker | None = None
        # Lauf-ID gegen verspätete Callbacks (Muster: _api_active_request_id).
        # Beim Plus besonders nötig: Anders als der Classic-Worker meldet er auch
        # nach cancel() ein (gültiges) Teilergebnis — nach `wait()`-Timeout könnte
        # das sonst in eine bereits neue Analyse schreiben.
        self._plus_active_run_id: int = 0
        self._factcheck_plus_enabled: bool = prefs.get("factcheck_plus_enabled", False)
        self._factcheck_plus_budget: int = prefs.get(
            "factcheck_plus_budget", DEFAULT_PLUS_BUDGET
        )

        # Lade Presets mit Fehlerbehandlung
        try:
            self.presets = load_presets()
        except Exception as e:
            logger.error(f"Fehler beim Laden der Presets: {e}")
            self.presets = {}
            QMessageBox.critical(
                None,
                "Preset-Fehler",
                f"Presets konnten nicht geladen werden:\n{e}\n\n"
                "Die App startet mit deaktivierten Presets."
            )

        self._setup_ui()
        self._connect_signals()
        # Die Plus-Checkbox wird VOR dem Signal-Connect gesetzt, ihr Handler
        # feuert also nicht — die SpinBox einmalig auf den Modus einnorden.
        self._apply_spin_mode(self._factcheck_plus_enabled)
        self._on_preset_changed()  # Initialisiere mit erstem Preset
        self._restore_api_selection()  # Letzte Provider/Modell-Auswahl wiederherstellen
        self._check_batch_recovery()  # Unvollständige Batch-Sessions prüfen

    def _check_batch_recovery(self):
        """Prüft beim Start auf unvollständige Batch-Sessions und bietet Wiederherstellung an."""
        from src.core.batch_persistence import find_recoverable_sessions, load_session, delete_batch_session
        sessions = find_recoverable_sessions()
        if not sessions:
            return

        session = sessions[0]  # Neueste Session
        reply = QMessageBox.question(
            self,
            "Batch-Session wiederherstellen",
            f"Es wurde eine unvollständige Batch-Session gefunden "
            f"({session['item_count']} URLs, {session['timestamp']}).\n\n"
            "Möchten Sie die Ergebnisse wiederherstellen?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )

        if reply == QMessageBox.StandardButton.Yes:
            try:
                config, items = load_session(session["path"])
                from src.gui.batch_dialog import BatchDialog
                dialog = BatchDialog(
                    self, config, self._rating_store, self._debug_logger
                )
                dialog.batch_completed.connect(self._on_batch_completed)
                dialog.batch_dismissed.connect(self._on_batch_dismissed)
                dialog.load_recovered_items(items, session_dir=session["path"])
                dialog.show()
            except Exception as e:
                logger.warning("Batch-Recovery fehlgeschlagen: %s", e)
                delete_batch_session(session["path"])
        else:
            delete_batch_session(session["path"])

        # Weitere alte Sessions aufräumen
        for old_session in sessions[1:]:
            delete_batch_session(old_session["path"])

    def _setup_ui(self):
        """Initialisiert das UI-Layout."""
        self.setWindowTitle(f"SOMAS Prompt Generator v{APP_VERSION}")
        self.setMinimumSize(800, 700)

        # ScrollArea als Container (damit CollapsibleSections Platz erzwingen können)
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.setCentralWidget(scroll_area)

        central_widget = QWidget()
        scroll_area.setWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setSpacing(15)
        main_layout.setContentsMargins(20, 20, 20, 20)

        # Eingabe-Tabs: YouTube URL / Manuelles Transkript
        self.input_tabs = QTabWidget()

        # Tab 1: YouTube URL + Meta
        youtube_tab = QWidget()
        youtube_layout = QVBoxLayout(youtube_tab)
        youtube_layout.setContentsMargins(5, 10, 5, 5)
        youtube_layout.addLayout(self._create_url_section())
        youtube_layout.addWidget(self._create_meta_section())
        self.input_tabs.addTab(youtube_tab, "YouTube URL")

        # Tab 2: Manuelles Transkript
        self.transcript_widget = TranscriptInputWidget()
        self.input_tabs.addTab(self.transcript_widget, "Transkript")

        main_layout.addWidget(self.input_tabs)

        # Zeitbereich (optional, nur für YouTube-Tab sichtbar)
        self.time_range_section = self._create_time_range_section()
        main_layout.addWidget(self.time_range_section)

        # Fragen-Sektion
        main_layout.addWidget(self._create_questions_section())

        # Preset-Auswahl
        main_layout.addLayout(self._create_preset_section())

        # API-Modus
        main_layout.addWidget(self._create_api_section())

        # Generate + Batch Buttons
        generate_row = QHBoxLayout()
        self.btn_generate = QPushButton("Generate Prompt")
        self.btn_generate.setMinimumHeight(40)
        self.btn_generate.setEnabled(False)
        generate_row.addWidget(self.btn_generate, stretch=1)

        self.btn_batch = QPushButton("Batch-Modus...")
        self.btn_batch.setMinimumHeight(40)
        self.btn_batch.setToolTip("2\u20135 YouTube-URLs sequenziell analysieren")
        generate_row.addWidget(self.btn_batch)

        # v0.11.0 (B2): Abbrechen-Button f\u00fcr den laufenden Analyse-Call (auch f\u00fcr
        # den automatischen Retry). Nur w\u00e4hrend eines Laufs aktiv.
        self.btn_api_cancel = QPushButton("Abbrechen")
        self.btn_api_cancel.setMinimumHeight(40)
        self.btn_api_cancel.setEnabled(False)
        self.btn_api_cancel.setToolTip("Laufenden Analyse-Aufruf abbrechen")
        self.btn_api_cancel.clicked.connect(self._on_api_cancel)
        generate_row.addWidget(self.btn_api_cancel)
        main_layout.addLayout(generate_row)

        # Generierter Prompt
        main_layout.addWidget(self._create_prompt_section())

        # Analyse-Ergebnis
        main_layout.addWidget(self._create_result_section())

        # Export-Buttons
        main_layout.addLayout(self._create_export_section())

    def _create_url_section(self) -> QHBoxLayout:
        """Erstellt die URL-Eingabezeile."""
        layout = QHBoxLayout()

        label = QLabel("YouTube URL:")
        label.setMinimumWidth(100)
        layout.addWidget(label)

        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://www.youtube.com/watch?v=...")
        layout.addWidget(self.url_input)

        self.btn_get_meta = QPushButton("Get Meta")
        self.btn_get_meta.setMinimumWidth(100)
        layout.addWidget(self.btn_get_meta)

        return layout

    def _create_meta_section(self) -> CollapsibleSection:
        """Erstellt den Metadaten-Bereich als einklappbare Sektion."""
        section = CollapsibleSection("Quellen-Informationen")

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)

        self.meta_text = QTextEdit()
        self.meta_text.setMaximumHeight(100)
        self.meta_text.setPlaceholderText("Metadaten werden hier angezeigt...")
        layout.addWidget(self.meta_text)

        section.set_content_widget(content)
        self.meta_section = section
        return section

    def _create_time_range_section(self) -> CollapsibleSection:
        """Erstellt den Zeitbereich-Bereich als einklappbare Sektion."""
        section = CollapsibleSection("Zeitbereich (optional)")
        section.set_summary("Inaktiv")

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)

        # Haupt-Checkbox
        self.time_range_checkbox = QCheckBox("Nur Ausschnitt analysieren")
        layout.addWidget(self.time_range_checkbox)

        # Start/Ende-Eingabefelder
        time_layout = QHBoxLayout()
        time_layout.addWidget(QLabel("Start:"))
        self.time_start_edit = QLineEdit()
        self.time_start_edit.setPlaceholderText("00:00:00")
        self.time_start_edit.setMaximumWidth(100)
        time_layout.addWidget(self.time_start_edit)

        time_layout.addWidget(QLabel("Ende:"))
        self.time_end_edit = QLineEdit()
        self.time_end_edit.setPlaceholderText("00:00:00")
        self.time_end_edit.setMaximumWidth(100)
        time_layout.addWidget(self.time_end_edit)
        time_layout.addStretch()
        layout.addLayout(time_layout)

        # Kontext-Checkbox
        self.time_context_checkbox = QCheckBox(
            "Kontext des Gesamtvideos einbeziehen"
        )
        layout.addWidget(self.time_context_checkbox)

        # Initial deaktiviert
        self.time_start_edit.setEnabled(False)
        self.time_end_edit.setEnabled(False)
        self.time_context_checkbox.setEnabled(False)

        section.set_content_widget(content)
        section.collapse()  # Standard: eingeklappt
        self.time_range_section = section
        return section

    def _create_questions_section(self) -> QFrame:
        """Erstellt den Fragen-Bereich."""
        frame = QFrame()
        frame.setFrameStyle(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(frame)

        label = QLabel("FRAGEN (optional):")
        label.setFont(QFont("", -1, QFont.Weight.Bold))
        layout.addWidget(label)

        self.questions_text = QTextEdit()
        self.questions_text.setMaximumHeight(80)
        self.questions_text.setPlaceholderText("Anschlussfragen an die Analyse...")
        layout.addWidget(self.questions_text)

        return frame

    def _create_preset_section(self) -> QVBoxLayout:
        """Erstellt die Preset-Auswahl zweizeilig (Preset | Perspektive)."""
        outer = QVBoxLayout()
        outer.setSpacing(6)

        # --- Zeile 1: Preset-Dropdown + Anpassen-Button + Benutzerdefiniert-Checkbox ---
        row1 = QHBoxLayout()

        label = QLabel("Variante:")
        label.setMinimumWidth(60)
        row1.addWidget(label)

        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(150)
        for preset in self.presets.values():
            self.preset_combo.addItem(preset.name)
        row1.addWidget(self.preset_combo)

        # "Anpassen…" Button
        self.btn_prompt_edit = QPushButton("Anpassen\u2026")
        self.btn_prompt_edit.setToolTip(
            "System-Prompt und Modul-Vorgabe des Presets anpassen"
        )
        row1.addWidget(self.btn_prompt_edit)

        # Toggle-Checkbox: Standard ↔ Benutzerdefiniert
        self.user_presets_checkbox = QCheckBox("Benutzerdefiniert")
        self.user_presets_checkbox.setToolTip(
            "Zwischen Standard-Presets und eigenen gespeicherten Presets wechseln"
        )
        row1.addWidget(self.user_presets_checkbox)

        row1.addStretch()
        outer.addLayout(row1)

        # --- Zeile 2: Perspektive + Beschreibung + Lesezeit + Max-Zeichen ---
        row2 = QHBoxLayout()

        perspective_label = QLabel("Perspektive:")
        row2.addWidget(perspective_label)

        self.perspective_combo = QComboBox()
        self.perspective_combo.addItem("Neutral-Deskriptiv", "neutral")
        self.perspective_combo.addItem("Kritisch-Analytisch", "critical")
        self.perspective_combo.addItem("Empathisch-Rekonstruktiv", "empathic")
        self.perspective_combo.setMinimumWidth(180)
        row2.addWidget(self.perspective_combo)

        self.preset_description = QLabel("")
        self.preset_description.setStyleSheet("color: gray; font-style: italic;")
        row2.addWidget(self.preset_description)

        row2.addStretch()

        self.reading_time_label = QLabel("")
        self.reading_time_label.setStyleSheet(
            "background-color: #e8f4e8; padding: 4px 8px; border-radius: 4px;"
        )
        row2.addWidget(self.reading_time_label)

        self.max_chars_label = QLabel("")
        self.max_chars_label.setStyleSheet(
            "background-color: #e8e8f4; padding: 4px 8px; border-radius: 4px;"
        )
        row2.addWidget(self.max_chars_label)

        outer.addLayout(row2)

        return outer

    def _create_api_section(self) -> QFrame:
        """Erstellt den API-Modus-Bereich."""
        frame = QFrame()
        frame.setFrameStyle(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(frame)

        # Zeile 1: Checkbox
        self.api_checkbox = QCheckBox("API-Automatik aktivieren")
        layout.addWidget(self.api_checkbox)

        # Zeile 2: Provider + Modell + Settings
        controls_layout = QHBoxLayout()

        controls_layout.addWidget(QLabel("Provider:"))
        self.provider_combo = QComboBox()
        self.provider_combo.setMinimumWidth(150)
        for provider in self._api_providers.values():
            self.provider_combo.addItem(provider.name, provider.id)
        controls_layout.addWidget(self.provider_combo)

        self.model_label = QLabel("Modell:")
        controls_layout.addWidget(self.model_label)
        self.model_combo = QComboBox()
        self.model_combo.setMinimumWidth(380)
        controls_layout.addWidget(self.model_combo)

        # OpenRouter: FilterableModelSelector (Popup-Dropdown, initial versteckt)
        self.model_selector = FilterableModelSelector()
        self.model_selector.setVisible(False)
        controls_layout.addWidget(self.model_selector)

        self.btn_settings = QPushButton("Settings")
        self.btn_settings.setMaximumWidth(80)
        controls_layout.addWidget(self.btn_settings)

        controls_layout.addStretch()

        # Debug-Icon (nur sichtbar wenn Debug-Logging aktiv)
        self.debug_icon_label = QLabel("Debug")
        self.debug_icon_label.setStyleSheet("color: #FFC107; font-weight: bold;")
        self.debug_icon_label.setToolTip("Debug-Logging aktiv — Logs in %TEMP%/somas_debug/")
        self.debug_icon_label.setVisible(self._debug_logger.enabled)
        controls_layout.addWidget(self.debug_icon_label)

        # Status-Anzeige
        self.api_status_label = QLabel("Bereit")
        self.api_status_label.setStyleSheet(
            "padding: 4px 8px; border-radius: 4px; "
            "background-color: #f0f0f0; color: #808080;"
        )
        controls_layout.addWidget(self.api_status_label)

        layout.addLayout(controls_layout)

        # --- Modellvergleich (v0.9.0) ---
        self.compare_checkbox = QCheckBox("Zwei Modell-Analysen vergleichen")
        self.compare_checkbox.setToolTip(
            "Dasselbe Video von zwei Modellen analysieren lassen und ein "
            "drittes Modell eine Kurzbeschreibung erzeugen lassen."
        )
        layout.addWidget(self.compare_checkbox)

        self.compare_section = CollapsibleSection("Modellvergleich")
        compare_content = QWidget()
        compare_layout = QVBoxLayout(compare_content)
        compare_layout.setContentsMargins(0, 0, 0, 0)
        compare_layout.setSpacing(6)

        self.picker_a = ProviderModelPicker("Modell A (Analyse):", self._api_providers)
        self.picker_b = ProviderModelPicker("Modell B (Analyse):", self._api_providers)
        self.picker_synth = ProviderModelPicker(
            "Modell C (Zusammenfassung):", self._api_providers
        )
        compare_layout.addWidget(self.picker_a)
        compare_layout.addWidget(self.picker_b)
        compare_layout.addWidget(self.picker_synth)

        # Abbrechen-Button (nur während eines Laufs aktiv)
        cancel_row = QHBoxLayout()
        cancel_row.addStretch()
        self.btn_compare_cancel = QPushButton("Abbrechen")
        self.btn_compare_cancel.setEnabled(False)
        self.btn_compare_cancel.clicked.connect(self._on_compare_cancel)
        cancel_row.addWidget(self.btn_compare_cancel)
        compare_layout.addLayout(cancel_row)

        self.compare_section.set_content_widget(compare_content)
        self.compare_section.setVisible(False)
        layout.addWidget(self.compare_section)

        # --- Faktencheck-Verifikation (v0.10.0) ---
        self.verify_checkbox = QCheckBox("Behauptungen verifizieren (Faktencheck Stufe 2)")
        self.verify_checkbox.setToolTip(
            "Nach der Analyse die überprüfbaren Behauptungen automatisch von einem "
            "web-fähigen Modell prüfen lassen (Verdikt + Quelle pro Behauptung)."
        )
        layout.addWidget(self.verify_checkbox)

        self.verify_section = CollapsibleSection("Faktencheck-Verifikation")
        verify_content = QWidget()
        verify_layout = QVBoxLayout(verify_content)
        verify_layout.setContentsMargins(0, 0, 0, 0)
        verify_layout.setSpacing(6)

        self.verify_picker = ProviderModelPicker("Verifikationsmodell:", self._api_providers)
        verify_layout.addWidget(self.verify_picker)

        verify_hint = QLabel("Empfohlen: web-fähiges Modell (z. B. Perplexity Sonar).")
        verify_hint.setStyleSheet("color: gray; font-style: italic; font-size: 11px;")
        verify_layout.addWidget(verify_hint)

        # Web-Suche (:online) — nur für OpenRouter-Modelle wirksam
        self.verify_online_checkbox = QCheckBox("Web-Suche aktivieren (:online, nur OpenRouter)")
        self.verify_online_checkbox.setToolTip(
            "Das ':online'-Suffix aktiviert die modellspezifische Internetsuche "
            "(nur OpenRouter). Die Recherche-Qualität hängt stark vom Modell ab — "
            "dedizierte Such-Modelle (z. B. Perplexity Sonar) liefern oft bessere "
            "Quellen als allgemeine Modelle mit ':online'."
        )
        verify_layout.addWidget(self.verify_online_checkbox)

        # --- Faktencheck Plus (v0.13.0) — argumentgewichtete Recherche ---
        self.verify_plus_checkbox = QCheckBox(
            "Faktencheck Plus (argumentgewichtete Recherche)"
        )
        self.verify_plus_checkbox.setToolTip(
            "Prüft vorrangig zentrale, strittige und folgenreiche Behauptungen. "
            "Überspringt Basisfakten und dokumentiert die Auswahlkriterien.\n\n"
            "Kosten: Der Plus-Modus macht 3 + N API-Calls statt 1 (N = Budget) — "
            "Verfeinerung, Gewichtung und Recherche-Planung laufen über das "
            "Analyse-Modell, die Recherche pro Behauptung über das "
            "Verifikationsmodell."
        )
        self.verify_plus_checkbox.setChecked(self._factcheck_plus_enabled)
        verify_layout.addWidget(self.verify_plus_checkbox)

        verify_opts = QHBoxLayout()
        # Label und Bedeutung wechseln mit dem Modus: Classic kappt die Liste,
        # Plus vergibt ein Deep-Research-Budget (die Auswahl trifft der Scorer).
        self.verify_max_label = QLabel(CLASSIC_SPIN_LABEL)
        verify_opts.addWidget(self.verify_max_label)
        self.verify_max_spin = QSpinBox()
        self.verify_max_spin.setRange(0, 100)
        self.verify_max_spin.setValue(self._verification_max_claims)
        self.verify_max_spin.setToolTip(CLASSIC_SPIN_TOOLTIP)
        verify_opts.addWidget(self.verify_max_spin)
        verify_opts.addStretch()
        # Nur Stufe 2 auf den vorhandenen Behauptungen wiederholen (z. B. nach
        # Modellwechsel) — ohne erneuten Analyse-Lauf. Aktiv erst nach einem Lauf.
        self.btn_verify_retry = QPushButton("Verifikation erneut versuchen")
        self.btn_verify_retry.setEnabled(False)
        self.btn_verify_retry.setToolTip(
            "Prüft nur die bereits ermittelten Behauptungen erneut (mit dem aktuell "
            "gewählten Verifikationsmodell) — die Analyse wird nicht neu erstellt."
        )
        self.btn_verify_retry.clicked.connect(self._on_verify_retry)
        verify_opts.addWidget(self.btn_verify_retry)
        self.btn_verify_cancel = QPushButton("Abbrechen")
        self.btn_verify_cancel.setEnabled(False)
        self.btn_verify_cancel.clicked.connect(self._on_verify_cancel)
        verify_opts.addWidget(self.btn_verify_cancel)
        verify_layout.addLayout(verify_opts)

        self.verify_section.set_content_widget(verify_content)
        self.verify_section.setVisible(False)
        layout.addWidget(self.verify_section)

        # Initial: Controls deaktiviert bis Checkbox aktiv
        self._set_api_controls_enabled(False)

        return frame

    def _create_prompt_section(self) -> QFrame:
        """Erstellt den Prompt-Ausgabebereich."""
        frame = QFrame()
        frame.setFrameStyle(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(frame)

        # Header mit Copy-Button
        header_layout = QHBoxLayout()
        header_label = QLabel("GENERIERTER PROMPT")
        header_label.setFont(QFont("", -1, QFont.Weight.Bold))
        header_layout.addWidget(header_label)
        header_layout.addStretch()

        self.btn_copy_prompt = QPushButton("Copy")
        self.btn_copy_prompt.setMaximumWidth(80)
        header_layout.addWidget(self.btn_copy_prompt)
        layout.addLayout(header_layout)

        # Prompt-Textfeld (read-only)
        self.prompt_text = QTextEdit()
        self.prompt_text.setReadOnly(True)
        self.prompt_text.setMinimumHeight(150)
        self.prompt_text.setPlaceholderText("Der generierte Prompt erscheint hier...")
        layout.addWidget(self.prompt_text)

        return frame

    def _create_result_section(self) -> QFrame:
        """Erstellt den Analyse-Ergebnis-Bereich."""
        frame = QFrame()
        frame.setFrameStyle(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(frame)

        # Header mit Paste-Button
        header_layout = QHBoxLayout()
        header_label = QLabel("ANALYSE-ERGEBNIS")
        header_label.setFont(QFont("", -1, QFont.Weight.Bold))
        header_layout.addWidget(header_label)
        header_layout.addStretch()

        # Bewertungs-Widget (erscheint nach API-Response)
        self.rating_widget = RatingWidget()
        self.rating_widget.setVisible(False)
        header_layout.addWidget(self.rating_widget)

        # Kanal-Bewertung (erscheint nach API-Response wenn channel_name vorhanden)
        self.btn_channel_rating = QPushButton("Kanal bewerten")
        self.btn_channel_rating.setStyleSheet(
            "padding: 2px 8px; border: 1px solid #90CAF9; "
            "border-radius: 3px; background: #E3F2FD; "
            "color: #1565C0; font-size: 11px;"
        )
        self.btn_channel_rating.setVisible(False)
        self.btn_channel_rating.clicked.connect(self._on_channel_rating_clicked)
        header_layout.addWidget(self.btn_channel_rating)

        self.btn_paste_result = QPushButton("Paste")
        self.btn_paste_result.setMaximumWidth(80)
        header_layout.addWidget(self.btn_paste_result)
        layout.addLayout(header_layout)

        # Ergebnis-Textfeld
        self.result_text = QTextEdit()
        self.result_text.setMinimumHeight(150)
        self.result_text.setPlaceholderText("Analyse-Ergebnis hier einfügen...")
        layout.addWidget(self.result_text)

        # Zeichenzähler-Zeile mit Kürzen-Button
        counter_layout = QHBoxLayout()

        # Kürzen-Button (initial versteckt)
        self.btn_rework = QPushButton("\u2702 Kürzen lassen")
        self.btn_rework.setVisible(False)
        self.btn_rework.setToolTip(
            "Sendet das Ergebnis an das aktive Modell zur Kürzung auf das Preset-Limit"
        )
        self.btn_rework.setStyleSheet(
            "background-color: #FFF3E0; border: 1px solid #FFB74D; "
            "color: #E65100; padding: 4px 12px; border-radius: 4px; font-size: 11px;"
        )
        counter_layout.addWidget(self.btn_rework)

        counter_layout.addStretch()
        self.result_char_counter = QLabel("")
        self.result_char_counter.setStyleSheet("font-size: 11px; color: #888;")
        counter_layout.addWidget(self.result_char_counter)
        layout.addLayout(counter_layout)

        return frame

    def _create_export_section(self) -> QHBoxLayout:
        """Erstellt die Export-Buttons."""
        layout = QHBoxLayout()

        self.btn_export_linkedin = QPushButton("Export: LinkedIn")
        self.btn_export_markdown = QPushButton("Export: Markdown")
        self.btn_export_pdf = QPushButton("Export: PDF")
        self.btn_send_blog = QPushButton("An Blog senden")
        self.btn_send_blog.setToolTip(
            "Analyse als WordPress-Beitrag senden (Konfiguration unter Settings)"
        )

        # Quellen-Detail-Button (erscheint nach LinkedIn-Export)
        self.btn_sources_detail = QPushButton("Quellen (Details)")
        self.btn_sources_detail.setVisible(False)
        self._detailed_sources: str = ""

        # PDF vorerst deaktiviert (Phase 3)
        self.btn_export_pdf.setEnabled(False)

        layout.addWidget(self.btn_export_linkedin)
        layout.addWidget(self.btn_export_markdown)
        layout.addWidget(self.btn_export_pdf)
        layout.addWidget(self.btn_send_blog)
        layout.addWidget(self.btn_sources_detail)
        layout.addStretch()

        return layout

    def _connect_signals(self):
        """Verbindet Signals mit Slots."""
        self.btn_get_meta.clicked.connect(self._on_get_meta)
        self.btn_generate.clicked.connect(self._on_generate_prompt)
        self.btn_batch.clicked.connect(self._on_batch_mode)
        self.btn_copy_prompt.clicked.connect(self._on_copy_prompt)
        self.btn_paste_result.clicked.connect(self._on_paste_result)
        self.url_input.returnPressed.connect(self._on_get_meta)
        # Preset-Dropdown
        self.preset_combo.currentTextChanged.connect(self._on_preset_changed)
        self.btn_prompt_edit.clicked.connect(self._on_prompt_edit)
        self.user_presets_checkbox.toggled.connect(self._on_user_presets_toggle)
        # Rechtsklick-Kontextmenü für User-Preset-Verwaltung
        # QComboBox swallows right-click events, so we use an event filter
        self.preset_combo.installEventFilter(self)
        # Export-Buttons
        self.btn_export_linkedin.clicked.connect(self._on_export_linkedin)
        self.btn_export_markdown.clicked.connect(self._on_export_markdown)
        self.btn_send_blog.clicked.connect(self._on_send_to_wordpress)
        self.btn_sources_detail.clicked.connect(self._on_copy_sources_detail)
        # Input-Tabs (YouTube / Transkript)
        self.input_tabs.currentChanged.connect(self._on_input_tab_changed)
        self.transcript_widget.data_changed.connect(self._update_generate_enabled)
        # B4 (v0.16.0): Ersetzen eines nicht-leeren Transkripts = Quellenwechsel
        self.transcript_widget.transcript_replaced.connect(
            self._reset_source_bound_inputs
        )
        self.transcript_widget.data_changed.connect(
            lambda: self._update_transcript_tab_indicator(
                self.transcript_widget.has_valid_data()
            )
        )
        # Zeichenzähler am Ergebnis-Feld
        self.result_text.textChanged.connect(self._update_result_char_counter)
        # Kürzen-Button
        self.btn_rework.clicked.connect(self._on_rework_result)
        # Bewertungs-Widget
        self.rating_widget.rating_submitted.connect(self._on_rating_submitted)
        # Zeitbereich
        self.time_range_checkbox.toggled.connect(self._toggle_time_range_fields)
        self.time_start_edit.textChanged.connect(self._update_time_range_summary)
        self.time_end_edit.textChanged.connect(self._update_time_range_summary)
        self.time_context_checkbox.toggled.connect(self._update_time_range_summary)
        # API-Controls
        self.api_checkbox.toggled.connect(self._on_api_toggle)
        self.compare_checkbox.toggled.connect(self._on_compare_toggled)
        self.verify_checkbox.toggled.connect(self._on_verify_toggled)
        self.verify_max_spin.valueChanged.connect(self._on_verify_max_changed)
        self.verify_plus_checkbox.toggled.connect(self._on_verify_plus_toggled)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.model_selector.model_selected.connect(self._on_openrouter_model_selected)
        self.btn_settings.clicked.connect(self._on_settings)

    @pyqtSlot()
    def _on_preset_changed(self) -> None:
        """Handler für Preset-Auswahl."""
        # User-Preset-Modus: Lade Custom-Overrides aus gespeichertem Preset
        if self._show_user_presets:
            preset_id = self.preset_combo.currentData()
            user_preset = self._user_preset_store.get_by_id(preset_id) if preset_id else None
            if user_preset:
                self._custom_system_prompt = user_preset.system_prompt or None
                self._custom_module = user_preset.fixed_module
                # Basis-Preset für max_chars, reading_time etc. laden
                base = get_preset_by_name(user_preset.base_preset)
                if not base:
                    base = get_preset_by_id(user_preset.base_preset)
                self.current_preset = base
                if base:
                    self.preset_description.setText(
                        f"Benutzerdefiniert \u2013 basiert auf: {base.name}"
                    )
                    self.reading_time_label.setText(
                        f"Lesezeit: {base.reading_time_display}"
                    )
                    self.max_chars_label.setText(
                        f"Max: {base.max_chars_display} Zeichen"
                    )
                self._update_prompt_edit_button_style()
            self._check_web_search_compatibility()
            self._update_result_char_counter()
            return

        # Standard-Preset: Custom-Overrides zurücksetzen
        self._custom_system_prompt = None
        self._custom_module = None
        self._update_prompt_edit_button_style()

        preset_name = self.preset_combo.currentText()
        self.current_preset = get_preset_by_name(preset_name)

        if self.current_preset:
            # Beschreibung aktualisieren
            self.preset_description.setText(self.current_preset.description)
            # Lesezeit aktualisieren
            self.reading_time_label.setText(
                f"Lesezeit: {self.current_preset.reading_time_display}"
            )
            # Max-Zeichen aktualisieren (nutzt max_chars_display Property)
            self.max_chars_label.setText(
                f"Max: {self.current_preset.max_chars_display} Zeichen"
            )
            # Perspektive auf Preset-Default setzen
            perspective_index = self.perspective_combo.findData(
                self.current_preset.perspective
            )
            if perspective_index >= 0:
                self.perspective_combo.setCurrentIndex(perspective_index)
            # Model-Hint anzeigen (z.B. bei Research-Preset)
            if self.current_preset.show_model_hint and self.current_preset.model_hint_message:
                QMessageBox.information(
                    self, "Preset-Hinweis", self.current_preset.model_hint_message
                )
        else:
            # Keine Presets verfügbar
            self.preset_description.setText("Keine Presets verfügbar")
            self.reading_time_label.setText("")
            self.max_chars_label.setText("")

        # Zeichenzähler aktualisieren (Limit könnte sich geändert haben)
        self._update_result_char_counter()

        # Web-Search-Kompatibilität prüfen
        if self.api_checkbox.isChecked():
            self._check_web_search_compatibility()

    @pyqtSlot(int)
    def _on_input_tab_changed(self, index: int) -> None:
        """Handler für Tab-Wechsel zwischen YouTube und Transkript."""
        is_youtube = index == 0
        # Zeitbereich nur für YouTube-Tab sinnvoll
        self.time_range_section.setVisible(is_youtube)
        self._update_generate_enabled()

    def _update_transcript_tab_indicator(self, has_content: bool) -> None:
        """Zeigt/versteckt den grünen Punkt am Transkript-Tab."""
        tab_index = 1  # Transkript-Tab
        if has_content:
            self.input_tabs.setTabText(tab_index, "Transkript \u25cf")
        else:
            self.input_tabs.setTabText(tab_index, "Transkript")

    @pyqtSlot()
    def _update_generate_enabled(self) -> None:
        """Aktualisiert den Enable-Status des Generate-Buttons."""
        if self._api_worker and self._api_worker.isRunning():
            self.btn_generate.setEnabled(False)
            return
        if self.input_tabs.currentIndex() == 0:
            has_youtube_meta = (
                self.video_info is not None
                and self.video_info_source == "youtube"
            )
            self.btn_generate.setEnabled(has_youtube_meta)
        else:
            self.btn_generate.setEnabled(
                self.transcript_widget.has_valid_data()
            )

    @pyqtSlot(bool)
    def _toggle_time_range_fields(self, enabled: bool) -> None:
        """Aktiviert/deaktiviert die Zeitbereich-Eingabefelder."""
        self.time_start_edit.setEnabled(enabled)
        self.time_end_edit.setEnabled(enabled)
        self.time_context_checkbox.setEnabled(enabled)
        if not enabled:
            self.time_start_edit.clear()
            self.time_end_edit.clear()
            self.time_context_checkbox.setChecked(False)
        self._update_time_range_summary()

    @pyqtSlot()
    def _update_time_range_summary(self) -> None:
        """Aktualisiert die Zusammenfassung im Zeitbereich-Header."""
        if not self.time_range_checkbox.isChecked():
            self.time_range_section.set_summary("Inaktiv")
            return
        start = self.time_start_edit.text() or "00:00"
        end = self.time_end_edit.text() or "?"
        context = " (mit Kontext)" if self.time_context_checkbox.isChecked() else ""
        self.time_range_section.set_summary(
            f"{start} – {end}{context}", color="#2E7D32"
        )

    @pyqtSlot()
    def _update_result_char_counter(self) -> None:
        """Aktualisiert den Zeichenzähler unter dem Ergebnis-Feld."""
        text = self.result_text.toPlainText()
        char_count = len(text)

        if not text.strip():
            self.result_char_counter.setText("")
            self.btn_rework.setVisible(False)
            return

        # Limit aus aktuellem Preset holen
        max_chars = 0
        preset_name = ""
        if self.current_preset:
            max_chars = self.current_preset.max_chars or 0
            preset_name = self.current_preset.name

        if max_chars == 0:
            # Unbegrenztes Preset (z.B. Research) — nur Zeichenzahl zeigen
            self.result_char_counter.setText(f"{char_count:,} Zeichen")
            self.result_char_counter.setStyleSheet("font-size: 11px; color: #888;")
            self.btn_rework.setVisible(False)
            return

        # Ampel-Logik
        ratio = char_count / max_chars

        if ratio <= 0.9:
            color = "#2E7D32"
            icon = "\u2713"
        elif ratio <= 1.0:
            color = "#F57F17"
            icon = "\u26A0"
        else:
            color = "#C62828"
            icon = "\u2717"

        # Anzeige-Text
        if ratio > 1.0:
            over = char_count - max_chars
            display = (
                f"{icon} {char_count:,} / {max_chars:,} Zeichen ({preset_name})"
                f" \u2014 {over:,} \u00fcber Limit"
            )
        else:
            display = f"{icon} {char_count:,} / {max_chars:,} Zeichen ({preset_name})"

        self.result_char_counter.setText(display)
        self.result_char_counter.setStyleSheet(
            f"font-size: 11px; color: {color};"
            f" font-weight: {'bold' if ratio > 1.0 else 'normal'};"
        )

        # Kürzen-Button: nur bei Überschreitung UND aktiver API
        show_rework = (
            ratio > 1.0
            and self.api_checkbox.isChecked()
            and not (self._api_worker and self._api_worker.isRunning())
        )
        self.btn_rework.setVisible(show_rework)

    @pyqtSlot()
    def _on_get_meta(self):
        """Handler für 'Get Meta' Button."""
        # Defensiv: laufende Verifikation abbrechen, damit ihr Callback nicht
        # in die neue Analyse hineinschreibt (Stale-State / Race-Condition).
        # Gilt für beide Wege — Plus läuft deutlich länger und ist damit umso
        # eher noch aktiv, wenn der Nutzer schon das nächste Video lädt.
        for worker in (self._verification_worker, self._factcheck_plus_worker):
            if worker and worker.isRunning():
                worker.cancel()
                worker.wait(2000)
        # Lauf-ID hochzählen: Der Plus-Worker meldet auch nach cancel() sein
        # Teilergebnis. Steckt er noch in einem Claim-Call, läuft `wait()` ins
        # Timeout und das Signal käme NACH dem Quellenwechsel — es würde in die
        # neue Analyse schreiben. Ab hier gehören alle laufenden Plus-Callbacks
        # zu einem toten Lauf und werden verworfen.
        self._plus_active_run_id += 1

        url = self.url_input.text().strip()
        if not url:
            QMessageBox.warning(self, "Fehler", "Bitte eine YouTube-URL eingeben.")
            return

        # B4: Nur ein echter Quellenwechsel leert Fragen/Rahmung — wer vor dem
        # ersten Video der Sitzung schon eine Frage tippt, behält sie (PO).
        had_source = self.video_info is not None

        try:
            self.video_info = resolve_video_info(url)
            self.video_info_source = "youtube"
            if had_source:
                self._reset_source_bound_inputs()
            self._display_meta()
            self._clear_stale_sources()
            self.btn_generate.setEnabled(True)

            # Transkript-Brücke: YouTube-Transkript in Transkript-Tab übernehmen
            if self.video_info.transcript:
                self.transcript_widget.set_auto_transcript(
                    transcript=self.video_info.transcript,
                    title=self.video_info.title,
                    author=self.video_info.channel,
                    url=self.video_info.url,
                )
                self._update_transcript_tab_indicator(has_content=True)
            else:
                # Altes Transkript entfernen (verhindert Stale-State)
                self.transcript_widget.clear()
                self._update_transcript_tab_indicator(has_content=False)

            # Stale Analyse-Ergebnis entfernen (vom vorherigen Video)
            self.result_text.clear()
            self._last_api_response = None
            self.rating_widget.reset()
            self.rating_widget.setVisible(False)
            self.btn_channel_rating.setVisible(False)
            self._current_analysis_id = None
            # Verifikations-Retry für das alte Video verfällt.
            self._verification_base_text = ""
            self.btn_verify_retry.setEnabled(False)
        except ValueError as e:
            QMessageBox.critical(self, "Fehler", str(e))
            logger.error(f"Fehler beim Abrufen der Metadaten: {e}")

    def _display_meta(self):
        """Zeigt die Video-Metadaten im Textfeld an."""
        if not self.video_info:
            return

        meta_text = (
            f"Titel: {self.video_info.title}\n"
            f"Kanal: {self.video_info.channel}\n"
            f"Dauer: {self.video_info.duration_formatted}\n"
            f"URL: {self.video_info.url}"
        )

        # Kanal-Meta anzeigen wenn Preference aktiv
        channel_meta = self._get_channel_meta_display(self.video_info.channel)
        if channel_meta:
            meta_text += f"\n{channel_meta}"

        self.meta_text.setText(meta_text)

        # Zusammenfassung setzen und einklappen
        title_short = self.video_info.title[:40]
        if len(self.video_info.title) > 40:
            title_short += "…"
        transcript_status = (
            "Transkript \u2713" if self.video_info.transcript else "Kein Transkript"
        )
        self.meta_section.set_summary(
            f"\u2713 {title_short} \u00b7 {self.video_info.channel} "
            f"\u00b7 {self.video_info.duration_formatted} \u00b7 {transcript_status}",
            color="#2E7D32",
        )
        self.meta_section.collapse()

    @pyqtSlot()
    def _on_batch_mode(self):
        """Öffnet den Batch-Verarbeitungsdialog."""
        from src.core.batch_item import BatchConfig
        from src.gui.batch_dialog import BatchDialog

        provider_id = self.provider_combo.currentData()
        if not provider_id:
            QMessageBox.warning(self, "Provider fehlt", "Bitte Provider wählen.")
            return

        api_key = get_api_key(provider_id)
        if not api_key:
            QMessageBox.warning(
                self, "API-Key fehlt",
                f"Kein API-Key für {self.provider_combo.currentText()} konfiguriert.\n"
                "Bitte in den Einstellungen hinterlegen.",
            )
            return

        model_id = self._get_active_model_id()
        if not model_id:
            QMessageBox.warning(self, "Modell fehlt", "Bitte ein Modell auswählen.")
            return

        config = BatchConfig(
            provider_id=provider_id,
            model_id=model_id,
            model_name=self._get_model_display_name(model_id),
            preset_name=self.current_preset.name if self.current_preset else "Standard",
            perspective=self.perspective_combo.currentData() or "neutral",
            depth=self.config.depth,
            language=self.config.language,
            api_key=api_key,
        )

        dialog = BatchDialog(
            self, config, self._rating_store, self._debug_logger
        )
        dialog.batch_completed.connect(self._on_batch_completed)
        dialog.batch_dismissed.connect(self._on_batch_dismissed)
        dialog.show()

    def _on_batch_completed(self):
        """Callback wenn alle Batch-Items verarbeitet wurden."""
        logger.info("Batch-Verarbeitung abgeschlossen")

    def _on_batch_dismissed(self):
        """Callback wenn Batch-Dialog geschlossen wird."""
        logger.info("Batch-Dialog geschlossen")

    @pyqtSlot()
    def _on_generate_prompt(self):
        """Handler für 'Generate Prompt' Button."""
        # Modellvergleich aktiv → eigener Pfad
        if self.compare_checkbox.isChecked():
            self._start_comparison()
            return

        # Verifikation aktiv → Vorab-Validierung (Modell/Key/Web-Hinweis)
        if self.verify_checkbox.isChecked() and not self._verification_preflight():
            return

        # Transcript-Tab aktiv → eigene Generierungslogik
        if self.input_tabs.currentIndex() == 1:
            self._generate_from_transcript()
            return

        if not self.video_info or self.video_info_source != "youtube":
            QMessageBox.warning(self, "Fehler", "Bitte zuerst Metadaten abrufen.")
            return

        # Bewertungswidgets zurücksetzen
        self.rating_widget.reset()
        self.rating_widget.setVisible(False)
        self.btn_channel_rating.setVisible(False)
        self._current_analysis_id = None

        # Zeitbereich validieren und setzen
        if self.time_range_checkbox.isChecked():
            start = parse_time_input(self.time_start_edit.text())
            end = parse_time_input(self.time_end_edit.text())

            if not start or not end:
                QMessageBox.warning(
                    self, "Zeitbereich ungültig",
                    "Bitte Start und Ende im Format MM:SS oder HH:MM:SS eingeben."
                )
                return

            if time_to_seconds(start) >= time_to_seconds(end):
                QMessageBox.warning(
                    self, "Zeitbereich ungültig",
                    "Start muss vor Ende liegen."
                )
                return

            # Ende auf Videodauer begrenzen
            if self.video_info and self.video_info.duration > 0:
                if time_to_seconds(end) > self.video_info.duration:
                    dur = self.video_info.duration
                    end = f"{dur // 3600:02d}:{(dur % 3600) // 60:02d}:{dur % 60:02d}"
                    self.time_end_edit.setText(end)
                    QMessageBox.information(
                        self, "Zeitbereich angepasst",
                        f"Ende wurde auf die Videodauer "
                        f"({self.video_info.duration_formatted}) begrenzt."
                    )
                    # Nach Clamping erneut prüfen: Start < neues Ende
                    if time_to_seconds(start) >= time_to_seconds(end):
                        QMessageBox.warning(
                            self, "Zeitbereich ungültig",
                            "Start liegt nach der Videodauer — "
                            "bitte Zeitbereich korrigieren."
                        )
                        return

            self.config.time_range = TimeRange(
                start=start,
                end=end,
                include_context=self.time_context_checkbox.isChecked(),
                video_duration_formatted=(
                    self.video_info.duration_formatted
                    if self.video_info and self.video_info.duration > 0
                    else ""
                ),
            )
        else:
            self.config.time_range = None

        questions = self.questions_text.toPlainText()

        # Verwende das ausgewählte Preset und Perspektive
        preset_name = self.current_preset.name if self.current_preset else None
        perspective = self.perspective_combo.currentData()

        # Anti-Monotonie: Hint berechnen falls letzte Module identisch waren
        recent_modules = self._rating_store.get_recent_modules(3)
        anti_monotony_hint = get_anti_monotony_hint(recent_modules)

        # Verifikation erzwingt das FAKTENCHECK-Modul (liefert die Behauptungsliste)
        effective_module = (
            "FAKTENCHECK" if self.verify_checkbox.isChecked() else self._custom_module
        )

        # Wenn Transkript vorhanden → transkript-aware Prompt bauen
        if self.video_info.transcript:
            # Transkript aus dem Transcript-Widget holen (könnte editiert worden sein)
            transcript_data = self.transcript_widget.get_data()
            transcript_text = (
                transcript_data["transcript"]
                if transcript_data and transcript_data.get("transcript")
                else self.video_info.transcript
            )

            prompt = build_prompt_from_transcript(
                title=self.video_info.title,
                author=self.video_info.channel,
                transcript=transcript_text,
                config=self.config,
                url=self.video_info.url,
                questions=questions,
                preset_name=preset_name,
                is_auto_transcript=True,
                perspective=perspective,
                anti_monotony_hint=anti_monotony_hint,
                custom_system_prompt=self._custom_system_prompt,
                custom_module=effective_module,
                video_published=self.video_info.published,  # v0.15.0 Zeitanker
            )
        else:
            # Kein Transkript → nur URL/Metadaten (bisheriges Verhalten)
            prompt = build_prompt(
                self.video_info, self.config, questions, preset_name,
                perspective=perspective,
                anti_monotony_hint=anti_monotony_hint,
                custom_system_prompt=self._custom_system_prompt,
                custom_module=effective_module,
            )

        self.prompt_text.setText(prompt)

        # Zeige Zeichenzahl im Prompt-Header
        char_count = len(prompt)
        max_chars = self.current_preset.max_chars if self.current_preset else 2800
        logger.info(f"Prompt generiert: {char_count} Zeichen (Max: {max_chars})")

        # API-Automatik: Falls aktiv, automatisch API-Call starten
        if self.api_checkbox.isChecked():
            self._start_api_call(
                prompt, require_faktencheck=(effective_module == "FAKTENCHECK")
            )

    def _generate_from_transcript(self) -> None:
        """Generiert einen SOMAS-Prompt aus manuellem Transkript."""
        # Bewertungswidgets zurücksetzen
        self.rating_widget.reset()
        self.rating_widget.setVisible(False)
        self.btn_channel_rating.setVisible(False)
        self._current_analysis_id = None

        data = self.transcript_widget.get_data()
        if not data:
            QMessageBox.warning(
                self, "Fehlende Eingaben",
                "Bitte Titel und Transkript eingeben."
            )
            return

        # VideoInfo für Export-Kompatibilität erstellen
        self.video_info = VideoInfo(
            title=data["title"],
            channel=data["author"],
            duration=0,
            url=data["url"] or "",
        )
        self.video_info_source = "transcript"

        # Kein Zeitbereich bei Transkript-Modus
        self.config.time_range = None

        questions = self.questions_text.toPlainText()
        preset_name = self.current_preset.name if self.current_preset else None
        perspective = self.perspective_combo.currentData()

        # Anti-Monotonie: Hint berechnen falls letzte Module identisch waren
        recent_modules = self._rating_store.get_recent_modules(3)
        anti_monotony_hint = get_anti_monotony_hint(recent_modules)

        # Verifikation erzwingt das FAKTENCHECK-Modul (liefert die Behauptungsliste)
        effective_module = (
            "FAKTENCHECK" if self.verify_checkbox.isChecked() else self._custom_module
        )

        prompt = build_prompt_from_transcript(
            title=data["title"],
            author=data["author"],
            transcript=data["transcript"],
            config=self.config,
            url=data["url"],
            questions=questions,
            preset_name=preset_name,
            is_auto_transcript=self.transcript_widget.is_auto_source(),
            perspective=perspective,
            anti_monotony_hint=anti_monotony_hint,
            custom_system_prompt=self._custom_system_prompt,
            custom_module=effective_module,
            is_bundle=self.transcript_widget.is_bundle(),  # v0.16.0
            framing=self.transcript_widget.get_framing(),
        )
        self.prompt_text.setText(prompt)

        char_count = len(prompt)
        logger.info(
            f"Transkript-Prompt generiert: {char_count} Zeichen, "
            f"{data['word_count']} Wörter Transkript"
        )

        # API-Automatik
        if self.api_checkbox.isChecked():
            self._start_api_call(
                prompt, require_faktencheck=(effective_module == "FAKTENCHECK")
            )

    @pyqtSlot()
    def _on_copy_prompt(self):
        """Kopiert den generierten Prompt in die Zwischenablage."""
        prompt = self.prompt_text.toPlainText()
        if prompt:
            clipboard = QApplication.clipboard()
            clipboard.setText(prompt)
            # Kurzes visuelles Feedback
            original_text = self.btn_copy_prompt.text()
            self.btn_copy_prompt.setText("Copied!")
            self.btn_copy_prompt.setEnabled(False)
            # Nach 1 Sekunde zurücksetzen
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(1000, lambda: self._reset_copy_button(original_text))

    def _reset_copy_button(self, text: str):
        """Setzt den Copy-Button zurück."""
        self.btn_copy_prompt.setText(text)
        self.btn_copy_prompt.setEnabled(True)

    @pyqtSlot()
    def _on_paste_result(self):
        """Fügt Text aus der Zwischenablage ins Ergebnis-Feld ein."""
        clipboard = QApplication.clipboard()
        text = clipboard.text()
        if text:
            self.result_text.setText(text)

    @pyqtSlot()
    def _on_export_linkedin(self):
        """Exportiert das Analyse-Ergebnis für LinkedIn (Unicode-formatiert)."""
        result = self.result_text.toPlainText()
        if not result:
            QMessageBox.warning(self, "Fehler", "Kein Analyse-Ergebnis vorhanden.")
            return

        # Stale-Daten zurücksetzen vor neuem Export-Versuch
        self._detailed_sources = ""
        self.btn_sources_detail.setVisible(False)

        try:
            # Konvertiere zu LinkedIn-Format (mit Post-Header aus Video-Metadaten)
            video_title = self.video_info.title if self.video_info else ""
            video_channel = self.video_info.channel if self.video_info else ""

            # API-Modell/Provider-Info für Header
            model_name = ""
            provider_name = ""
            if self._last_api_response:
                model_name = self._get_model_display_name(
                    self._last_api_response.model_used
                )
                provider_name = self._last_api_response.provider_used

            # Quellen aus API-Response (z.B. Perplexity citations)
            api_citations = None
            if self._last_api_response and self._last_api_response.citations:
                api_citations = self._last_api_response.citations

            logger.info(f"LinkedIn-Export: {len(result)} Zeichen Eingabe")
            linkedin_text, detailed_sources = format_for_linkedin(
                result, video_title, video_channel, model_name, provider_name,
                citations=api_citations,
            )
            logger.info(f"LinkedIn-Export: {len(linkedin_text)} Zeichen Ausgabe")

            # In Zwischenablage kopieren
            clipboard = QApplication.clipboard()
            clipboard.setText(linkedin_text)
            logger.info("LinkedIn-Export: In Zwischenablage kopiert")

            # Detail-Quellen speichern und Button anzeigen
            self._detailed_sources = detailed_sources
            self.btn_sources_detail.setVisible(bool(detailed_sources))

            # Visuelles Feedback
            self._show_button_feedback(self.btn_export_linkedin, "Copied!")

        except Exception as e:
            logger.error(f"LinkedIn-Export fehlgeschlagen: {e}")
            QMessageBox.critical(self, "Fehler", f"LinkedIn-Export fehlgeschlagen:\n{e}")

    @pyqtSlot()
    def _on_export_markdown(self):
        """Exportiert das Analyse-Ergebnis als Markdown-Datei."""
        from PyQt6.QtWidgets import QFileDialog

        result = self.result_text.toPlainText()
        if not result:
            QMessageBox.warning(self, "Fehler", "Kein Analyse-Ergebnis vorhanden.")
            return

        # Modellvergleich: bereits vollständiges Dokument → ohne Header speichern
        if self._is_comparison_result:
            self._export_comparison_markdown(result)
            return

        # Dateiname vorschlagen (sanitized für sichere Dateinamen)
        preset_name = self.current_preset.name if self.current_preset else ""
        suggested = get_suggested_filename(self.video_info, preset_name)
        default_name = str(get_default_save_dir() / f"{suggested}.md")

        # Datei-Dialog
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Markdown exportieren",
            default_name,
            "Markdown Files (*.md);;All Files (*)"
        )

        if file_path:
            try:
                # API-Modell/Provider-Info und Quellen
                model_name = ""
                provider_name = ""
                sources = None
                if self._last_api_response:
                    model_name = self._get_model_display_name(
                        self._last_api_response.model_used
                    )
                    provider_name = self._last_api_response.provider_used
                    if self._last_api_response.citations:
                        sources = self._last_api_response.citations

                export_to_markdown(
                    result, self.video_info, file_path,
                    model_name, provider_name, sources,
                )
                self._show_button_feedback(self.btn_export_markdown, "Saved!")
            except Exception as e:
                QMessageBox.critical(self, "Fehler", f"Export fehlgeschlagen: {e}")
                logger.error(f"Markdown-Export fehlgeschlagen: {e}")

    @pyqtSlot()
    def _on_send_to_wordpress(self) -> None:
        """Öffnet den WordPress-Sende-Dialog mit der aktuellen Analyse."""
        result = self.result_text.toPlainText().strip()
        if not result:
            QMessageBox.warning(self, "An Blog senden", "Kein Analyse-Ergebnis vorhanden.")
            return

        from src.gui.wordpress_dialog import WordPressSendDialog
        from src.core.youtube_client import extract_video_id, build_thumbnail_urls

        suggested_title = self.video_info.title if self.video_info else ""

        # Beitragsbild: YouTube-Thumbnail als Fallback-Kette [maxres, hq, sd].
        # Nur bei echter YouTube-Quelle: video_info_source explizit prüfen, damit
        # ein im Transkript-Feld eingetragener YouTube-Link NICHT versehentlich ein
        # Beitragsbild erzeugt (Transkript-Modus → kein Bild).
        thumbnail_urls: list[str] = []
        video_id = ""
        if (
            self.video_info_source == "youtube"
            and self.video_info
            and self.video_info.url
        ):
            video_id = extract_video_id(self.video_info.url) or ""
            if video_id:
                thumb = build_thumbnail_urls(video_id)
                thumbnail_urls = [thumb["maxres"], thumb["hq"], thumb["sd"]]

        dialog = WordPressSendDialog(
            result, suggested_title,
            thumbnail_urls=thumbnail_urls, video_id=video_id, parent=self,
        )
        dialog.exec()

    def _export_comparison_markdown(self, content: str) -> None:
        """Speichert das fertige Vergleichs-Markdown ohne zusätzlichen Header."""
        from PyQt6.QtWidgets import QFileDialog
        from src.core.export import sanitize_filename

        title = self.video_info.title if self.video_info else "SOMAS"
        base = sanitize_filename(title) if title else "SOMAS"
        default_path = str(get_default_save_dir() / f"{base}_Modellvergleich.md")

        file_path, _ = QFileDialog.getSaveFileName(
            self, "Modellvergleich exportieren", default_path,
            "Markdown Files (*.md);;All Files (*)",
        )
        if not file_path:
            return
        try:
            save_markdown(content, title, file_path)
            self._show_button_feedback(self.btn_export_markdown, "Saved!")
        except Exception as e:
            QMessageBox.critical(self, "Fehler", f"Export fehlgeschlagen: {e}")
            logger.error(f"Vergleichs-Export fehlgeschlagen: {e}")

    @pyqtSlot()
    def _on_copy_sources_detail(self) -> None:
        """Kopiert die Detail-Quellen (mit vollen URLs) in die Zwischenablage."""
        if not self._detailed_sources:
            return

        clipboard = QApplication.clipboard()
        clipboard.setText(self._detailed_sources)
        logger.info("Detail-Quellen in Zwischenablage kopiert")

        # Visuelles Feedback
        self._show_button_feedback(self.btn_sources_detail, "Copied!")

    @pyqtSlot()
    def _on_rework_result(self) -> None:
        """Sendet das Ergebnis zur Kürzung an das aktive Modell."""
        result_text = self.result_text.toPlainText()
        if not result_text:
            return

        max_chars = self.current_preset.max_chars if self.current_preset else 0
        if max_chars == 0:
            return

        current_chars = len(result_text)
        over_chars = current_chars - max_chars

        # Kürzungs-Prompt bauen
        rework_prompt = REWORK_PROMPT_TEMPLATE.format(
            max_chars=max_chars,
            current_chars=current_chars,
            over_chars=over_chars,
            result_text=result_text,
        )

        logger.info(
            f"Rework gestartet: {current_chars} → Ziel {max_chars} "
            f"({over_chars} über Limit)"
        )

        # Button deaktivieren während der Verarbeitung
        self.btn_rework.setEnabled(False)
        self.btn_rework.setText("\u2702 Wird gekürzt...")

        # Flag setzen NACH Validierung, direkt vor API-Call
        self._is_rework = True
        # API-Call starten (nutzt bestehende Infrastruktur)
        self._start_api_call(rework_prompt)

    # --- API-Methoden ---

    def _get_model_display_name(self, model_id: str) -> str:
        """Gibt den Anzeigenamen für eine Modell-ID zurück."""
        for provider in self._api_providers.values():
            for model in provider.models:
                if model.id == model_id:
                    return model.name
        return model_id

    def _get_active_model_id(self) -> str | None:
        """Gibt die Model-ID des aktuell sichtbaren Modell-Selectors zurück."""
        provider_id = self.provider_combo.currentData()
        if provider_id == "openrouter":
            return self.model_selector.get_selected_model_id()
        return self.model_combo.currentData()

    def _convert_to_model_data(self, raw_models: list[dict]) -> list[ModelData]:
        """Konvertiert Roh-Modell-Dicts (von OpenRouter) zu ModelData-Objekten."""
        result = []
        for m in raw_models:
            try:
                price_prompt = float(m.get("pricing_prompt") or "0")
                price_completion = float(m.get("pricing_completion") or "0")
            except (ValueError, TypeError):
                price_prompt = 0.0
                price_completion = 0.0

            price_input = price_prompt * 1_000_000
            price_output = price_completion * 1_000_000

            result.append(ModelData(
                id=m["id"],
                name=m.get("name", m["id"].split("/")[-1]),
                provider=extract_provider(m["id"]),
                context_length=m.get("context_length", 0) or 0,
                price_input=price_input,
                price_output=price_output,
                is_free=(price_prompt == 0 and price_completion == 0),
            ))
        return result

    def _load_dynamic_models(self, provider_id: str) -> None:
        """OpenRouter-Katalog pro Sitzung einmal laden, bei Fehler erneut versuchen."""
        if self._models_loading:
            return
        if not self._openrouter_raw_models or (
            self._openrouter_raw_models is OpenRouterClient.FALLBACK_MODELS
        ):
            key = get_api_key(provider_id)
            if key:
                self._models_loading = True
                self.model_selector.set_models([])
                self.model_selector.search_field.setReadOnly(True)
                self.model_selector.search_field.setText("Modelle werden geladen…")
                task = ProviderQuery(
                    provider_id, lambda: OpenRouterClient(key).get_available_models()
                )
                task.result.finished.connect(self._models_loaded)
                QThreadPool.globalInstance().start(task)
                return
        self._show_models(provider_id)

    @pyqtSlot(str, object)
    def _models_loaded(self, provider_id: str, models: list[dict] | None) -> None:
        """Verspätete Antworten dürfen keinen anderen Provider umstellen."""
        from src.config.api_config import ProviderModel

        self._models_loading = False
        self.model_selector.search_field.setReadOnly(False)
        if models and all(
            isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
            and isinstance(m.get("name"), str) for m in models
        ):
            self._openrouter_raw_models = models
            self._api_providers[provider_id].models = [
                ProviderModel(id=m["id"], name=m["name"], description=m.get("description", ""))
                for m in models
            ]
        if self.provider_combo.currentData() == provider_id:
            self._show_models(provider_id)

    def _show_models(self, provider_id: str) -> None:
        """Katalog oder statische Liste mit gespeicherter Auswahl anzeigen."""
        provider = self._api_providers[provider_id]
        # Roh-Daten zu ModelData konvertieren und an Widget übergeben
        model_data_list = self._convert_to_model_data(
            self._openrouter_raw_models or [
                {
                    "id": m.id, "name": m.name,
                    "context_length": 0,
                    "pricing_prompt": "0", "pricing_completion": "0",
                }
                for m in provider.models
            ]
        )
        self.model_selector.set_models(model_data_list)

        # Letztes Modell wiederherstellen oder Default
        last_model = get_last_model(provider_id)
        if last_model:
            self.model_selector.set_selected_model_id(last_model)
        elif provider.default_model:
            self.model_selector.set_selected_model_id(provider.default_model)
        # Fallback: falls gespeichertes Modell nicht mehr verfügbar
        if not self.model_selector.get_selected_model_id() and model_data_list:
            self.model_selector.set_selected_model_id(model_data_list[0].id)

    def _set_api_controls_enabled(self, enabled: bool) -> None:
        """Aktiviert/deaktiviert die API-Controls (Provider, Modell, Settings)."""
        self.provider_combo.setEnabled(enabled)
        self.model_combo.setEnabled(enabled)
        self.model_selector.setEnabled(enabled)
        self.btn_settings.setEnabled(enabled)

    @pyqtSlot(bool)
    def _on_api_toggle(self, checked: bool) -> None:
        """Handler für API-Checkbox."""
        self._set_api_controls_enabled(checked)
        if checked:
            self._check_api_key_configured()
        else:
            self._update_api_status("idle")

    def _check_api_key_configured(self) -> None:
        """Prüft ob ein API-Key für den aktuellen Provider konfiguriert ist."""
        provider_id = self.provider_combo.currentData()
        if provider_id and not has_api_key(provider_id):
            self._update_api_status("error")
            self.api_status_label.setText("Kein API-Key")
            QMessageBox.information(
                self,
                "API-Key fehlt",
                f"Kein API-Key für {self.provider_combo.currentText()} konfiguriert.\n\n"
                "Bitte über 'Settings' einen Key eingeben.",
            )

    @pyqtSlot(int)
    def _on_provider_changed(self, index: int) -> None:
        """Handler für Provider-Dropdown-Änderung."""
        provider_id = self.provider_combo.currentData()
        if not provider_id or provider_id not in self._api_providers:
            return

        provider = self._api_providers[provider_id]

        if provider_id == "openrouter":
            # OpenRouter: FilterableModelSelector anzeigen
            self.model_combo.setVisible(False)
            self.model_label.setVisible(False)
            self.model_selector.setVisible(True)

            if provider.supports_dynamic_models:
                self._load_dynamic_models(provider_id)
            else:
                self._show_models(provider_id)
        else:
            # Andere Provider: Standard-QComboBox
            self.model_combo.setVisible(True)
            self.model_label.setVisible(True)
            self.model_selector.setVisible(False)

            self.model_combo.blockSignals(True)
            self.model_combo.clear()
            for model in provider.models:
                self.model_combo.addItem(
                    f"{model.name} - {model.description}", model.id
                )

            # Letztes Modell wiederherstellen oder Default
            last_model = get_last_model(provider_id)
            if last_model:
                for i in range(self.model_combo.count()):
                    if self.model_combo.itemData(i) == last_model:
                        self.model_combo.setCurrentIndex(i)
                        break
            else:
                for i in range(self.model_combo.count()):
                    if self.model_combo.itemData(i) == provider.default_model:
                        self.model_combo.setCurrentIndex(i)
                        break

            self.model_combo.blockSignals(False)

        # Key-Status prüfen wenn API aktiv
        if self.api_checkbox.isChecked():
            if has_api_key(provider_id):
                self._update_api_status("idle")
            else:
                self._update_api_status("error")
                self.api_status_label.setText("Kein API-Key")

            # Web-Search-Kompatibilität prüfen
            self._check_web_search_compatibility()

    @pyqtSlot(str)
    def _on_openrouter_model_selected(self, model_id: str) -> None:
        """Handler für FilterableModelSelector-Auswahl."""
        provider_id = self.provider_combo.currentData()
        if provider_id and model_id:
            save_last_selection(provider_id, model_id)

    @pyqtSlot(int)
    def _on_model_changed(self, _index: int) -> None:
        """Handler für Modell-Dropdown-Änderung (Perplexity QComboBox)."""
        # Auswahl speichern
        provider_id = self.provider_combo.currentData()
        model_id = self.model_combo.currentData()
        if provider_id and model_id:
            save_last_selection(provider_id, model_id)

    def _check_web_search_compatibility(self) -> None:
        """Prüft ob das aktuelle Preset Web-Search braucht und der Provider es bietet."""
        if not self.current_preset or not self.current_preset.requires_web_search:
            return

        provider_id = self.provider_combo.currentData()
        if not provider_id or provider_id not in self._api_providers:
            return

        provider = self._api_providers[provider_id]
        if provider.supports_web_search:
            return  # Alles gut

        # Ersten Web-Search-fähigen Provider dynamisch ermitteln
        web_search_provider_name = None
        web_search_index = None
        for i in range(self.provider_combo.count()):
            pid = self.provider_combo.itemData(i)
            if pid in self._api_providers and self._api_providers[pid].supports_web_search:
                web_search_provider_name = self._api_providers[pid].name
                web_search_index = i
                break

        if web_search_provider_name:
            hint = f"Möchtest du zu {web_search_provider_name} wechseln?"
        else:
            hint = "Es ist kein Web-Search-fähiger Provider konfiguriert."

        reply = QMessageBox.warning(
            self,
            "Web-Search erforderlich",
            f'Das Preset "{self.current_preset.name}" erfordert ein Modell mit '
            f"Web-Search-Fähigkeit.\n\n"
            f"Der aktuelle Provider ({provider.name}) unterstützt kein Web-Search. "
            f"Die Analyse wird ohne Recherche-Zugriff wahrscheinlich unzuverlässig.\n\n"
            f"{hint}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )

        if reply == QMessageBox.StandardButton.Yes and web_search_index is not None:
            self.provider_combo.setCurrentIndex(web_search_index)

    @pyqtSlot()
    def _on_settings(self) -> None:
        """Öffnet den Settings-Dialog für API-Key-Verwaltung."""
        from src.gui.settings_dialog import SettingsDialog
        dialog = SettingsDialog(self)
        if dialog.exec():
            # Nach Speichern: Key-Status prüfen
            if self.api_checkbox.isChecked():
                provider_id = self.provider_combo.currentData()
                if provider_id and has_api_key(provider_id):
                    self._update_api_status("idle")
                else:
                    self._update_api_status("error")
                    self.api_status_label.setText("Kein API-Key")

            # Debug-Logger-Status aktualisieren
            prefs = load_preferences()
            self._debug_logger.enabled = prefs.get("debug_logging", False)
            self.debug_icon_label.setVisible(self._debug_logger.enabled)

    def _restore_api_selection(self) -> None:
        """Stellt die letzte Provider/Modell-Auswahl wieder her."""
        last_provider = get_last_provider()
        for i in range(self.provider_combo.count()):
            if self.provider_combo.itemData(i) == last_provider:
                self.provider_combo.setCurrentIndex(i)
                break
        # Manuell triggern (falls Index bereits 0 war, feuert kein Signal)
        self._on_provider_changed(self.provider_combo.currentIndex())

    def _update_api_status(self, status: str) -> None:
        """Aktualisiert die Status-Anzeige."""
        _, color, text = STATUS_DISPLAY.get(status, ("", "#808080", status))
        self.api_status_label.setText(text)
        self.api_status_label.setStyleSheet(
            f"padding: 4px 8px; border-radius: 4px; "
            f"background-color: {color}22; color: {color};"
        )

    def _start_api_call(
        self, prompt: str, require_faktencheck: bool = False, is_retry: bool = False
    ) -> None:
        """Startet einen API-Call im Worker-Thread.

        Args:
            prompt: Der zu sendende Analyse-Prompt.
            require_faktencheck: True, wenn dieser Lauf FAKTENCHECK erzwingt (der
                Struktur-Validator prüft dann zusätzlich den FAKTENCHECK-Block).
            is_retry: True, wenn dies der automatische Wiederholungsversuch (B2)
                ist — dann wird der Retry-Zähler nicht zurückgesetzt.
        """
        provider_id = self.provider_combo.currentData()
        model_id = self._get_active_model_id()

        if not provider_id or not model_id:
            return

        # v0.11.0 (B2): Kontext für einen möglichen Auto-Retry merken.
        self._analysis_prompt = prompt
        self._analysis_requires_faktencheck = require_faktencheck
        if not is_retry:
            self._analysis_retry_count = 0

        # v0.11.0: neue Lauf-ID vergeben (gegen verspätete/abgebrochene Antworten).
        self._api_request_seq += 1
        current_request_id = self._api_request_seq
        self._api_active_request_id = current_request_id

        api_key = get_api_key(provider_id)
        if not api_key:
            self._update_api_status("error")
            self.api_status_label.setText("Kein API-Key")
            QMessageBox.warning(
                self,
                "API-Key fehlt",
                f"Kein API-Key für {self.provider_combo.currentText()} konfiguriert.",
            )
            return

        # Laufenden Worker abbrechen
        if self._api_worker and self._api_worker.isRunning():
            self._api_worker.cancel()
            self._api_worker.wait(2000)

        # Client erstellen
        if provider_id == "perplexity":
            client = PerplexityClient(api_key)
        elif provider_id == "openrouter":
            client = OpenRouterClient(api_key)
        elif provider_id == "anthropic":
            from src.core.anthropic_client import AnthropicClient
            client = AnthropicClient(api_key)
        elif provider_id == "openai":
            from src.core.openai_client import OpenAIClient
            client = OpenAIClient(api_key)
        else:
            self._update_api_status("error")
            self.api_status_label.setText("Provider nicht unterstützt")
            return

        # Debug-Meta zusammenbauen
        debug_meta = {
            "app_version": APP_VERSION,
            "preset_name": self.current_preset.name if self.current_preset else "",
            "depth": self.config.depth,
            "language": self.config.language,
            "api_mode": "automatic",
            "video_url": self.video_info.url if self.video_info else "",
            "video_title": self.video_info.title if self.video_info else "",
            "questions": self.questions_text.toPlainText(),
        }

        # Worker starten
        self._api_worker = APIWorker(
            client, prompt, model_id,
            debug_logger=self._debug_logger,
            debug_meta=debug_meta,
        )
        # Response/Error mit der Lauf-ID verbinden, damit eine verspätete Antwort
        # eines überholten/abgebrochenen Laufs verworfen werden kann.
        self._api_worker.status_changed.connect(self._on_api_status_changed)
        self._api_worker.response_received.connect(
            lambda resp, rid=current_request_id: self._on_api_response(resp, rid)
        )
        self._api_worker.error_occurred.connect(
            lambda msg, rid=current_request_id: self._on_api_error(msg, rid)
        )
        self._api_worker.start()

        # UI während API-Call sperren; Abbrechen-Button aktivieren.
        self.btn_generate.setEnabled(False)
        self.btn_generate.setText("API-Aufruf läuft...")
        self.btn_api_cancel.setEnabled(True)

    @pyqtSlot(str)
    def _on_api_status_changed(self, status: str) -> None:
        """Handler für API-Statusänderungen."""
        self._update_api_status(status)

    def _on_api_response(
        self, response: APIResponse, request_id: int | None = None
    ) -> None:
        """Handler für erfolgreiche API-Antwort.

        Args:
            response: Die API-Antwort.
            request_id: Lauf-ID (via Lambda gebunden). Gehört sie nicht zum aktuell
                aktiven Lauf (z.B. nach Abbruch/Neustart), wird die Antwort
                verworfen. ``None`` (direkter Aufruf, z.B. Test) überspringt die Prüfung.
        """
        # v0.11.0: verspätete/abgebrochene Antwort verwerfen (Race nach cancel()).
        if request_id is not None and request_id != self._api_active_request_id:
            logger.info("Verwerfe verspätete/abgebrochene API-Antwort")
            return
        self._last_api_response = response
        self._is_comparison_result = False
        # Neues Analyse-Ergebnis → alter Retry-Stand ungültig (wird neu gesetzt,
        # falls die Verifikation für diesen Lauf läuft).
        self.btn_verify_retry.setEnabled(False)
        self.btn_api_cancel.setEnabled(False)  # Lauf beendet
        self._clear_stale_sources()

        from src.core.prompt_builder import (
            strip_reasoning_preamble, looks_like_reasoning_leak,
            validate_analysis_structure,
        )

        # Rework (reine Kürzung): keine Struktur-/Retry-Logik, nur anzeigen.
        if self._is_rework:
            display_content, was_stripped = strip_reasoning_preamble(response.content)
            self.result_text.setText(display_content)
            if was_stripped or looks_like_reasoning_leak(display_content):
                self._warn_reasoning_leak(was_stripped)
            self._is_rework = False
            self._update_generate_enabled()
            self.btn_generate.setText("Generate Prompt")
            self.btn_rework.setText("✂ Kürzen lassen")
            self.btn_rework.setEnabled(True)
            return

        # v0.11.0 (B2): Qualitäts-Gate + Eskalation für frische Analysen. Prüfe
        # (a) Trunkierung via finish_reason UND (b) Struktur/Trunkierung via
        # Validator auf dem preamble-bereinigten Text. Bei Leak/Trunkierung/
        # fehlender Struktur wird EINMAL sichtbar neu angefordert (statt eine
        # kosmetisch reparierte Scheinanalyse anzuzeigen).
        display_content, was_stripped = strip_reasoning_preamble(response.content)
        truncated = _is_truncated_finish_reason(response.finish_reason)
        validation = validate_analysis_structure(
            display_content, require_faktencheck=self._analysis_requires_faktencheck
        )
        if truncated or not validation.ok:
            reason = (
                "Antwort abgeschnitten (Token-Limit)" if truncated
                else validation.reason
            )
            self._escalate_failed_analysis(reason)
            return

        # --- gültige, vollständige Analyse ---
        # Der ROH-Content in `response` bleibt für DB-Speicherung und Faktencheck-
        # Verifikation unverändert (dort hilft die vollständige Behauptungsliste).
        self.result_text.setText(display_content)
        if was_stripped or looks_like_reasoning_leak(display_content):
            self._warn_reasoning_leak(was_stripped)

        logger.info(
            f"API-Antwort: {len(response.content)} Zeichen, "
            f"{response.tokens_used} Tokens ({response.model_used}, "
            f"finish_reason={response.finish_reason or '-'})"
        )

        # Analyse in Datenbank speichern + Bewertungs-Widget aktivieren
        self._save_analysis_record(response)
        self.rating_widget.reset()
        self.rating_widget.set_visible_after_analysis(True)
        # Kanal-Button zeigen wenn channel_name vorhanden
        channel_name = self._get_current_channel_name()
        self.btn_channel_rating.setVisible(bool(channel_name))
        # Automatisch speichern wenn Custom-Overrides aktiv
        has_custom = any([self._custom_system_prompt, self._custom_module])
        if has_custom:
            self._autosave_user_preset()

        # UI entsperren
        self._update_generate_enabled()
        self.btn_generate.setText("Generate Prompt")

        # Faktencheck-Verifikation (Stufe 2): nur auf gültiger, nicht-trunkierter
        # Analyse (durch das Gate oben garantiert).
        self._maybe_start_verification(response)

        # Rework-Button zurücksetzen
        self.btn_rework.setText("\u2702 Kürzen lassen")
        self.btn_rework.setEnabled(True)

    def _warn_reasoning_leak(self, was_stripped: bool) -> None:
        """Weist nicht-fatal darauf hin, dass der Output rohes Reasoning enthielt.

        Manche Modelle (z.B. einzelne Reasoning-Varianten) schreiben ihren
        Denkprozess statt der reinen Analyse in den Content. Der Hinweistext
        unterscheidet, ob tatsächlich ein Vorspann entfernt wurde
        (``was_stripped=True``) oder der Text nur heuristisch verdächtig wirkt,
        aber UNVERÄNDERT angezeigt wird.

        Args:
            was_stripped: True, wenn strip_reasoning_preamble() einen Vorspann
                entfernt hat; False, wenn nur die Heuristik angeschlagen hat.
        """
        intro = (
            "Das gewählte Modell hat vermutlich Teile seines Denkprozesses "
            "(„Reasoning“) in die Antwort geschrieben. "
        )
        if was_stripped:
            detail = (
                "Ein vorangestellter Reasoning-Block wurde automatisch entfernt; "
                "der angezeigte Text kann aber noch Reste enthalten."
            )
        else:
            detail = (
                "Der angezeigte Text wurde NICHT automatisch verändert – bitte "
                "prüfe ihn auf eingestreute Denkschritte."
            )
        tip = (
            "\n\nTipp: Ein anderes Modell liefert für diese Analyse meist ein "
            "saubereres Ergebnis."
        )
        QMessageBox.warning(
            self,
            "Hinweis: Modell-Reasoning erkannt",
            intro + detail + tip,
        )

    def _escalate_failed_analysis(self, reason: str) -> None:
        """Eskaliert eine ungültige/trunkierte Analyse (v0.11.0, B2).

        Fordert genau EINMAL automatisch neu an (sichtbar + abbrechbar). Bei
        erneutem Fehlschlag wird die Analyse als „Modelllauf fehlgeschlagen"
        gemeldet — es wird bewusst KEINE kosmetisch reparierte Scheinanalyse
        angezeigt (Grundsatz: lieber offener Fehlschlag).

        Args:
            reason: Kurzbegründung (Trunkierung oder Validator-Grund).
        """
        # Guard: kein Auto-Retry, wenn der Lauf abgebrochen wurde (active_id == 0,
        # _analysis_prompt geleert). Defense-in-depth zusätzlich zum Request-ID-Riegel
        # in _on_api_response/_on_api_error.
        if (
            self._analysis_retry_count < 1
            and self._analysis_prompt
            and self._api_active_request_id != 0
        ):
            self._analysis_retry_count += 1
            logger.warning(
                f"Analyse ungültig ({reason}) — automatischer Retry "
                f"{self._analysis_retry_count}/1"
            )
            # Keine Scheinanalyse zeigen; sichtbaren Fortschritt setzen.
            self.result_text.setPlainText(
                f"⏳ Die Antwort war ungültig ({reason}).\n\n"
                "Automatischer erneuter Versuch läuft … (kann abgebrochen werden)."
            )
            self._start_api_call(
                self._analysis_prompt,
                require_faktencheck=self._analysis_requires_faktencheck,
                is_retry=True,
            )
            # btn_generate-Text nach _start_api_call überschreiben, damit der Retry
            # klar erkennbar ist (_start_api_call setzt „API-Aufruf läuft...").
            self.btn_generate.setText("Erneuter Versuch läuft…")
            return

        self._handle_failed_analysis(reason)

    def _handle_failed_analysis(self, reason: str) -> None:
        """Zeigt einen offenen Fehlschlag statt einer reparierten Scheinanalyse.

        v0.11.0 (B2): Wird nach einem erfolglosen Auto-Retry aufgerufen. Die
        Analyse wird NICHT gespeichert und die Faktencheck-Verifikation NICHT
        gestartet.

        Args:
            reason: Kurzbegründung des Fehlschlags.
        """
        logger.error(f"Modelllauf fehlgeschlagen (nach Retry): {reason}")
        self.result_text.setPlainText(
            "⚠ Modelllauf fehlgeschlagen — keine gültige Analyse.\n\n"
            f"Grund: {reason}\n\n"
            "Die Antwort war auch nach einem erneuten Versuch unvollständig oder "
            "enthielt statt der Analyse Arbeitsnotizen. Es wird bewusst KEINE "
            "reparierte Teil-Analyse angezeigt (eine abgeschnittene "
            "Behauptungsliste wäre für den Faktencheck irreführend).\n\n"
            "Bitte ein anderes Modell wählen und erneut ausführen."
        )
        self.api_status_label.setText(
            "Modelllauf fehlgeschlagen — anderes Modell wählen"
        )
        # Terminaler Zustand: Abbrechen aus (der Leer-Inhalt-Pfad deaktiviert ihn
        # nicht vorab, der Trunkierungspfad schon — hier zentral für beide).
        self.btn_api_cancel.setEnabled(False)
        self._update_generate_enabled()
        self.btn_generate.setText("Generate Prompt")
        self.btn_rework.setEnabled(True)
        QMessageBox.warning(
            self,
            "Modelllauf fehlgeschlagen",
            "Die Analyse ist auch nach einem automatischen erneuten Versuch "
            f"ungültig geblieben.\n\nGrund: {reason}\n\n"
            "Es wird bewusst keine kosmetisch reparierte Teil-Analyse angezeigt. "
            "Bitte ein anderes Modell wählen.",
        )

    @pyqtSlot()
    def _on_api_cancel(self) -> None:
        """Bricht den laufenden Analyse-Call ab (auch den Auto-Retry, B2)."""
        if self._api_worker and self._api_worker.isRunning():
            self._api_worker.cancel()
            logger.info("Analyse-Call vom Benutzer abgebrochen")
        # Aktiven Lauf invalidieren: eine evtl. schon gequeuedte Antwort/Fehler
        # wird in _on_api_response/_on_api_error verworfen. Weitere Auto-Retries
        # für diesen Lauf unterbinden — Retry-Kontext vollständig neutralisieren,
        # damit weder eine verspätete Antwort noch eine Eskalation einen neuen
        # Auto-Retry auslöst (auch während des laufenden Auto-Retrys wirksam).
        self._api_active_request_id = 0
        self._analysis_retry_count = 1
        self._analysis_prompt = ""
        self.btn_api_cancel.setEnabled(False)
        self.api_status_label.setText("Abgebrochen")
        self._update_generate_enabled()
        self.btn_generate.setText("Generate Prompt")

    def _on_api_error(
        self, error_message: str, request_id: int | None = None
    ) -> None:
        """Handler für API-Fehler.

        Args:
            error_message: Die Fehlermeldung.
            request_id: Lauf-ID (via Lambda gebunden). Ein Fehler aus einem
                überholten/abgebrochenen Lauf wird verworfen (kein Dialog nach
                „Abgebrochen"). ``None`` (direkter Aufruf) überspringt die Prüfung.
        """
        # v0.11.0: verspäteten/abgebrochenen Fehler verwerfen (Race nach cancel()).
        if request_id is not None and request_id != self._api_active_request_id:
            logger.info("Verwerfe verspäteten/abgebrochenen API-Fehler")
            return

        # Leer-Inhalt (HTTP 200, aber Content leer — Reasoning fraß das Budget) ist
        # DERSELBE Fehlermodus wie eine Trunkierung. Statt hartem Dialog denselben
        # Eskalationspfad wie ungültige/trunkierte Analysen: 1× sichtbarer Auto-Retry,
        # dann offener „Modelllauf fehlgeschlagen" (Fehlertext inkl. finish_reason
        # bleibt als Grund erhalten). Nur für frische Analysen, nicht für Rework.
        if not self._is_rework and is_empty_content_error(error_message):
            logger.warning(f"Leer-Inhalt → Eskalationspfad: {error_message}")
            self._escalate_failed_analysis(error_message)
            return

        logger.error(f"API-Fehler: {error_message}")
        self.api_status_label.setText(f"Fehler: {error_message[:50]}")
        self.btn_api_cancel.setEnabled(False)
        QMessageBox.warning(self, "API-Fehler", error_message)

        # Rework-Flag zurücksetzen (sonst bleibt es nach Fehler hängen)
        self._is_rework = False

        # UI entsperren
        self._update_generate_enabled()
        self.btn_generate.setText("Generate Prompt")

        # Rework-Button zurücksetzen
        self.btn_rework.setText("\u2702 Kürzen lassen")
        self.btn_rework.setEnabled(True)

    # ── Modellvergleich (v0.9.0) ──────────────────────────────────────

    @pyqtSlot(bool)
    def _on_compare_toggled(self, checked: bool) -> None:
        """Blendet den Modellvergleich ein/aus (gegenseitiger Ausschluss mit Einzel-API)."""
        self.compare_section.setVisible(checked)
        if checked:
            self.compare_section.expand()
            if self.api_checkbox.isChecked():
                self.api_checkbox.setChecked(False)
            self.api_checkbox.setEnabled(False)
            # Gegenseitiger Ausschluss mit der Faktencheck-Verifikation
            if self.verify_checkbox.isChecked():
                self.verify_checkbox.setChecked(False)
            self.verify_checkbox.setEnabled(False)
            self.btn_generate.setText("Modellvergleich starten")
        else:
            self.api_checkbox.setEnabled(True)
            self.verify_checkbox.setEnabled(True)
            self.btn_generate.setText("Generate Prompt")

    def _set_comparison_running(self, running: bool) -> None:
        """Sperrt/entsperrt Controls während eines Vergleichslaufs."""
        self.btn_generate.setEnabled(not running)
        self.btn_compare_cancel.setEnabled(running)
        self.compare_checkbox.setEnabled(not running)
        self.btn_batch.setEnabled(not running)
        self.picker_a.set_enabled(not running)
        self.picker_b.set_enabled(not running)
        self.picker_synth.set_enabled(not running)
        if running:
            self.btn_generate.setText("Vergleich läuft…")
        else:
            self.btn_generate.setText(
                "Modellvergleich starten"
                if self.compare_checkbox.isChecked()
                else "Generate Prompt"
            )

    def _start_comparison(self) -> None:
        """Validiert die Auswahl und startet den ComparisonWorker."""
        if self._comparison_worker and self._comparison_worker.isRunning():
            return

        sel_a = self.picker_a.get_selection()
        sel_b = self.picker_b.get_selection()
        sel_s = self.picker_synth.get_selection()
        if not (sel_a and sel_b and sel_s):
            QMessageBox.warning(
                self, "Modelle fehlen",
                "Bitte für alle drei Picker (A, B, Synthese) ein Modell wählen.",
            )
            return

        # API-Keys prüfen (kein Start bei fehlendem Key)
        missing = sorted({
            (ch.provider_name or ch.provider_id)
            for ch in (sel_a, sel_b, sel_s)
            if not get_api_key(ch.provider_id)
        })
        if missing:
            QMessageBox.warning(
                self, "API-Key fehlt",
                "Kein API-Key für: " + ", ".join(missing) + ".\n"
                "Bitte in den Einstellungen hinterlegen.",
            )
            return

        # A==B Hinweis (kein echter Vergleich)
        if sel_a.provider_id == sel_b.provider_id and sel_a.model_id == sel_b.model_id:
            reply = QMessageBox.question(
                self, "Identische Modelle",
                "Modell A und B sind identisch — das ist kein echter Vergleich.\n"
                "Trotzdem fortfahren?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        config = self._build_comparison_config(sel_a, sel_b, sel_s)
        if not config:
            return

        # Ergebnisbereich zurücksetzen
        self.result_text.clear()
        self._is_comparison_result = False
        self._last_api_response = None
        self.rating_widget.setVisible(False)
        self.btn_channel_rating.setVisible(False)
        self._current_analysis_id = None

        worker = ComparisonWorker(
            config, rating_store=self._rating_store, debug_logger=self._debug_logger
        )
        worker.step_status_changed.connect(self._on_compare_step)
        worker.metadata_loaded.connect(self._on_compare_meta)
        worker.analysis_completed.connect(self._on_compare_analysis)
        worker.synthesis_completed.connect(self._on_compare_synth)
        worker.comparison_finished.connect(self._on_compare_finished)
        worker.error_occurred.connect(self._on_compare_error)
        worker.finished.connect(lambda: self._set_comparison_running(False))

        self._comparison_worker = worker
        self._comparison_config = config
        self._set_comparison_running(True)
        self.compare_section.set_summary("Vergleich gestartet…", color="#1565C0")
        worker.start()

    def _build_comparison_config(self, sel_a, sel_b, sel_s) -> ComparisonConfig | None:
        """Baut die ComparisonConfig aus dem aktiven Eingabetab."""
        preset_name = self.current_preset.name if self.current_preset else "Standard"
        perspective = self.perspective_combo.currentData() or "neutral"
        questions = self.questions_text.toPlainText()

        if self.input_tabs.currentIndex() == 1:
            data = self.transcript_widget.get_data()
            if not data:
                QMessageBox.warning(
                    self, "Fehlende Eingaben", "Bitte Titel und Transkript eingeben."
                )
                return None
            return ComparisonConfig(
                input_mode="transcript",
                transcript_title=data["title"],
                transcript_author=data["author"],
                transcript_text=data["transcript"],
                is_auto_transcript=self.transcript_widget.is_auto_source(),
                is_bundle=self.transcript_widget.is_bundle(),  # v0.16.0
                framing=self.transcript_widget.get_framing(),
                preset_name=preset_name,
                perspective=perspective,
                depth=self.config.depth,
                language=self.config.language,
                questions=questions,
                model_a=sel_a, model_b=sel_b, model_synth=sel_s,
            )

        url = self.url_input.text().strip()
        if not url:
            QMessageBox.warning(self, "URL fehlt", "Bitte eine YouTube-URL eingeben.")
            return None
        return ComparisonConfig(
            input_mode="youtube",
            url=url,
            preset_name=preset_name,
            perspective=perspective,
            depth=self.config.depth,
            language=self.config.language,
            questions=questions,
            model_a=sel_a, model_b=sel_b, model_synth=sel_s,
        )

    @pyqtSlot(str)
    def _on_compare_step(self, step: str) -> None:
        """Aktualisiert die kompakte Fortschrittsanzeige im Section-Header."""
        labels = {
            "meta": "Metadaten werden geladen…",
            "a": "Analyse A läuft…",
            "b": "Analyse B läuft…",
            "a_retry": "Analyse A ungültig — wird wiederholt…",
            "b_retry": "Analyse B ungültig — wird wiederholt…",
            "synth": "Kurzbeschreibung wird erstellt…",
            "render": "Dokument wird gebaut…",
            "done": "Fertig ✓",
        }
        # Retry-Hinweis in Warnfarbe absetzen, sonst Standard-Blau/Grün.
        if step in ("a_retry", "b_retry"):
            color = "#E65100"
        elif step == "done":
            color = "#2E7D32"
        else:
            color = "#1565C0"
        self.compare_section.set_summary(labels.get(step, step), color=color)

    @pyqtSlot(object)
    def _on_compare_meta(self, video_info) -> None:
        """Übernimmt die Metadaten (für Export-Dateiname etc.)."""
        self.video_info = video_info
        if self._comparison_config:
            self.video_info_source = (
                "youtube" if self._comparison_config.input_mode == "youtube" else "transcript"
            )

    @pyqtSlot(str, str, object)
    def _on_compare_analysis(self, step: str, text: str, response) -> None:
        """Loggt den Abschluss einer Einzelanalyse."""
        logger.info(
            f"Vergleich: Analyse {step.upper()} fertig "
            f"({len(text)} Zeichen, {getattr(response, 'tokens_used', 0)} Tokens)"
        )

    @pyqtSlot(str)
    def _on_compare_synth(self, summary: str) -> None:
        """Loggt den Abschluss der Synthese."""
        logger.info(f"Vergleich: Kurzbeschreibung erstellt ({len(summary)} Zeichen)")

    @pyqtSlot(str)
    def _on_compare_finished(self, markdown: str) -> None:
        """Zeigt das fertige Vergleichsdokument im Ergebnisbereich."""
        self.result_text.setPlainText(markdown)
        self._is_comparison_result = True
        self.compare_section.set_summary(
            "Fertig ✓ — als Markdown exportierbar", color="#2E7D32"
        )
        self._set_comparison_running(False)
        logger.info(f"Modellvergleich abgeschlossen ({len(markdown)} Zeichen)")

    @pyqtSlot(str, str)
    def _on_compare_error(self, step: str, message: str) -> None:
        """Behandelt Fehler im Vergleichslauf (Synthese-Fehler nicht fatal)."""
        if step == "synth":
            QMessageBox.warning(
                self, "Synthese-Hinweis",
                f"Die Kurzbeschreibung konnte nicht erzeugt werden:\n{message}\n\n"
                "Das Dokument wird mit einem Platzhalter erstellt.",
            )
            return  # comparison_finished folgt trotzdem
        QMessageBox.warning(
            self, "Vergleich fehlgeschlagen", f"Schritt '{step}': {message}"
        )
        self.compare_section.set_summary(f"Fehler in Schritt '{step}'", color="#C62828")
        self._set_comparison_running(False)

    @pyqtSlot()
    def _on_compare_cancel(self) -> None:
        """Bricht einen laufenden Vergleich ab."""
        if self._comparison_worker and self._comparison_worker.isRunning():
            self._comparison_worker.cancel()
            self.compare_section.set_summary("Abgebrochen", color="#C62828")
            self.btn_compare_cancel.setEnabled(False)

    # ── Faktencheck-Verifikation (v0.10.0) ────────────────────────────

    @pyqtSlot(bool)
    def _on_verify_toggled(self, checked: bool) -> None:
        """Blendet die Verifikation ein/aus (Ausschluss mit Modellvergleich)."""
        self.verify_section.setVisible(checked)
        if checked:
            self.verify_section.expand()
            # Gegenseitiger Ausschluss mit dem Modellvergleich
            if self.compare_checkbox.isChecked():
                self.compare_checkbox.setChecked(False)
            self.compare_checkbox.setEnabled(False)
            # Verifikation braucht die API-Automatik (Auto-Stufe-2 nach der Analyse)
            self.api_checkbox.setChecked(True)
        else:
            self.compare_checkbox.setEnabled(True)

    @pyqtSlot(int)
    def _on_verify_max_changed(self, value: int) -> None:
        """Persistiert den SpinBox-Wert — je nach Modus Cap oder Budget.

        Dieselbe Box trägt zwei Bedeutungen (Spec §4), deshalb geht der Wert in
        den jeweils passenden Preference-Key. So bleibt der andere Wert erhalten,
        wenn der Nutzer zwischen den Modi wechselt.
        """
        prefs = load_preferences()
        if self.verify_plus_checkbox.isChecked():
            self._factcheck_plus_budget = value
            prefs["factcheck_plus_budget"] = value
        else:
            self._verification_max_claims = value
            prefs["verification_max_claims"] = value
        save_preferences(prefs)

    @pyqtSlot(bool)
    def _on_verify_plus_toggled(self, checked: bool) -> None:
        """Schaltet zwischen Classic- und Plus-Modus um.

        Die SpinBox wird umgedeutet (Label, Tooltip, Wertebereich, Wert), und der
        Retry-Button wird deaktiviert: Ein bestehender Verifikationsabschnitt
        stammt aus dem anderen Modus, ein Retry würde ihn stillschweigend durch
        einen andersartigen ersetzen.
        """
        self._factcheck_plus_enabled = checked
        prefs = load_preferences()
        prefs["factcheck_plus_enabled"] = checked
        save_preferences(prefs)
        self._apply_spin_mode(checked)
        self.btn_verify_retry.setEnabled(False)

    def _apply_spin_mode(self, plus: bool) -> None:
        """Deutet die SpinBox auf den gewählten Modus um (Label/Range/Wert).

        Args:
            plus: True = Deep-Research-Budget, False = Behauptungs-Obergrenze.
        """
        # Der valueChanged-Handler würde beim Umsetzen von Range/Wert feuern und
        # den Wert in den falschen Preference-Key schreiben.
        self.verify_max_spin.blockSignals(True)
        try:
            if plus:
                self.verify_max_label.setText(PLUS_SPIN_LABEL)
                self.verify_max_spin.setToolTip(PLUS_SPIN_TOOLTIP)
                self.verify_max_spin.setRange(*PLUS_BUDGET_RANGE)
                self.verify_max_spin.setValue(self._factcheck_plus_budget)
            else:
                self.verify_max_label.setText(CLASSIC_SPIN_LABEL)
                self.verify_max_spin.setToolTip(CLASSIC_SPIN_TOOLTIP)
                self.verify_max_spin.setRange(0, 100)
                self.verify_max_spin.setValue(self._verification_max_claims)
        finally:
            self.verify_max_spin.blockSignals(False)

    @staticmethod
    def _looks_web_capable(choice: ModelChoice) -> bool:
        """Heuristik: Hat das gewählte Modell vermutlich Web-Zugriff?"""
        if choice.provider_id == "perplexity":
            return True
        if choice.provider_id == "openrouter" and ":online" in (choice.model_id or ""):
            return True
        return False

    def _effective_verify_choice(self) -> ModelChoice | None:
        """Liefert die Verifikations-Auswahl inkl. ':online'-Suffix (falls aktiv).

        Der ':online'-Schalter wirkt nur bei OpenRouter-Modellen; so bleibt die
        Wiederverwendung des ProviderModelPicker im Modellvergleich unberührt.
        """
        sel = self.verify_picker.get_selection()
        if not sel:
            return None
        if (self.verify_online_checkbox.isChecked()
                and sel.provider_id == "openrouter"
                and not sel.model_id.endswith(":online")):
            return ModelChoice(
                sel.provider_id, f"{sel.model_id}:online",
                sel.model_name, sel.provider_name,
            )
        return sel

    def _verification_preflight(self) -> bool:
        """Validiert das Verifikations-Setup vor dem Analysestart.

        Returns:
            True, wenn gestartet werden darf; False bricht den Lauf ab.
        """
        sel = self._effective_verify_choice()
        if not sel:
            QMessageBox.warning(
                self, "Verifikationsmodell fehlt",
                "Bitte ein Verifikationsmodell wählen (oder die Verifikation deaktivieren).",
            )
            return False
        if not get_api_key(sel.provider_id):
            QMessageBox.warning(
                self, "API-Key fehlt",
                f"Kein API-Key für {sel.provider_name or sel.provider_id} konfiguriert.",
            )
            return False
        # Verifikation braucht die API-Automatik (Auto-Stufe-2 nach der Analyse)
        if not self.api_checkbox.isChecked():
            self.api_checkbox.setChecked(True)
        # Web-Fähigkeit: bei Unsicherheit Nachfrage mit Abbrechen / Trotzdem fortfahren
        if not self._looks_web_capable(sel):
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Kein bestätigter Web-Zugriff")
            box.setText(
                "Das gewählte Verifikationsmodell hat evtl. keinen Web-Zugriff; "
                "Quellen können unzuverlässig oder erfunden sein."
            )
            proceed_btn = box.addButton(
                "Trotzdem fortfahren", QMessageBox.ButtonRole.AcceptRole
            )
            box.addButton("Abbrechen", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not proceed_btn:
                return False
        return True

    def _set_verification_running(self, running: bool) -> None:
        """Sperrt/entsperrt Controls während eines Verifikationslaufs."""
        self.btn_generate.setEnabled(not running)
        self.btn_verify_cancel.setEnabled(running)
        self.verify_checkbox.setEnabled(not running)
        self.verify_picker.set_enabled(not running)
        self.verify_max_spin.setEnabled(not running)
        # Modus-Umschalter und :online-Suffix ändern die Bedeutung eines
        # laufenden Verifikationslaufs — während des Laufs gesperrt.
        self.verify_plus_checkbox.setEnabled(not running)
        self.verify_online_checkbox.setEnabled(not running)
        self.btn_batch.setEnabled(not running)
        # Quelle sperren: verhindert, dass ein neues Video das Ergebnis leert,
        # während die Stufe-2-Sektion noch angehängt wird (Stale-State / Race).
        self.btn_get_meta.setEnabled(not running)
        self.url_input.setEnabled(not running)
        # Retry während eines Laufs sperren; das Wieder-Aktivieren übernehmen die
        # finished/error-Slots (nur wenn ein Basis-Text vorliegt).
        if running:
            self.btn_verify_retry.setEnabled(False)
        self.btn_generate.setText("Verifikation läuft…" if running else "Generate Prompt")

    def _maybe_start_verification(self, response: APIResponse) -> None:
        """Startet Stufe 2 nach einer frischen Analyse, wenn die Verifikation aktiv ist."""
        if not self.verify_checkbox.isChecked():
            return
        sel = self._effective_verify_choice()
        if not sel:
            return  # Preflight hätte das abgefangen — defensiv überspringen
        # Analyse-Text als Basis merken (ohne Verifikationsabschnitt) — Grundlage
        # für ein späteres "erneut versuchen".
        self._verification_base_text = response.content.rstrip()
        self._start_verification(sel)

    def _start_verification(self, sel: ModelChoice) -> None:
        """Startet Stufe 2 — im Plus- oder im Classic-Modus.

        Args:
            sel: Das Verifikationsmodell (bei Plus nur für die Recherche, S5).
        """
        if self.verify_plus_checkbox.isChecked():
            self._start_factcheck_plus(sel)
            return
        self._start_verification_classic(sel)

    def _start_verification_classic(self, sel: ModelChoice) -> None:
        """Baut Config aus dem Basis-Text + Modellauswahl und startet den Worker."""
        all_claims = extract_claims_from_faktencheck(self._verification_base_text)
        claims, total = cap_claims(all_claims, self._verification_max_claims)
        config = VerificationConfig(
            claims=claims,
            model=sel,
            language=self.config.language,
            total_claims=total,
            source_title=self.video_info.title if self.video_info else "",
            source_url=self.video_info.url if self.video_info else "",
            web_unverified=not self._looks_web_capable(sel),
            video_published=self.video_info.published if self.video_info else None,
        )

        worker = VerificationWorker(config, debug_logger=self._debug_logger)
        worker.status_changed.connect(self._on_verify_status)
        worker.finished_ok.connect(self._on_verify_finished)
        worker.error_occurred.connect(self._on_verify_error)
        worker.finished.connect(lambda: self._set_verification_running(False))

        self._verification_worker = worker
        self._set_verification_running(True)
        self.verify_section.set_summary(
            f"Verifikation läuft … ({sel.model_name or sel.model_id})", color="#1565C0"
        )
        worker.start()

    # ── Faktencheck Plus (v0.13.0) ────────────────────────────────────

    def _current_analysis_choice(self) -> ModelChoice | None:
        """Liefert das aktuell gewählte Analyse-Modell als ``ModelChoice``.

        Plus lässt Refiner/Mapper/Planner über das Analyse-Modell laufen — es
        gibt bewusst keinen eigenen Picker dafür (PO-Entscheidung, Spec §8.3).

        Nutzt bewusst ``_get_active_model_id()``: Nur OpenRouter benutzt den
        filterbaren ``model_selector``, alle anderen Provider die ``model_combo``.
        Ein direkter Zugriff auf einen der beiden wäre für den jeweils anderen
        Provider falsch.

        Returns:
            Die Auswahl oder ``None``, wenn kein Modell gewählt ist.
        """
        provider_id = self.provider_combo.currentData()
        model_id = self._get_active_model_id()
        if not provider_id or not model_id:
            return None
        return ModelChoice(
            provider_id=provider_id,
            model_id=model_id,
            model_name=self._get_model_display_name(model_id),
            provider_name=self.provider_combo.currentText() or provider_id,
        )

    def _start_factcheck_plus(self, sel: ModelChoice) -> None:
        """Startet den Plus-Lauf (S1–S5).

        Anders als Classic wird hier NICHT gekappt: Der PolicyScorer wählt nach
        argumentativem Gewicht aus, das Budget begrenzt. `cap_claims(…, 0)`
        entfernt lediglich die Basisfakten und liefert die volle Restliste.

        Args:
            sel: Das Recherchemodell (S5) — web-fähig.
        """
        analysis_model = self._current_analysis_choice()
        if analysis_model is None:
            # Ohne Analyse-Modell kein Plus-Lauf. Der Classic-Weg bleibt möglich,
            # deshalb ist das ein Hinweis, kein harter Fehler.
            self._on_plus_error(
                "Kein Analyse-Modell gewählt — Faktencheck Plus braucht es für "
                "Verfeinerung, Gewichtung und Recherche-Planung."
            )
            return

        all_claims = extract_claims_from_faktencheck(self._verification_base_text)
        claims, _total = cap_claims(all_claims, 0)
        config = FactcheckPlusConfig(
            claims=claims,
            analysis_model=analysis_model,
            research_model=sel,
            budget=self._factcheck_plus_budget,
            language=self.config.language,
            core_thesis=extract_core_thesis(self._verification_base_text),
            source_title=self.video_info.title if self.video_info else "",
            source_url=self.video_info.url if self.video_info else "",
            web_unverified=not self._looks_web_capable(sel),
            video_published=self.video_info.published if self.video_info else None,
        )

        self._plus_active_run_id += 1
        run_id = self._plus_active_run_id

        worker = FactcheckPlusWorker(config, debug_logger=self._debug_logger)
        worker.status_changed.connect(self._on_verify_status)
        worker.stage_changed.connect(self._on_plus_stage)
        # Lauf-ID via Lambda binden — verspätete Signale eines verworfenen Laufs
        # dürfen nicht in eine neue Analyse schreiben.
        worker.finished_ok.connect(
            lambda section, result, rid=run_id: self._on_plus_finished(section, result, rid)
        )
        worker.error_occurred.connect(
            lambda message, rid=run_id: self._on_plus_error(message, rid)
        )
        worker.finished.connect(lambda: self._set_verification_running(False))

        self._factcheck_plus_worker = worker
        self._set_verification_running(True)
        self.verify_section.set_summary("Faktencheck Plus startet …", color="#1565C0")
        logger.info(
            "Faktencheck Plus: %d Behauptungen, Budget %d, Analyse=%s, Recherche=%s",
            len(claims), config.budget, analysis_model.model_id, sel.model_id,
        )
        worker.start()

    @pyqtSlot(str, int, int)
    def _on_plus_stage(self, text: str, index: int, total: int) -> None:
        """Zeigt den Stufenfortschritt im Sektions-Header an.

        Der Plus-Lauf macht 3 + N Calls und dauert entsprechend — ohne diese
        Anzeige stünde die App minutenlang scheinbar still.
        """
        self.verify_section.set_summary(f"[{index}/{total}] {text}", color="#1565C0")

    def _plus_run_is_stale(self, run_id: int | None) -> bool:
        """True, wenn das Callback zu einem nicht mehr aktiven Plus-Lauf gehört.

        Args:
            run_id: Die beim Start gebundene Lauf-ID. ``None`` (direkter Aufruf,
                z.B. Test) überspringt die Prüfung — wie bei ``_on_api_response``.
        """
        if run_id is not None and run_id != self._plus_active_run_id:
            logger.info("Verwerfe verspätetes Faktencheck-Plus-Ergebnis (Lauf %s)", run_id)
            return True
        return False

    @pyqtSlot(str, object)
    def _on_plus_finished(
        self, section: str, result: FactcheckPlusResult, run_id: int | None = None,
    ) -> None:
        """Hängt den fertigen Plus-Abschnitt an die Analyse an."""
        if self._plus_run_is_stale(run_id):
            return
        self._set_result_with_verification(section)

        if result.status == "skipped":
            self.verify_section.set_summary(
                "Keine überprüfbaren Behauptungen", color="#888888"
            )
        elif result.status == "cancelled":
            self.verify_section.set_summary(
                f"Abgebrochen — {result.verified_count} von "
                f"{result.selected_count} geprüft",
                color="#C62828",
            )
        else:
            summary = (
                f"Plus: {result.verified_count} von {result.refined_count} "
                f"Prüfeinheiten recherchiert"
            )
            if result.failed_count:
                summary += f" ({result.failed_count} fehlgeschlagen)"
            self.verify_section.set_summary(summary, color="#2E7D32")

        if self._verification_base_text:
            self.btn_verify_retry.setEnabled(True)

    @pyqtSlot(str)
    def _on_plus_error(self, message: str, run_id: int | None = None) -> None:
        """Meldet einen Plus-Fehler, ohne die Analyse zu verlieren."""
        if self._plus_run_is_stale(run_id):
            return
        logger.warning("Faktencheck Plus fehlgeschlagen: %s", message)
        self._set_result_with_verification(
            "---\n\n### FAKTENCHECK · VERIFIKATION PLUS\n"
            f"_Faktencheck Plus fehlgeschlagen: {message}_\n"
        )
        self.verify_section.set_summary("Plus fehlgeschlagen", color="#C62828")
        if self._verification_base_text:
            self.btn_verify_retry.setEnabled(True)
        # Wie beim Classic-Weg (`_on_verify_error`): Der Nutzer soll den Fehler
        # sehen, nicht nur im Ergebnistext finden — gerade „Kein Analyse-Modell
        # gewählt" ist ohne Dialog kaum als Ursache erkennbar.
        QMessageBox.warning(self, "Faktencheck Plus fehlgeschlagen", message)

    def _verification_is_running(self) -> bool:
        """True, wenn ein Verifikationslauf läuft — Classic ODER Plus.

        Zentral, damit die Abfrage nicht an jeder Aufrufstelle einen der beiden
        Worker vergisst (Race-Schutz, Abbruch, Retry).
        """
        for worker in (self._verification_worker, self._factcheck_plus_worker):
            if worker and worker.isRunning():
                return True
        return False

    @pyqtSlot()
    def _on_verify_retry(self) -> None:
        """Wiederholt NUR Stufe 2 auf den vorhandenen Behauptungen (Modellwechsel ok)."""
        if self._verification_is_running():
            return
        if self._api_worker and self._api_worker.isRunning():
            # Analyse läuft noch (Auto-Anhang folgt) — kein paralleler Retry,
            # sonst konkurrieren beide Pfade um result_text/Verifikationsstatus.
            return
        if not self._verification_base_text:
            # Fallback: aktuellen Ergebnistext als Basis nehmen (z. B. eingefügte Analyse)
            self._verification_base_text = self.result_text.toPlainText().rstrip()
        if not extract_claims_from_faktencheck(self._verification_base_text):
            QMessageBox.information(
                self, "Keine Behauptungen",
                "Im Ergebnis sind keine überprüfbaren Behauptungen (FAKTENCHECK-Block) "
                "vorhanden, die erneut geprüft werden könnten.",
            )
            return
        sel = self._effective_verify_choice()
        if not sel:
            QMessageBox.warning(
                self, "Verifikationsmodell fehlt", "Bitte ein Verifikationsmodell wählen.",
            )
            return
        if not get_api_key(sel.provider_id):
            QMessageBox.warning(
                self, "API-Key fehlt",
                f"Kein API-Key für {sel.provider_name or sel.provider_id} konfiguriert.",
            )
            return
        self._start_verification(sel)

    def _set_result_with_verification(self, section: str) -> None:
        """Setzt das Ergebnis = Analyse-Basis + Verifikationsabschnitt.

        Ersetzt einen evtl. vorhandenen früheren Abschnitt (Retry hängt nicht an).
        """
        base = self._verification_base_text or self.result_text.toPlainText().rstrip()
        self.result_text.setPlainText(f"{base}\n\n{section.strip()}\n")

    @pyqtSlot(str)
    def _on_verify_status(self, status: str) -> None:
        """Loggt den Verifikations-Status."""
        logger.info(f"Verifikation Status: {status}")

    @pyqtSlot(str, object)
    def _on_verify_finished(self, section: str, result: VerificationResult) -> None:
        """Setzt den Verifikationsabschnitt unter die Analyse (ersetzend)."""
        self._set_result_with_verification(section)
        if getattr(result, "status", "") == "skipped":
            self.verify_section.set_summary(
                "Keine überprüfbaren Behauptungen", color="#888888"
            )
        else:
            self.verify_section.set_summary("Verifikation fertig ✓", color="#2E7D32")
        self.btn_verify_retry.setEnabled(True)
        logger.info("Verifikationsabschnitt gesetzt")

    @pyqtSlot(str)
    def _on_verify_error(self, message: str) -> None:
        """Setzt einen Platzhalter (Analyse bleibt erhalten) + Warnung + Retry aktiv."""
        placeholder = (
            "---\n\n### FAKTENCHECK · VERIFIKATION\n"
            f"_Verifikation fehlgeschlagen: {message}. "
            "Behauptungen siehe FAKTENCHECK-Block oben._\n"
        )
        self._set_result_with_verification(placeholder)
        self.verify_section.set_summary("Verifikation fehlgeschlagen", color="#C62828")
        self.btn_verify_retry.setEnabled(True)
        QMessageBox.warning(self, "Verifikation fehlgeschlagen", message)

    @pyqtSlot()
    def _on_verify_cancel(self) -> None:
        """Bricht einen laufenden Verifikationslauf ab (Classic oder Plus).

        Beim Plus-Lauf ist der Abbruch kein Verlust: S5 hält zwischen den Claims
        an, und der Worker meldet das Teilergebnis weiterhin über ``finished_ok``
        — der Bericht weist den Abbruch dann sichtbar aus. Deshalb setzt dieser
        Handler die Summary nicht selbst, wenn Plus läuft.
        """
        if not self._verification_is_running():
            return

        plus_running = bool(
            self._factcheck_plus_worker and self._factcheck_plus_worker.isRunning()
        )
        for worker in (self._verification_worker, self._factcheck_plus_worker):
            if worker and worker.isRunning():
                worker.cancel()

        self.btn_verify_cancel.setEnabled(False)
        if plus_running:
            self.verify_section.set_summary(
                "Abbruch angefordert — laufende Recherche wird beendet …",
                color="#C62828",
            )
        else:
            self.verify_section.set_summary("Abgebrochen", color="#C62828")
            # Retry erlauben, falls bereits Behauptungen vorliegen.
            if self._verification_base_text:
                self.btn_verify_retry.setEnabled(True)

    # ── Custom Prompt Editor ──────────────────────────────────────────

    @pyqtSlot()
    def _on_prompt_edit(self) -> None:
        """Öffnet den Prompt-Edit-Dialog mit den aktuellen Preset-Werten."""
        from src.gui.prompt_edit_dialog import PromptEditDialog

        preset = self.current_preset
        if not preset:
            QMessageBox.warning(self, "Kein Preset", "Bitte zuerst ein Preset auswählen.")
            return

        # System-Prompt: Custom-Werte wenn vorhanden, sonst Preset-Default
        system_prompt = self._custom_system_prompt or preset.system_prompt
        module = self._custom_module

        dialog = PromptEditDialog(
            self,
            preset_name=preset.name,
            system_prompt=system_prompt,
            fixed_module=module,
        )
        dialog.apply_clicked.connect(self._on_prompt_edit_applied)
        dialog.exec()

    @pyqtSlot(str, object)
    def _on_prompt_edit_applied(self, system_prompt: str, module: object) -> None:
        """Übernimmt die Custom-Werte aus dem Edit-Dialog und startet Generierung."""
        # Prüfe ob tatsächlich etwas verändert wurde vs. Original-Preset
        preset = self.current_preset
        original_sp = preset.system_prompt if preset else ""

        if system_prompt == original_sp and module is None:
            # Nichts verändert → Overrides löschen
            self._custom_system_prompt = None
            self._custom_module = None
        else:
            self._custom_system_prompt = system_prompt or None
            self._custom_module = module  # str oder None

        self._update_prompt_edit_button_style()

        # Direkt generieren
        self._on_generate_prompt()

    def _update_prompt_edit_button_style(self) -> None:
        """Zeigt visuell an ob Custom-Overrides aktiv sind."""
        has_custom = any([self._custom_system_prompt, self._custom_module])
        self.btn_prompt_edit.setStyleSheet(
            "color: #1565C0; font-weight: bold;" if has_custom else ""
        )

    def _autosave_user_preset(self) -> None:
        """Speichert die aktuellen Custom-Overrides automatisch als User-Preset.

        Name: 'UserVersion_{Preset-Name}' — überschreibt gleichnamiges Preset (UPSERT).
        Verwendet base_preset als stabilen Key (nicht den veränderbaren Anzeigenamen).
        """
        from src.core.user_preset_store import UserPreset
        from datetime import datetime

        # Stabilen base_preset Key verwenden (Preset-ID aus prompt_presets.json)
        base_key = ""
        base_display = "Standard"
        if self.current_preset:
            base_key = self.current_preset.id or self.current_preset.name
            base_display = self.current_preset.name

        auto_name = f"UserVersion_{base_display}"

        # Bestehenden Eintrag mit gleichem base_preset finden (stabil über Renames)
        existing = None
        for p in self._user_preset_store.get_all():
            if p.base_preset == base_key:
                existing = p
                break

        preset_id = existing.id if existing else self._user_preset_store.generate_id()
        # Bestehenden Anzeigenamen beibehalten falls umbenannt
        display_name = existing.name if existing else auto_name

        preset = UserPreset(
            id=preset_id,
            name=display_name,
            base_preset=base_key,
            created_at=datetime.now().isoformat(timespec="seconds"),
            system_prompt=self._custom_system_prompt or "",
            fixed_module=self._custom_module,
        )
        self._user_preset_store.save_preset(preset)
        self._refresh_user_preset_dropdown()
        logger.info(f"User-Preset automatisch gespeichert: '{display_name}' (ID: {preset_id})")

    @pyqtSlot(bool)
    def _on_user_presets_toggle(self, checked: bool) -> None:
        """Schaltet das Preset-Dropdown zwischen Standard und Benutzerdefiniert."""
        self._show_user_presets = checked
        self._rebuild_preset_dropdown()

    def _rebuild_preset_dropdown(self) -> None:
        """Befüllt das Preset-Dropdown je nach Toggle-State."""
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()

        if self._show_user_presets:
            user_presets = self._user_preset_store.get_all()
            if not user_presets:
                self.preset_combo.addItem("(Noch keine benutzerdefinierten Presets)")
                self.preset_combo.setEnabled(False)
            else:
                for up in user_presets:
                    self.preset_combo.addItem(up.name, up.id)
                self.preset_combo.setEnabled(True)
        else:
            for preset in self.presets.values():
                self.preset_combo.addItem(preset.name)
            self.preset_combo.setEnabled(True)

        self.preset_combo.blockSignals(False)
        self._on_preset_changed()

    def _refresh_user_preset_dropdown(self) -> None:
        """Aktualisiert das User-Preset-Dropdown nach Speichern/Umbenennen/Löschen."""
        if self._show_user_presets:
            self._rebuild_preset_dropdown()

    def eventFilter(self, obj, event) -> bool:
        """Event-Filter für Rechtsklick auf preset_combo."""
        if obj is self.preset_combo and event.type() == QEvent.Type.MouseButtonPress:
            from PyQt6.QtCore import Qt as QtCore_Qt
            if event.button() == QtCore_Qt.MouseButton.RightButton:
                self._on_preset_combo_context_menu(event.globalPosition().toPoint())
                return True
        return super().eventFilter(obj, event)

    def _on_preset_combo_context_menu(self, global_pos: QPoint) -> None:
        """Rechtsklick-Kontextmenü für Umbenennen/Löschen von User-Presets."""
        if not self._show_user_presets:
            return

        preset_id = self.preset_combo.currentData()
        if not preset_id:
            return

        preset = self._user_preset_store.get_by_id(preset_id)
        if not preset:
            return

        menu = QMenu(self)
        action_rename = menu.addAction("Umbenennen…")
        action_delete = menu.addAction("Löschen")

        action = menu.exec(global_pos)

        if action == action_rename:
            new_name, ok = QInputDialog.getText(
                self,
                "Preset umbenennen",
                "Neuer Name:",
                text=preset.name,
            )
            if ok and new_name.strip():
                self._user_preset_store.rename_preset(preset_id, new_name.strip())
                self._refresh_user_preset_dropdown()

        elif action == action_delete:
            reply = QMessageBox.question(
                self,
                "Preset löschen",
                f"Benutzerdefiniertes Preset \"{preset.name}\" wirklich löschen?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._user_preset_store.delete_preset(preset_id)
                self._custom_system_prompt = None
                self._custom_module = None
                self._update_prompt_edit_button_style()
                self._refresh_user_preset_dropdown()

    # ── Ende Custom Prompt Editor ────────────────────────────────────

    def _save_analysis_record(self, response: APIResponse) -> None:
        """Speichert die automatischen Metriken einer Analyse."""
        price_input = 0.0
        price_output = 0.0
        if self.provider_combo.currentData() == "openrouter":
            model_data = self.model_selector.get_selected_model_data()
            if model_data:
                price_input = model_data.price_input
                price_output = model_data.price_output

        record = AnalysisRecord(
            provider_id=response.provider_used,
            model_id=response.model_used,
            model_name=self._get_model_display_name(response.model_used),
            video_url=self.video_info.url if self.video_info else "",
            video_title=self.video_info.title if self.video_info else "",
            channel_name=self.video_info.channel if self.video_info else "",
            video_duration=self.video_info.duration if self.video_info else 0,
            preset_name=self.current_preset.name if self.current_preset else "",
            preset_max_chars=(self.current_preset.max_chars or 0) if self.current_preset else 0,
            result_chars=len(response.content),
            response_time=response.duration_seconds,
            tokens_used=response.tokens_used,
            price_input=price_input,
            price_output=price_output,
            input_mode="transcript" if self.input_tabs.currentIndex() == 1 else "youtube",
            had_transcript=bool(
                (self.video_info and self.video_info.transcript)
                or self.input_tabs.currentIndex() == 1
            ),
            had_time_range=self.time_range_checkbox.isChecked(),
            had_questions=bool(self.questions_text.toPlainText().strip()),
        )

        try:
            self._current_analysis_id = self._rating_store.save_analysis(record)
            logger.info(f"Analyse #{self._current_analysis_id} gespeichert")

            # Gewähltes Modul aus Ergebnis extrahieren und speichern
            self._extract_and_store_module(
                self._current_analysis_id, response.content
            )
        except Exception as e:
            logger.exception(f"Analyse-Speicherung fehlgeschlagen: {e}")
            self._current_analysis_id = None

    def _extract_and_store_module(
        self, analysis_id: int, result_text: str
    ) -> None:
        """Extrahiert das gewählte Modul aus dem API-Ergebnis per Regex."""
        from src.core.rating_store import extract_module_from_result
        extract_module_from_result(
            self._rating_store, analysis_id, result_text
        )

    @pyqtSlot(int)
    def _on_rating_submitted(self, z_score: int) -> None:
        """Handler für Modell-Bewertung auf Z-Skala (-2 bis +2)."""
        if self._current_analysis_id is None:
            logger.warning("Keine aktive Analyse-ID für Bewertung")
            return

        try:
            self._rating_store.update_model_rating_z(
                self._current_analysis_id, z_score
            )
            sign = "+" if z_score > 0 else ""
            logger.info(
                f"Analyse #{self._current_analysis_id} bewertet: "
                f"Z-Score {sign}{z_score}"
            )
        except Exception as e:
            logger.exception(f"Bewertung fehlgeschlagen: {e}")

    def _get_current_channel_name(self) -> str:
        """Gibt den aktuellen Kanalnamen zurück (YouTube oder Transkript)."""
        if self.video_info and self.video_info.channel:
            return self.video_info.channel
        # Transkript-Tab: Autor als Kanal verwenden
        if self.input_tabs.currentIndex() == 1:
            data = self.transcript_widget.get_data()
            if data and data.get("author"):
                return data["author"]
        return ""

    def _get_channel_meta_display(self, channel_name: str) -> str:
        """Gibt eine kompakte Kanal-Meta-Anzeige zurück (oder leer).

        Nur wenn show_channel_meta Preference aktiv und Kanal bewertet ist.
        """
        prefs = load_preferences()
        if not prefs.get("show_channel_meta", False):
            return ""
        if not channel_name:
            return ""

        try:
            rating = self._rating_store.get_channel_rating(channel_name)
        except Exception:
            return ""

        if rating is None:
            return ""

        parts = []
        factual = rating.get("factual_score", 0)
        argument = rating.get("argument_score", 0)
        if factual != 0:
            sign = "+" if factual > 0 else ""
            parts.append(f"Fakten {sign}{factual}")
        if argument != 0:
            sign = "+" if argument > 0 else ""
            parts.append(f"Argument {sign}{argument}")

        bias_dir = rating.get("bias_direction", "")
        bias_str = rating.get("bias_strength", 0)
        if bias_dir:
            parts.append(f"Bias: {bias_dir} ({bias_str})")

        tags = rating.get("mode_tags", "")
        if tags:
            parts.append(f"Tags: {tags}")

        if not parts:
            return ""

        return "Kanal-Profil: " + " | ".join(parts)

    def _on_channel_rating_clicked(self) -> None:
        """Öffnet den Kanal-Bewertungsdialog."""
        channel_name = self._get_current_channel_name()
        if not channel_name:
            return
        dialog = ChannelRatingDialog(channel_name, self._rating_store, self)
        dialog.exec()

    @pyqtSlot()
    def _reset_source_bound_inputs(self) -> None:
        """Leert Fragen- und Rahmung-Feld bei Quellenwechsel (B4, v0.16.0).

        Fortsetzung der v0.5.0-Stale-State-Linie für ALLE Nutzer: Zurücksetzen
        statt Warnung (Beleg Probe 7: zweimal unbemerkt gefülltes Fragenfeld).
        Auslöser: neues Video nach einer vorherigen Quelle und das Ersetzen eines
        nicht-leeren Transkripts — nicht Preset-Wechsel, nicht Erst-Einfügen.
        """
        self.questions_text.clear()
        self.transcript_widget.clear_framing()

    def _clear_stale_sources(self) -> None:
        """Setzt den Quellen-Button und -Puffer zurück (verhindert Stale-State)."""
        self._detailed_sources = ""
        self.btn_sources_detail.setVisible(False)

    def _show_button_feedback(self, button: QPushButton, message: str):
        """Zeigt kurzes Feedback auf einem Button."""
        from PyQt6.QtCore import QTimer
        original_text = button.text()
        button.setText(message)
        button.setEnabled(False)
        QTimer.singleShot(1500, lambda: self._reset_button(button, original_text))

    def _reset_button(self, button: QPushButton, text: str):
        """Setzt einen Button zurück."""
        button.setText(text)
        button.setEnabled(True)
