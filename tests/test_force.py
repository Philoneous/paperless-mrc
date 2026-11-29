# SPDX-License-Identifier: AGPL-3.0-or-later
"""MRC_FORCE: Seiten, die die Erkennung nicht als Scan sieht, rendern und wie Scans behandeln (für die Mac-App)."""

import io
from dataclasses import replace

import pymupdf
from conftest import A4_PT, DPI, letter_page

from paperless_mrc import main as mrc

SETTINGS = mrc.Settings(language="deu", deskew=True, rotate=True, rotate_threshold=12.0)
FORCE = replace(SETTINGS, force=True)


def jpeg(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92, dpi=(DPI, DPI))
    return buf.getvalue()


def striped_scan(path, rng, strips=4):
    """Scan, den ein Druckertreiber (z. B. „Microsoft: Print To PDF“) in waagerechte Streifen zerlegt hat."""
    img = letter_page(rng)
    doc = pymupdf.open()
    page = doc.new_page(width=A4_PT[0], height=A4_PT[1])
    step = img.height // strips
    for k in range(strips):
        part = img.crop((0, k * step, img.width, img.height if k == strips - 1 else (k + 1) * step))
        y0 = page.rect.height * k * step / img.height
        y1 = page.rect.height * (k * step + part.height) / img.height
        page.insert_image(pymupdf.Rect(0, y0, page.rect.width, y1), stream=jpeg(part))
    doc.save(path)
    return path


def digital_with_scan(path, rng):
    """Digitale Seite mit echtem Text und einem großen eingefügten Scan (z. B. Anlage in einem Brief)."""
    doc = pymupdf.open()
    page = doc.new_page(width=A4_PT[0], height=A4_PT[1])
    page.insert_text((60, 60), "Anlage zum Schreiben vom 12. Mai 2026 Aktenzeichen 4711", fontsize=11)
    page.insert_image(pymupdf.Rect(40, 90, 555, 810), stream=jpeg(letter_page(rng)))
    doc.save(path)
    return path


def text_of(path) -> str:
    with pymupdf.open(path) as doc:
        return " ".join(page.get_text() for page in doc)


def test_streifen_werden_nur_mit_force_komprimiert(tmp_path, rng, capsys):
    path = striped_scan(tmp_path / "streifen.pdf", rng)
    before = path.read_bytes()
    mrc.process(path, SETTINGS)
    assert path.read_bytes() == before and "no scanned pages" in capsys.readouterr().out

    mrc.process(path, FORCE)
    out = capsys.readouterr().out
    assert len(path.read_bytes()) < len(before), out
    assert "1 rendered as scans (MRC_FORCE)" in out
    assert "Jahresabrechnung" in text_of(path)  # Textebene per Tesseract
    with pymupdf.open(path) as doc:
        assert len(doc[0].get_images()) <= 3  # MRC: Hintergrund und Maske statt vier Streifen


def test_echter_text_bleibt_als_unsichtbare_textebene(tmp_path, rng, capsys):
    path = digital_with_scan(tmp_path / "anlage.pdf", rng)
    before = path.read_bytes()
    mrc.process(path, FORCE)
    out = capsys.readouterr().out
    assert len(path.read_bytes()) < len(before), out
    text = text_of(path)
    assert "Aktenzeichen 4711" in text  # aus der vorhandenen Textebene übernommen, nicht neu erkannt
    with pymupdf.open(path) as doc:
        # Schrift steckt jetzt im Bild; die Textebene ist unsichtbar
        assert all(span["type"] == 3 or span.get("opacity", 1) == 0 for span in doc[0].get_texttrace())


def test_nicht_kleiner_bleibt_unveraendert(tmp_path, capsys):
    path = tmp_path / "digital.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Digitale Rechnung 4711 " * 4)
    doc.save(path)
    before = path.read_bytes()
    mrc.process(path, FORCE)
    assert path.read_bytes() == before  # gerendert wäre sie größer: feste Regel „nur wenn kleiner“
    assert '"reason": "not_smaller"' in capsys.readouterr().out


def test_aufloesung(tmp_path, rng):
    striped = striped_scan(tmp_path / "streifen.pdf", rng)
    digital = digital_with_scan(tmp_path / "anlage.pdf", rng)
    with pymupdf.open(striped) as doc:
        assert round(mrc.force_dpi(doc[0], 300)) == DPI  # Auflösung der Streifen
        assert round(mrc.force_dpi(doc[0], 150)) == 150  # höchstens MRC_VECTOR_DPI
    with pymupdf.open(digital) as doc:
        assert mrc.force_dpi(doc[0], 300) == 300  # sichtbarer Text: volle Auflösung für die Schrift
