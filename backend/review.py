from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout as core
import matching

REVIEW = core.LIBRARY / "На ручную проверку"
SESSIONS = core.HL / "work" / "decisions"
DATABASE = core.HL / "data" / "catalog.sqlite3"
ACTIONS = {"library": "В библиотеку", "trash": "К удалению", "review": "На ручную проверку"}


def connect():
    core.within(DATABASE, core.HL)
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE, timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY, folder TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL, author TEXT NOT NULL, year TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
            source TEXT NOT NULL, sha256 TEXT NOT NULL, role TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decisions (
            session TEXT NOT NULL, item TEXT NOT NULL, action TEXT NOT NULL,
            target TEXT NOT NULL, PRIMARY KEY(session, item)
        );
    """)
    return db


def collection(path, pair=None):
    anchor = pair.parent if pair else path.parent
    parts = anchor.relative_to(core.LIBRARY).parts
    return Path(*(parts[1:] if parts and parts[0].casefold() == "pilot" else parts))


def related_card(records, path):
    card = records.get(path, "")
    if not core.field(card, "Название"):
        base = core.field(card, "Точная копия")
        if base:
            return records.get(Path(base), card)
    return card


def tidy(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", value).strip(" .")
    if not name or Path(name).stem.upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)), *("LPT" + str(i) for i in range(1, 10))}:
        return "Документ " + name
    return name


def short_base(base, directory, extension):
    title, sep, year = base.rpartition(" (")
    if not sep or not re.fullmatch(r"\d{4}\)", year):
        title, sep, year = base, "", ""
    qualifier = " черновик 999999"
    candidate = base
    while title:
        test = directory / candidate / (candidate + qualifier + max(extension, " ocr 999999.docx", key=len))
        if core.path_length(test) <= core.PATH_BUDGET:
            return candidate
        title = title[:-1].rstrip(" .…")
        candidate = title + "…" + sep + year
    raise ValueError("Папка коллекции слишком длинная для имени документа")


def walk(root):
    for current, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs if Path(current) / name not in (core.ACTIVE, core.TRASH, REVIEW)]
        for name in dirs + names:
            core.within(Path(current) / name, root)
        yield from (Path(current) / name for name in names)


def describe(records, files, pairs):
    rows = []
    grouped = set()
    for path in files:
        card = related_card(records, path)
        archive = path.suffix.lower() in core.ARCHIVES
        pair = pairs.get(path)
        # A matched archive gets its own action. The extracted document is kept independently.
        if archive and pair:
            rows.append(dict(id=uuid.uuid4().hex, source=str(path), sha=core.digest(path),
                             name=path.name, title=path.name, category="trash",
                             detail=f"Архив полностью совпадает с папкой «{pair[0].name}». "
                             "Можно отправить архив в «К удалению», сохранив распакованные файлы.",
                             collection=str(collection(path)), backup=str(pair[0]), members=pair[1]))
            continue
        parent_pair = next((p for p, _ in pairs.values() if path.is_relative_to(p)), None)
        if parent_pair and len(pairs_for_folder(pairs, parent_pair)) > 1:
            if parent_pair in grouped:
                continue
            grouped.add(parent_pair)
            rows.append(dict(id=uuid.uuid4().hex, source=str(parent_pair), name=parent_pair.name,
                             title=parent_pair.name, category="review", collection=str(collection(path, parent_pair)),
                             detail="Папка с несколькими документами. Сохраняется целиком; основная карточка не выбрана.",
                             folder=core.folder_hashes(parent_pair)))
            continue
        metadata = {key: core.field(card, label) for key, label in
                    (("title", "Название"), ("author", "Автор"), ("year", "Год"), ("status", "Статус"))}
        try:
            if archive:
                raise ValueError("Сверенная распакованная папка не найдена")
            if "ОШИБКА:" in card:
                raise ValueError("Файл прочитан с ошибкой или не поддерживается")
            if re.search(r"страниц без OCR: \d+\s*$", card):
                raise ValueError("Для получения текста требуется OCR")
            base = core.base_name(card)
            category = "library"
            detail = "Сохранить в библиотеке. " + ("OCR DOCX создаётся при включённой и доступной ABBYY."
                                                   if path.suffix.lower() == ".pdf" else
                                                   "Исходное расширение сохранится.")
            if metadata["status"].casefold() == "неясно":
                category = "review"
                detail = "Полнота документа не установлена. Проверьте перед переносом."
        except ValueError as error:
            base = tidy(path.stem)
            category = "review"
            detail = str(error) + ". Проверьте документ перед переносом."
        row = dict(id=uuid.uuid4().hex, source=str(path), sha=core.digest(path), name=path.name,
                   title=metadata["title"] or path.name, metadata=metadata, base=base, category=category,
                   collection=str(collection(path, parent_pair)), detail=detail)
        if parent_pair:
            row["parent_pair"] = str(parent_pair)
        rows.append(row)

    known = {}
    for row in rows:
        if row["category"] != "library":
            continue
        key = (row["collection"].casefold(), row["sha"])
        if key in known:
            row["base"] = known[key]["base"]
            row["duplicate"] = True
            row["detail"] = "Точная копия. Сохранить в папке оригинала с пометкой «копия»."
        else:
            known[key] = row
    return rows


def pairs_for_folder(pairs, folder):
    return next(members for candidate, members in pairs.values() if candidate == folder)


def create_session(source, reports):
    source = core.within(source, core.LIBRARY)
    if any(source.is_relative_to(path) for path in (core.ACTIVE, core.TRASH, REVIEW)):
        raise ValueError("Выберите входную папку, а не раздел назначения")
    records = core.read_reports(reports)
    if source.is_file():
        files = [source]
        root = source.parent
    else:
        root = source
        files = sorted(walk(root), key=lambda path: str(path).casefold())
    pairs = {}
    for archive in (path for path in files if path.suffix.lower() in core.ARCHIVES):
        folder = archive.with_suffix("")
        if not folder.is_dir():
            continue
        try:
            contents = core.folder_hashes(folder)
            if contents and contents == core.archive_hashes(archive):
                pairs[archive] = folder, contents
        except (OSError, ValueError, core.subprocess.SubprocessError):
            continue
    rows = describe(records, files, pairs)
    with connect() as db:
        candidates = matching.inventory(db)
    if candidates:
        for row in rows:
            matching.enrich(row, candidates)
    token = uuid.uuid4().hex
    core.within(SESSIONS, core.HL)
    SESSIONS.mkdir(parents=True, exist_ok=True)
    (SESSIONS / (token + ".json")).write_text(json.dumps({"root": str(root), "rows": rows}, ensure_ascii=False), encoding="utf-8")
    return screen(token, rows)


def load(token):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Недействительный список решений")
    return json.loads(core.within(SESSIONS / (token + ".json"), core.HL).read_text(encoding="utf-8"))


def screen(token, rows):
    with connect() as db:
        done = dict(db.execute("SELECT item, action FROM decisions WHERE session = ?", (token,)))
    items = []
    for row in rows:
        item = {key: row[key] for key in ("id", "title", "name", "category", "detail")}
        item["collection"] = row["collection"] if row["collection"] != "." else ""
        item["done"] = ACTIONS.get(done.get(row["id"]), "")
        items.append(item)
    return dict(session=token, items=items)


def archived_backup_exists(db, row):
    backup = Path(row["backup"])
    for relative, expected in row["members"].items():
        source = core.within(backup / relative, core.LIBRARY)
        if source.is_file() and core.digest(source) == expected:
            continue
        files = db.execute("SELECT path FROM files WHERE source = ? AND sha256 = ?", (str(source).casefold(), expected))
        valid_copy = False
        for (candidate,) in files:
            candidate = core.within(candidate, core.ACTIVE)
            if candidate.is_file() and core.digest(candidate) == expected:
                valid_copy = True
                break
        if not valid_copy:
            return False
    return True


def free_target(directory, name):
    candidate = directory / name
    initial = Path(name)
    for index in range(1, 100000):
        if not candidate.exists():
            return candidate
        candidate = directory / f"{initial.stem} ({index}){initial.suffix}"
    raise ValueError("Нет свободного имени")


def next_member(directory, base, label, extension, separator=" "):
    index = 1
    while True:
        marker = f"{separator}{label} {index}"
        filename = base + marker + extension
        if core.path_length(directory / filename) > core.PATH_BUDGET:
            title, year_marker, year = base.rpartition(" (")
            if not year_marker or not re.fullmatch(r"\d{4}\)", year):
                title, year_marker, year = base, "", ""
            while title and core.path_length(directory / filename) > core.PATH_BUDGET:
                title = title[:-1].rstrip(" .…")
                filename = title + "…" + year_marker + year + marker + extension
        candidate = directory / filename
        if not candidate.exists():
            return candidate, index
        index += 1


def library_target(db, row, source):
    if row.get("link"):
        link = row["link"]
        original = core.within(link["path"], core.ACTIVE)
        directory = core.within(link["folder"], core.ACTIVE)
        if not directory.is_dir() or not original.is_file() or core.digest(original) != link["sha"]:
            raise ValueError("Связанный документ изменился. Обновите результаты анализа")
        role = link["role"]
        target, number = next_member(directory, link["base"], role, source.suffix, " - ")
        ocr = None
        if source.suffix.lower() == ".pdf":
            ocr, _ = next_member(directory, link["base"], "ocr", ".docx", " - ")
        return target, ocr, role

    shelf = core.within(core.ACTIVE / row["collection"], core.ACTIVE)
    metadata = row.get("metadata", {})
    base = short_base(row.get("base", tidy(source.stem)), shelf, source.suffix)
    found = None
    if row.get("sha"):
        for (candidate,) in db.execute("SELECT folder FROM documents JOIN files ON documents.id = files.document_id WHERE sha256 = ?", (row["sha"],)):
            directory = core.within(candidate, core.ACTIVE)
            if directory.parent == shelf:
                found = directory
                base = directory.name
                break
    directory = found if found else shelf / base
    primary = directory / (base + source.suffix)
    role = "оригинал"
    number = 0
    if row.get("duplicate") or primary.exists():
        identical = primary.is_file() and row.get("sha") and core.digest(primary) == row["sha"]
        role = "копия" if row.get("duplicate") or found or identical else ("черновик" if metadata.get("status", "").casefold() == "черновик" else "версия")
        target, number = next_member(directory, base, role, source.suffix)
    elif metadata.get("status", "").casefold() == "черновик":
        role = "черновик"
        target, number = next_member(directory, base, role, source.suffix)
    else:
        target = primary
    ocr = directory / (base + (" ocr" if not number else f" ocr {number}") + ".docx") if source.is_file() and source.suffix.lower() == ".pdf" else None
    if ocr and ocr.exists():
        ocr, _ = next_member(directory, base, "ocr", ".docx")
    return target, ocr, role


def commit(token, row_id, action):
    if action not in ACTIONS:
        raise ValueError("Неизвестное действие")
    session = load(token)
    row = next((item for item in session["rows"] if item["id"] == row_id), None)
    if row is None:
        raise ValueError("Позиция не найдена")
    source_root = core.within(session["root"], core.LIBRARY)
    source = core.within(row["source"], source_root)
    core.WORK.mkdir(parents=True, exist_ok=True)
    with connect() as db, core.tempfile.TemporaryDirectory(prefix=".hl-decision-", dir=core.LIBRARY) as work:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM decisions WHERE session = ? AND item = ?", (token, row_id)).fetchone():
            raise ValueError("Это действие уже выполнено")
        if source.is_dir():
            if core.folder_hashes(source) != row.get("folder"):
                raise ValueError("Содержимое папки изменилось. Повторите анализ")
        elif not source.is_file() or core.digest(source) != row.get("sha"):
            raise ValueError("Файл перемещён или изменился. Обновите результаты")

        metadata = row.get("metadata", {})
        ocr = None
        role = ""
        if action == "library":
            target, ocr, role = library_target(db, row, source)
            if core.abbyy_executable() is None:
                ocr = None
            target_root = core.ACTIVE
        else:
            target_root = core.TRASH if action == "trash" else REVIEW
            if action == "trash" and row.get("backup") and not archived_backup_exists(db, row):
                raise ValueError("Не удалось подтвердить наличие сохранённой распакованной копии")
            target = free_target(target_root / row["collection"], source.name)

        target = core.within(target, target_root)
        if ocr:
            ocr = core.within(ocr, target_root)
        for path in (target, ocr):
            if path and (path.exists() or core.path_length(path) > core.PATH_BUDGET):
                raise ValueError("Имя уже занято или путь слишком длинный")

        staged = Path(work) / "ocr.docx"
        if ocr:
            shutil.copyfile(core.cached_ocr(source, row["sha"]), staged)
        member_paths = list(core.folder_hashes(source).items()) if source.is_dir() else []
        moved = []
        made = []
        try:
            parent = target.parent
            while not parent.exists():
                made.append(parent)
                parent = parent.parent
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            moved.append((target, source))
            if ocr:
                staged.rename(ocr)
                moved.append((ocr, staged))
            if action == "library":
                folder = target if member_paths else target.parent
                db.execute("INSERT OR IGNORE INTO documents(folder,title,author,year) VALUES(?,?,?,?)",
                           (str(folder), metadata.get("title") or row["title"], metadata.get("author", ""), metadata.get("year", "")))
                document_id = db.execute("SELECT id FROM documents WHERE folder = ?", (str(folder),)).fetchone()[0]
                entries = [(target / member, source / member, checksum, "файл папки") for member, checksum in member_paths]
                if not entries:
                    entries = [(target, source, row["sha"], role)]
                if ocr:
                    entries.append((ocr, source, core.digest(ocr), "ocr"))
                db.executemany("INSERT INTO files(path,document_id,source,sha256,role) VALUES(?,?,?,?,?)",
                               [(str(dest), document_id, str(origin).casefold(), checksum, label) for dest, origin, checksum, label in entries])
            db.execute("INSERT INTO decisions VALUES(?,?,?,?)", (token, row_id, action, str(target)))
            db.commit()
        except BaseException:
            for current, original in reversed(moved):
                current.rename(original)
            for directory in made:
                if directory.exists() and not any(directory.iterdir()):
                    directory.rmdir()
            raise
    if action == "library" and row.get("parent_pair"):
        folder = Path(row["parent_pair"])
        try:
            folder.rmdir()
        except OSError:
            pass
    return screen(token, session["rows"])


def main():
    mode, *args = sys.argv[1:]
    if mode == "prepare":
        output = create_session(Path(args[0]), [Path(args[1])])
    elif mode == "latest":
        sessions = sorted(SESSIONS.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        if not sessions:
            raise ValueError("Сначала выполните анализ файла или папки")
        token = sessions[0].stem
        output = screen(token, load(token)["rows"])
    elif mode == "apply":
        output = commit(*args)
    else:
        raise ValueError("Неизвестный режим")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
