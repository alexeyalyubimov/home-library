"""Exercise the job controls and incremental sorting with a disposable local model server."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
engine = Path(sys.argv[1]).resolve()

class Ollama(BaseHTTPRequestHandler):
    def reply(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply({"models": [{"name": "fixture"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = request["messages"][-1]["content"]
        if "second.txt" in text or "Другой текст второй книги" in text:
            command.write_text("stop", encoding="utf-8")
        answer = json.dumps(dict(title="Тестовая книга", author="Иванов И.И.", year="2020", type="книга",
                                 topics="тест", status="полный", reason="Текст проверен"))
        self.reply({"message": {"content": answer}, "prompt_eval_count": 12, "eval_count": 4, "eval_duration": 200000000})

    def log_message(self, *_):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory(prefix="hl-job-", dir=os.environ.get("HL_TEST_TEMP")) as folder:
        root = Path(folder).resolve()
        data = root / "Данные HL"
        inbox = root / "К обработке"
        child = inbox / "Z - первая"
        remaining = inbox / "A - вторая" / "second.txt"
        remaining.parent.mkdir(parents=True)
        child.mkdir(parents=True)
        (child / "first.txt").write_text("Первый тестовый документ.", encoding="utf-8")
        remaining.write_text("Другой текст второй книги.", encoding="utf-8")
        job = uuid.uuid4().hex
        command = data / "work" / "controls" / (job + ".txt")
        command.parent.mkdir(parents=True)
        command.write_text("pause", encoding="utf-8")
        instruction = "Определи вид документа, заголовок, авторов, год, темы и статус полноты (полный, черновик, фрагмент, неясно). Укажи основания, а неизвестные сведения пометь как неизвестные."
        env = dict(os.environ, HL_LIBRARY=str(root), HL_DATA=str(data), HL_WORKSPACE="1", HL_ABBYY="0",
                   OLLAMA_HOST=f"127.0.0.1:{server.server_port}")
        with subprocess.Popen([engine], encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) as process:
            process.stdin.write(json.dumps(dict(operation="run", path=str(inbox), instruction=instruction,
                                                model="fixture", job=job)) + "\n")
            process.stdin.close()
            events = []
            for line in process.stdout:
                event = json.loads(line)
                events.append(event)
                if event == {"kind": "job-state", "value": "paused"}:
                    command.write_text("resume", encoding="utf-8")
                if event["kind"] == "task-progress" and event["value"]["done"] == 1:
                    assert not child.exists() and remaining.exists(), event
                    assert list((root / "Действующая библиотека").rglob("*.txt")), event
                    command.write_text("stop", encoding="utf-8")
            code = process.wait(15)
            assert code == 0, (code, events, process.stderr.read())
            assert {"kind": "job-state", "value": "paused"} in events, events
            assert {"kind": "job-state", "value": "stopped"} in events, events
            assert not any(e["kind"] == "error" for e in events), events
            history = json.loads(next((data / "work" / "task-history").glob("*.json")).read_text(encoding="utf-8"))
            assert history["done"] == 1 and history["left"] == 1 and history["inputTokens"] > 0, history
            assert history["books"]["count"] == 1 and history["state"] == "stopped", history
    with tempfile.TemporaryDirectory(prefix="hl-archive-job-", dir=os.environ.get("HL_TEST_TEMP")) as folder:
        root = Path(folder).resolve()
        inbox = root / "К обработке"
        inbox.mkdir()
        document = inbox / "document.txt"
        document.write_text("Документ для сравнения с архивом.", encoding="utf-8")
        with zipfile.ZipFile(inbox / "book.zip", "w") as archive:
            archive.write(document, "files/document.txt")
        env.update(HL_LIBRARY=str(root), HL_DATA=str(root / "Данные HL"))
        request = dict(operation="run", path=str(inbox), instruction=instruction, model="fixture",
                       job=uuid.uuid4().hex)
        result = subprocess.run([engine], encoding="utf-8", input=json.dumps(request), capture_output=True,
                                env=env, timeout=40)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        assert result.returncode == 0 and not any(event["kind"] == "error" for event in events), events
        copies = list((root / "Действующая библиотека").rglob("*.txt"))
        assert len(copies) == 1 and (copies[0].parent / "book.zip").is_file() and not list(inbox.iterdir())
        assert not (root / "Данные HL" / "work" / "controls").exists()
    print("PASS: live pause, immediate move and empty-directory cleanup, stop, recorded statistics, and normal completion with an archive")
finally:
    server.shutdown()
    server.server_close()
