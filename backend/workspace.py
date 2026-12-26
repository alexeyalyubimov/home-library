"""Initialize and migrate portable Home Library workspaces."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

import layout as core
from review import DATABASE, SESSIONS, REVIEW, connect, map_session_paths


ROOT = core.LIBRARY
MARKER = core.HL / "workspace.json"
PREFERENCES = core.HL / "preferences.json"
DIRECTORIES = (core.INBOX, core.ACTIVE, REVIEW, core.TRASH, core.REPORTS, core.HL)
LEGACY_SECTIONS = {
    "действующая библиотека": core.ACTIVE,
    "на ручную проверку": REVIEW,
    "ручная проверка": REVIEW,
    "к удалению": core.TRASH,
    "корзина": core.TRASH,
    "к обработке": core.INBOX,
}


def preferences(value):
    return {key: value[key] for key, kind in (("sounds", bool), ("abbyy", bool), ("model", str))
            if isinstance(value.get(key), kind)}


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def open_workspace():
    for folder in DIRECTORIES:
        if folder == core.REPORTS and core.within(core.LEGACY_REPORTS, ROOT).is_dir():
            continue
        if not core.within(folder, ROOT).is_dir():
            raise ValueError(f"В рабочей папке отсутствует раздел «{folder.name}».")
    if not core.within(MARKER, ROOT).is_file() or not core.within(DATABASE, ROOT).is_file():
        raise ValueError("Рабочая папка HL не найдена: отсутствует описание папки или каталог SQLite.")
    if json.loads(MARKER.read_bytes()).get("version") != 1:
        raise ValueError("Эта версия HL не поддерживает формат выбранной рабочей папки.")
    with closing(sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True)) as db:
        for table in ("documents", "files", "decisions", "analysis_reports"):
            db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
    configuration = core.within(PREFERENCES, ROOT)
    return {"root": str(ROOT), "inbox": str(core.INBOX), "reports": str(core.REPORTS),
            "preferences": preferences(json.loads(configuration.read_bytes())) if configuration.is_file() else {}}


def copy_entry(source, target, root, excluded=()):
    core.within(source, root)
    if source in excluded:
        return
    if source.is_dir():
        target.mkdir(exist_ok=True)
        for child in source.iterdir():
            copy_entry(child, target / child.name, root, excluded)
    elif source.is_file():
        if target.exists():
            raise ValueError(f"При переносе совпали имена файлов: {target.name}.")
        shutil.copy2(source, target)
    else:
        raise ValueError(f"Неподдерживаемый тип файла: {source}")


def migrate(stage, library, data):
    def staged(path):
        return stage / path.relative_to(ROOT)

    def relative(path):
        parts = Path(os.path.abspath(path)).relative_to(library).parts
        if parts and parts[0].casefold() in LEGACY_SECTIONS:
            destination = LEGACY_SECTIONS[parts[0].casefold()].joinpath(*parts[1:])
        else:
            destination = core.INBOX.joinpath(*parts)
        return core.store_path(destination)

    def relative_report(path):
        return core.store_path(core.REPORTS / Path(path).relative_to(data / "reports"))

    for child in library.iterdir():
        copy_entry(child, stage / relative(child), library)

    old_db = data / "data" / "catalog.sqlite3"
    excluded = tuple(old_db.with_name(old_db.name + suffix) for suffix in ("", "-shm", "-wal", "-journal"))
    if data.is_dir():
        for child in data.iterdir():
            target = staged(core.REPORTS) if child.name.casefold() == "reports" else staged(core.HL) / child.name
            copy_entry(child, target, data, excluded)

    if old_db.is_file():
        core.within(old_db, data)
        with closing(sqlite3.connect(old_db.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(staged(DATABASE))) as target:
            source.backup(target)

    with closing(connect(staged(DATABASE))) as db, db:
        fields = {"documents": ("folder",), "files": ("path", "source"),
                  "decisions": ("target",), "match_index": ("path",),
                  "tracked_files": ("path",), "file_companions": ("path",), "author_cards": ("path",),
                  "decision_history": ("previous", "target")}
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table, columns in fields.items():
            if table not in tables:
                continue
            values = db.execute(f"SELECT rowid, {', '.join(columns)} FROM {table}").fetchall()
            if table == "files":
                for _, path, _ in values:
                    if Path(path).is_file() and not (stage / relative(path)).is_file():
                        raise ValueError(f"Файл из каталога отсутствует в перенесённой библиотеке: {path}")
            updates = ((*(relative(value) for value in row[1:]), row[0]) for row in values)
            assignments = ", ".join(f"{column} = ?" for column in columns)
            db.executemany(f"UPDATE {table} SET {assignments} WHERE rowid = ?", updates)

    for path in staged(SESSIONS).glob("*.json"):
        if re.fullmatch(r"[a-f0-9]{32}", path.stem):
            timestamps = path.stat()
            write_json(path, map_session_paths(json.loads(path.read_bytes()), relative, relative_report))
            os.utime(path, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))

    def remap_report_path(match):
        try:
            return match[1] + relative(match[2]) + (match[3] or "")
        except ValueError:
            return match[0]

    with closing(connect(staged(DATABASE))) as db, db:
        for path in staged(core.REPORTS).rglob("*.txt"):
            try:
                report = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                continue
            updated = re.sub(r"^(=== |Точная копия: |Папка: )(.+?)( ===)?$", remap_report_path, report, flags=re.MULTILINE)
            if updated != report:
                timestamps = path.stat()
                path.write_text(updated, encoding="utf-8-sig")
                os.utime(path, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
            db.execute("INSERT OR REPLACE INTO analysis_reports VALUES (?, ?)", (path.relative_to(stage).as_posix(), updated))


def initialize(action, previous_library, previous_data, initial_preferences):
    core.within(ROOT, ROOT)
    if not ROOT.is_dir() or any(ROOT.iterdir()):
        raise ValueError("Для создания или переноса выберите пустую папку. Готовую библиотеку можно подключить.")
    if action == "migrate":
        library, data = Path(previous_library), Path(previous_data)
        if not library.is_absolute() or not library.is_dir() or not data.is_absolute():
            raise ValueError("Папка библиотеки версии 1.0.0 недоступна.")
        for source in (library, data):
            core.within(source, source)
            if ROOT.is_relative_to(source) or source.is_relative_to(ROOT):
                raise ValueError("Выберите отдельную рабочую папку за пределами исходных папок.")

    # Keep the selected directory in place: Explorer can hold it open on Windows.
    with tempfile.TemporaryDirectory(prefix=".hl-init-", dir=ROOT) as temp:
        stage = Path(temp) / "workspace"
        for folder in DIRECTORIES:
            (stage / folder.relative_to(ROOT)).mkdir(parents=True)
        if action == "migrate":
            migrate(stage, library, data)
        else:
            with closing(connect(stage / DATABASE.relative_to(ROOT))):
                pass
        write_json(stage / MARKER.relative_to(ROOT), {"version": 1})
        write_json(stage / PREFERENCES.relative_to(ROOT), initial_preferences)
        if any(path != Path(temp) for path in ROOT.iterdir()):
            raise ValueError("Содержимое выбранной папки изменилось. Выберите пустую папку.")
        published = []
        try:
            # Publish the data directory and its workspace marker last.
            for folder in DIRECTORIES:
                prepared = stage / folder.name
                prepared.rename(folder)
                published.append((folder, prepared))
        except BaseException:
            for folder, prepared in reversed(published):
                folder.rename(prepared)
            raise
    return open_workspace()


def dispatch(action, previous_library, previous_data, value):
    if not core.WORKSPACE:
        raise ValueError("Команда доступна только для рабочей папки HL.")
    if action == "open":
        return open_workspace()
    if action == "attach":
        core.within(ROOT, ROOT)
        if ROOT.is_dir() and not any(ROOT.iterdir()):
            return initialize("create", "", "", preferences(json.loads(value)))
        return open_workspace()
    if action in ("create", "migrate"):
        return initialize(action, previous_library, previous_data, preferences(json.loads(value)))
    if action == "preferences":
        core.within(PREFERENCES, ROOT)
        write_json(PREFERENCES, preferences(json.loads(value)))
        return {}
    raise ValueError("Неизвестная команда рабочей папки.")
