"""scripts/pdf_batch.py against a small stand-in for the app's API."""

from __future__ import annotations

import importlib.util
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pdf_batch.py"
spec = importlib.util.spec_from_file_location("pdf_batch", SCRIPT)
assert spec is not None and spec.loader is not None
pdf_batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pdf_batch)

KEY = "sk-cail-p_test"
BASE = "/pdf-accessibility/api"


class App:
    """Finishes every PDF it holds each time the list is read."""

    def __init__(self) -> None:
        self.jobs: list[dict] = []
        self.uploads: list[dict] = []
        self.most_active = 0
        self.keys: set[str | None] = set()
        self.budget: float | None = 5.0
        self.outcomes: dict[str, str] = {}
        self.answers: list[tuple[int, dict] | None] = []  # For the next uploads; None drops the reply.
        self.breaks: list[str] = []  # How the next downloads break off half way.
        self.opened = threading.Event()  # The script has the start of an answer.
        self.finishing = True

    def list(self) -> dict:
        body = json.loads(json.dumps({"jobs": self.jobs, "total": len(self.jobs)}))
        if self.finishing:
            for job in self.jobs:
                if job["status"] == "queued":
                    job["status"] = self.outcomes.get(job["original_filename"], "complete")
                    job["has_html"] = job["status"] == "complete"
                    job["error"] = "It is damaged." if job["status"] == "failed" else None
        return body

    def add(self, query: dict, size: int) -> dict:
        job = {
            # As the Worker's safeFilename (worker/src/http.ts) keeps it.
            "id": f"job-{len(self.jobs)}", "original_filename": query["filename"][0].split("\\")[-1].strip(), "status": "queued",
            "file_size_bytes": size, "has_html": False, "error": None,
        }
        self.jobs.append(job)
        self.uploads.append(query)
        self.most_active = max(self.most_active, sum(job["status"] == "queued" for job in self.jobs))
        return job


def handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def break_off(self, body: bytes, how: str) -> None:
            """Half of the answer, then the connection closes or is reset."""
            app.opened.clear()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            assert app.opened.wait(5)
            if how == "reset":
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.connection.close()
            self.close_connection = True

        def do_GET(self) -> None:
            app.keys.add(self.headers.get("authorization"))
            path = self.path.removeprefix(BASE)
            if path == "/jobs":
                self.reply(200, json.dumps(app.list()).encode())
            elif path == "/budget":
                self.reply(200, json.dumps({"remaining_usd": app.budget}).encode())
            elif path.startswith("/jobs/") and "/download" in path:
                if app.breaks:
                    self.break_off(path.encode(), app.breaks.pop(0))
                else:
                    self.reply(200, path.encode())
            else:
                self.reply(404, b'{"detail": "Not Found"}')

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            answer = app.answers.pop(0) if app.answers else (201, {})
            if answer is not None and answer[0] != 201:
                self.reply(answer[0], json.dumps(answer[1]).encode())
                return
            job = app.add(parse_qs(urlsplit(self.path).query), len(body))
            if answer is None:
                self.close_connection = True  # Taken, but the caller never hears so.
                return
            self.reply(201, json.dumps({"jobs": [job]}).encode())

    return Handler


@pytest.fixture
def app(monkeypatch):
    app = App()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(app))
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("CAIL_API_KEY", KEY)
    monkeypatch.setattr(pdf_batch, "SERVICE", f"http://127.0.0.1:{server.server_port}/pdf-accessibility")
    monkeypatch.setattr(pdf_batch.time, "sleep", lambda _seconds: None)
    yield app
    server.shutdown()
    server.server_close()


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "pdfs"
    (folder / "week 2").mkdir(parents=True)
    (folder / "a.pdf").write_bytes(b"%PDF a")
    (folder / "week 2" / "b & c.PDF").write_bytes(b"%PDF bcd")
    (folder / "notes.txt").write_text("no")
    return folder


def run(folder: Path, *options: str) -> tuple[int, Path]:
    out = folder.parent / "out"
    return pdf_batch.main([str(folder), "--out", str(out), *options]), out


def test_saves_every_result_under_its_own_folder(app, folder):
    code, out = run(folder)
    assert code == 0
    assert app.keys == {f"Bearer {KEY}"}
    assert app.uploads == [{"filename": ["a.pdf"]}, {"filename": ["b & c.PDF"]}]
    assert (out / "a.pdf").read_text() == "/jobs/job-0/download"
    assert (out / "a.pdf.html").read_text() == "/jobs/job-0/download/document.html"
    assert (out / "week 2" / "b & c.PDF.report.html").read_text() == "/jobs/job-1/download/report.html"
    assert not list(out.rglob("*.partial"))
    assert KEY not in (out / "batch.json").read_text()


def test_running_again_sends_nothing_twice(app, folder):
    run(folder)
    (folder / "new.pdf").write_bytes(b"%PDF new")
    assert run(folder)[0] == 0
    assert [query["filename"][0] for query in app.uploads] == ["a.pdf", "b & c.PDF", "new.pdf"]


def test_stopping_and_starting_picks_up_what_was_sent(app, folder, monkeypatch):
    app.finishing = False

    def stop(_seconds):
        raise KeyboardInterrupt

    with monkeypatch.context() as during:
        during.setattr(pdf_batch.time, "sleep", stop)
        assert run(folder)[0] == 2
    app.finishing = True
    assert run(folder)[0] == 0
    assert len(app.uploads) == 2


def test_an_upload_whose_answer_was_lost_is_not_sent_again(app, folder):
    app.answers = [None]
    code, out = run(folder)
    assert code == 0
    assert len(app.uploads) == 2
    assert (out / "a.pdf").read_text() == "/jobs/job-0/download"


@pytest.mark.parametrize("name", [" week 1.pdf", "week 1\\notes.pdf"])
def test_nor_is_one_whose_name_the_app_lists_differently(app, tmp_path, name):
    folder = tmp_path / "pdfs"
    folder.mkdir()
    (folder / name).write_bytes(b"%PDF a")
    app.answers = [None]
    code, out = run(folder)
    assert code == 0
    assert len(app.uploads) == 1
    assert (out / name).read_text() == "/jobs/job-0/download"


@pytest.mark.parametrize("how", ["closed", "reset"])
def test_a_download_that_breaks_off_is_fetched_again(app, folder, monkeypatch, how):
    open_answer = pdf_batch.Service.open

    def opened(*args):
        answer = open_answer(*args)
        app.opened.set()
        return answer

    monkeypatch.setattr(pdf_batch.Service, "open", opened)
    app.breaks = [how]
    code, out = run(folder)
    assert code == 0
    assert (out / "a.pdf").read_text() == "/jobs/job-0/download"
    assert len(app.uploads) == 2


def test_no_more_are_in_line_than_asked(app, folder):
    for number in range(7):
        (folder / f"{number}.pdf").write_bytes(b"%PDF" + b"x" * number)
    assert run(folder, "--at-once", "3")[0] == 0
    assert len(app.uploads) == 9
    assert app.most_active == 3


def test_a_full_line_is_waited_for(app, folder):
    app.answers = [(429, {"detail": "You have 50 PDFs in progress."}), (503, {"detail": "Busy."})]
    assert run(folder)[0] == 0
    assert len(app.uploads) == 2


def test_failures_and_reviews_are_told_apart_and_only_retried_when_asked(app, folder, capsys):
    app.outcomes = {"a.pdf": "failed", "b & c.PDF": "manual_remediation"}
    code, out = run(folder)
    assert code == 1
    shown = capsys.readouterr().out
    assert "a.pdf: could not be finished. It is damaged." in shown
    assert "1 ready, needs your review" in shown
    assert not (out / "a.pdf").exists()
    assert (out / "week 2" / "b & c.PDF").exists()
    run(folder)
    assert len(app.uploads) == 2
    app.outcomes = {}
    run(folder, "--retry")
    assert [query["filename"][0] for query in app.uploads] == ["a.pdf", "b & c.PDF", "a.pdf"]


def test_a_pdf_the_app_will_not_take_does_not_hold_up_the_rest(app, folder, capsys):
    app.answers = [(413, {"detail": "Too large."})]
    assert run(folder)[0] == 1
    assert "a.pdf: not accepted. Too large." in capsys.readouterr().out
    assert len(app.uploads) == 1


def test_nothing_is_sent_once_the_budget_is_used_up(app, folder, capsys):
    app.budget = 0
    assert run(folder)[0] == 2
    assert app.uploads == []
    assert "budget is used up" in capsys.readouterr().err


def test_a_refused_key_stops_the_run_and_says_why(app, folder, capsys):
    app.answers = [(401, {"error": {"code": "api_key_invalid", "message": "That API key is not valid here."}})]
    assert run(folder)[0] == 2
    assert "That API key is not valid here." in capsys.readouterr().err


def test_a_result_the_app_no_longer_has_is_reported(app, folder):
    run(folder)
    state = folder.parent / "out" / "batch.json"
    files = json.loads(state.read_text())
    del files["files"]["a.pdf"]["status"]
    files["files"]["a.pdf"]["id"] = "deleted"
    state.write_text(json.dumps(files))
    assert run(folder)[0] == 1


@pytest.mark.parametrize("service", ["http://example.org/app", "ftp://example.org"])
def test_the_key_is_never_sent_without_encryption(app, folder, service):
    assert run(folder, "--service", service)[0] == 2


def test_the_originals_are_never_the_place_results_go(app, folder):
    assert pdf_batch.main([str(folder), "--out", str(folder)]) == 2
    assert (folder / "a.pdf").read_bytes() == b"%PDF a"
    assert app.uploads == []
