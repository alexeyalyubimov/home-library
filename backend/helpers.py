"""Entry point for the packaged Python document helpers."""
from pathlib import Path
import runpy
import sys

sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')

scripts = {"extract-pdf.py", "extract-rtf.py", "review.py"}
if len(sys.argv) < 2 or sys.argv[1] not in scripts:
    raise SystemExit("Неизвестный обработчик документа.")
name = sys.argv.pop(1)
runpy.run_path(str(Path(__file__).resolve().parent / name), run_name="__main__")
