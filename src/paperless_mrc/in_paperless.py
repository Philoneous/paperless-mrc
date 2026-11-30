# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Philoneous
"""Datenbankseite des Nachkomprimierens (paperless-mrc-backlog, backlog.py).

Läuft mit dem Python von Paperless-ngx (Django), nicht in der Umgebung von paperless-mrc, und wird deshalb
nie importiert, sondern als Skript gestartet: python -P in_paperless.py <befehl> <json>, Arbeitsverzeichnis
<Paperless>/src. Ausgabe: eine Zeile „paperless-mrc-db: {json}“.

Paperless-ngx 3 ersetzt die Datei eines Dokuments nie selbst (Drehen usw. legen Versionen an, die erste Version ist
nicht löschbar). Deshalb ersetzt „replace“ die gespeicherte Datei direkt, nach dem Muster von Paperless'
update_document_content_maybe_archive_file: unter MEDIA_LOCK, Datenbank und Dateitausch in einer Transaktion,
ohne Document.save() (das würde Dateien umbenennen). Inhalt, Vorschaubild und Suchindex erneuert danach Paperless'
eigene Funktion.

Befehle:
  list     {"names": [...], "create": name}  Tag suchen (sonst anlegen), Dokumente mit diesem Tag
  replace  {"id", "checksum", "file", "pages", "tags"}  Datei ersetzen, Tags entfernen, Inhalt neu erzeugen
  untag    {"id", "tags"}  nur Tags entfernen (Dokument blieb unverändert)
"""

import json
import os
import shutil
import sys
from pathlib import Path

PREFIX = "paperless-mrc-db: "


class Refused(Exception):
    """Dokument darf (gerade) nicht ersetzt werden; reason für das Protokoll."""


def setup() -> None:
    sys.path.insert(0, os.getcwd())  # <Paperless>/src; -P lässt den Ordner dieses Skripts weg
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "paperless.settings")
    import django

    django.setup()


def find_tag(names: list[str], create: str | None):
    from documents.models import Tag

    tag = Tag.objects.filter(name__in=names).order_by("id").first()
    if tag is None and create:
        # Keine automatische Zuordnung: sonst bekäme jedes neue Dokument das Tag
        tag = Tag.objects.create(name=create, matching_algorithm=Tag.MATCH_NONE, color="#7a5195")
    return tag


def cmd_list(args: dict) -> dict:
    from documents.models import Document

    tag = find_tag(args["names"], args.get("create"))
    if tag is None:
        return {"tag": None, "documents": []}
    docs = []
    for doc in Document.objects.filter(tags=tag, root_document__isnull=True).order_by("id"):
        docs.append({"id": doc.pk, "title": doc.title, "path": str(doc.source_path), "checksum": doc.checksum,
                     "mime_type": doc.mime_type,
                     "versions": Document.objects.filter(root_document=doc).count(),
                     "archive": doc.has_archive_version})
    return {"tag": {"id": tag.pk, "name": tag.name}, "documents": docs}


def remove_tags(doc_id: int, tag_ids: list[int]) -> None:
    from documents.models import Document

    # m2m-Änderung: Paperless benennt die Datei bei Bedarf selbst um (Dateiname mit Tags)
    Document.objects.get(pk=doc_id).tags.remove(*tag_ids)


def refresh_index(doc_id: int) -> None:
    from documents.caching import clear_document_caches
    from documents.models import Document
    from documents.search import get_backend

    get_backend().add_or_update(Document.objects.get(pk=doc_id))
    clear_document_caches(doc_id)


def cmd_untag(args: dict) -> dict:
    remove_tags(args["id"], args["tags"])
    refresh_index(args["id"])
    return {}


def cmd_replace(args: dict) -> dict:
    from django.conf import settings
    from django.db import transaction
    from django.utils import timezone
    from filelock import FileLock

    from documents.models import Document
    from documents.tasks import update_document_content_maybe_archive_file
    from documents.utils import compute_checksum

    doc_id, new_file = args["id"], Path(args["file"])
    with FileLock(settings.MEDIA_LOCK):
        doc = Document.objects.filter(pk=doc_id).first()  # ohne Papierkorb
        if doc is None:
            raise Refused("deleted")
        if doc.root_document_id is not None or Document.objects.filter(root_document=doc).exists():
            raise Refused("has_versions")
        source = doc.source_path
        if doc.checksum != args["checksum"] or compute_checksum(source) != args["checksum"]:
            raise Refused("changed")  # inzwischen bearbeitet: beim nächsten Lauf neu
        new_checksum = compute_checksum(new_file)
        archive = doc.archive_path if doc.has_archive_version else None
        staged = source.with_name(source.name + ".mrc-tmp")
        shutil.copyfile(new_file, staged)
        try:
            with transaction.atomic():
                Document.objects.filter(pk=doc.pk).update(
                    checksum=new_checksum, page_count=args["pages"], modified=timezone.now(),
                    archive_checksum=None, archive_filename=None)
                if settings.AUDIT_LOG_ENABLED:
                    from auditlog.models import LogEntry

                    LogEntry.objects.log_create(
                        instance=doc, action=LogEntry.Action.UPDATE,
                        changes={"checksum": [doc.checksum, new_checksum],
                                 "page_count": [doc.page_count, args["pages"]],
                                 "archive_filename": [doc.archive_filename, None]},
                        additional_data={"reason": "paperless-mrc: compressed in place"})
                os.replace(staged, source)  # schlägt das fehl, wird die Transaktion zurückgerollt
        finally:
            staged.unlink(missing_ok=True)
    # Ab hier ist die Datei ersetzt: Fehler nur melden (ok bleibt True, das abgelegte Original wird angehängt)
    finish_error = None
    try:
        if archive is not None:
            archive.unlink(missing_ok=True)  # Archivdatei-Erzeugung „never“: die alte Archivdatei zeigt das Original
        remove_tags(doc_id, args["tags"])
        # Inhalt, Vorschaubild, Barcodes, Suchindex, Caches wie „Erneut verarbeiten“ in Paperless
        update_document_content_maybe_archive_file(doc_id)
    except Exception as exc:
        finish_error = repr(exc)
    return {"checksum": new_checksum, "archive_removed": archive is not None, "finish_error": finish_error}


COMMANDS = {"list": cmd_list, "replace": cmd_replace, "untag": cmd_untag}


def main() -> int:
    command, args = sys.argv[1], json.loads(sys.argv[2])
    setup()
    try:
        result = {"ok": True, **COMMANDS[command](args)}
    except Refused as exc:
        result = {"ok": False, "reason": str(exc)}
    print(PREFIX + json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
