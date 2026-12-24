from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from platform_paths import DATA

sys.path.insert(0, str(DATA / "runtime" / "packages"))
from striprtf.striprtf import rtf_to_text

source, work = map(Path, sys.argv[1:])
(work / "text.txt").write_text(rtf_to_text(source.read_bytes().decode("latin-1")), encoding="utf-8")
