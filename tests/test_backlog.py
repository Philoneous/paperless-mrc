# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nachkomprimieren per Tag (backlog.py). Die Datenbankseite (in_paperless.py) ist hier eine Attrappe; gegen ein
echtes Paperless-ngx prüft sie tests/test_backlog_paperless.py."""

import hashlib
import json
import shutil
from dataclasses import dataclass, field

import pymupdf
import pytest
from conftest import letter_page, write_scan_pdf
from paperless_api import TOKEN, Paperless

import paperless_mrc.main as mrc
from paperless_mrc import backlog, originals


@dataclass
class FakeDb:
    """Attrappe von in_paperless.py: ein Dokument je Datei, replace kopiert die neue Datei an ihren Platz."""
    docs: list[dict]
    force_docs: list[dict] = field(default_factory=list)  # mit Tag „MRC: force“
    calls: list[tuple] = field(default_factory=list)
    replace_answer: dict | None = None
    replace_error: Exception | None = None

    def __call__(self, command, **args):
        self.calls.append((command, args))
        if command == "list":
            force = args["create"] in backlog.FORCE_TAGS
            return {"tag": {"id": 10 if force else 9, "name": args["create"]},
                    "documents": self.force_docs if force else self.docs}
        if command == "untag":
            return {"ok": True}
        if self.replace_error:
            raise self.replace_error
        if self.replace_answer:
            return self.replace_answer
        doc = next(d for d in self.docs + self.force_docs if d["id"] == args["id"])
        shutil.copyfile(args["file"], doc["path"])
        return {"ok": True, "finish_error": None}

    def commands(self):
        return [c for c, _ in self.calls]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MRC_BACKLOG", "true")
    monkeypatch.setenv("MRC_KEEP_ORIGINAL", "true")
    monkeypatch.setenv("MRC_ORIGINALS_DIR", str(tmp_path / "originals"))
    monkeypatch.setenv("MRC_API_TOKEN", TOKEN)
    monkeypatch.setenv("PAPERLESS_OCR_LANGUAGE", "deu")
    monkeypatch.setenv("MRC_PAPERLESS_CONF", str(tmp_path / "paperless" / "paperless.conf"))
    for key in ("TASK_ID", "DOCUMENT_ID", "MRC_LANGUAGE", "MRC_BACKLOG_TAG", "MRC_NOTE_UNCHANGED"):
        monkeypatch.delenv(key, raising=False)
    python = tmp_path / "paperless" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()  # run() prüft nur, dass es Paperless' Python gibt
    monkeypatch.setattr(originals, "CONF", tmp_path / "paperless" / "paperless.conf")
    server = Paperless(tmp_path, consume_hook=lambda p: mrc.process(p, mrc.Settings.from_env()))
    monkeypatch.setenv("MRC_API_URL", server.url)
    yield tmp_path, server
    server.close()


def stored_doc(tmp_path, server, doc_id, path, **extra):
    """Dokument wie in Paperless gespeichert (Liste von in_paperless.py list)."""
    server.add_document(doc_id, path, task_id=f"upload-{doc_id}")
    doc = {"id": doc_id, "title": path.stem, "path": str(path), "checksum": originals.sha256(path),
           "mime_type": "application/pdf", "versions": 0, "archive": False}
    return {**doc, **extra}


def digital_pdf(path):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Digitale Rechnung 4711 " * 4)
    doc.save(path)
    return path


def test_scan_wird_ersetzt_und_original_angehaengt(env, rng, monkeypatch, capsys):
    tmp_path, server = env
    path = write_scan_pdf(tmp_path / "Brief.pdf", [letter_page(rng)])
    original = path.read_bytes()
    fake = FakeDb([stored_doc(tmp_path, server, 7, path)])
    monkeypatch.setattr(backlog, "db", fake)

    assert backlog.run() == 0
    assert fake.commands() == ["list", "list", "replace"]  # replace entfernt das Tag selbst
    args = fake.calls[2][1]
    assert args["checksum"] == hashlib.sha256(original).hexdigest()
    assert args["pages"] == 1 and args["tags"] == [9]
    assert len(path.read_bytes()) < len(original)  # gespeicherte Datei ist jetzt die komprimierte
    doc = server.docs[7]
    kept = [v for v in doc["versions"] if v["version_label"] == originals.VERSION_LABEL]
    assert len(kept) == 1 and kept[0]["checksum"] == hashlib.sha256(original).hexdigest()
    assert any(cf["value"] == originals.AUTO for cf in doc["custom_fields"])  # „Löschen nach N Tagen“
    assert doc["notes"] and "Compressed" in doc["notes"][0]["note"]
    meta = json.loads(next((tmp_path / "originals").glob("mrc-backlog-7-*.json")).read_text())
    assert meta["document"] == 7 and meta["doc_id"] == 7
    assert "1 compressed, 0 unchanged, 0 left" in capsys.readouterr().out


def test_digitale_pdf_verliert_nur_das_tag(env, monkeypatch):
    tmp_path, server = env
    path = digital_pdf(tmp_path / "Digital.pdf")
    before = path.read_bytes()
    fake = FakeDb([stored_doc(tmp_path, server, 8, path)])
    monkeypatch.setattr(backlog, "db", fake)

    assert backlog.run() == 0
    assert fake.commands() == ["list", "list", "untag"]
    assert path.read_bytes() == before
    assert server.docs[8]["notes"] == []  # wie beim Einlesen: Notiz für Unverändertes nur mit MRC_NOTE_UNCHANGED
    assert not list((tmp_path / "originals").glob("*.pdf"))


@pytest.mark.parametrize("extra, reason", [({"versions": 1}, "has further versions"),
                                           ({"mime_type": "image/jpeg"}, "not a PDF")])
def test_versionen_und_bilder_bleiben_unveraendert(env, rng, monkeypatch, capsys, extra, reason):
    tmp_path, server = env
    monkeypatch.setenv("MRC_NOTE_UNCHANGED", "true")
    path = write_scan_pdf(tmp_path / "Scan.pdf", [letter_page(rng)])
    before = path.read_bytes()
    fake = FakeDb([stored_doc(tmp_path, server, 9, path, **extra)])
    monkeypatch.setattr(backlog, "db", fake)
    monkeypatch.setattr(backlog, "compress", lambda *a: pytest.fail("darf nicht komprimiert werden"))

    assert backlog.run() == 0
    assert fake.commands() == ["list", "list", "untag"]
    assert path.read_bytes() == before
    assert reason in server.docs[9]["notes"][0]["note"]
    assert reason in capsys.readouterr().out


def test_abgelehnt_gibt_ablage_frei_und_behaelt_tag(env, rng, monkeypatch, capsys):
    tmp_path, server = env
    path = write_scan_pdf(tmp_path / "Brief.pdf", [letter_page(rng)])
    before = path.read_bytes()
    fake = FakeDb([stored_doc(tmp_path, server, 7, path)], replace_answer={"ok": False, "reason": "changed"})
    monkeypatch.setattr(backlog, "db", fake)

    assert backlog.run() == 0
    assert fake.commands() == ["list", "list", "replace"]  # kein untag: nächster Lauf versucht es erneut
    assert path.read_bytes() == before
    assert not list((tmp_path / "originals").glob("*"))  # Ablage zurückgenommen
    assert not list((tmp_path / "notes").glob("*.json"))
    assert server.docs[7]["notes"] == [] and len(server.docs[7]["versions"]) == 1
    out = capsys.readouterr().out
    assert "changed in the meantime" in out and "0 compressed, 0 unchanged, 1 left" in out


def test_unklarer_fehler_beim_ersetzen_behaelt_original(env, rng, monkeypatch, capsys):
    tmp_path, server = env
    path = write_scan_pdf(tmp_path / "Brief.pdf", [letter_page(rng)])
    original = path.read_bytes()
    fake = FakeDb([stored_doc(tmp_path, server, 7, path)], replace_error=RuntimeError("Verbindung weg"))
    monkeypatch.setattr(backlog, "db", fake)

    assert backlog.run() == 0
    held = list((tmp_path / "originals").glob("mrc-backlog-7-*.pdf"))
    assert len(held) == 1 and held[0].read_bytes() == original  # nichts freigegeben, solange unklar
    assert len(server.docs[7]["versions"]) == 1  # nicht angehängt
    assert "Verbindung weg" in capsys.readouterr().out


def test_geaenderte_datei_wird_nicht_komprimiert(env, rng, monkeypatch):
    tmp_path, server = env
    path = write_scan_pdf(tmp_path / "Brief.pdf", [letter_page(rng)])
    doc = stored_doc(tmp_path, server, 7, path)
    doc["checksum"] = "0" * 64
    fake = FakeDb([doc])
    monkeypatch.setattr(backlog, "db", fake)
    monkeypatch.setattr(backlog, "compress", lambda *a: pytest.fail("darf nicht komprimiert werden"))
    assert backlog.run() == 0
    assert fake.commands() == ["list", "list"]


def test_ohne_token_wird_nichts_geaendert(env, monkeypatch, capsys):
    monkeypatch.delenv("MRC_API_TOKEN")
    monkeypatch.setattr(backlog, "db", lambda *a, **k: pytest.fail("darf Paperless nicht ansprechen"))
    assert backlog.run() == 1
    assert "MRC_API_TOKEN" in capsys.readouterr().out


def test_ausgeschaltet_macht_nichts(env, monkeypatch):
    monkeypatch.setenv("MRC_BACKLOG", "false")
    monkeypatch.setattr(backlog, "db", lambda *a, **k: pytest.fail("darf Paperless nicht ansprechen"))
    assert backlog.run() == 0


@pytest.mark.parametrize("explicit, language, names, create", [
    ("", "de", ["MRC: compress", "MRC: komprimieren"], "MRC: komprimieren"),
    ("", "en", ["MRC: compress", "MRC: komprimieren"], "MRC: compress"),
    ("Neu scannen", "de", ["Neu scannen"], "Neu scannen"),
])
def test_tag_namen(monkeypatch, explicit, language, names, create):
    monkeypatch.setenv("MRC_BACKLOG_TAG", explicit)
    monkeypatch.setenv("MRC_LANGUAGE", language)
    assert backlog.tag_names(None) == (names, create)


def test_aufraeumen_findet_dokument_ohne_paperless_aufgabe(env, rng, monkeypatch):
    """Scheitert das Anhängen beim Nachkomprimieren, holt das Aufräumen es nach (keine Paperless-Aufgabe dazu)."""
    tmp_path, server = env
    path = write_scan_pdf(tmp_path / "Brief.pdf", [letter_page(rng)])
    fake = FakeDb([stored_doc(tmp_path, server, 7, path)])
    monkeypatch.setattr(backlog, "db", fake)
    monkeypatch.setattr(backlog, "post_consume", lambda *a: None)  # z. B. Paperless gerade nicht erreichbar
    assert backlog.run() == 0
    assert len(server.docs[7]["versions"]) == 1

    originals.cleanup(originals.Api.from_env())
    assert any(v["version_label"] == originals.VERSION_LABEL for v in server.docs[7]["versions"])


def test_force_tag_rendert_jede_seite(env, rng, monkeypatch, capsys):
    """„MRC: force“: in Streifen zerlegter Scan wird erzwungen komprimiert; mit beiden Tags werden beide entfernt."""
    from test_force import striped_scan
    tmp_path, server = env
    plain = striped_scan(tmp_path / "ohne.pdf", rng)
    forced = striped_scan(tmp_path / "mit.pdf", rng)
    plain_before, forced_before = plain.read_bytes(), forced.read_bytes()
    both = stored_doc(tmp_path, server, 12, forced)
    fake = FakeDb([stored_doc(tmp_path, server, 11, plain), both], force_docs=[both])
    monkeypatch.setattr(backlog, "db", fake)

    assert backlog.run() == 0
    assert plain.read_bytes() == plain_before  # ohne Force: keine Scan-Seite erkannt
    assert len(forced.read_bytes()) < len(forced_before) / 3
    calls = {args["id"]: (command, args["tags"]) for command, args in fake.calls if command != "list"}
    assert calls == {11: ("untag", [9]), 12: ("replace", [9, 10])}
    out = capsys.readouterr().out
    assert "1 document(s) tagged “MRC: force”" in out and "rendered as scans (MRC_FORCE)" in out


def test_force_tag_namen(monkeypatch):
    monkeypatch.setenv("MRC_LANGUAGE", "de")
    monkeypatch.delenv("MRC_BACKLOG_FORCE_TAG", raising=False)
    assert backlog.tag_names(None, force=True) == (["MRC: force", "MRC: erzwingen"], "MRC: erzwingen")
    monkeypatch.setenv("MRC_BACKLOG_FORCE_TAG", "Neu rendern")
    assert backlog.tag_names(None, force=True) == (["Neu rendern"], "Neu rendern")
