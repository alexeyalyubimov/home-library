from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
from platform_paths import DATA, NO_WINDOW, abbyy_executable

sys.path.append(str(DATA / "runtime" / "packages"))
import pymupdf

source, work = map(Path, sys.argv[1:])
abbyy = abbyy_executable()

def read_ocr(path):
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    try:
        return data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return data.decode("cp1251").strip()

def extract():
    with pymupdf.open(source) as pdf:
        if pdf.needs_pass:
            raise RuntimeError("PDF защищён паролем.")
        if not pdf.page_count:
            raise RuntimeError("Не удалось восстановить страницы PDF. Файл повреждён либо неполон.")
        texts = []
        scans = []
        for page in pdf:
            text = page.get_text(sort=True).strip()
            if page.get_image_info() and sum(c.isalnum() for c in text) < 30:
                scans.append(page.number)
            texts.append(text)
        recognized = 0
        for index in scans if abbyy else []:
            page = pdf[index]
            image = work / f"page-{index + 1}.png"
            result = image.with_suffix(".txt")
            scale = min(3, 3400 / max(page.rect.width, page.rect.height))
            page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(image)
            try:
                subprocess.run([str(abbyy), str(image), "/lang", "Russian", "/out", str(result)],
                               timeout=90, creationflags=NO_WINDOW, check=True)
            except FileNotFoundError:
                break
            if not result.is_file():
                raise RuntimeError(f"ABBYY не сохранил результат для страницы {index + 1}.")
            recognized_text = read_ocr(result)
            if recognized_text:
                recognized += 1
                texts[index] = recognized_text
        if not any(texts) and not scans:
            raise RuntimeError("В PDF не найден текст.")
        output = "\n\n".join(f"[Страница {index}]\n{text}" for index, text in enumerate(texts, 1)) if any(texts) else ""
        info = f"PDF: {len(texts)} стр.; ABBYY OCR: {recognized} стр."
        if len(scans) > recognized:
            info += f"; страниц без OCR: {len(scans) - recognized}"
        if pdf.is_repaired:
            info += "; структура PDF восстановлена при чтении"
        (work / "text.txt").write_text(output, encoding="utf-8")
        (work / "info.txt").write_text(info, encoding="utf-8")

try:
    extract()
except Exception as error:
    sys.stderr.buffer.write(str(error).encode("utf-8"))
    sys.exit(1)
