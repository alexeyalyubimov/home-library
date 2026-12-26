"""Exercise the portable workspace and decision workflow on disposable files."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from zipfile import ZipFile


BACKEND = Path(__file__).resolve().parents[1] / "backend"
BOOK = "Название: Книга 1\nАвтор: Иванов И.И.\nВид: книга\nГод: 2025\nСтатус: полный\n"


def review(root, portable, *args):
    helper = os.environ.get("HL_TEST_HELPER")
    command = [helper, "review.py"] if helper else [sys.executable, "-B", "-X", "utf8", str(BACKEND / "review.py")]
    data = root / "Данные HL" if portable else root.parent / "hl"
    env = dict(os.environ, HL_LIBRARY=str(root), HL_DATA=str(data), HL_WORKSPACE=str(int(portable)),
               HL_ABBYY="0", HL_PREVIOUS_DATA=str(root.parent / "hl"))
    result = subprocess.run([*command, *map(str, args)], capture_output=True, encoding="utf-8", env=env)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def report(root, name, files):
    file = root / "Отчёт" / name
    inputs = {path.relative_to(root).as_posix(): checksum(path) for path in files}
    file.write_text("".join(f"=== {path.relative_to(root).as_posix()} ===\n{card}\n" for path, card in files.items()),
                    encoding="utf-8")
    file.with_name(name + ".files.json").write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
    return file


def run(sandbox):
    root = sandbox / "Рабочая библиотека"
    root.mkdir()
    # On Windows another process can keep the selected directory open as its cwd.
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          cwd=root, stdin=subprocess.PIPE) as holder:
        try:
            result = review(root, True, "workspace", "attach", "", "", "{}")
        finally:
            holder.stdin.close()
    assert Path(result["inbox"]).is_dir()
    assert (root / "Данные HL" / "catalog.sqlite3").is_file()
    assert review(root, True, "workspace", "attach", "", "", "{}")["root"] == str(root)
    unrelated = sandbox / "Папка с документами"
    unrelated.mkdir()
    existing = unrelated / "исходный.txt"
    existing.write_text("Исходный документ", encoding="utf-8")
    try:
        review(unrelated, True, "workspace", "attach", "", "", "{}")
    except AssertionError as error:
        assert "К обработке" in str(error)
    else:
        raise AssertionError("An unrelated nonempty directory was accepted as an HL workspace")
    assert list(unrelated.iterdir()) == [existing]
    inbox = root / "К обработке"
    novel = inbox / "книга.txt"
    duplicate = inbox / "тот же текст.txt"
    empty = inbox / "пустой.txt"
    uncertain = inbox / "сомнительный.txt"
    archive = inbox / "книги.zip"
    nested = inbox / "Книги" / "Озеров"
    nested.mkdir(parents=True)
    (inbox / "Пустая" / "Вложенная").mkdir(parents=True)
    ozerov = nested / "Ozerov polniy txt.rtf"
    ozerov.write_bytes(b"{\\rtf1 Ozerov test document}")
    ozerov_card = ("Название: Беседы с родителями незрячих детей\nАвтор: Озеров Вячеслав Дмитриевич\n"
                   "Вид: не указано\nГод: не указано\nСтатус: неясно\nОснование: Нет признаков окончания.\n")
    ozerov_archive = inbox / "Ozerov 472.rar"
    ozerov_archive.write_bytes(b"synthetic RAR container manifest fixture")
    novel.write_text("Первая книга о домашней библиотеке.", encoding="utf-8")
    shutil.copyfile(novel, duplicate)
    empty.touch()
    uncertain.write_text("Документ без карточки.", encoding="utf-8")
    with ZipFile(archive, "w") as package:
        package.write(novel, "files/книга.txt")
    files = {novel: BOOK, duplicate: BOOK, empty: "", uncertain: "", archive: "",
             ozerov: ozerov_card, ozerov_archive: ""}
    seven_zip = os.environ.get("HL_7ZIP")
    if seven_zip:
        packed = inbox / "книги.7z"
        subprocess.run([seven_zip, "a", "-t7z", str(packed), str(novel)],
                       capture_output=True, check=True)
        files[packed] = ""
    initial = report(root, "first.txt", files)
    initial.with_name(initial.name + ".members.json").write_text(json.dumps({
        archive.relative_to(root).as_posix(): {
            "sha": checksum(archive), "members": {"files/книга.txt": checksum(novel)}, "unreadable": 0,
        },
        ozerov_archive.relative_to(root).as_posix(): {
            "sha": checksum(ozerov_archive), "members": {ozerov.name: checksum(ozerov)}, "unreadable": 0,
        },
    }, ensure_ascii=False), encoding="utf-8")
    fixture = report(root, "historical-conflict.txt", {
        ozerov_archive: "Файл в архиве: document.rtf\n" + ozerov_card.replace("неясно", "фрагмент"),
        ozerov: ozerov_card.replace("неясно", "полный"),
    })
    fixture.with_name(fixture.name + ".members.json").write_text(json.dumps({
        ozerov_archive.relative_to(root).as_posix(): {
            "sha": checksum(ozerov_archive), "members": {"document.rtf": checksum(ozerov)}, "unreadable": 0,
        },
    }), encoding="utf-8")
    conflict = review(root, True, "historical-conflicts")[checksum(ozerov)]
    assert set(conflict["status"]) == {"полный", "фрагмент"}
    assert conflict["title"] == ["Беседы с родителями незрячих детей"]

    first = review(root, True, "prepare", inbox, initial)
    items = {item["name"]: item for item in first["items"]}
    assert items[novel.name]["action"] == items[duplicate.name]["action"] == items[archive.name]["action"] == "library"
    assert items[empty.name]["action"] == "trash" and items[uncertain.name]["action"] == "review"
    directory = root / "Действующая библиотека" / "Иванов И.И" / "Книга 1"
    assert (directory / archive.name).is_file()
    assert items[ozerov.name]["action"] == items[ozerov_archive.name]["action"] == "library"
    assert "Полнота документа не установлена" in items[ozerov.name]["detail"]
    ozerov_path = root / items[ozerov.name]["location"]
    assert "Озеров В.Д" in ozerov_path.parts
    assert ozerov_path.parent == (root / items[ozerov_archive.name]["location"]).parent
    assert inbox.is_dir() and not nested.parent.exists() and not (inbox / "Пустая").exists()
    if seven_zip:
        assert items[packed.name]["action"] == "library"
        assert (directory / packed.name).is_file()
    assert any("копия 1" in path.name for path in directory.iterdir())
    changed = review(root, True, "apply", first["session"], items[novel.name]["id"], "trash", "")
    item = next(item for item in changed["items"] if item["id"] == items[novel.name]["id"])
    assert item["action"] == "trash" and len(item["history"]) == 2
    target = root / item["location"]
    recovered = report(root, "again.txt", {target: BOOK})
    result = review(root, True, "prepare", root, recovered, "reprocess")
    assert result["items"][0]["action"] == "library"
    older = review(root, True, "report", first["session"])
    item = next(item for item in older["items"] if item["id"] == items[novel.name]["id"])
    assert item["action"] == "library" and len(item["history"]) == 3
    restored = sandbox / "Восстановленная библиотека"
    root.rename(restored)
    if "HL_TEST_ALIAS" in os.environ:
        restored = Path(os.environ["HL_TEST_ALIAS"]) / restored.relative_to(Path(os.environ["HL_TEST_TEMP"]))
    assert review(restored, True, "workspace", "open", "", "", "{}")["root"] == str(restored)
    assert (restored / item["location"]).is_file()
    assert review(restored, True, "report", first["session"])["items"]

    joint = restored / "К обработке" / "Соавторы.txt"
    joint.write_text("Совместная книга трёх авторов.", encoding="utf-8")
    joint_card = BOOK.replace("Книга 1", "Совместная книга").replace(
        "Иванов И.И.", "И. И. Иванов, Петров, П.П.; Сидоров Сергей Сергеевич")
    joint_report = report(restored, "authors.txt", {joint: joint_card})
    joint_state = review(restored, True, "prepare", restored / "К обработке", joint_report)
    joint_item = joint_state["items"][0]
    cards = [card for card in review(restored, True, "catalog") if card["title"] == "Совместная книга"]
    assert {card["author"] for card in cards} == {"Иванов И.И.", "Петров П.П.", "Сидоров С.С."}
    assert {card["path"] for card in cards} == {joint_item["location"]}
    assert all(Path(review(restored, True, "catalog-path", card["path"])).is_file() for card in cards)
    moved = review(restored, True, "apply", joint_state["session"], joint_item["id"], "review", "")
    assert not any(card["title"] == "Совместная книга" for card in review(restored, True, "catalog"))
    pending = restored / moved["items"][0]["location"]
    occupied = restored / joint_item["location"]
    occupied.write_text("Другой файл занимает прежний адрес.", encoding="utf-8")
    moved_report = report(restored, "authors-again.txt", {pending: joint_card})
    moved_again = review(restored, True, "prepare", restored, moved_report, "reprocess")
    cards = [card for card in review(restored, True, "catalog") if card["title"] == "Совместная книга"]
    new_path = moved_again["items"][0]["location"]
    assert new_path != joint_item["location"]
    assert len(cards) == 3 and {card["path"] for card in cards} == {new_path}

    compiler = restored / "К обработке" / "Составитель.txt"
    compiler.write_text("Отдельное пособие составителя.", encoding="utf-8")
    compiler_card = BOOK.replace("Книга 1", "Другое пособие").replace(
        "Иванов И.И.", "Г. С. Елфимова (составитель, переводчик)").replace("Вид: книга", "Вид: учебная программа")
    result = review(restored, True, "prepare", compiler, report(restored, "compiler.txt", {compiler: compiler_card}))
    cards = [card for card in review(restored, True, "catalog") if card["title"] == "Другое пособие"]
    assert {card["author"] for card in cards} == {"Елфимова Г.С."}
    assert len(cards) == 1 and set(cards[0]["role"].split(", ")) == {"составитель", "переводчик"}
    assert "Елфимова Г.С" in Path(result["items"][0]["location"]).parts

    legacy = restored / "К обработке" / "Старый каталог.txt"
    legacy.write_text("Третья книга для переноса старого каталога.", encoding="utf-8")
    legacy_card = BOOK.replace("Книга 1", "Третья книга").replace("Вид: книга", "Вид: статья").replace(
        "Иванов И.И.", "Смирнов Александр")
    legacy_input = report(restored, "legacy-layout.txt", {legacy: legacy_card})
    state = review(restored, True, "prepare", legacy, legacy_input)
    old_location = restored / state["items"][0]["location"]
    plan = review(restored, True, "reclassify-preview")
    row = next(row for row in plan["rows"] if row["source"] == old_location.parent.relative_to(restored).as_posix())
    assert row["sha"] and old_location.is_file()
    new_location = restored / row["target"] / old_location.name
    assert not new_location.exists()
    assert review(restored, True, "reclassify-apply", plan["token"])["moved"] >= 1
    assert review(restored, True, "reclassify-apply", plan["token"])["moved"] >= 1
    assert new_location.is_file() and not old_location.exists()
    assert review(restored, True, "report", state["session"])["items"][0]["location"] == new_location.relative_to(restored).as_posix()
    assert any(card["path"] == new_location.relative_to(restored).as_posix()
               for card in review(restored, True, "catalog"))

    merged = sandbox / "Объединение"
    merged.mkdir()
    review(merged, True, "workspace", "attach", "", "", "{}")
    active = merged / "Действующая библиотека"
    first_edition = active / "Старый автор" / "Первая версия"
    second_edition = active / "И. И. Иванов" / "Вторая версия"
    first_edition.mkdir(parents=True)
    second_edition.mkdir(parents=True)
    first_book = first_edition / "Книга.txt"
    second_book = second_edition / "Книга.txt"
    first_book.write_text("Первое издание книги", encoding="utf-8")
    second_book.write_text("Второе издание книги", encoding="utf-8")
    existing_copy = first_edition / "Книга копия 1.txt"
    shutil.copyfile(first_book, existing_copy)
    (second_edition / "Книга ocr.docx").write_bytes(b"OCR companion")
    outside = active / "Старая папка"
    outside.mkdir()
    duplicate = outside / "Незарегистрированная копия.txt"
    shutil.copyfile(first_book, duplicate)
    from_report = outside / "Из отчёта.txt"
    from_report.write_text("Новое произведение из отчёта", encoding="utf-8")
    unknown = outside / "Без сведений.txt"
    unknown.write_text("Неопределённый материал", encoding="utf-8")
    report(merged, "known.txt", {from_report: BOOK.replace("Книга 1", "Другая книга")})
    with closing(sqlite3.connect(merged / "Данные HL" / "catalog.sqlite3")) as db, db:
        for index, file in enumerate((first_book, second_book), 1):
            db.execute("INSERT INTO documents VALUES (?,?,?,?,?)",
                       (index, file.parent.relative_to(merged).as_posix(), "Книга 1", "Иванов И.И.", str(2005 + index)))
            path = file.relative_to(merged).as_posix()
            db.execute("INSERT INTO files VALUES (?,?,?,?,?)", (path, index, path, checksum(file), "оригинал"))
        stored = existing_copy.relative_to(merged).as_posix()
        db.execute("INSERT INTO files VALUES (?,?,?,?,?)", (stored, 1, stored, checksum(existing_copy), "копия"))
        ocr = second_edition / "Книга ocr.docx"
        db.execute("INSERT INTO files VALUES (?,?,?,?,?)",
                   (ocr.relative_to(merged).as_posix(), 2, second_book.relative_to(merged).as_posix(), checksum(ocr), "ocr"))
    plan = review(merged, True, "reclassify-preview")
    assert len([row for row in plan["rows"] if "sha" in row]) == 4, plan
    assert len([row for row in plan["rows"] if "reason" in row]) == 1, plan
    assert review(merged, True, "reclassify-apply", plan["token"]) == {"moved": 4, "pending": 1}
    assert review(merged, True, "reclassify-apply", plan["token"]) == {"moved": 4, "pending": 1}
    destination = active / "Иванов И.И" / "Книга 1"
    assert (destination / "Издание 2006" / "Книга копия 1.txt").is_file()
    assert (destination / "Издание 2006" / "Книга копия 2.txt").is_file()
    assert (destination / "Издание 2007" / "Книга ocr.docx").is_file()
    assert (active / "Иванов И.И" / "Другая книга" / from_report.name).is_file()
    assert unknown.is_file()
    assert len(review(merged, True, "catalog")) == 5
    assert len(review(merged, True, "reclassify-preview")["rows"]) == 1

    previous = sandbox / "Library"
    previous.mkdir()
    old_file = previous / "старый.txt"
    old_file.write_text("Старая карточка.", encoding="utf-8")
    old_report = sandbox / "hl" / "reports" / "old.txt"
    old_report.parent.mkdir(parents=True)
    old_report.write_text(f"=== {old_file} ===\n{BOOK}", encoding="utf-8")
    old_state = review(previous, False, "prepare", old_file, old_report)
    review(previous, False, "apply", old_state["session"], old_state["items"][0]["id"], "library", "")
    migrated = sandbox / "Перенос"
    migrated.mkdir()
    review(migrated, True, "workspace", "migrate", previous, old_report.parent.parent, "{}")
    old_result = review(migrated, True, "report", old_state["session"])["items"][0]
    assert old_result["action"] == "library" and (migrated / old_result["location"]).is_file()
    assert (previous / "Действующая библиотека").is_dir()


if __name__ == "__main__":
    directory_root = Path(os.environ["HL_TEST_TEMP"]) if "HL_TEST_TEMP" in os.environ else None
    with tempfile.TemporaryDirectory(prefix="hl-release-", dir=directory_root) as directory:
        run(Path(directory).resolve())
    print("PASS: workspace, archive placement, automatic sorting, revision, reprocessing, relocation, migration, historical conflicts and library reclassification")
