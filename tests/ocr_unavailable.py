"""Regression test for PDF extraction and filing without ABBYY."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pymupdf

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def run(script, env, *arguments):
    helper = os.environ.get("HL_TEST_HELPER")
    command = [helper, script] if helper else [sys.executable, "-X", "utf8", str(BACKEND / script)]
    process = subprocess.run(
        [*command, *map(str, arguments)],
        env=env, encoding="utf-8", capture_output=True, check=True,
    )
    return process.stdout


def main():
    with tempfile.TemporaryDirectory(prefix="hl-ocr-test-") as directory:
        root = Path(directory).resolve()
        library = root / "Library"
        work = root / "extract"
        data = root / "hl"
        report = data / "reports" / "report.txt"
        library.mkdir()
        work.mkdir()
        report.parent.mkdir(parents=True)
        env = dict(os.environ, HL_LIBRARY=str(library), HL_DATA=str(data), HL_ABBYY="0")
        mixed = library / "mixed.pdf"
        scan = library / "scan.pdf"
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((32, 60), "Readable text")
            page = pdf.new_page()
            image = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 20, 20), False)
            image.clear_with(120)
            page.insert_image(page.rect, pixmap=image)
            pdf.save(mixed)
            with pymupdf.open() as selected:
                selected.insert_pdf(pdf, from_page=1, to_page=1)
                selected.save(scan)

        run("extract-pdf.py", env, mixed, work)
        assert "Readable text" in (work / "text.txt").read_text(encoding="utf-8")
        assert "страниц без OCR: 1" in (work / "info.txt").read_text(encoding="utf-8")

        # An enabled setting with no installed executable also uses the fallback.
        env.update(HL_ABBYY="1", ProgramFiles=str(root), ProgramW6432=str(root))
        env["ProgramFiles(x86)"] = str(root)
        run("extract-pdf.py", env, scan, work)
        assert not (work / "text.txt").read_text(encoding="utf-8")
        report.write_text(f"=== {scan} ===\n" + (work / "info.txt").read_text(encoding="utf-8"), encoding="utf-8")
        state = json.loads(run("review.py", env, "prepare", scan, report))
        item = state["items"][0]
        assert item["category"] == "review"
        assert "OCR" in item["detail"]
        final = json.loads(run("review.py", env, "apply", state["session"], item["id"], "library"))
        assert final["items"][0]["done"]
        assert list((library / "Действующая библиотека").rglob("*.pdf"))
        assert not list((library / "Действующая библиотека").rglob("*.docx"))


if __name__ == "__main__":
    main()
