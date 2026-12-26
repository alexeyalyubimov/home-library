from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

import layout as core

NAME_TAG = re.compile(r"(?:\s+-)?\s+(?:копия|черновик|фрагмент|версия|ocr)(?:\s+\d+)?$", re.I)
WORD = re.compile(r"[^\W_]+", re.UNICODE)
MATCH_MIN = 45


def clean_base(name):
    return NAME_TAG.sub("", Path(name).stem).strip()


def snapshot_path(checksum):
    if not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("Недействительный идентификатор текста")
    return core.within(core.HL / "work" / "texts" / (checksum + ".txt"), core.HL)


def read_text(path, checksum):
    snapshot = snapshot_path(checksum)
    if snapshot.is_file():
        return snapshot.read_text(encoding="utf-8-sig")
    if path.suffix.casefold() in {".docx", ".docm", ".dotx", ".dotm"}:
        try:
            with ZipFile(path) as package:
                entry = package.getinfo("word/document.xml")
                if entry.file_size > 12000000:
                    return ""
                node = ElementTree.fromstring(package.read(entry))
            base = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            return "\n".join("".join(child.text or "" for child in paragraph.iter(base + "t"))
                             for paragraph in node.iter(base + "p"))
        except (OSError, KeyError, ValueError, BadZipFile, ElementTree.ParseError):
            return ""
    if path.suffix.casefold() in {".txt", ".md", ".csv", ".log"} and path.stat().st_size <= 12000000:
        try:
            return path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return path.read_text(encoding="cp1251", errors="replace")
    return ""


def fingerprint(path, checksum):
    text = read_text(path, checksum)
    if not text:
        return None
    words = WORD.findall(text.casefold().replace("ё", "е"))
    normalized = " ".join(words)
    whole = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    marks = set()
    for index in range(len(words) - 4):
        token = " ".join(words[index:index + 5]).encode("utf-8")
        value = int.from_bytes(hashlib.blake2b(token, digest_size=8).digest(), "big")
        if value % 2 == 0:
            marks.add(value)
    return whole, len(words), sorted(marks)


def inventory(db):
    db.execute("""CREATE TABLE IF NOT EXISTS match_index (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, modified INTEGER NOT NULL,
        sha TEXT NOT NULL, fingerprint TEXT, cached_text INTEGER NOT NULL
    )""")
    cached = dict((p, (size, modified, sha, fp, has_text)) for p, size, modified, sha, fp, has_text in
                  db.execute("SELECT path,size,modified,sha,fingerprint,cached_text FROM match_index"))
    metadata = dict((p.casefold(), (title, author, year, role)) for p, title, author, year, role in db.execute(
        "SELECT path,title,author,year,role FROM files JOIN documents ON documents.id = files.document_id"))
    found = []
    if not core.ACTIVE.is_dir():
        return found
    for folder, directories, names in core.os.walk(core.ACTIVE):
        directories[:] = [name for name in directories if not (Path(folder) / name).is_junction() and not (Path(folder) / name).is_symlink()]
        for name in sorted(names):
            path = Path(folder) / name
            try:
                core.within(path, core.ACTIVE)
                if path.suffix.casefold() in core.ARCHIVES:
                    continue
                key = core.store_path(path)
                known = metadata.get(key.casefold())
                if (known and known[3] == "ocr") or re.search(r"\socr(?:\s+\d+)?$", path.stem, re.I):
                    continue
                stat = path.stat()
                entry = cached.get(key)
                if entry and entry[:2] == (stat.st_size, stat.st_mtime_ns):
                    checksum = entry[2]
                else:
                    checksum = core.digest(path)
                has_text = snapshot_path(checksum).is_file()
                if entry and entry[:3] == (stat.st_size, stat.st_mtime_ns, checksum) and bool(entry[4]) == has_text:
                    signature = json.loads(entry[3]) if entry[3] else None
                else:
                    signature = fingerprint(path, checksum)
                    db.execute("INSERT OR REPLACE INTO match_index VALUES(?,?,?,?,?,?)",
                               (key, stat.st_size, stat.st_mtime_ns, checksum, json.dumps(signature) if signature else None, has_text))
                base = clean_base(name)
                common = clean_base(path.parent.name + ".keep")
                # A legacy '... копия 1' directory points to its canonical sibling if present.
                canonical = path.parent
                if canonical.name != common and (canonical.parent / common).is_dir():
                    canonical = canonical.parent / common
                title, author, year = (known or ("", "", "", ""))[:3]
                if not author:
                    match = re.fullmatch(r"(.+?) - (.+) \((\d{4})\)", base)
                    if match:
                        author, title, year = match.groups()
                found.append(dict(path=str(path), folder=str(canonical), base=base, sha=checksum,
                                  fingerprint=signature, title=title or base, author=author, year=year,
                                  primary=base == path.stem))
            except (OSError, ValueError, UnicodeError):
                continue
    return found


def select_match(path, checksum, status, candidates):
    exact = [item for item in candidates if item["sha"] == checksum]
    if exact:
        exact.sort(key=lambda item: (not item["primary"], item["path"].casefold()))
        return exact[0], "копия", False

    signature = fingerprint(path, checksum)
    if not signature:
        return None, "", False
    current_hash, current_words, current = signature
    current = set(current)
    ranked = {}
    for item in candidates:
        target = item["fingerprint"]
        if not target:
            continue
        target_hash, target_words, target_marks = target
        if current_hash == target_hash and min(current_words, target_words) >= 20:
            score, role = 1.0, "копия"
        else:
            if min(len(current), len(target_marks)) < MATCH_MIN:
                continue
            overlap = len(current.intersection(target_marks))
            new_coverage = overlap / len(current)
            old_coverage = overlap / len(target_marks)
            if new_coverage >= 0.88 and current_words <= target_words * 0.78:
                score, role = 0.65 + 0.29 * new_coverage, "фрагмент"
            elif min(new_coverage, old_coverage) >= 0.68:
                score = min(new_coverage, old_coverage)
                role = "черновик" if status.casefold() == "черновик" else "версия"
            else:
                continue
        key = (item["folder"].casefold(), item["base"].casefold())
        previous = ranked.get(key)
        if previous is None or score > previous[0] or (score == previous[0] and item["primary"]):
            ranked[key] = (score, role, item)
    ordered = sorted(ranked.values(), key=lambda value: value[0], reverse=True)
    if not ordered:
        return None, "", False
    if len(ordered) > 1 and ordered[0][0] - ordered[1][0] < 0.07:
        return None, "", True
    _, role, item = ordered[0]
    return item, role, False


def enrich(row, candidates):
    if not row.get("sha") or row.get("backup") or Path(row["source"]).suffix.lower() in core.ARCHIVES:
        return
    match, role, ambiguous = select_match(Path(row["source"]), row["sha"],
                                          row.get("metadata", {}).get("status", ""), candidates)
    if ambiguous:
        row["category"] = "review"
        row.pop("automatic", None)
        row["detail"] = "Текст похож на несколько работ. Связь требует ручной проверки."
        return
    if not match:
        return
    row["link"] = {key: match[key] for key in ("path", "folder", "base", "sha")}
    row["link"]["role"] = role
    row["category"] = "library"
    if row["sha"] == match["sha"]:
        row["automatic"] = "library"
    else:
        row.pop("automatic", None)
    row["base"] = match["base"]
    row["title"] = match["title"]
    metadata = row.setdefault("metadata", {})
    for field in ("title", "author", "year"):
        if match[field] and (field != "author" or not metadata.get("author")):
            metadata[field] = match[field]
    row["detail"] = ("Точная копия по байтам." if row["sha"] == match["sha"] else
                     "Найден связанный текст: " + role + ".") + \
                    " Файл предлагается сохранить в существующей папке «" + Path(match["folder"]).name + "»."
