"""Exercise the portable workspace and decision workflow on disposable files."""
import hashlib
import json
import os
from pathlib import Path
import shutil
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
    file = root / "Отчёты" / name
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
    novel.write_text("Первая книга о домашней библиотеке.", encoding="utf-8")
    shutil.copyfile(novel, duplicate)
    empty.touch()
    uncertain.write_text("Документ без карточки.", encoding="utf-8")
    with ZipFile(archive, "w") as package:
        package.write(novel, "files/книга.txt")
    files = {novel: BOOK, duplicate: BOOK, empty: "", uncertain: "", archive: ""}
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
    }, ensure_ascii=False), encoding="utf-8")
    first = review(root, True, "prepare", inbox, initial)
    items = {item["name"]: item for item in first["items"]}
    assert items[novel.name]["action"] == items[duplicate.name]["action"] == items[archive.name]["action"] == "library"
    assert items[empty.name]["action"] == "trash" and items[uncertain.name]["action"] == "review"
    directory = root / "Действующая библиотека" / "Иванов И.И" / "Книга 1"
    assert (directory / archive.name).is_file()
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
    print("PASS: workspace, archive placement, automatic sorting, revision, reprocessing, relocation and migration")
