from collections import defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

from platform_paths import DATA as HL, INBOX, LIBRARY, NO_WINDOW, LEGACY_REPORTS, REPORTS, WORKSPACE, abbyy_executable

ACTIVE = LIBRARY / "Действующая библиотека"
TRASH = LIBRARY / ("Корзина" if WORKSPACE else "К удалению")
WORK = HL / "work"
ZIP = os.environ.get("HL_7ZIP") or "7zz"
ARCHIVES = {".rar", ".zip", ".7z"}


def within(path, root):
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(root):
        raise ValueError(f"Путь вне разрешённой папки: {path}")
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Точка перенаправления: {part}")
    return path


def store_path(path):
    return Path(path).relative_to(LIBRARY).as_posix() if WORKSPACE else str(path)


def load_path(path):
    return within(LIBRARY / path, LIBRARY) if WORKSPACE else Path(path)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def folder_hashes(folder):
    files = {}
    for current, dirs, names in os.walk(folder):
        for name in dirs + names:
            within(Path(current) / name, folder)
        for name in names:
            path = Path(current) / name
            relative = path.relative_to(folder).as_posix().casefold()
            if relative in files:
                raise ValueError("Повтор относительного имени")
            files[relative] = digest(path)
    return files


def archive_hashes(archive):
    listing = subprocess.run([str(ZIP), "l", "-ba", "-slt", "-sccUTF-8", "--", str(archive)],
                             capture_output=True, timeout=30, check=True, creationflags=NO_WINDOW)
    files = {}
    total = 0
    for block in re.split(r"\r?\n\r?\n", listing.stdout.decode("utf-8-sig").strip()):
        fields = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        name = fields.get("Path", "")
        if not name or fields.get("Folder") == "+" or fields.get("Attributes", "").startswith("D"):
            continue
        size = int(fields.get("Size") or "0")
        total += size
        relative = PurePosixPath(name.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts or re.search(r'[:*?\[\]"]', name):
            raise ValueError("Недопустимый путь внутри архива")
        key = relative.as_posix().casefold()
        if key in files or size > 64 * 1024**2 or total > 96 * 1024**2 or len(files) >= 250:
            raise ValueError("Повтор имени либо превышен лимит архива")
        data = subprocess.run([str(ZIP), "x", "-so", "-spd", "-bso0", "-bsp0", "-bse2", "--", str(archive), name],
                              capture_output=True, timeout=60, check=True, creationflags=NO_WINDOW).stdout
        if len(data) != size:
            raise ValueError("Размер извлечённого файла отличается от оглавления")
        files[key] = hashlib.sha256(data).hexdigest()
    return files


def report_path(path):
    try:
        return within(path, REPORTS)
    except ValueError:
        return within(path, LEGACY_REPORTS)


def read_reports(paths):
    records = {}
    for report in paths:
        body = report_path(report).read_text(encoding="utf-8-sig")
        sections = re.split(r"^=== (.+) ===\s*$", body, flags=re.MULTILINE)
        for name, card in zip(sections[1::2], sections[2::2]):
            try:
                records.setdefault(load_path(name), card)
            except (OSError, ValueError):
                continue
    return records


def field(card, name):
    match = re.search(rf"^{name}: (.+)$", card, re.MULTILINE)
    return match.group(1).strip() if match else ""


def base_name(card, require_year=True):
    title, author, year = (field(card, key) for key in ("Название", "Автор", "Год"))
    year = year if re.fullmatch(r"\d{4}", year) else ""
    if not title or not author or (require_year and not year) or any(
        item.casefold() in {"не указано", "неизвестно", "неясно"} for item in (title, author)
    ):
        raise ValueError("Не хватает подтверждённого имени, названия или года")
    first = re.split(r"[;,]", author)[0]
    words = re.sub(r"\b[^\W\d_]\.", " ", first).split()
    if not words:
        raise ValueError("Не удалось выделить фамилию")
    # Full Russian name may be printed in either order; patronymic position disambiguates it.
    if len(words) >= 3 and words[-1].lower().endswith(("ович", "евич", "овна", "евна", "ична")):
        surname = words[0]
    else:
        surname = words[-1]
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title).strip(" .«»")
    surname = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", surname)
    if not title or not surname:
        raise ValueError("Недопустимые метаданные имени")
    base = f"{surname} - {title[:120].rstrip(' .')}"
    return base + (f" ({year})" if year else "")


PATH_BUDGET = 240


def path_length(value):
    return len(str(value).encode("utf-16-le")) // 2


def planned_paths(base, suffix, extension):
    directory = ACTIVE / (base + suffix)
    destination = directory / (base + suffix + extension)
    ocr = directory / (base + " ocr.docx") if extension.lower() == ".pdf" else None
    return destination, ocr


def fit_base(base, extension):
    author_title, marker, year = base.rpartition(" (")
    author, separator, title = author_title.partition(" - ")
    if not marker or not separator:
        raise ValueError("Не удалось определить границы названия для сокращения пути")
    ending = marker + year
    prefix = author + separator
    # Reserve room for duplicate numbering and the longer OCR sidecar.
    suffix = " копия 999999"
    candidates = [base]
    while candidates:
        candidate = candidates.pop()
        paths = planned_paths(candidate, suffix, extension)
        if all(path_length(path) <= PATH_BUDGET for path in paths if path is not None):
            return candidate
        if not title:
            break
        title = title[:-1].rstrip(" .…")
        candidates.append(prefix + title + "…" + ending)
    raise ValueError("Имя автора и год не помещаются в безопасную длину пути")


def make_plan(source, paths):
    source = within(source, LIBRARY)
    if source in (LIBRARY, ACTIVE, TRASH) or source.is_relative_to(ACTIVE) or source.is_relative_to(TRASH):
        raise ValueError("Выберите отдельную входную папку, например pilot")
    records = read_reports(paths)
    plan = {"items": [], "review": [], "source": str(source)}
    groups = []
    paired = []
    claims = defaultdict(int)
    allocated = set()

    def inspect(path, reason):
        plan["review"].append({"path": str(path), "reason": str(reason)})

    def add_group(file, card, archive=None, directory=None, hashes=None):
        checksum = digest(file)
        if "ОШИБКА:" in card:
            raise ValueError("Отчёт содержит ошибку")
        if checksum in canonical:
            base = canonical[checksum]
            suffix = f" копия {claims[checksum] + 1}"
        else:
            base = fit_base(base_name(card), file.suffix)
            suffix = ""
        destination = ACTIVE / (base + suffix)
        if destination.exists() or str(destination).casefold() in allocated:
            raise ValueError("Имя уже занято, нужна проверка")
        destination_file, ocr = planned_paths(base, suffix, file.suffix)
        item = {"source": str(file), "hash": checksum, "destination": str(destination_file)}
        if ocr:
            item["ocr"] = str(ocr)
        if archive:
            quarantine = TRASH / archive.relative_to(source)
            if quarantine.exists():
                raise ValueError("В папке для удаления уже есть одноимённый архив")
            item.update(archive=str(archive), archive_hash=digest(archive), directory=str(directory),
                        members=hashes, quarantine=str(quarantine))
        allocated.add(str(destination).casefold())
        if suffix:
            claims[checksum] += 1
        else:
            canonical[checksum] = base
        groups.append(item)

    canonical = {}
    all_files = []
    for current, directories, names in os.walk(source):
        for directory in directories:
            within(Path(current) / directory, source)
        all_files.extend(within(Path(current) / name, source) for name in names)

    for archive in sorted(p for p in all_files if p.suffix.lower() in ARCHIVES):
        directory = archive.with_suffix("")
        if not directory.is_dir():
            inspect(archive, "Нет одноимённой распакованной папки")
            continue
        paired.append(directory)
        try:
            stored = archive_hashes(archive)
            actual = folder_hashes(directory)
            if not stored or stored != actual:
                raise ValueError("Список файлов или содержимое не совпадает с архивом")
            if len(actual) != 1:
                raise ValueError("Совпадение подтверждено, но для папки с несколькими файлами нужно выбрать основную карточку")
            file = next(p for p in all_files if p.is_relative_to(directory))
            card = records.get(file, records.get(archive, ""))
            if not field(card, "Название") and "ОШИБКА:" not in card:
                card = records.get(archive, "")
            add_group(file, card, archive, directory, actual)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            inspect(archive, error)

    singles = [p for p in all_files if p.suffix.lower() not in ARCHIVES and
               not any(p.is_relative_to(directory) for directory in paired)]
    # Originals with their own card precede report entries that only point to a copy.
    for file in sorted(singles, key=lambda p: (not bool(field(records.get(p, ""), "Название")), str(p).casefold())):
        try:
            add_group(file, records.get(file, ""))
        except (ValueError, OSError) as error:
            inspect(file, error)
    plan["items"] = groups
    return plan


def ocr_pdf(source, output):
    abbyy = abbyy_executable()
    if abbyy is None:
        raise ValueError("Установите ABBYY FineReader 16 для создания OCR DOCX")
    subprocess.run([str(abbyy), str(source), "/lang", "Russian", "/out", str(output)],
                   timeout=3600, check=True, creationflags=NO_WINDOW)
    if not output.is_file() or output.stat().st_size == 0:
        raise ValueError("ABBYY не сохранил DOCX")
    from zipfile import ZipFile
    with ZipFile(output) as package:
        if "word/document.xml" not in package.namelist():
            raise ValueError("Результат ABBYY не является DOCX")


def cached_ocr(source, checksum):
    cache = within(WORK / "ocr-docx", HL)
    cache.mkdir(parents=True, exist_ok=True)
    artifact = within(cache / f"{checksum}.docx", cache)
    if artifact.is_file():
        return artifact
    with tempfile.TemporaryDirectory(prefix="ocr-", dir=cache) as temporary:
        candidate = Path(temporary) / "result.docx"
        ocr_pdf(source, candidate)
        try:
            candidate.rename(artifact)
        except FileExistsError:
            pass
    return artifact


def prepare_ocr(source):
    source = within(source, LIBRARY)
    sys.path.insert(0, str(HL / "runtime" / "packages"))
    import pymupdf
    notes = []
    for current, dirs, names in os.walk(source):
        for directory in dirs:
            within(Path(current) / directory, source)
        for name in sorted(names):
            if not name.lower().endswith(".pdf"):
                continue
            path = within(Path(current) / name, source)
            try:
                with pymupdf.open(path) as pdf:
                    if pdf.needs_pass or not pdf.page_count:
                        raise ValueError("PDF защищён или страницы повреждены")
                artifact = cached_ocr(path, digest(path))
                notes.append(f"{path}\nOCR DOCX: {artifact}")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                notes.append(f"{path}\nОШИБКА OCR: {error}")
    report = REPORTS / ("ocr-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".txt")
    report.write_text("\n\n".join(notes), encoding="utf-8")
    print(report)

def already_applied(item):
    source = within(item["source"], LIBRARY)
    destination = within(item["destination"], ACTIVE)
    if source.exists() or not destination.is_file() or digest(destination) != item["hash"]:
        return False
    if "ocr" in item and not within(item["ocr"], ACTIVE).is_file():
        return False
    if "archive" in item:
        archive = within(item["archive"], LIBRARY)
        quarantine = within(item["quarantine"], TRASH)
        if archive.exists() or not quarantine.is_file() or digest(quarantine) != item["archive_hash"]:
            return False
    return True


def recovery_plan(plan):
    source_root = within(plan["source"], LIBRARY)
    result = {"source": str(source_root), "items": [], "review": []}
    reserved = set()
    for item in plan["items"]:
        try:
            if already_applied(item):
                continue
            source = within(item["source"], source_root)
            if not source.is_file() or digest(source) != item["hash"]:
                raise ValueError("Исходник отсутствует или изменился")
            original_destination = within(item["destination"], ACTIVE)
            base, suffix, _ = re.split(r"( копия \d+)$", original_destination.parent.name) if re.search(
                r" копия \d+$", original_destination.parent.name) else (original_destination.parent.name, "", "")
            shortened = fit_base(base, source.suffix)
            destination, ocr = planned_paths(shortened, suffix, source.suffix)
            key = str(destination.parent).casefold()
            if key in reserved or destination.parent.exists():
                raise ValueError("Сокращённое имя уже занято")
            revised = dict(item, destination=str(destination))
            if ocr:
                revised["ocr"] = str(ocr)
            result["items"].append(revised)
            reserved.add(key)
        except (OSError, ValueError) as error:
            result["review"].append({"path": item["source"], "reason": str(error)})
    return result


def apply_item(item, source_root):
    source = within(item["source"], source_root)
    destination = within(item["destination"], ACTIVE)
    ocr = within(item["ocr"], ACTIVE) if "ocr" in item else None
    if any(path_length(path) >= 260 for path in (destination, ocr) if path is not None):
        raise ValueError("Длинный путь. Сформируйте новый план с сокращёнными именами")
    if destination.parent.exists() or digest(source) != item["hash"] or (ocr and ocr.parent != destination.parent):
        raise ValueError("Исходник изменился либо папка назначения уже существует")
    archive = within(item["archive"], source_root) if "archive" in item else None
    original_folder = within(item["directory"], source_root) if archive else None
    quarantine = within(item["quarantine"], TRASH) if archive else None
    if archive and (quarantine.exists() or digest(archive) != item["archive_hash"]
                    or folder_hashes(original_folder) != item["members"]
                    or archive_hashes(archive) != item["members"]):
        raise ValueError("Совпадение архива и папки больше не подтверждается")

    work = within(WORK, HL)
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="layout-", dir=work) as temporary:
        temporary_docx = Path(temporary) / "ocr.docx"
        if ocr:
            shutil.copyfile(cached_ocr(source, item["hash"]), temporary_docx)
        ACTIVE.mkdir(parents=True, exist_ok=True)
        moved = []
        made_destination = False
        try:
            if archive:
                relative_name = source.relative_to(original_folder)
                original_folder.rename(destination.parent)
                moved.append((destination.parent, original_folder))
                previous = destination.parent / relative_name
                if previous != destination:
                    previous.rename(destination)
                    moved.append((destination, previous))
            else:
                destination.parent.mkdir(exist_ok=False)
                made_destination = True
                source.rename(destination)
                moved.append((destination, source))
            if ocr:
                temporary_docx.rename(ocr)
                moved.append((ocr, temporary_docx))
            if archive:
                quarantine.parent.mkdir(parents=True, exist_ok=True)
                archive.rename(quarantine)
                moved.append((quarantine, archive))
        except BaseException:
            for current, original in reversed(moved):
                current.rename(original)
            if made_destination:
                destination.parent.rmdir()
            raise


def save_preview(plan):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    prefix = REPORTS / ("layout-" + stamp)
    prefix.with_suffix(".json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"План: {len(plan['items'])}. На проверку: {len(plan['review'])}."]
    for item in plan["items"]:
        lines += ["", item["source"], "→ " + item["destination"]]
        if "archive" in item:
            lines += ["Архив и папка совпадают побайтно.", item["archive"], "→ " + item["quarantine"]]
        if "ocr" in item:
            lines += ["OCR → " + item["ocr"]]
    for item in plan["review"]:
        lines += ["", "Проверить: " + item["path"], item["reason"]]
    prefix.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8")
    return prefix.with_suffix(".txt")


def main():
    if len(sys.argv) < 3:
        raise ValueError("layout.py plan ПАПКА ОТЧЁТ [ОТЧЁТ...] или layout.py apply ПЛАН.json")
    if sys.argv[1] == "plan":
        print(save_preview(make_plan(Path(sys.argv[2]), [Path(value) for value in sys.argv[3:]])))
    elif sys.argv[1] == "recover":
        original = report_path(sys.argv[2])
        print(save_preview(recovery_plan(json.loads(original.read_text(encoding="utf-8")))))
    elif sys.argv[1] == "ocr":
        prepare_ocr(Path(sys.argv[2]))
    elif sys.argv[1] == "apply":
        plan_path = within(sys.argv[2], REPORTS)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        source = within(plan["source"], LIBRARY)
        applied = 0
        skipped = 0
        errors = []
        for item in plan["items"]:
            try:
                if already_applied(item):
                    skipped += 1
                    continue
                apply_item(item, source)
                applied += 1
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                errors.append(f"{item['source']}: {error}")
        log = plan_path.with_suffix(".applied.txt")
        log.write_text(f"Выполнено: {applied}; уже выполнено: {skipped}; ошибки: {len(errors)}.\n" + "\n".join(errors), encoding="utf-8")
        print(log)
    else:
        raise ValueError("Неизвестный режим")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
