# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nachkomprimieren gegen ein echtes Paperless-ngx (Datenbankseite in_paperless.py, SQLite).

Läuft nur mit MRC_TEST_PAPERLESS=<Paperless-Checkout mit .venv> und einem Redis auf localhost:6379 (Paperless
nutzt es auch außerhalb des Workers als Cache), z. B. vor einem Paperless-Update:
  git clone --depth 1 --branch v3.5.1 https://github.com/paperless-ngx/paperless-ngx /tmp/pngx
  (cd /tmp/pngx && uv sync --frozen --no-dev)        # ohne torch: --no-install-package torch
  MRC_TEST_PAPERLESS=/tmp/pngx uv run pytest tests/test_backlog_paperless.py
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
from conftest import blank_back, letter_page, write_scan_pdf

import paperless_mrc.main as mrc
from paperless_mrc import backlog, originals

PAPERLESS = os.environ.get("MRC_TEST_PAPERLESS", "")
pytestmark = pytest.mark.skipif(not PAPERLESS, reason="MRC_TEST_PAPERLESS nicht gesetzt")

SETUP = r'''
import json, shutil, sys
from pathlib import Path
from django.conf import settings
from documents.models import Document, Tag
from documents.tasks import update_document_content_maybe_archive_file
from documents.utils import compute_checksum
src = Path(sys.argv[1])
settings.THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)  # legt sonst der Consumer an
doc = Document.objects.create(title="Brief", mime_type="application/pdf", checksum=compute_checksum(src),
                              filename="Brief.pdf", archive_filename="Brief.pdf", page_count=3,
                              original_filename="Brief.pdf")
doc.source_path.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(src, doc.source_path)
doc.archive_path.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(src, doc.archive_path)  # stellvertretend für eine alte Archivdatei
Document.objects.filter(pk=doc.pk).update(archive_checksum=compute_checksum(doc.archive_path))
update_document_content_maybe_archive_file(doc.pk)  # Vorschaubild und Inhalt wie nach dem Einlesen
other = Tag.objects.create(name="Wichtig", matching_algorithm=Tag.MATCH_NONE)
doc.tags.add(other)
print("RESULT " + json.dumps({"id": doc.pk, "archive": str(doc.archive_path)}))
'''

STATE = r'''
import json, sys
from documents.models import Document
from documents.utils import compute_checksum
from auditlog.models import LogEntry
doc = Document.objects.get(pk=int(sys.argv[1]))
print("RESULT " + json.dumps({
    "checksum": doc.checksum, "file_checksum": compute_checksum(doc.source_path), "pages": doc.page_count,
    "archive": doc.archive_filename, "tags": sorted(t.name for t in doc.tags.all()), "content": doc.content,
    "thumbnail": doc.thumbnail_path.is_file(),
    "audit": [e.additional_data for e in LogEntry.objects.get_for_object(doc)]}))
'''


def django(script: str, *args: str) -> dict:
    proc = subprocess.run([str(Path(PAPERLESS) / ".venv/bin/python"), "-P", "-c",
                           "import os, sys; sys.path.insert(0, os.getcwd());"
                           "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'paperless.settings');"
                           "import django; django.setup()\n" + script, *args],
                          cwd=Path(PAPERLESS) / "src", capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    line = next(line for line in proc.stdout.splitlines() if line.startswith("RESULT "))
    return json.loads(line[len("RESULT "):])


@pytest.fixture
def paperless(tmp_path, monkeypatch):
    for folder in ("data", "media", "consume"):
        (tmp_path / folder).mkdir()
    conf = tmp_path / "paperless.conf"
    conf.write_text("\n".join([
        f"PAPERLESS_DATA_DIR={tmp_path / 'data'}", f"PAPERLESS_MEDIA_ROOT={tmp_path / 'media'}",
        f"PAPERLESS_CONSUMPTION_DIR={tmp_path / 'consume'}", "PAPERLESS_ARCHIVE_FILE_GENERATION=never",
        "PAPERLESS_OCR_LANGUAGE=deu", "PAPERLESS_SECRET_KEY=test"]) + "\n")
    for key in [k for k in os.environ if k.startswith(("PAPERLESS_", "MRC_"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("PAPERLESS_CONFIGURATION_PATH", str(conf))
    monkeypatch.setenv("PAPERLESS_OCR_LANGUAGE", "deu")
    monkeypatch.setenv("MRC_ORIGINALS_DIR", str(tmp_path / "originals"))
    monkeypatch.setenv("MRC_NOTE", "false")
    monkeypatch.setattr(originals, "CONF", Path(PAPERLESS) / "paperless.conf")  # nur für die Pfade
    subprocess.run([str(Path(PAPERLESS) / ".venv/bin/python"), "manage.py", "migrate", "-v0"],
                   cwd=Path(PAPERLESS) / "src", check=True, capture_output=True)
    return tmp_path


def test_datei_wird_in_paperless_ersetzt(paperless, rng):
    scan = write_scan_pdf(paperless / "Brief.pdf", [letter_page(rng), blank_back(rng), letter_page(rng)])
    created = django(SETUP, str(scan))
    listing = backlog.db("list", names=list(backlog.TAGS), create=backlog.TAGS[0])
    assert listing["documents"] == []
    tag = listing["tag"]
    django("from documents.models import Document; Document.objects.get(pk=int(sys.argv[1])).tags.add(int(sys.argv[2]));"
           "print('RESULT {}')", str(created["id"]), str(tag["id"]))
    docs = backlog.db("list", names=list(backlog.TAGS), create=backlog.TAGS[0])["documents"]
    assert [d["id"] for d in docs] == [created["id"]] and docs[0]["archive"]

    assert backlog.process_document(docs[0], [tag["id"]], mrc.Settings.from_env()) == "compressed"

    state = django(STATE, str(created["id"]))
    assert state["checksum"] == state["file_checksum"]  # Datenbank passt zur Datei
    assert state["checksum"] != docs[0]["checksum"]
    assert state["pages"] == 2  # leere Rückseite entfernt
    assert state["archive"] is None and not Path(created["archive"]).exists()
    assert state["tags"] == ["Wichtig"]  # nur das Auslöser-Tag ist weg
    assert "Jahresabrechnung" in state["content"] and state["thumbnail"]
    assert {"reason": "paperless-mrc: compressed in place"} in state["audit"]
    check = subprocess.run([str(Path(PAPERLESS) / ".venv/bin/python"), "manage.py", "document_sanity_checker"],
                           cwd=Path(PAPERLESS) / "src", capture_output=True, text=True)
    assert check.returncode == 0 and "ERROR" not in check.stdout, check.stdout

    # Erneut markiert: jetzt ohne Scan-Seiten, also unverändert
    django("from documents.models import Document; Document.objects.get(pk=int(sys.argv[1])).tags.add(int(sys.argv[2]));"
           "print('RESULT {}')", str(created["id"]), str(tag["id"]))
    again = backlog.db("list", names=list(backlog.TAGS), create=backlog.TAGS[0])["documents"]
    assert backlog.process_document(again[0], [tag["id"]], mrc.Settings.from_env()) == "unchanged"
    assert django(STATE, str(created["id"]))["checksum"] == state["checksum"]
    assert not list((paperless / "originals").glob("*"))
