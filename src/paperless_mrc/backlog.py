# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Philoneous
"""Bestehende Dokumente nachträglich komprimieren (MRC_BACKLOG, Standard aus).

Dokumente bekommen in Paperless das Tag „MRC: komprimieren“ (bzw. „MRC: compress“, MRC_BACKLOG_TAG) oder
„MRC: erzwingen“ (bzw. „MRC: force“, MRC_BACKLOG_FORCE_TAG; dann mit MRC_FORCE: jede Seite gerendert und wie ein Scan
behandelt). paperless-mrc-backlog (systemd-Timer) verarbeitet sie wie beim Einlesen; Dokument-ID und alle Angaben
bleiben:
1. Kopie der gespeicherten Datei mit dem Pre-Consume-Skript komprimieren (gleiche Einstellungen und Prüfungen;
   eigene TASK_ID, damit Original-Ablage und Notiz wie beim Einlesen entstehen).
2. in_paperless.py replace (mit dem Python von Paperless): Datei an Ort und Stelle ersetzen, Prüfsumme und
   Seitenzahl nachziehen, Archivdatei entfernen, Tag entfernen, Inhalt/Vorschau/Suchindex erneuern.
3. Wie das Post-Consume-Skript: Original als Version „Original“ anhängen (MRC_KEEP_ORIGINAL), Notiz (MRC_NOTE).
Unverändert gebliebene Dokumente verlieren nur das Tag. Dokumente mit Versionen bleiben unverändert: Paperless zeigt
die neueste Version an, und eine angehängte Version „Original“ würde sie verdrängen.

Gleichzeitige Läufe sind unschädlich: replace prüft unter Paperless' Dateisperre, dass die Datei noch die alte
Prüfsumme hat. Ist unklar, ob ersetzt wurde, bleibt die abgelegte Kopie des Originals liegen.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from paperless_mrc import main as mrc
from paperless_mrc import notes, originals

TAGS = ("MRC: compress", "MRC: komprimieren")  # Standardnamen (Englisch, Deutsch)
FORCE_TAGS = ("MRC: force", "MRC: erzwingen")
DB_PREFIX = "paperless-mrc-db: "
RESULT_PREFIX = "paperless-mrc-result: "


def enabled() -> bool:
    return mrc._env_bool("MRC_BACKLOG", False)


def tag_names(api: originals.Api | None, force: bool = False) -> tuple[list[str], str]:
    """Gesuchte Tag-Namen und der Name für ein neues Tag (Sprache wie beim Feld „Original (MRC)“)."""
    explicit = (os.environ.get("MRC_BACKLOG_FORCE_TAG", "") if force else os.environ.get("MRC_BACKLOG_TAG", "")).strip()
    if explicit:
        return [explicit], explicit
    names = FORCE_TAGS if force else TAGS
    return list(names), names[1] if originals.german(api) else names[0]


def paperless_python() -> Path:
    return originals.CONF.parent / ".venv" / "bin" / "python"


def db(command: str, **args) -> dict:
    """Befehl in Paperless' Django ausführen (in_paperless.py)."""
    script = Path(__file__).with_name("in_paperless.py")
    proc = subprocess.run([str(paperless_python()), "-P", str(script), command, json.dumps(args)],
                          cwd=originals.CONF.parent / "src", capture_output=True, text=True,
                          timeout=mrc.TOOL_TIMEOUT)
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(DB_PREFIX):
            return json.loads(line[len(DB_PREFIX):])
    raise RuntimeError(f"{command}: exit {proc.returncode} {proc.stderr.strip()[-500:]}".strip())


def compress(path: Path, task_id: str, force: bool = False) -> dict:
    """Pre-Consume-Skript auf der Kopie, wie Paperless es aufruft; gibt dessen Ergebniszeile zurück.
    force: jede Seite rendern und wie einen Scan behandeln (MRC_FORCE)."""
    env = {**os.environ, "DOCUMENT_WORKING_PATH": str(path), "TASK_ID": task_id}
    if force:
        env["MRC_FORCE"] = "true"
    proc = subprocess.run([sys.executable, "-m", "paperless_mrc.main"], env=env, capture_output=True, text=True)
    result = {"status": "error", "reason": "error", "message": proc.stderr.strip()[-500:]}
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            result = json.loads(line[len(RESULT_PREFIX):])
        else:
            print(line, flush=True)
    return result


def post_consume(task_id: str, doc_id: int) -> None:
    """Wie PAPERLESS_POST_CONSUME_SCRIPT: Original anhängen, Notiz schreiben."""
    os.environ.update(TASK_ID=task_id, DOCUMENT_ID=str(doc_id))
    try:
        originals.post_consume()
    finally:
        for key in ("TASK_ID", "DOCUMENT_ID"):
            os.environ.pop(key, None)


def reason_text(reason: str, result: dict | None = None) -> str:
    key = f"backlog_reason_{reason}"
    if key in mrc.MESSAGES:
        return mrc.t(key)
    de = os.environ.get("MRC_LANGUAGE", "en").strip().lower().startswith("de")
    text = notes.TEXTS.get(f"reason_{reason}")
    values = {"photos": (result or {}).get("photos", 0), "blank": (result or {}).get("blank", 0)}
    return text[1 if de else 0].format(**values) if text else reason


def skip(doc: dict, tags: list[int], reason: str, settings: mrc.Settings) -> str:
    """Nicht anfassen: Tag entfernen, Notiz nur mit MRC_NOTE_UNCHANGED (wie beim Einlesen)."""
    task_id = f"mrc-backlog-{doc['id']}-{uuid.uuid4().hex[:12]}"
    os.environ["TASK_ID"] = task_id
    try:
        mrc.save_note(settings, "unchanged", reason)
    finally:
        os.environ.pop("TASK_ID", None)
    db("untag", id=doc["id"], tags=tags)
    post_consume(task_id, doc["id"])
    mrc.log(mrc.t("backlog_unchanged", doc=doc["id"], reason=reason_text(reason)))
    return "unchanged"


def process_document(doc: dict, tags: list[int], settings: mrc.Settings, force: bool = False) -> str:
    """Ein Dokument; tags: zu entfernende Auslöser-Tags; Ergebnis: compressed | unchanged | retry."""
    if doc["mime_type"] != "application/pdf":
        return skip(doc, tags, "not_pdf", settings)
    if doc["versions"]:
        return skip(doc, tags, "has_versions", settings)
    task_id = f"mrc-backlog-{doc['id']}-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="paperless-mrc-backlog-") as tmp:
        work = Path(tmp) / Path(doc["path"]).name
        shutil.copyfile(doc["path"], work)
        if originals.sha256(work) != doc["checksum"]:
            mrc.log(mrc.t("backlog_refused", doc=doc["id"], reason=reason_text("changed")))
            return "retry"
        result = compress(work, task_id, force)
        if result["status"] != "compressed":
            db("untag", id=doc["id"], tags=tags)
            post_consume(task_id, doc["id"])  # Notiz (Fehler immer, unverändert mit MRC_NOTE_UNCHANGED)
            reason = (result.get("message", "") if result["status"] == "error"
                      else reason_text(result["reason"], result))
            mrc.log(mrc.t("backlog_unchanged", doc=doc["id"], reason=reason))
            return "unchanged"
        held = originals.hold_dir() / f"{task_id}.json"
        try:
            answer = db("replace", id=doc["id"], checksum=doc["checksum"], file=str(work),
                        pages=result["pages"], tags=tags)
        except Exception as exc:
            # Unklar, ob die Datei schon ersetzt ist: abgelegtes Original und Notiz behalten (Aufräumen meldet es)
            mrc.log(mrc.t("backlog_failed", doc=doc["id"], error=exc))
            if held.exists():
                mrc.log(mrc.t("backlog_held", doc=doc["id"], file=held.with_suffix(".pdf")))
            return "retry"
    if not answer["ok"]:  # sicher nicht ersetzt
        originals.release(task_id)
        notes.discard(task_id)
        mrc.log(mrc.t("backlog_refused", doc=doc["id"], reason=reason_text(answer["reason"])))
        return "retry"
    if held.exists():  # damit das Aufräumen das Original auch ohne Paperless-Aufgabe zuordnen kann
        meta = json.loads(held.read_text())
        held.write_text(json.dumps({**meta, "document": doc["id"]}))
    mrc.log(mrc.t("backlog_compressed", doc=doc["id"], before=result["size_before"] // 1024,
                  after=result["size_after"] // 1024))
    if answer.get("finish_error"):
        mrc.log(mrc.t("backlog_finish_failed", doc=doc["id"], error=answer["finish_error"]))
    post_consume(task_id, doc["id"])
    return "compressed"


def run() -> int:
    originals.load_conf()
    if not enabled():
        mrc.log(mrc.t("backlog_disabled"))
        return 0
    settings = mrc.Settings.from_env()
    token = os.environ.get("MRC_API_TOKEN", "").strip()
    if settings.keep_original and not token:
        mrc.log(mrc.t("backlog_no_token"))
        return 1
    if not paperless_python().exists():
        mrc.log(mrc.t("backlog_no_paperless", python=paperless_python()))
        return 1
    api = originals.Api.from_env() if token else None
    work: dict[int, tuple[dict, list[int], bool]] = {}  # Dokument-ID → (Dokument, Auslöser-Tags, erzwingen)
    for force in (False, True):
        names, create = tag_names(api, force)
        listing = db("list", names=names, create=create)
        mrc.log(mrc.t("backlog_start", n=len(listing["documents"]), tag=listing["tag"]["name"]))
        for doc in listing["documents"]:
            _, tags, forced = work.get(doc["id"], (doc, [], False))
            work[doc["id"]] = (doc, tags + [listing["tag"]["id"]], forced or force)
    counts = {"compressed": 0, "unchanged": 0, "retry": 0}
    for doc, tags, force in (work[key] for key in sorted(work)):
        try:
            outcome = process_document(doc, tags, settings, force)
        except Exception as exc:
            mrc.log(mrc.t("backlog_failed", doc=doc["id"], error=exc))
            outcome = "retry"
        counts[outcome] += 1
    mrc.log(mrc.t("backlog_done", **counts))
    return 0


def main_cli() -> int:
    """Einstieg paperless-mrc-backlog (systemd-Timer oder von Hand: systemctl start paperless-mrc-backlog)."""
    try:
        return run()
    except Exception as exc:
        mrc.log(mrc.t("backlog_error", error=exc))
        return 1


if __name__ == "__main__":
    sys.exit(main_cli())
