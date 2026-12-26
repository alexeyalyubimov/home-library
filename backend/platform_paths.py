from pathlib import Path
import os

DATA = Path(os.environ["HL_DATA"])
LIBRARY = Path(os.environ["HL_LIBRARY"])
WORKSPACE = os.environ.get("HL_WORKSPACE") == "1"
INBOX = LIBRARY / "К обработке" if WORKSPACE else LIBRARY
REPORTS = LIBRARY / "Отчёт" if WORKSPACE else DATA / "reports"
NO_WINDOW = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)


def abbyy_executable():
    if os.name != "nt" or os.environ.get("HL_ABBYY") != "1":
        return None
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(variable)
        if root:
            path = Path(root) / "ABBYY FineReader 16" / "FineReaderOCR.exe"
            if path.is_file():
                return path
    return None

LEGACY_REPORTS = LIBRARY / "Отчёты" if WORKSPACE else REPORTS
