from pathlib import Path

from pypdf import PdfReader


def extract_pdf(path: str) -> str:
    reader = PdfReader(path)
    text = "\n\n".join(page.extract_text() or "" for page in reader.pages)

    if not text.strip():
        raise ValueError(
            "PDF contains no extractable text; OCR is not supported yet"
        )

    return text


def extract_txt(path: str) -> str:
    with open(path, "r", encoding="utf-8") as file:
        return file.read()


EXTRACTORS = {
    ".pdf": extract_pdf,
    ".txt": extract_txt,
}


def extract_text(path: str, mime_type: str | None = None) -> str:
    suffix = Path(path).suffix.lower()
    extractor = EXTRACTORS.get(suffix)

    if extractor is None:
        raise ValueError(f"unsupported file type: {suffix}")

    return extractor(path)
