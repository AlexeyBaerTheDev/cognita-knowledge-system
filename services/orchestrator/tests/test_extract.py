from pathlib import Path

import pytest
from pypdf import PdfWriter

from app.pipeline.extract import extract_text


def make_text_pdf(path: Path, text: str) -> None:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 24 Tf 72 720 Td ({escaped}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        (
            f"<< /Length {len(stream)} >>\nstream\n".encode()
            + stream
            + b"\nendstream"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode())
        data.extend(body)
        data.extend(b"\nendobj\n")

    xref_offset = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    data.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode()
    )

    path.write_bytes(bytes(data))


def test_extract_txt(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_text("hello from txt", encoding="utf-8")

    assert extract_text(str(path)) == "hello from txt"


def test_extract_pdf(tmp_path):
    path = tmp_path / "sample.pdf"
    make_text_pdf(path, "Hello PDF")

    assert "Hello PDF" in extract_text(str(path))


def test_extract_empty_pdf_raises(tmp_path):
    path = tmp_path / "empty.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with path.open("wb") as file:
        writer.write(file)

    with pytest.raises(ValueError, match="no extractable text"):
        extract_text(str(path))


def test_extract_unsupported_type_raises(tmp_path):
    path = tmp_path / "sample.md"
    path.write_text("hello", encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported file type"):
        extract_text(str(path))


def test_extract_missing_file_raises(tmp_path):
    path = tmp_path / "missing.txt"

    with pytest.raises(FileNotFoundError):
        extract_text(str(path))
