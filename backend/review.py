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

REVIEW = core.LIBRARY / ("Ручная проверка" if core.WORKSPACE else "На ручную проверку")
SESSIONS = core.HL / "work" / "decisions"
DATABASE = (core.HL if core.WORKSPACE else core.HL / "data") / "catalog.sqlite3"
ACTIONS = {"library": "В библиотеку", "trash": core.TRASH.name, "review": REVIEW.name}
JOURNAL = core.WORK / "decision-journal"


def connect(database=DATABASE):
    if database == DATABASE:
        core.within(database, core.HL)
    database.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database, timeout=30)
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
        CREATE TABLE IF NOT EXISTS analysis_reports (
            path TEXT PRIMARY KEY, body TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tracked_files (
            id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, sha TEXT NOT NULL, action TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decision_items (
            session TEXT NOT NULL, item TEXT NOT NULL, file_id TEXT NOT NULL,
            PRIMARY KEY(session, item)
        );
        CREATE TABLE IF NOT EXISTS decision_history (
            id TEXT PRIMARY KEY, file_id TEXT NOT NULL, timestamp TEXT NOT NULL,
            previous TEXT NOT NULL, target TEXT NOT NULL, action TEXT NOT NULL,
            reason TEXT NOT NULL, automatic INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS file_companions (
            file_id TEXT NOT NULL, path TEXT PRIMARY KEY, sha TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS decisions_target ON decisions(target);
        CREATE INDEX IF NOT EXISTS decision_history_file ON decision_history(file_id);
    """)
    return db


def collection(path):
    root = next(root for root in (core.TRASH, REVIEW, core.INBOX) if path.is_relative_to(root))
    parts = path.parent.relative_to(root).parts
    if parts and parts[0].casefold() == "pilot":
        parts = parts[1:]
    return Path(*(part for index, part in enumerate(parts)
                  if index == 0 or parts[index - 1].casefold() != part.casefold()))


def related_card(records, path):
    card = records.get(path, "")
    if not core.field(card, "Название"):
        base = core.field(card, "Точная копия")
        if base:
            return records.get(core.load_path(base), card)
    return card


def tidy(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", value).strip(" .")
    if not name or Path(name).stem.upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)), *("LPT" + str(i) for i in range(1, 10))}:
        return "Документ " + name
    return name


def short_base(base, directory, extension, nested=True):
    title, sep, year = base.rpartition(" (")
    if not sep or not re.fullmatch(r"\d{4}\)", year):
        title, sep, year = base, "", ""
    qualifier = " черновик 999999"
    candidate = base
    while title:
        folder = directory / candidate if nested else directory
        test = folder / (candidate + qualifier + max(extension, " ocr 999999.docx", key=len))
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


BOOK = re.compile(r"книг|учебник|пособи|монограф|брошюр|роман|сборник|энциклоп|словар", re.I)
UNKNOWN = {"не указано", "неизвестно", "неясно", "не указан", "неизвестен", "нет данных"}


def book_author(author):
    initials = re.fullmatch(r"([А-ЯЁа-яё-]+)\s+([А-ЯЁа-яё])\.\s*([А-ЯЁа-яё])\.?", author)
    if initials:
        family, first, middle = initials.groups()
        return f"{family} {first.upper()}.{middle.upper()}."
    words = author.split()
    patronymic = ("ович", "евич", "ич", "овна", "евна", "ична")
    if len(words) == 3 and all(re.fullmatch(r"[А-ЯЁа-яё-]+", word) for word in words):
        if words[-1].casefold().endswith(patronymic):
            family, first, middle = words
        elif words[1].casefold().endswith(patronymic):
            first, middle, family = words
        else:
            return author
        return f"{family} {first[0].upper()}.{middle[0].upper()}."
    return author


def describe(records, files, observed=None):
    rows = []
    for path in files:
        card = related_card(records, path)
        checksum = observed[path] if observed is not None else core.digest(path)
        row = dict(id=uuid.uuid4().hex, source=str(path), sha=checksum,
                   name=path.name, title=path.name, collection=str(collection(path)))
        if path.stat().st_size == 0:
            row.update(category="trash", detail="Файл пуст: размер 0 байт.", automatic="trash",
                       archive=path.suffix.casefold() in core.ARCHIVES)
            rows.append(row)
            continue
        if path.suffix.casefold() in core.ARCHIVES:
            row.update(archive=True, category="review", detail="Не удалось сверить файлы внутри архива.")
            rows.append(row)
            continue
        metadata = {key: core.field(card, label) for key, label in
                    (("title", "Название"), ("author", "Автор"), ("year", "Год"), ("status", "Статус"))}
        book = bool(BOOK.search(core.field(card, "Вид")))
        try:
            if "ОШИБКА:" in card:
                raise ValueError("Файл прочитан с ошибкой или не поддерживается")
            if re.search(r"страниц без OCR: \d+\s*$", card):
                raise ValueError("Для получения текста требуется OCR")
            if book:
                author, title, year = (metadata[key] for key in ("author", "title", "year"))
                if any(not value or value.casefold() in UNKNOWN for value in (author, title)):
                    raise ValueError("Для книги не определены автор или название")
                metadata["year"] = year if re.fullmatch(r"\d{4}", year) else ""
                base = tidy(f"{book_author(author)} - {title}" + (f" ({metadata['year']})" if metadata["year"] else ""))
                row["book"] = True
            else:
                base = core.base_name(card)
            category = "library"
            detail = "Сохранить в библиотеке. " + ("OCR DOCX создаётся при включённой и доступной ABBYY."
                                                   if path.suffix.lower() == ".pdf" else
                                                   "Исходное расширение сохранится.")
            if metadata["status"].casefold() not in ("полный", "черновик", "фрагмент"):
                category = "review"
                detail = "Полнота документа не установлена. Проверьте перед переносом."
        except ValueError as error:
            base = tidy(path.stem)
            category = "review"
            detail = str(error) + ". Проверьте документ перед переносом."
        row.update(title=metadata["title"] or path.name, metadata=metadata, base=base, category=category, detail=detail)
        if category == "library":
            row["automatic"] = "library"
        rows.append(row)

    known = {}
    for row in rows:
        if row["category"] != "library":
            continue
        key = row["sha"]
        if key in known:
            original = known[key]
            row.update({field: original[field] for field in ("base", "collection", "metadata")})
            row["book"] = original.get("book", False)
            row["duplicate"] = True
            row["detail"] = "Точная копия. Сохранить в папке оригинала с пометкой «копия»."
        else:
            known[key] = row
    return rows


def document_folder(row, extension):
    if row.get("book"):
        metadata = row["metadata"]
        folder = core.ACTIVE / tidy(book_author(metadata["author"])) / tidy(metadata["title"])
        return folder, short_base(row["base"], folder, extension, nested=False)
    shelf = core.within(core.ACTIVE / row["collection"], core.ACTIVE)
    base = short_base(row.get("base", tidy(Path(row["source"]).stem)), shelf, extension)
    return shelf / base, base


def match_archives(rows, candidates, reports):
    archives = [row for row in rows if row.get("archive") and row["category"] != "trash"]
    if not archives:
        return
    manifests = {}
    for report in reports:
        manifest = core.within(report.with_name(report.name + ".members.json"), core.REPORTS)
        if manifest.is_file():
            manifests.update({core.load_path(path): value for path, value in json.loads(manifest.read_bytes()).items()})

    documents = {}
    for candidate in sorted(candidates, key=lambda item: (not item["primary"], item["path"].casefold())):
        path = Path(candidate["path"])
        documents.setdefault(candidate["sha"], []).append((path.parent, {"path": str(path)}))
    for row in rows:
        if row.get("archive"):
            continue
        try:
            if row.get("link"):
                folder = core.within(row["link"]["folder"], core.ACTIVE)
            else:
                folder, _ = document_folder(row, Path(row["source"]).suffix)
        except ValueError:
            continue
        documents.setdefault(row["sha"], []).append((folder, {"items": [row["id"]], "pending": row["category"] != "library"}))

    contents = {}
    for row in archives:
        path = Path(row["source"])
        manifest = manifests.get(path)
        if manifest and manifest["sha"] == row["sha"]:
            contents[row["id"]] = manifest
        else:
            try:
                members = core.archive_hashes(path)
                if members and core.digest(path) == row["sha"]:
                    contents[row["id"]] = {"members": members, "unreadable": 0}
            except (OSError, ValueError, core.subprocess.SubprocessError):
                continue

    for row in archives:
        manifest = contents.get(row["id"])
        if not manifest or not manifest["members"]:
            continue
        targets = {}
        unmatched = 0
        for member, checksum in manifest["members"].items():
            matches = documents.get(checksum, [])
            if not matches:
                unmatched += 1
            for folder, candidate in matches:
                # Prefer a saved file over a document awaiting its move, in the same folder.
                previous = targets.get(folder)
                if previous is None or ("path" in candidate and "path" not in previous):
                    targets[folder] = dict(candidate, sha=checksum, member=member,
                                           label=str(folder.relative_to(core.ACTIVE)))
                elif previous["sha"] == checksum and "items" in previous and "items" in candidate:
                    previous["items"] += candidate["items"]
                    previous["pending"] = previous["pending"] and candidate["pending"]
        row["archive_targets"] = [dict(target, id=uuid.uuid4().hex) for target in targets.values()]
        if len(targets) == 1 and not manifest["unreadable"] and not next(iter(targets.values())).get("pending"):
            row["category"] = "library"
            row["detail"] = "Найден совпавший конечный файл. Сохраните исходный архив рядом с документом."
            if not unmatched:
                row["automatic"] = "library"
        elif targets:
            if len(targets) > 1:
                row["detail"] = "Файлы архива совпали с документами в разных папках. Выберите папку для архива."
            elif manifest["unreadable"]:
                row["detail"] = "Часть архива не прочитана. Проверьте найденную папку перед переносом."
            else:
                row["detail"] = "Найден совпавший документ. Сначала проверьте его и сохраните в библиотеке."
        else:
            sha = set(manifest["members"].values())
            repeated = any(sha.intersection(other["members"].values()) for item, other in contents.items()
                           if item != row["id"])
            row["detail"] = ("Совпавшие файлы найдены в другом архиве. Сначала сохраните документ отдельным файлом."
                             if repeated else "В проверенных папках не найден ни один конечный файл из архива.")
        if targets and unmatched:
            row["detail"] += f" Файлов без совпадения: {unmatched}."


def create_session(source, reports, reprocess=False):
    source = core.within(source, core.LIBRARY if reprocess else core.INBOX)
    if not reprocess and any(source.is_relative_to(path) for path in (core.ACTIVE, core.TRASH, REVIEW)):
        raise ValueError("Для этой папки используйте команду повторной обработки")
    records = core.read_reports(reports)
    root = source.parent if source.is_file() else source
    declared = {}
    trusted = False
    for report in reports:
        manifest = core.within(report.with_name(report.name + ".files.json"), core.REPORTS)
        if manifest.is_file():
            trusted = True
            declared.update({core.load_path(path): sha for path, sha in json.loads(manifest.read_bytes()).items()})
    failures = {}
    files = []
    rejected = []
    for path, checksum in sorted(declared.items(), key=lambda item: str(item[0]).casefold()):
        core.within(path, root)
        if reprocess and not (path.is_relative_to(core.TRASH) or path.is_relative_to(REVIEW)):
            continue
        try:
            if not path.is_file() or core.digest(path) != checksum:
                raise ValueError("Файл перемещён или изменился после анализа. Выполните анализ повторно.")
        except (ValueError, OSError) as error:
            key = uuid.uuid4().hex
            rejected.append(dict(id=key, source=str(path), sha=checksum, name=path.name, title=path.name,
                                 collection=str(collection(path)), category="review", detail=str(error)))
            failures[key] = str(error)
        else:
            files.append(path)
    if trusted:
        rows = describe(records, files, declared)
    else:
        files = [source] if source.is_file() else sorted(walk(root), key=lambda path: str(path).casefold())
        rows = describe(records, files)
    with connect() as db:
        candidates = matching.inventory(db)
        if core.WORKSPACE:
            db.executemany("INSERT OR REPLACE INTO analysis_reports VALUES (?, ?)",
                           [(core.store_path(report), report.read_text(encoding="utf-8-sig")) for report in reports])
    if candidates:
        for row in rows:
            if row["category"] != "trash":
                matching.enrich(row, candidates)
    match_archives(rows, candidates, reports)
    rows.extend(rejected)
    token = uuid.uuid4().hex
    core.within(SESSIONS, core.HL)
    SESSIONS.mkdir(parents=True, exist_ok=True)
    session = {"root": str(root), "rows": rows, "report": str(reports[0]), "failures": failures,
               "created": datetime.now().strftime("%d.%m.%Y %H:%M:%S")}
    save_session(token, session)
    if trusted:
        apply_automatic(token, session)
    return screen(token, rows)


def map_session_paths(session, convert, report_path=None):
    rows = []
    for row in session["rows"]:
        mapped = dict(row)
        for key in ("source", "backup", "parent_pair"):
            if row.get(key):
                mapped[key] = convert(row[key])
        if row.get("link"):
            link = row["link"]
            mapped["link"] = dict(link, path=convert(link["path"]), folder=convert(link["folder"]))
        if row.get("archive_targets"):
            mapped["archive_targets"] = [
                dict(target, path=convert(target["path"])) if "path" in target else target
                for target in row["archive_targets"]
            ]
        rows.append(mapped)
    mapped = dict(session, root=convert(session["root"]), rows=rows)
    if session.get("report"):
        # Report files live outside the document root in the legacy layout.
        mapped["report"] = (report_path or convert)(session["report"])
    return mapped


def atomic_json(path, value):
    temporary = path.with_name(f".hl-{uuid.uuid4().hex[:12]}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def save_session(token, session):
    encoded = map_session_paths(session, core.store_path) if core.WORKSPACE else session
    path = core.within(SESSIONS / (token + ".json"), core.HL)
    timestamps = path.stat() if path.exists() else None
    atomic_json(path, encoded)
    if timestamps:
        os.utime(path, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))


def load(token):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Недействительный список решений")
    session = json.loads(core.within(SESSIONS / (token + ".json"), core.HL).read_text(encoding="utf-8-sig"))
    return map_session_paths(session, lambda path: str(core.load_path(path))) if core.WORKSPACE else session


def current_decisions(db, token):
    return {item: (action, path) for item, action, path in db.execute("""
        SELECT d.item, COALESCE(t.action, d.action), COALESCE(t.path, d.target)
        FROM decisions d LEFT JOIN decision_items i ON i.session = d.session AND i.item = d.item
        LEFT JOIN tracked_files t ON t.id = i.file_id WHERE d.session = ?
    """, (token,))}


def saved_sessions():
    reports = []
    for path in sorted(SESSIONS.glob("*.json"), key=lambda file: file.stat().st_mtime, reverse=True):
        if not re.fullmatch("[0-9a-f]{32}", path.stem):
            continue
        session = json.loads(core.within(path, core.HL).read_bytes())
        stamp = session.get("created") or datetime.fromtimestamp(path.stat().st_mtime).strftime("%d.%m.%Y %H:%M:%S")
        name = Path(session.get("report", session["root"])).name
        reports.append({"id": path.stem, "label": f"{stamp} — {name}"})
    return reports


def report_text(session, items):
    path = session.get("report")
    if not path:
        return ""
    original = core.within(path, core.REPORTS)
    if not original.is_file():
        return ""
    body = original.read_text(encoding="utf-8-sig")
    lines = []
    for item in items:
        label = "Ошибка переноса" if item["failure"] else item["done"] or "Ожидает решения"
        lines.append(f"{item['name']} — {label}\nОснование: {item['detail']}\nПуть: {item['location']}")
        if item["failure"]:
            lines.append(item["failure"])
        if item["history"]:
            lines.extend(item["history"])
    return body + "\n\n=== Текущие решения ===\n" + "\n\n".join(lines)


def save_report_snapshot(report, text):
    if not report or not text:
        return ""
    original = core.within(report, core.REPORTS)
    destination = core.within(original.with_name(original.stem + "-решения.txt"), core.REPORTS)
    temporary = destination.with_name(f".hl-{uuid.uuid4().hex[:12]}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8-sig")
        temporary.replace(destination)
    except OSError as error:
        return f"Не удалось сохранить копию отчёта с решениями: {error}"
    finally:
        temporary.unlink(missing_ok=True)
    return ""


def screen(token, rows):
    session = load(token)
    failures = session.get("failures", {})
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        recover_pending(db)
        done = current_decisions(db, token)
        histories = {}
        for item, stamp, action, target, reason in db.execute("""
            SELECT i.item, h.timestamp, h.action, h.target, h.reason FROM decision_items i
            JOIN decision_history h ON i.file_id = h.file_id WHERE i.session = ? ORDER BY h.rowid
        """, (token,)):
            histories.setdefault(item, []).append(f"{stamp} — {ACTIONS.get(action, action)}: {target}. {reason}")
    items = []
    for row in rows:
        item = {key: row[key] for key in ("id", "title", "name", "category", "detail")}
        key = row["id"]
        action, location = done.get(key, ("", core.store_path(row["source"])))
        item.update(collection=row["collection"] if row["collection"] != "." else "",
                    action=action, done=ACTIONS.get(action, ""), location=location,
                    failure=failures.get(key, ""), history=histories.get(key, []))
        if row.get("archive"):
            item["archive_targets"] = []
            for target in row.get("archive_targets", []):
                path = saved_document(target, done)
                label = str(path.parent.relative_to(core.ACTIVE)) if path else target["label"]
                item["archive_targets"].append(dict(id=target["id"], label=label, member=target["member"],
                                                    ready=path is not None))
        items.append(item)
    report = report_text(session, items)
    warning = save_report_snapshot(session.get("report"), report)
    return dict(session=token, items=items, report=report, reports=saved_sessions(), warning=warning)


def saved_document(target, done):
    paths = [target["path"]] if "path" in target else [
        core.load_path(done[item][1]) for item in target["items"] if item in done and done[item][0] == "library"
    ]
    for path in paths:
        path = core.within(path, core.ACTIVE)
        if path.is_file():
            return path
    return None


def archive_target(db, token, row, source, requested):
    options = row.get("archive_targets", [])
    if not requested and len(options) == 1:
        requested = options[0]["id"]
    target = next((option for option in options if option["id"] == requested), None)
    if target is None:
        raise ValueError("Выберите папку совпавшего документа")
    done = current_decisions(db, token)
    document = saved_document(target, done)
    if document is None:
        raise ValueError("Сначала перенесите совпавший документ в библиотеку")
    if core.digest(document) != target["sha"]:
        raise ValueError("Совпавший документ изменился. Повторите анализ")
    return source if source.parent == document.parent else free_target(document.parent, source.name)


def archived_backup_exists(db, row):
    backup = Path(row["backup"])
    for relative, expected in row["members"].items():
        source = core.within(backup / relative, core.LIBRARY)
        if source.is_file() and core.digest(source) == expected:
            continue
        files = db.execute("SELECT path FROM files WHERE source = ? AND sha256 = ?", (core.store_path(source).casefold(), expected))
        valid_copy = False
        for (candidate,) in files:
            candidate = core.within(core.load_path(candidate), core.ACTIVE)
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
            if core.path_length(directory / filename) > core.PATH_BUDGET:
                raise ValueError("Папка книги слишком длинная для имени файла")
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

    metadata = row.get("metadata", {})
    directory, base = document_folder(row, source.suffix)
    found = False
    if row.get("sha"):
        existing = db.execute("""SELECT path FROM files WHERE sha256 = ? AND role NOT IN ('ocr', 'архив')
                              ORDER BY CASE WHEN role = 'оригинал' THEN 0 ELSE 1 END, path""", (row["sha"],))
        for (candidate,) in existing:
            path = core.within(core.load_path(candidate), core.ACTIVE)
            if path.is_file() and core.digest(path) == row["sha"]:
                directory, base = path.parent, matching.clean_base(path.name)
                found = True
                break
    primary = directory / (base + source.suffix)
    role = "оригинал"
    number = 0
    if found or primary.exists():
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


def signature(row):
    return row.get("sha") or core.hashlib.sha256(json.dumps(row["folder"], sort_keys=True).encode()).hexdigest()


def undo_moves(moves):
    for move in reversed(moves):
        source = core.within(core.load_path(move["source"]), core.LIBRARY)
        target = core.within(core.load_path(move["target"]), core.LIBRARY)
        if not target.exists():
            continue
        if source.exists():
            raise ValueError(f"Действие прервано и оба пути заняты. Проверьте: {source} и {target}")
        checksum = (signature({"folder": core.folder_hashes(target)}) if target.is_dir()
                    else core.digest(target))
        if checksum != move["sha"]:
            raise ValueError(f"Файл после прерванного переноса изменился: {target}")
        if move["generated"]:
            target.unlink()
        else:
            target.rename(source)
    for move in reversed(moves):
        for parent in move["created"]:
            path = core.within(core.load_path(parent), core.LIBRARY)
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()


def recover_pending(db):
    journal = core.within(JOURNAL, core.HL)
    if not journal.is_dir():
        return
    for path in journal.glob("*.json"):
        path = core.within(path, journal)
        if not db.execute("SELECT 1 FROM decision_history WHERE id = ?", (path.stem,)).fetchone():
            undo_moves(json.loads(path.read_bytes()))
        path.unlink()


def find_current(db, token, session, row):
    original = core.within(row["source"], core.within(session["root"], core.LIBRARY))
    own = current_decisions(db, token).get(row["id"])
    source = core.within(core.load_path(own[1]), core.LIBRARY) if own else original
    identity = db.execute("SELECT id, sha, action, path FROM tracked_files WHERE path = ?",
                          (core.store_path(source),)).fetchone()
    checksum = signature(row)
    if not own and not source.exists() and not identity:
        history = db.execute("""SELECT DISTINCT t.id,t.sha,t.action,t.path FROM tracked_files t
                             JOIN decision_history h ON h.file_id = t.id
                             WHERE h.previous = ? AND t.sha = ?""", (core.store_path(original), checksum)).fetchall()
        if len(history) == 1:
            identity = history[0]
            source = core.within(core.load_path(identity[3]), core.LIBRARY)
    if identity and identity[1] != checksum:
        raise ValueError("По этому адресу уже учтён другой файл")
    if source.is_dir():
        if core.folder_hashes(source) != row.get("folder"):
            raise ValueError("Содержимое папки изменилось. Повторите анализ")
    elif not source.is_file() or core.digest(source) != row.get("sha"):
        raise ValueError("Файл перемещён или изменился. Обновите результаты")
    return source, identity, own


def attach_legacy_decisions(db, source, row, file_id):
    old = db.execute("""SELECT d.session,d.item,d.action,d.target FROM decisions d
                     LEFT JOIN decision_items i ON i.session=d.session AND i.item=d.item
                     WHERE d.target=? AND i.item IS NULL""", (core.store_path(source),)).fetchall()
    for token, key, action, target in old:
        try:
            session = load(token)
            member = next(item for item in session["rows"] if item["id"] == key)
            if signature(member) != signature(row):
                continue
        except (OSError, ValueError, KeyError, StopIteration):
            continue
        db.execute("INSERT INTO decision_items VALUES (?,?,?)", (token, key, file_id))
        db.execute("INSERT INTO decision_history VALUES (?,?,?,?,?,?,?,0)", (
            uuid.uuid4().hex, file_id, session.get("created", "Версия 1.0.0"), core.store_path(member["source"]),
            target, action, member["detail"]))


def companions_for(db, file_id, source):
    known = db.execute("SELECT path,sha FROM file_companions WHERE file_id = ?", (file_id,)).fetchall()
    if not known and source.is_relative_to(core.ACTIVE):
        known = db.execute("""SELECT ocr.path,ocr.sha256 FROM files original JOIN files ocr
                           ON ocr.document_id=original.document_id AND ocr.source=original.source
                           WHERE original.path=? AND ocr.role='ocr'""", (core.store_path(source),)).fetchall()
    companions = [(core.within(core.load_path(path), core.LIBRARY), sha) for path, sha in known]
    for path, sha in companions:
        if not path.is_file() or core.digest(path) != sha:
            raise ValueError(f"OCR-файл перемещён или изменился: {path.name}")
    return companions


def catalog_move(db, row, source, target, action, role, companions, new_companions):
    members = row.get("folder")
    originals = [source / name for name in members] if members else [source]
    paths = [core.store_path(path) for path in originals + [path for path, _ in companions]]
    for path in paths:
        document = db.execute("SELECT document_id FROM files WHERE path = ?", (path,)).fetchone()
        db.execute("DELETE FROM files WHERE path = ?", (path,))
        if document:
            db.execute("""DELETE FROM documents WHERE id=? AND NOT EXISTS
                       (SELECT 1 FROM files WHERE document_id=documents.id)""", document)
    if action != "library":
        return
    folder = target if members else target.parent
    metadata = row.get("metadata", {})
    db.execute("INSERT OR IGNORE INTO documents(folder,title,author,year) VALUES(?,?,?,?)",
               (core.store_path(folder), metadata.get("title") or (folder.name if role == "архив" else row["title"]),
                metadata.get("author", ""), metadata.get("year", "")))
    document_id = db.execute("SELECT id FROM documents WHERE folder=?", (core.store_path(folder),)).fetchone()[0]
    entries = [(target / name, source / name, sha, "файл папки") for name, sha in members.items()] if members else [
        (target, source, row["sha"], role)]
    entries += [(path, source, sha, "ocr") for path, sha in new_companions]
    db.executemany("INSERT INTO files VALUES (?,?,?,?,?)", [
        (core.store_path(path), document_id, core.store_path(origin).casefold(), sha, label)
        for path, origin, sha, label in entries])


def apply_decision(token, session, row, action, archive_destination="", automatic=False):
    with connect() as db, core.tempfile.TemporaryDirectory(prefix=".hl-decision-", dir=core.LIBRARY) as work:
        db.execute("BEGIN IMMEDIATE")
        recover_pending(db)
        source, identity, own = find_current(db, token, session, row)
        file_id = identity[0] if identity else uuid.uuid4().hex
        previous = identity[2] if identity else own[0] if own else ""
        if not identity:
            attach_legacy_decisions(db, source, row, file_id)
        target_root = {"library": core.ACTIVE, "trash": core.TRASH, "review": REVIEW}[action]
        ocr = None
        role = ""
        if action == "library" and row.get("archive"):
            target = archive_target(db, token, row, source, archive_destination)
            role = "архив"
        elif source.is_relative_to(target_root):
            target = source
        elif action == "library":
            target, ocr, role = library_target(db, row, source)
        else:
            if action == "trash" and row.get("backup") and not archived_backup_exists(db, row):
                raise ValueError("Не удалось подтвердить наличие сохранённой распакованной копии")
            target = free_target(target_root / row["collection"], source.name)
        target = core.within(target, target_root)
        moves = []
        companions = companions_for(db, file_id, source)
        new_companions = companions
        if target != source:
            moves.append((source, target, False, signature(row)))
            new_companions = []
            for index, (path, checksum) in enumerate(companions):
                suffix = " ocr" if index == 0 else f" ocr {index + 1}"
                destination = free_target(target.parent, target.stem + suffix + path.suffix)
                moves.append((path, destination, False, checksum))
                new_companions.append((destination, checksum))
            if not companions and ocr and core.abbyy_executable() is not None:
                cached = core.cached_ocr(source, row["sha"])
                staged = Path(work) / "ocr.docx"
                shutil.copyfile(cached, staged)
                checksum = core.digest(staged)
                moves.append((staged, ocr, True, checksum))
                new_companions.append((ocr, checksum))

        journal = []
        for before, destination, generated, checksum in moves:
            core.within(destination, target_root)
            if destination.exists() or core.path_length(destination) > core.PATH_BUDGET:
                raise ValueError(f"Имя уже занято или путь слишком длинный: {destination}")
            missing = []
            parent = destination.parent
            while not parent.exists():
                missing.append(core.store_path(parent))
                parent = parent.parent
            journal.append(dict(source=core.store_path(before), target=core.store_path(destination),
                                generated=generated, sha=checksum, created=missing))
        operation = uuid.uuid4().hex
        journal_path = core.within(JOURNAL / (operation + ".json"), core.HL)
        if journal:
            JOURNAL.mkdir(parents=True, exist_ok=True)
            atomic_json(journal_path, journal)
        try:
            for before, after, _, _ in moves:
                after.parent.mkdir(parents=True, exist_ok=True)
                before.rename(after)
            if target != source:
                catalog_move(db, row, source, target, action, role, companions, new_companions)
            db.execute("INSERT INTO tracked_files VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET path=excluded.path,action=excluded.action",
                       (file_id, core.store_path(target), signature(row), action))
            db.execute("DELETE FROM file_companions WHERE file_id=?", (file_id,))
            db.executemany("INSERT INTO file_companions VALUES (?,?,?)",
                           [(file_id, core.store_path(path), checksum) for path, checksum in new_companions])
            db.execute("INSERT OR REPLACE INTO decisions VALUES (?,?,?,?)", (token, row["id"], action, core.store_path(target)))
            db.execute("INSERT OR REPLACE INTO decision_items VALUES (?,?,?)", (token, row["id"], file_id))
            if previous != action or moves or not identity:
                db.execute("INSERT INTO decision_history VALUES (?,?,?,?,?,?,?,?)", (
                    operation, file_id, datetime.now().strftime("%d.%m.%Y %H:%M:%S"), core.store_path(source),
                    core.store_path(target), action, row["detail"] if automatic else "Решение пользователя", int(automatic)))
            db.commit()
        except BaseException:
            if journal:
                undo_moves(journal)
                journal_path.unlink(missing_ok=True)
            raise
        if journal:
            try:
                journal_path.unlink(missing_ok=True)
            except OSError:
                # The committed history is authoritative when the journal is reopened.
                pass


def apply_automatic(token, session):
    for row in sorted(session["rows"], key=lambda item: bool(item.get("archive"))):
        if row["id"] in session["failures"]:
            continue
        action = row.get("automatic", "review")
        try:
            apply_decision(token, session, row, action, automatic=True)
        except (ValueError, OSError, sqlite3.Error, core.subprocess.SubprocessError) as error:
            session["failures"][row["id"]] = str(error)
    save_session(token, session)


def commit(token, row_id, action, archive_destination=""):
    if action not in ACTIONS:
        raise ValueError("Неизвестное действие")
    session = load(token)
    row = next((item for item in session["rows"] if item["id"] == row_id), None)
    if row is None:
        raise ValueError("Позиция не найдена")
    apply_decision(token, session, row, action, archive_destination)
    if session.get("failures", {}).pop(row_id, None) is not None:
        save_session(token, session)
    return screen(token, session["rows"])


def main():
    mode, *args = sys.argv[1:]
    if mode == "prepare":
        output = create_session(Path(args[0]), [Path(args[1])], len(args) > 2 and args[2] == "reprocess")
    elif mode in ("latest", "report"):
        sessions = sorted(SESSIONS.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        if not sessions:
            raise ValueError("Сначала выполните анализ файла или папки")
        token = args[0] if mode == "report" else sessions[0].stem
        output = screen(token, load(token)["rows"])
    elif mode in ("recover", "companions"):
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            recover_pending(db)
            if mode == "companions":
                output = [str(core.load_path(path)) for (path,) in db.execute(
                    "SELECT path FROM file_companions UNION SELECT path FROM files WHERE role='ocr'")]
            else:
                output = {}
    elif mode == "apply":
        output = commit(*args)
    elif mode == "workspace":
        from workspace import dispatch
        output = dispatch(*args)
    else:
        raise ValueError("Неизвестный режим")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
