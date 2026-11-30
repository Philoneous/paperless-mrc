# SPDX-License-Identifier: AGPL-3.0-or-later
"""paperless-mrc – Pre-Consume-Skript für Paperless-ngx.

Komprimiert gescannte PDFs per Mixed Raster Content (MRC, archive-pdf-tools) und
ersetzt damit die Arbeitskopie. Paperless speichert so nur noch eine, kleine Datei.

Ablauf je Dokument:
  1. Gescannte Seiten erkennen (Seite = ein Seitenbild, kein sichtbarer Text); andere Seiten
     (z. B. angehängte digitale Seiten) bleiben unverändert, signierte PDFs ganz.
  2. Wirklich leere gescannte Seiten entfernen.
  3. Jede Seite in nativer Auflösung rendern (inkl. darübergelegter Grafiken).
  4. Textebene: vorhandene übernehmen, sonst Tesseract (mit Drehung/Begradigung).
  5. MRC-Kodierung je Scan-Seite, an ihrer Stelle in die Originaldatei einsetzen (Lesezeichen und
     Metadaten bleiben), Übergrößen auf A4 (oder Letter/Legal), SMask-Farbraum korrigieren.
  6. Ergebnis prüfen; nur wenn alles stimmt und es kleiner ist, Arbeitskopie ersetzen.

Bei jedem Fehler bleibt die Arbeitskopie unverändert und das Skript endet mit 0,
damit Paperless das Dokument normal verarbeitet.
"""

from __future__ import annotations

import contextlib
import json
import re
import os
import shutil
import signal
import subprocess
import sys
import multiprocessing
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pikepdf
import pymupdf
from PIL import Image, ImageFilter

from paperless_mrc import notes, originals

A4 = (595.28, 841.89)  # pt
PAGE_SIZES = {"a4": A4, "letter": (612.0, 792.0), "legal": (612.0, 1008.0)}  # Ziele für MRC_FIT_PAGE_SIZE (pt)
A3_WIDTH = 841.89  # pt; ist die kürzere Seite größer, ist die Seitengröße offensichtlich falsch
BLANK_INK_PERCENT = 0.005  # nur wirklich leere Seiten (nur eine Seitenzahl: gemessen 0,008–0,01 %)
INK_CONTRAST = 40  # „Tinte“ = so viel dunkler als der lokale Papierton (Helligkeitsstufen)
# Für die Leerseitenprüfung zählen schon schwächere Kontraste: blasse Inhalte (Foto einer hellen Wand, verblasster
# Beleg) lagen auf echten Scans unter 40 und wurden als leer gelöscht. Gemessen (11/2026, echte Scans und daraus
# abgeleitete Varianten): leere Seiten auch mit Lichtabfall bis 35 Stufen, Recyclingpapier oder durchscheinender
# Rückseite (25 Stufen) 0 %; blasse Wand 0,012–0,016 %, Beleg mit 30 Stufen Kontrast 0,18 %. Bei 15 zählte bereits
# kräftiges Durchscheinen als Tinte.
BLANK_INK_CONTRAST = 20
MIN_SKEW_DEG = 0.2
TOOLS_DIR = Path(sys.executable).parent  # recode_pdf, pdf-to-hocr, pdf-metadata-json


def log(message: str) -> None:
    print(f"paperless-mrc: {message}", flush=True)


# Meldungen: Englisch (Standard) und Deutsch (MRC_LANGUAGE=de)
MESSAGES = {
    "not_pdf": ("{name}: not a PDF – unchanged", "{name}: keine PDF – unverändert"),
    "signed": ("{name}: digitally signed – unchanged so the signature stays valid",
               "{name}: digital signiert – unverändert, damit die Signatur gültig bleibt"),
    "no_scanned_pages": ("{name}: no scanned pages – unchanged", "{name}: keine gescannten Seiten – unverändert"),
    "encrypted": ("{name}: encrypted/protected – unchanged so the protection stays",
                  "{name}: verschlüsselt/geschützt – unverändert, damit der Schutz erhalten bleibt"),
    "mixed_disabled": ("{name}: contains non-scanned pages – unchanged (MRC_MIXED_PDFS off)",
                       "{name}: enthält nicht gescannte Seiten – unverändert (MRC_MIXED_PDFS aus)"),
    "nothing_to_compress": ("{name}: no page to compress ({photos} photo, {blank} blank) – unchanged",
                            "{name}: keine Seite zu komprimieren ({photos} Foto, {blank} leer) – unverändert"),
    "not_smaller": ("{name}: result not smaller ({size_after} KB) – unchanged",
                    "{name}: Ergebnis nicht kleiner ({size_after} KB) – unverändert"),
    "compressed": ("{name}: {size_before} KB -> {size_after} KB, {pages} page(s){details}, text layer {source}",
                   "{name}: {size_before} KB -> {size_after} KB, {pages} Seite(n){details}, Textebene {source}"),
    "detail_blank": ("{n} blank removed", "{n} leere entfernt"),
    "detail_photos": ("{n} photo(s) unchanged", "{n} Foto(s) unverändert"),
    "detail_vectors": ("{n} vectorised rasterised", "{n} vektorisierte gerastert"),
    "detail_digital": ("{n} digital unchanged", "{n} digitale unverändert"),
    "detail_forced": ("{n} rendered as scans (MRC_FORCE)", "{n} als Scan gerendert (MRC_FORCE)"),
    "source_kept": ("kept", "übernommen"),
    "source_ocr": ("via Tesseract", "per Tesseract"),
    "source_mixed": ("mixed", "gemischt"),
    "page": ("Page {n}", "Seite {n}"),
    "photo_text_layer": ("{label}: photo (little text in text layer) – unchanged",
                         "{label}: Foto (kaum Text in der Textebene) – unverändert"),
    "photo_words": ("{label}: photo ({n} confidently recognised words) – unchanged",
                    "{label}: Foto ({n} sicher erkannte Wörter) – unverändert"),
    "rotated": ("{label}: rotated by {degrees}°", "{label}: um {degrees}° gedreht"),
    "rotate_checked": ("{label}: orientation uncertain (confidence {confidence:.1f}) – text recognition: {kept} words "
                       "upright, {turned} rotated by {degrees}°",
                       "{label}: Ausrichtung unsicher (Sicherheit {confidence:.1f}) – Texterkennung: {kept} Wörter "
                       "ungedreht, {turned} um {degrees}° gedreht"),
    "skew_unclear": ("{label}: skew unclear – not straightened", "{label}: Schräglage nicht eindeutig – nicht begradigt"),
    "deskewed": ("{label}: skew {angle:+.1f}° corrected", "{label}: Schräglage {angle:+.1f}° korrigiert"),
    "resized": ("{n} page(s) with wrong page size scaled to {size}",
                "{n} Seite(n) mit falscher Seitengröße auf {size} skaliert"),
    "page_count": ("page count {got} instead of {expected}", "Seitenzahl {got} statt {expected}"),
    "text_incomplete": ("page {n}: text incomplete ({after}/{before} words)",
                        "Seite {n}: Text unvollständig ({after}/{before} Wörter)"),
    "poppler_failed": ("rendering check with Poppler failed: {error}",
                       "Darstellungsprüfung mit Poppler fehlgeschlagen: {error}"),
    "no_working_path": ("DOCUMENT_WORKING_PATH is not set – nothing to do",
                        "DOCUMENT_WORKING_PATH ist nicht gesetzt – nichts zu tun"),
    "error": ("error, document left unchanged: {error}", "Fehler, Dokument bleibt unverändert: {error}"),
    "time": ("{label}: time {clock}", "{label}: Zeit {clock}"),
    "own_version": ("{name}: original attached as a version by paperless-mrc – unchanged",
                    "{name}: von paperless-mrc als Version angehängtes Original – unverändert"),
    "original_held": ("{name}: original kept until review (MRC_KEEP_ORIGINAL)",
                      "{name}: Original bis zur Prüfung aufbewahrt (MRC_KEEP_ORIGINAL)"),
    "original_attached": ("document #{doc}: original attached as version “Original” (deleted after {days} days unless "
                          "changed in the field “Original (MRC)”)",
                          "Dokument #{doc}: Original als Version „Original“ angehängt (wird nach {days} Tagen gelöscht, "
                          "sofern im Feld „Original (MRC)“ nicht anders gewählt)"),
    "original_attach_failed": ("document #{doc}: could not attach the original ({error}); it stays in {folder}",
                               "Dokument #{doc}: Original konnte nicht angehängt werden ({error}); es bleibt in {folder}"),
    "original_orphan": ("original {file} was never attached (post-consume script not set up?) – kept",
                        "Original {file} wurde nie angehängt (Post-Consume-Skript nicht eingerichtet?) – bleibt erhalten"),
    "original_not_arrived": ("document #{doc}: the original version has not arrived in Paperless yet – {file} is kept",
                             "Dokument #{doc}: Die Version „Original“ ist noch nicht in Paperless angekommen – {file} "
                             "bleibt erhalten"),
    "original_unknown_value": ("document #{doc}: unknown value {value!r} in “Original (MRC)” – nothing deleted",
                               "Dokument #{doc}: unbekannter Wert {value!r} in „Original (MRC)“ – nichts gelöscht"),
    "original_deleted": ("document #{doc}: original version deleted", "Dokument #{doc}: Version „Original“ gelöscht"),
    "original_retried": ("document #{doc}: the original version did not arrive within {hours} h (e.g. Paperless was "
                         "restarted) – uploaded once more",
                         "Dokument #{doc}: Die Version „Original“ kam nicht innerhalb von {hours} h an (z. B. Neustart "
                         "von Paperless) – erneut hochgeladen"),
    "cleanup_done": ("cleanup: {deleted} original(s) deleted, {kept} kept, {waiting} waiting, {attached} attached "
                     "later, {retried} uploaded again, {released} held cop(y/ies) released",
                     "Aufräumen: {deleted} Original(e) gelöscht, {kept} behalten, {waiting} wartend, {attached} "
                     "nachträglich angehängt, {retried} erneut hochgeladen, {released} abgelegte Kopie(n) freigegeben"),
    "cleanup_failed": ("cleanup failed: {error}", "Aufräumen fehlgeschlagen: {error}"),
    "invalid_setting": ("{name}={value!r} is not a number – using the default {default}",
                        "{name}={value!r} ist keine Zahl – Standard {default} wird verwendet"),
    "invalid_choice": ("{name}={value!r} is not one of {choices} – using the default {default}",
                       "{name}={value!r} ist nicht eins von {choices} – Standard {default} wird verwendet"),
    "note_failed": ("could not prepare the note for the document: {error}",
                    "Notiz für das Dokument konnte nicht vorbereitet werden: {error}"),
    "note_written": ("document #{doc}: note written", "Dokument #{doc}: Notiz geschrieben"),
    "note_write_failed": ("document #{doc}: could not write the note ({error})",
                          "Dokument #{doc}: Notiz konnte nicht geschrieben werden ({error})"),
    "backlog_disabled": ("compressing existing documents is off (MRC_BACKLOG=false)",
                         "Nachkomprimieren ist ausgeschaltet (MRC_BACKLOG=false)"),
    "backlog_no_token": ("MRC_KEEP_ORIGINAL needs MRC_API_TOKEN to attach the original; no document was changed",
                         "MRC_KEEP_ORIGINAL braucht MRC_API_TOKEN, um das Original anzuhängen; kein Dokument geändert"),
    "backlog_no_paperless": ("Paperless not found: {python} is missing (set MRC_PAPERLESS_CONF)",
                             "Paperless nicht gefunden: {python} fehlt (MRC_PAPERLESS_CONF setzen)"),
    "backlog_start": ("{n} document(s) tagged “{tag}”", "{n} Dokument(e) mit Tag „{tag}“"),
    "backlog_compressed": ("document #{doc}: file replaced ({before} KB → {after} KB), tag removed",
                           "Dokument #{doc}: Datei ersetzt ({before} KB → {after} KB), Tag entfernt"),
    "backlog_unchanged": ("document #{doc}: unchanged, {reason}; tag removed",
                          "Dokument #{doc}: unverändert, {reason}; Tag entfernt"),
    "backlog_refused": ("document #{doc}: not replaced, {reason}; will be retried in the next run",
                        "Dokument #{doc}: nicht ersetzt, {reason}; wird im nächsten Lauf erneut versucht"),
    "backlog_failed": ("document #{doc}: failed ({error}); the tag stays for the next run",
                       "Dokument #{doc}: fehlgeschlagen ({error}); das Tag bleibt für den nächsten Lauf"),
    "backlog_held": ("document #{doc}: the original is kept in {file}", "Dokument #{doc}: Das Original liegt in {file}"),
    "backlog_finish_failed": ("document #{doc}: file replaced, but removing the tag or renewing content and preview "
                              "failed ({error})",
                              "Dokument #{doc}: Datei ersetzt, aber Tag entfernen oder Inhalt und Vorschau erneuern "
                              "schlug fehl ({error})"),
    "backlog_done": ("finished: {compressed} compressed, {unchanged} unchanged, {retry} left for the next run",
                     "fertig: {compressed} komprimiert, {unchanged} unverändert, {retry} für den nächsten Lauf"),
    "backlog_error": ("compressing existing documents failed: {error}", "Nachkomprimieren fehlgeschlagen: {error}"),
    "backlog_reason_changed": ("changed in the meantime", "inzwischen geändert"),
    "backlog_reason_deleted": ("deleted", "gelöscht"),
    "lap_render": ("render", "Rendern"),
    "lap_text_layer": ("text layer", "Textebene"),
    "lap_orientation": ("orientation", "Ausrichtung"),
    "lap_deskew": ("deskew", "Begradigen"),
    "lap_detect": ("detection", "Erkennung"),
    "lap_analyse": ("page analysis", "Seitenanalyse"),
    "lap_encode": ("encoding ({n} p., {jobs} parallel)", "Kodieren ({n} S., {jobs} parallel)"),
    "lap_verify": ("verification", "Prüfung"),
    "total": ("total", "gesamt"),
}


def t(key: str, **values) -> str:
    """Meldung in der Sprache aus MRC_LANGUAGE (en, de; Standard en)."""
    german = os.environ.get("MRC_LANGUAGE", "en").strip().lower().startswith("de")
    return MESSAGES[key][1 if german else 0].format(**values)


def report(name: str, status: str, reason: str, **data) -> None:
    """Maschinenlesbare Ergebniszeile (eine je Dokument, unabhängig von MRC_LANGUAGE), z. B. für die Mac-App.
    status: compressed | unchanged | error; reason: compressed, not_pdf, signed, no_scanned_pages,
    mixed_disabled, encrypted, original_version, nothing_to_compress, not_smaller, error."""
    line = json.dumps({"version": 1, "file": name, "status": status, "reason": reason, **data}, ensure_ascii=False)
    print(f"paperless-mrc-result: {line}", flush=True)


def progress(settings: "Settings", done: int, total: int) -> None:
    """Maschinenlesbarer Fortschritt je fertiger Seite (MRC_PROGRESS, setzt die Mac-App für ihren Balken)."""
    if settings.progress:
        print(f"paperless-mrc-progress: {json.dumps({'done': done, 'total': total})}", flush=True)


# Gültige Bereiche (Minimum, Maximum) der Zahleneinstellungen. Werte außerhalb werden auf den Bereich begrenzt,
# ungültige (kein Zahlwert) durch den Standard ersetzt. Dieselben Bereiche nutzt die Mac-App.
RANGES: dict[str, tuple[float, float]] = {
    "PAPERLESS_OCR_ROTATE_PAGES_THRESHOLD": (0, 100),
    "MRC_JOBS": (1, 64),
    "MRC_BLANK_INK_PERCENT": (0, 1),
    "MRC_BLANK_INK_CONTRAST": (10, 100),
    "MRC_BLANK_PAPER_PERCENT": (0, 100),
    "MRC_BG_DOWNSAMPLE": (1, 4),
    "MRC_BG_COMPRESSION_RATE": (50, 800),
    "MRC_DESKEW_MIN_ANGLE": (0, 2),
    "MRC_DESKEW_MAX_ANGLE": (0.5, 45),
    "MRC_DESKEW_MIN_CONFIDENCE": (1, 3),
    "MRC_PHOTO_PAPER_PERCENT": (0, 100),
    "MRC_PHOTO_MIN_WORDS": (0, 100),
    "MRC_VECTOR_MIN_ITEMS": (1, 100000),
    "MRC_VECTOR_DPI": (150, 600),
    "MRC_MAX_DPI": (0, 1200),  # 0 = aus; sonst mindestens 150 (s. _env_num)
    "MRC_SHARPEN": (0, 300),
    "MRC_SHARPEN_RADIUS": (0.5, 5),
    "MRC_MASK_FACTOR": (0.1, 1),
    "MRC_KEEP_ORIGINAL_DAYS": (1, 3650),
    "MRC_KEEP_ORIGINAL_RETRY_HOURS": (0, 720),
    "MRC_ROTATE_CHECK_MIN_WORDS": (1, 100),
    "MRC_ROTATE_CHECK_FACTOR": (1, 5),
}


def _env_num(name: str, default: float, cast: type = float, fallback: str | None = None):
    """Zahl aus der Umgebung (oder aus fallback, z. B. Paperless-Variable), auf RANGES[name] begrenzt."""
    raw = os.environ.get(name) or (os.environ.get(fallback) if fallback else None)
    try:
        value = float(raw) if raw not in (None, "") else float(default)
    except ValueError:
        log(t("invalid_setting", name=name, value=raw, default=default))
        value = float(default)
    lo, hi = RANGES[name]
    value = min(max(value, lo), hi)
    if name == "MRC_MAX_DPI" and 0 < value < 150:
        value = 150
    return cast(round(value)) if cast is int else cast(value)


def _env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """Wert aus einer festen Auswahl (Groß-/Kleinschreibung egal); ungültig → Standard + Meldung."""
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in choices:
        log(t("invalid_choice", name=name, value=value, choices="/".join(choices), default=default))
        return default
    return value


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("true", "1", "t", "y", "yes")


# Unsichere Drehung: gedrehte Lage gewinnt nur mit deutlich mehr sicher erkannten Wörtern. Gemessen an einem hochkant
# gescannten Querformat-Formular (kleine Schrift, Tabellen, Wasserzeichen; OSD-Sicherheit 1,6 bzw. 4,1):
# 82 → 432 und 89 → 420 sichere Wörter. Seiten mit wenig Text (Grußformel, Summenzeilen, Anlagenvermerk; 11/2026,
# synthetisch, je aufrecht und kopfstehend): richtige Lage 4–9, falsche 0–4 Wörter, Verhältnis ≥ 1,33; echte
# kopfstehende Schlussseite 7 zu 1. Mindestens 5 Wörter: dreht solche Seiten, reine Zahlenzeilen (teils
# drehsymmetrisch, 4 zu 2–3) bleiben. Früher 10 – kopfstehende Seiten mit wenig Text blieben stehen.
ROTATE_CHECK_FACTOR = 1.5  # MRC_ROTATE_CHECK_FACTOR
ROTATE_CHECK_MIN_WORDS = 5  # MRC_ROTATE_CHECK_MIN_WORDS


@dataclass(frozen=True)
class Settings:
    """Übernimmt die passenden OCR-Einstellungen von Paperless (gleiche Standardwerte)."""

    language: str
    deskew: bool
    rotate: bool
    rotate_threshold: float
    jobs: int = 1  # Seiten parallel; wie Paperless' OCRmyPDF-Aufruf (THREADS_PER_WORKER)
    # Eigene Einstellungen (MRC_*), Standardwerte = bisheriges festes Verhalten
    remove_blank: bool = True
    blank_ink_percent: float = BLANK_INK_PERCENT
    blank_ink_contrast: int = BLANK_INK_CONTRAST  # für „leer“ zählt schon so viel Kontrast als Tinte (Stufen)
    bg_downsample: int = 2  # Hintergrund in 1/n der Auflösung
    bg_rate: float = 200.0  # JPEG2000-Kompressionsrate des Hintergrunds (opj_compress -r)
    fit_a4: bool = True  # unplausibel große Seiten verkleinern (Name historisch; Ziel: fit_size)
    fit_size: str = "a4"  # Zielformat dafür: a4, letter, legal
    deskew_min: float = MIN_SKEW_DEG  # kleinere Schräglagen werden nicht korrigiert
    deskew_max: float = 5.0  # gesuchter Bereich ±; Ergebnis am Rand gilt als unklar → nicht drehen
    deskew_confidence: float = 1.3  # bester Winkel muss sich so deutlich abheben (× Median), sonst nicht drehen
    skip_photos: bool = True  # Fotoseiten unverändert lassen
    photo_paper_percent: float = 50.0  # Seiten mit weniger Papierfläche (%) werden per Texterkennung geprüft
    photo_min_words: int = 10  # … und gelten unter so vielen sicher erkannten Wörtern als Foto
    blank_paper_percent: float = 90.0  # leer nur, wenn mindestens so viel Fläche Papierton hat (%)
    vector_pages: bool = True  # in Vektorgrafik umgewandelte Scans rastern und komprimieren
    vector_min_items: int = 1000  # ab so vielen Vektorelementen (ohne Bild und Text) gilt eine Seite als solcher Scan
    vector_dpi: int = 300  # Rasterauflösung für diese Seiten
    force: bool = False  # alle übrigen Seiten rendern und wie Scans behandeln (Mac-App; Server nur per Force-Tag)
    progress: bool = False  # Fortschrittszeilen ausgeben (Mac-App)
    mixed_pdfs: bool = True  # PDFs mit nicht gescannten Seiten bearbeiten (diese Seiten bleiben unverändert)
    keep_text_layer: bool = True  # vorhandene Textebene übernehmen statt neu erkennen
    rotate_check: bool = True  # unsichere Drehung per Texterkennung in beiden Lagen entscheiden
    rotate_min_words: int = ROTATE_CHECK_MIN_WORDS  # … gedrehte Lage braucht mindestens so viele sichere Wörter
    rotate_factor: float = ROTATE_CHECK_FACTOR  # … und so viel mal mehr als die ungedrehte
    sharpen: int = 150  # Nachschärfen vor der Kodierung in % (Unscharfmaskierung); 0 = aus
    sharpen_radius: float = 1.5  # Radius in Pixeln bei 200 dpi (skaliert mit der Auflösung)
    mask_sensitivity: float = 0.5  # Faktor auf die Schwellen der Textmaske; kleiner = mehr Schrift scharf, 1 = recode_pdf-Standard
    max_dpi: int = 0  # Obergrenze der Auflösung für kodierte Seiten; 0 = aus (Originalauflösung)
    timing: bool = False  # Laufzeiten je Schritt und Seite ausgeben (Analyse/Optimierung)
    poppler_check: bool = True  # Ergebnis zusätzlich mit Poppler (pdftoppm) rendern – wie Paperless es liest
    keep_original: bool = False  # Original bis zur Prüfung als Version aufbewahren (originals.py)
    note: bool = False  # Notiz am Dokument: was an der Datei gemacht wurde (notes.py; braucht API-Token)
    note_unchanged: bool = False  # … auch für nicht komprimierte Dateien (Grund)

    @classmethod
    def from_env(cls) -> Settings:
        workers = int(os.environ.get("PAPERLESS_TASK_WORKERS", "1"))
        default_jobs = max((os.cpu_count() or 1) // max(workers, 1), 1)
        return cls(
            language=os.environ.get("PAPERLESS_OCR_LANGUAGE", "eng"),
            deskew=_env_bool("PAPERLESS_OCR_DESKEW", True),
            rotate=_env_bool("PAPERLESS_OCR_ROTATE_PAGES", True),
            rotate_threshold=_env_num("PAPERLESS_OCR_ROTATE_PAGES_THRESHOLD", 12.0),
            # MRC_JOBS (eigener Wert) vor PAPERLESS_THREADS_PER_WORKER vor Kerne ÷ Worker
            jobs=_env_num("MRC_JOBS", default_jobs, int, fallback="PAPERLESS_THREADS_PER_WORKER"),
            remove_blank=_env_bool("MRC_REMOVE_BLANK_PAGES", True),
            blank_ink_percent=_env_num("MRC_BLANK_INK_PERCENT", BLANK_INK_PERCENT),
            blank_ink_contrast=_env_num("MRC_BLANK_INK_CONTRAST", BLANK_INK_CONTRAST, int),
            bg_downsample=_env_num("MRC_BG_DOWNSAMPLE", 2, int),
            bg_rate=_env_num("MRC_BG_COMPRESSION_RATE", 200.0),
            fit_a4=_env_bool("MRC_FIT_A4", True),
            fit_size=_env_choice("MRC_FIT_PAGE_SIZE", "a4", tuple(PAGE_SIZES)),
            deskew_min=_env_num("MRC_DESKEW_MIN_ANGLE", MIN_SKEW_DEG),
            deskew_max=_env_num("MRC_DESKEW_MAX_ANGLE", 5.0),
            deskew_confidence=_env_num("MRC_DESKEW_MIN_CONFIDENCE", 1.3),
            skip_photos=_env_bool("MRC_SKIP_PHOTOS", True),
            photo_paper_percent=_env_num("MRC_PHOTO_PAPER_PERCENT", 50.0),
            photo_min_words=_env_num("MRC_PHOTO_MIN_WORDS", 10, int),
            blank_paper_percent=_env_num("MRC_BLANK_PAPER_PERCENT", 90.0),
            vector_pages=_env_bool("MRC_VECTOR_PAGES", True),
            vector_min_items=_env_num("MRC_VECTOR_MIN_ITEMS", 1000, int),
            vector_dpi=_env_num("MRC_VECTOR_DPI", 300, int),
            force=_env_bool("MRC_FORCE", False),
            progress=_env_bool("MRC_PROGRESS", False),
            mixed_pdfs=_env_bool("MRC_MIXED_PDFS", True),
            keep_text_layer=_env_bool("MRC_KEEP_TEXT_LAYER", True),
            rotate_check=_env_bool("MRC_ROTATE_CHECK", True),
            rotate_min_words=_env_num("MRC_ROTATE_CHECK_MIN_WORDS", ROTATE_CHECK_MIN_WORDS, int),
            rotate_factor=_env_num("MRC_ROTATE_CHECK_FACTOR", ROTATE_CHECK_FACTOR),
            max_dpi=_env_num("MRC_MAX_DPI", 0, int),
            sharpen=_env_num("MRC_SHARPEN", 150, int),
            mask_sensitivity=_env_num("MRC_MASK_FACTOR", 0.5),
            sharpen_radius=_env_num("MRC_SHARPEN_RADIUS", 1.5),
            timing=_env_bool("MRC_TIMING", False),
            poppler_check=_env_bool("MRC_POPPLER_CHECK", True),
            keep_original=_env_bool("MRC_KEEP_ORIGINAL", False),
            note=_env_bool("MRC_NOTE", True),
            note_unchanged=_env_bool("MRC_NOTE_UNCHANGED", False),
        )


class Stopwatch:
    """Misst aufeinanderfolgende Schritte: lap("Name") schließt den laufenden Schritt ab."""

    def __init__(self) -> None:
        self.start = self.last = time.perf_counter()
        self.laps: list[tuple[str, float]] = []

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.laps.append((name, now - self.last))
        self.last = now

    def __str__(self) -> str:
        parts = ", ".join(f"{name} {seconds:.1f}s" for name, seconds in self.laps)
        return f"{parts} | {t('total')} {self.last - self.start:.1f}s"


# Höchstdauer eines externen Programms (Tesseract, recode_pdf, pdftoppm …) je Seite. Normal: Sekunden bis wenige
# Minuten; ein hängendes Programm hielte sonst den Paperless-Worker unbegrenzt fest.
TOOL_TIMEOUT = 1800


def run(*cmd: str | Path, timeout: float = TOOL_TIMEOUT) -> subprocess.CompletedProcess:
    """Externes Programm ausführen; bei Überschreitung von timeout wird es samt allen Unterprozessen beendet
    (eigene Prozessgruppe – recode_pdf startet z. B. opj_compress und jbig2) und subprocess.TimeoutExpired geworfen."""
    env = {**os.environ, "PATH": f"{TOOLS_DIR}{os.pathsep}{os.environ.get('PATH', '')}"}
    args = [str(c) for c in cmd]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                          start_new_session=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


# ----------------------------------------------------------------------------- Erkennung


def is_scan_page(page: pymupdf.Page) -> bool:
    """Genau ein Bild, das die Seite fast ganz bedeckt, und kein sichtbarer Text."""
    images = page.get_image_info()
    if len(images) != 1:
        return False
    covered = pymupdf.Rect(images[0]["bbox"]) & page.rect
    if covered.get_area() < 0.9 * page.rect.get_area():
        return False
    return all(span["type"] == 3 or span.get("opacity", 1) == 0 for span in page.get_texttrace())


def is_vector_page(page: pymupdf.Page, min_items: int) -> bool:
    """Kein Bild, kein sichtbarer Text, aber sehr viele Vektorelemente (Linien, Kurven, Rechtecke): ein beim Scannen
    vektorisierter Scan (ohne Textebene, groß)."""
    if page.get_image_info():
        return False
    if any(span["type"] != 3 and span.get("opacity", 1) != 0 for span in page.get_texttrace()):
        return False
    return sum(len(path["items"]) for path in page.get_cdrawings()) >= min_items


def force_dpi(page: pymupdf.Page, limit: int) -> float:
    """Auflösung, mit der MRC_FORCE eine Seite rendert. Besteht sie nur aus Bildern (zusammengesetzter Scan, z. B. vom
    Kopierer in Ebenen zerlegt oder von einem Druckertreiber in Streifen), die höchste Auflösung der Bilder ab 1 % der
    Seitenfläche – kleine Logos und Stempel zählen nicht –, höchstens limit. Mit sichtbarem Text oder Vektorgrafik
    limit (MRC_VECTOR_DPI), damit Schrift scharf bleibt."""
    visible_text = any(span["type"] != 3 and span.get("opacity", 1) != 0 for span in page.get_texttrace())
    if visible_text or page.get_cdrawings():
        return limit
    dpis = []
    for info in page.get_image_info():
        box = pymupdf.Rect(info["bbox"]) & page.rect
        if box.get_area() >= 0.01 * page.rect.get_area():
            dpis.append(72 * max(info["width"] / box.width, info["height"] / box.height))
    return min(max(dpis), limit) if dpis else limit


def ink_contrast(page: pymupdf.Page) -> np.ndarray:
    """Je Pixel: um wie viele Helligkeitsstufen dunkler als der lokale Papierton (Rand ignoriert)."""
    zoom = 600 / page.rect.width
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY, alpha=False)
    gray = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    # lokaler Papierton: Median auf 1/4 der Auflösung (wie Fenster 31 px bei voller), dann zurückskaliert
    paper = gray.reduce(4).filter(ImageFilter.MedianFilter(7)).resize(gray.size, Image.BILINEAR)
    darker = np.asarray(paper, np.int16) - np.asarray(gray, np.int16)
    m_y, m_x = max(int(0.02 * darker.shape[0]), 1), max(int(0.02 * darker.shape[1]), 1)
    return darker[m_y:-m_y, m_x:-m_x]


def ink_percent(page: pymupdf.Page, contrast: int = INK_CONTRAST) -> float:
    """Anteil Pixel (%), die mindestens um contrast dunkler sind als der lokale Papierton."""
    return float((ink_contrast(page) > contrast).mean() * 100)


def paper_percent(page: pymupdf.Page) -> float:
    """Anteil der Fläche in Papierton (hell, ungesättigt) in %; 3 % Rand ignoriert.
    Für die Leerseitenprüfung: eine leere Seite ist fast vollständig Papier."""
    zoom = 600 / page.rect.width
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csRGB, alpha=False)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).astype(np.int16)
    m = int(0.03 * pix.width)
    a = a[m:-m, m:-m]
    luma = a @ np.array([0.299, 0.587, 0.114])
    saturation = a.max(axis=2) - a.min(axis=2)
    paper = np.percentile(luma, 95)
    return float(((np.abs(luma - paper) < 30) & (saturation < 40)).mean() * 100)


def analyse_page(path: Path, index: int, blank_contrast: int = BLANK_INK_CONTRAST) -> tuple[float, float, float]:
    """Tintenanteil, Tintenanteil bei blank_contrast (für die Leerseitenprüfung) und Papieranteil einer Seite (je %)."""
    with pymupdf.open(path) as doc:
        page = doc[index]
        darker = ink_contrast(page)
        return (float((darker > INK_CONTRAST).mean() * 100), float((darker > blank_contrast).mean() * 100),
                paper_percent(page))


def confident_words(hocr: str, min_confidence: int = 60) -> int:
    """Anzahl sicher erkannter Wörter (≥ 3 Buchstaben/Ziffern) in Tesseract-hOCR."""
    count = 0
    for confidence, inner in re.findall(r"class='ocrx_word'[^>]*x_wconf (\d+)[^>]*>(.*?)</span>", hocr, re.S):
        text = re.sub(r"<[^>]+>", "", inner)
        if int(confidence) >= min_confidence and sum(c.isalnum() for c in text) >= 3:
            count += 1
    return count


def image_scale(page: pymupdf.Page) -> float:
    """Auflösung des Seitenbilds als Faktor zu 72 dpi (wie pdf-metadata-json, ohne eigenen Prozess)."""
    scale_x = scale_y = 1.0
    for info in page.get_image_info():
        x0, y0, x1, y1 = info["bbox"]
        if abs(x1 - x0) < info["width"]:
            scale_x = info["width"] / abs(x1 - x0)
        if abs(y1 - y0) < info["height"]:
            scale_y = info["height"] / abs(y1 - y0)
    scale = max(scale_x, scale_y) if page.get_image_info() else 300 / 72
    return min(scale, 25000 / page.rect.width, 25000 / page.rect.height)


def pmap(fn, args: list[tuple], jobs: int, done: Callable[[], None] = lambda: None) -> list:
    """fn(*a) für alle a, bei jobs > 1 in getrennten Prozessen; Reihenfolge bleibt erhalten. done() nach jedem
    fertigen Aufruf (Fortschritt)."""
    if jobs <= 1 or len(args) <= 1:
        results = []
        for a in args:
            results.append(fn(*a))
            done()
        return results
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # Tesseract nicht zusätzlich mehrfädig
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=min(jobs, len(args)), mp_context=ctx) as pool:
        futures = [pool.submit(fn, *a) for a in args]
        for _ in as_completed(futures):
            done()
        return [future.result() for future in futures]


# ----------------------------------------------------------------------------- OCR-Hilfen


def orientation(image_path: Path) -> tuple[int, float]:
    """Nötige Drehung laut Tesseract-OSD (0, 90, 180, 270) und deren Sicherheit."""
    try:
        out = run("tesseract", image_path, "-", "--psm", "0").stdout
    except subprocess.CalledProcessError:
        return 0, 0.0  # z. B. zu wenig Text für eine Erkennung
    values = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
    return int(values.get("Rotate", "0").strip()), float(values.get("Orientation confidence", "0").strip())




def decide_rotation(rotate: int, confidence: float, threshold: float, check: bool,
                    count: Callable[[int], int], min_words: int = ROTATE_CHECK_MIN_WORDS,
                    factor: float = ROTATE_CHECK_FACTOR) -> tuple[int, int | None, int | None]:
    """Drehung für eine Seite: OSD bei ausreichender Sicherheit; sonst (falls check) entscheidet die Texterkennung
    in beiden Lagen – count(Grad) liefert die sicher erkannten Wörter. Rückgabe: (Drehung, Wörter ungedreht,
    Wörter gedreht); die Wortzahlen nur, wenn verglichen wurde."""
    if not rotate:
        return 0, None, None
    if confidence >= threshold:
        return rotate, None, None
    if not check:
        return 0, None, None
    kept, turned = count(0), count(rotate)
    better = turned >= max(min_words, factor * kept)
    return (rotate if better else 0), kept, turned


def skew_angle(image: Image.Image, max_angle: float = 5.0, min_confidence: float = 1.3) -> float | None:
    """Schräglage per Projektionsprofil: Winkel mit der größten Varianz der Zeilensummen.
    None (= unklar, nicht drehen), wenn
    - das Ergebnis am Rand des Suchbereichs liegt (keine erkennbaren Zeilen, z. B. Foto) oder
    - sich der beste Winkel kaum abhebt: Varianz am besten Winkel < min_confidence × Median über den Suchbereich.
      Das passiert, wenn statt Textzeilen Logos, Stempel o. Ä. die Bewertung bestimmen (z. B. ein Wort neben einem
      Logo: früher +3,3° auf einer geraden Seite). Gemessen: ohne Zeilenstruktur ≤ 1,14, mit ≥ 1,43.
      Gleiches Prinzip wie Leptonica (pixFindSkew), das erst ab einer Konfidenz von 3 (max/min seiner
      Bewertungsfunktion) dreht."""
    small = image.convert("L").resize((800, round(800 * image.height / image.width)))
    a = np.asarray(small, np.float32)
    binary = Image.fromarray(((a < a.mean() - a.std()) * 255).astype(np.uint8))

    def score(angle: float) -> float:
        return float(np.asarray(binary.rotate(angle), np.float32).sum(axis=1).var())

    angles = np.arange(-max_angle, max_angle + 0.01, 0.5)
    scores = [score(angle) for angle in angles]
    best = int(np.argmax(scores))
    coarse = float(angles[best])
    if abs(coarse) >= max_angle - 0.01:
        return None
    if scores[best] < min_confidence * float(np.median(scores)):
        return None
    return round(float(max(np.arange(coarse - 0.5, coarse + 0.51, 0.1), key=score)), 1)


# ----------------------------------------------------------------------------- Verarbeitung


def encode_page(page_pdf: Path, work: Path, settings: Settings, label: str = "Page",
                render_dpi: float | None = None, photo_check: bool = False) -> tuple[Path | None, bool, dict]:
    """Kodiert eine einseitige Scan-PDF per MRC. Rückgabe: Ergebnis (None = Foto, Seite bleibt),
    Textebene übernommen?, Angaben für die Notiz (rotated: Grad, deskewed: Winkel).
    render_dpi: feste Auflösung (Vektorseiten); sonst die des Seitenbilds.
    photo_check: Seite nur kodieren, wenn genug Text erkannt wird (sonst Foto)."""
    clock = Stopwatch()
    info: dict = {}
    with pymupdf.open(page_pdf) as doc:
        page = doc[0]
        scale = render_dpi / 72 if render_dpi else image_scale(page)
        if settings.max_dpi:
            scale = min(scale, settings.max_dpi / 72)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
        words = [w[4] for w in page.get_text("words")]
        has_text = settings.keep_text_layer and bool(words)
        x0, y0, x1, y1 = page.rect
    meta_file = work / "meta.json"  # Eingabe für pdf-to-hocr, Felder wie bei pdf-metadata-json
    meta_file.write_text(json.dumps({"page_data": [{
        "estimated_scale": scale, "estimated_ppi": int(72 * scale),
        "estimated_default_render_res": [x0 * scale, y0 * scale, x1 * scale, y1 * scale]}]}))
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    image_path = work / "page.png"
    dpi = 72 * scale
    clock.lap(t("lap_render"))

    def save(img: Image.Image) -> None:
        img.save(image_path, dpi=(dpi, dpi), compress_level=1)  # Zwischendatei: schnell statt klein

    if has_text:
        if photo_check and sum(sum(c.isalnum() for c in w) >= 3 for w in words) < settings.photo_min_words:
            log(t("photo_text_layer", label=label))
            return None, has_text, info
        hocr = run(sys.executable, "-m", "paperless_mrc.compat", "pdf-to-hocr", "-f", page_pdf, "-J", meta_file).stdout
        save(image)
        clock.lap(t("lap_text_layer"))
    else:
        save(image)
        if settings.rotate:
            suggested, confidence = orientation(image_path)

            def count(degrees: int) -> int:
                candidate = work / f"orientation-{degrees}.png"
                (image.rotate(-degrees, expand=True) if degrees else image).save(
                    candidate, dpi=(dpi, dpi), compress_level=1)
                return confident_words(run("tesseract", candidate, "-", "-l", settings.language, "hocr").stdout)

            rotate, kept, turned = decide_rotation(suggested, confidence, settings.rotate_threshold,
                                                   settings.rotate_check, count, settings.rotate_min_words,
                                                   settings.rotate_factor)
            if kept is not None:
                log(t("rotate_checked", label=label, confidence=confidence, kept=kept, turned=turned,
                      degrees=suggested))
            if rotate:
                image = image.rotate(-rotate, expand=True)
                log(t("rotated", label=label, degrees=rotate))
                info["rotated"] = rotate
        clock.lap(t("lap_orientation"))
        if settings.deskew:
            angle = skew_angle(image, settings.deskew_max, settings.deskew_confidence)
            if angle is None:
                log(t("skew_unclear", label=label))
            elif abs(angle) >= max(settings.deskew_min, 0.05):
                image = image.rotate(angle, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
                log(t("deskewed", label=label, angle=angle))
                info["deskewed"] = round(float(angle), 1)
        save(image)
        clock.lap(t("lap_deskew"))
        hocr = run("tesseract", image_path, "-", "-l", settings.language, "hocr").stdout
        clock.lap("OCR")
        if photo_check and (found := confident_words(hocr)) < settings.photo_min_words:
            log(t("photo_words", label=label, n=found))
            return None, has_text, info

    if settings.sharpen:
        # Erst nach der Texterkennung (die würde durch verstärktes Rauschen schlechter): hellgraue,
        # dünne Striche fallen sonst teils unter die Schwelle der Maske und landen im verkleinerten
        # Hintergrund – sie wirken dann unscharf. Nachschärfen hebt ihren Kontrast.
        radius = settings.sharpen_radius * dpi / 200
        save(image.filter(ImageFilter.UnsharpMask(radius=radius, percent=settings.sharpen, threshold=2)))
    hocr_path = work / "page.hocr"
    hocr_path.write_text(hocr)
    out = work / "page_mrc.pdf"
    mask = "jbig2" if shutil.which("jbig2") else "ccitt"
    run(sys.executable, "-m", "paperless_mrc.recode", f"{settings.mask_sensitivity:g}", "-I", image_path, "-T", hocr_path, "-o", out, "--dpi", str(round(dpi)),
        "-J", "openjpeg", "--mrc-image-format", "jpeg2000", "--mask-compression", mask,
        "--bg-downsample", str(settings.bg_downsample), f"--bg-compression-flags=-r {settings.bg_rate:g}")
    clock.lap("MRC")
    if settings.timing:
        log(t("time", label=label, clock=clock) + f" ({image.width}x{image.height} px, {dpi:.0f} dpi)")
    return out, has_text, info


def fit_page(pdf: pikepdf.Pdf, page: pikepdf.Page, size: tuple[float, float] = A4) -> bool:
    """Skaliert offensichtlich zu große Seiten (z. B. 72-ppi-Handyscans) in das Zielformat (Seitenverhältnis bleibt)."""
    x0, y0, x1, y1 = (float(v) for v in page.mediabox)
    w, h = x1 - x0, y1 - y0
    if min(w, h) <= A3_WIDTH:
        return False
    box_w, box_h = (size[1], size[0]) if w > h else size
    f = min(box_w / w, box_h / h)
    page.contents_add(pikepdf.Stream(pdf, f"q {f:.6f} 0 0 {f:.6f} {-x0 * f:.4f} {-y0 * f:.4f} cm\n".encode()),
                      prepend=True)
    page.contents_add(pikepdf.Stream(pdf, b"\nQ"))
    page.mediabox = pikepdf.Array([0, 0, w * f, h * f])
    if "/CropBox" in page.obj:
        del page.obj["/CropBox"]
    return True


def fix_smask_colorspace(page: pikepdf.Page) -> None:
    """recode_pdf legt die Maske im ICC-Farbraum an; die PDF-Norm verlangt DeviceGray
    (sonst zeigt z. B. Poppler nur den Hintergrund)."""
    for image in page.get_images().values():
        smask = image.get("/SMask")
        if smask is not None and smask.get("/ColorSpace") != pikepdf.Name.DeviceGray:
            smask.ColorSpace = pikepdf.Name.DeviceGray


def replace_page_content(pdf: pikepdf.Pdf, page: pikepdf.Page, new: pikepdf.Page) -> None:
    """Ersetzt Inhalt und Größe einer Seite, behält aber das Seitenobjekt selbst – damit bleiben
    Lesezeichen und Verweise auf die Seite gültig."""
    obj, copied = page.obj, pdf.copy_foreign(new.obj)  # nicht eingebundene Reste entfallen beim Speichern
    obj.Contents = copied.Contents
    obj.Resources = copied.Resources
    obj.MediaBox = pikepdf.Array([float(v) for v in new.mediabox])
    # Drehung und Anmerkungen sind im neuen Seitenbild bereits enthalten
    for key in ("/CropBox", "/TrimBox", "/BleedBox", "/ArtBox", "/Rotate", "/UserUnit", "/Annots", "/Thumb"):
        if key in obj:
            del obj[key]


def build(src: Path, encode: list[int], blank: list[int], settings: Settings, work: Path,
          vectors: set[int] = frozenset(), doubtful: set[int] = frozenset(), forced: dict[int, float] | None = None
          ) -> tuple[Path | None, list[tuple[bool, bool, dict]]]:
    """Kodiert die Scan-Seiten neu und setzt sie an ihrer Stelle in die Originaldatei ein.
    Alle anderen Seiten, Lesezeichen und Metadaten bleiben, wie sie sind; leere Seiten entfallen."""
    with pikepdf.open(src) as pdf, contextlib.ExitStack() as parts:
        page_dirs = []
        for index in encode:
            page_dir = work / f"p{index:04d}"
            page_dir.mkdir()
            single = pikepdf.new()
            single.pages.append(pdf.pages[index])
            single.save(page_dir / "in.pdf")
            page_dirs.append(page_dir)

        forced = forced or {}
        args = [(d / "in.pdf", d, settings, t("page", n=index + 1),
                 settings.vector_dpi if index in vectors else forced.get(index), index in doubtful)
                for d, index in zip(page_dirs, encode)]
        finished = [0]

        def page_done() -> None:
            finished[0] += 1
            progress(settings, finished[0], len(args))

        progress(settings, 0, len(args))
        encoded = pmap(encode_page, args, settings.jobs, page_done)
        results = [(path is not None, had_text, info) for path, had_text, info in encoded]
        if not any(coded for coded, _, _ in results):
            return None, results

        resized = 0
        for index, (path, _, info) in zip(encode, encoded):
            if path is None:  # Foto: Seite bleibt unverändert
                continue
            part = parts.enter_context(pikepdf.open(path))  # bis zum Speichern offen halten
            page = pdf.pages[index]
            replace_page_content(pdf, page, part.pages[0])
            if settings.fit_a4 and fit_page(pdf, page, PAGE_SIZES[settings.fit_size]):
                resized += 1
                info["resized"] = True
            fix_smask_colorspace(page)
        if resized:
            log(t("resized", n=resized, size={"a4": "A4", "letter": "Letter", "legal": "Legal"}[settings.fit_size]))
        for index in sorted(blank, reverse=True):
            del pdf.pages[index]
        out = work / "result.pdf"
        # fix_metadata_version=False: sonst schreibt pikepdf beim Speichern die PDF-Version in vorhandene
        # XMP-Metadaten (Kopierer/Scanner schreiben sie) und braucht dafür lxml; fehlt es (Mac-App) oder sind die
        # Metadaten fehlerhaft, scheitert das Speichern („While trying to update XMP metadata“). XMP bleibt unverändert.
        pdf.save(out, compress_streams=True, object_stream_mode=pikepdf.ObjectStreamMode.generate,
                 fix_metadata_version=False)
    return out, results


def verify(src: Path, keep: list[int], out: Path, text_checked: set[int], work: Path,
           poppler_check: bool = True) -> None:
    """Wirft eine Ausnahme, wenn das Ergebnis nicht verwendet werden darf.
    text_checked: Seiten (alte Nummern), deren Text erhalten bleiben muss."""
    with pymupdf.open(src) as before, pymupdf.open(out) as after:
        if after.page_count != len(keep):
            raise RuntimeError(t("page_count", got=after.page_count, expected=len(keep)))
        for n, index in enumerate(keep):
            if index not in text_checked:
                continue
            words_before = len(before[index].get_text("words"))
            words_after = len(after[n].get_text("words"))
            if words_after < 0.95 * words_before:
                raise RuntimeError(t("text_incomplete", n=index + 1, after=words_after, before=words_before))
    if not poppler_check:  # z. B. Mac-App: prüft stattdessen mit dem PDF-Darsteller von macOS
        return
    check = run("pdftoppm", "-r", "10", "-png", out, work / "check")
    if "error" in check.stderr.lower():
        raise RuntimeError(t("poppler_failed", error=check.stderr.strip()))


def save_note(settings: Settings, status: str, reason: str, **data) -> None:
    """Angaben für die Notiz am Dokument ablegen (notes.py) – nie zu Lasten der Komprimierung."""
    if not settings.note or (status == "unchanged" and not settings.note_unchanged):
        return
    if reason == "original_version":  # das angehängte Original ist eine Version, kein neues Dokument
        return
    try:
        notes.save(os.environ.get("TASK_ID", ""), {"status": status, "reason": reason, **data})
    except Exception as exc:
        log(t("note_failed", error=exc))


def process(path: Path, settings: Settings) -> None:
    def finish(status: str, reason: str, **data) -> None:
        report(path.name, status, reason, **data)
        save_note(settings, status, reason, **data)

    if path.suffix.lower() != ".pdf":
        log(t("not_pdf", name=path.name))
        finish("unchanged", "not_pdf")
        return
    if originals.is_own_upload(path):  # auch bei inzwischen abgeschalteter Option: nie das Original komprimieren
        log(t("own_version", name=path.name))
        finish("unchanged", "original_version")
        return
    clock = Stopwatch()
    with pymupdf.open(path) as doc:
        if doc.get_sigflags() > 0:
            log(t("signed", name=path.name))
            finish("unchanged", "signed")
            return
        if doc.metadata.get("encryption"):  # pikepdf würde Schutz und Rechtebeschränkungen beim Speichern entfernen
            log(t("encrypted", name=path.name))
            finish("unchanged", "encrypted")
            return
        pages = doc.page_count
        scans = [i for i, page in enumerate(doc) if is_scan_page(page)]
        vectors = [i for i, page in enumerate(doc) if settings.vector_pages and i not in scans
                   and is_vector_page(page, settings.vector_min_items)]
        forced = {i: force_dpi(page, settings.vector_dpi) for i, page in enumerate(doc)
                  if settings.force and i not in scans and i not in vectors}
    candidates = sorted(scans + vectors + list(forced))
    if not candidates:
        log(t("no_scanned_pages", name=path.name))
        finish("unchanged", "no_scanned_pages")
        return
    if not settings.mixed_pdfs and len(candidates) < pages:
        log(t("mixed_disabled", name=path.name))
        finish("unchanged", "mixed_disabled")
        return

    clock.lap(t("lap_detect"))
    photos, blank, doubtful = [], [], set()
    if settings.remove_blank or settings.skip_photos:
        # im eigenen Prozess: ~0,1 s je Seite, Prozessstart wäre teurer (live: 2,3 s statt 6,6 s mit 4 Prozessen)
        stats = [analyse_page(path, i, settings.blank_ink_contrast) for i in candidates]
        for i, (ink, faint_ink, paper) in zip(candidates, stats):
            little_ink = ink < settings.blank_ink_percent
            if faint_ink < settings.blank_ink_percent and paper >= settings.blank_paper_percent:  # leeres Papier
                if settings.remove_blank:
                    blank.append(i)
            elif settings.skip_photos and i not in vectors:  # Scans und erzwungene Seiten
                if little_ink:  # kaum Kontraste, aber kein leeres Papier (z. B. Foto einer Wand, blasser Beleg)
                    photos.append(i)
                elif paper < settings.photo_paper_percent:
                    # farbig hinterlegtes Dokument oder Foto: entscheidet die Texterkennung
                    doubtful.add(i)
    clock.lap(t("lap_analyse"))
    encode = [i for i in candidates if i not in photos and i not in blank]
    if not encode:
        log(t("nothing_to_compress", name=path.name, photos=len(photos), blank=len(blank)))
        finish("unchanged", "nothing_to_compress", photos=len(photos), blank=len(blank))
        return
    keep = [i for i in range(pages) if i not in blank]
    others = pages - len(candidates)

    with tempfile.TemporaryDirectory(prefix="paperless-mrc-") as tmp:
        work = Path(tmp)
        out, results = build(path, encode, blank, settings, work, set(vectors), doubtful, forced)
        clock.lap(t("lap_encode", n=len(encode), jobs=settings.jobs))
        photos += [i for i, (coded, _, _) in zip(encode, results) if not coded]
        if out is None:
            log(t("nothing_to_compress", name=path.name, photos=len(photos), blank=len(blank)))
            finish("unchanged", "nothing_to_compress", photos=len(photos), blank=len(blank))
            return
        text_kept = [had for coded, had, _ in results if coded]
        coded = [i for i, (c, _, _) in zip(encode, results) if c]
        must_keep_text = {i for i, (c, had, _) in zip(encode, results) if c and had} | (set(keep) - set(coded))
        verify(path, keep, out, must_keep_text, work, settings.poppler_check)
        clock.lap(t("lap_verify"))
        size_before, size_after = path.stat().st_size, out.stat().st_size
        if size_after >= size_before:
            log(t("not_smaller", name=path.name, size_after=size_after // 1024))
            finish("unchanged", "not_smaller", size_before=size_before, size_after=size_after)
            return
        task_id = os.environ.get("TASK_ID", "")
        if settings.keep_original:
            originals.hold(path, task_id)  # wirft bei Fehlern: Datei bleibt unverändert
            log(t("original_held", name=path.name))
        staged = path.with_name(path.name + ".mrc-tmp")
        try:
            shutil.copyfile(out, staged)
            os.replace(staged, path)
        except BaseException:
            staged.unlink(missing_ok=True)
            if settings.keep_original:  # Paperless speichert dann das Original selbst – Ablage zurücknehmen
                originals.release(task_id)
            raise

    source = "kept" if all(text_kept) else "ocr" if not any(text_kept) else "mixed"
    vectorised = len([i for i in vectors if i in coded])
    details = [t("detail_blank", n=len(blank)) if blank else "",
               t("detail_photos", n=len(photos)) if photos else "",
               t("detail_vectors", n=vectorised) if vectors else "",
               t("detail_forced", n=len([i for i in forced if i in coded])) if forced else "",
               t("detail_digital", n=others) if others else ""]
    if settings.timing:
        log(t("time", label=path.name, clock=clock))
    log(t("compressed", name=path.name, size_before=size_before // 1024, size_after=size_after // 1024,
          pages=len(keep), details="".join(f", {d}" for d in details if d), source=t(f"source_{source}")))
    report(path.name, "compressed", "compressed", size_before=size_before, size_after=size_after, pages=len(keep),
           blank_removed=len(blank), photos=len(photos), vectorised=vectorised, digital=others, text_layer=source)
    coded_info = [(i, had, info) for i, (c, had, info) in zip(encode, results) if c]
    save_note(settings, "compressed", "compressed", size_before=size_before, size_after=size_after,
              pages=len(keep), pages_before=pages, blank_pages=[i + 1 for i in blank],
              photos_pages=sorted(i + 1 for i in photos), vectorised_pages=[i + 1 for i in vectors if i in coded],
              digital_pages=[i + 1 for i in range(pages) if i not in candidates],
              rotated=[(i + 1, info["rotated"]) for i, _, info in coded_info if info.get("rotated")],
              deskewed=[(i + 1, info["deskewed"]) for i, _, info in coded_info if info.get("deskewed") is not None],
              resized_pages=[i + 1 for i, _, info in coded_info if info.get("resized")],
              fit_size={"a4": "A4", "letter": "Letter", "legal": "Legal"}[settings.fit_size],
              text_kept_pages=[i + 1 for i, had, _ in coded_info if had],
              text_ocr_pages=[i + 1 for i, had, _ in coded_info if not had],
              languages=settings.language, seconds=round(clock.last - clock.start, 1))

def main() -> int:
    working_path = os.environ.get("DOCUMENT_WORKING_PATH")
    if not working_path:
        log(t("no_working_path"))
        return 0
    settings = None
    try:
        settings = Settings.from_env()
        process(Path(working_path), settings)
    except Exception as exc:  # fail-safe: Paperless soll das Original normal verarbeiten
        detail = exc.stderr.strip()[-500:] if isinstance(exc, subprocess.CalledProcessError) else ""
        error = f"{exc!r} {detail}".strip()
        log(t("error", error=error))
        report(Path(working_path).name, "error", "error", message=error)
        if settings is not None:
            save_note(settings, "error", "error", message=error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
