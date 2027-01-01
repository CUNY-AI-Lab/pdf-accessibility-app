#!/usr/bin/env python3
"""Make a folder of PDFs accessible through the PDF Accessibility API.

    export CAIL_API_KEY=sk-cail-p_...
    python3 pdf_batch.py my-pdfs --out accessible

Needs Python 3.9 or later and nothing else. It sends the PDFs a few at a time,
waits, and saves each result as it is ready. Stop it whenever you like: the same
command carries on where it left off. See docs/api.md.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote, urlsplit

SERVICE = "https://tools.ailab.gc.cuny.edu/pdf-accessibility"
STATE_FILE = "batch.json"
MAX_BYTES = 100 * 1024 * 1024
MAX_AT_ONCE = 50  # The app's own limit for one person.
POLL_SECONDS = 15
LONGEST_WAIT_SECONDS = 300
TIMEOUT_SECONDS = 300

READY = ("complete", "manual_remediation")
LABELS = {
    "complete": "ready",
    "manual_remediation": "ready, needs your review",
    "failed": "could not be finished",
    "refused": "not accepted",
    "gone": "deleted from the app before it was saved",
}


class Stop(Exception):
    """Nothing more can be done in this run. The next one carries on."""


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Unreachable(Exception):
    """No usable answer. For an upload, the app may still have taken the file."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The key goes to the service that was named, and nowhere it points to."""

    def redirect_request(self, *args, **kwargs):
        return None


class Service:
    def __init__(self, base: str, key: str) -> None:
        parts = urlsplit(base)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if parts.scheme != "https" and not (local and parts.scheme == "http"):
            raise Stop("The service address must start with https://")
        self.base = base.rstrip("/")
        self.key = key
        self.opener = urllib.request.build_opener(NoRedirects)

    def open(self, path: str, body=None, length: int | None = None):
        headers = {"Authorization": f"Bearer {self.key}", "User-Agent": "cail-pdf-batch/1"}
        if body is not None:
            headers.update({"Content-Type": "application/pdf", "Content-Length": str(length)})
        request = urllib.request.Request(f"{self.base}/api{path}", data=body, headers=headers)
        try:
            return self.opener.open(request, timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as error:
            with error:
                message = self.message(error)
            if error.code in (401, 403):
                raise Stop(f"The app refused this key: {message}") from None
            if error.code >= 500 and error.code != 503:
                raise Unreachable(message) from None
            raise Refused(error.code, message) from None
        except (OSError, http.client.HTTPException) as error:
            raise Unreachable(str(error)) from None

    @staticmethod
    def message(error: urllib.error.HTTPError) -> str:
        """The app says `detail`; the sign-in service in front of it says `error.message`."""
        try:
            body = json.loads(error.read(65536))
            text = body.get("detail") or body["error"]["message"]
            return str(text)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return f"HTTP {error.code}"

    def read(self, path: str) -> dict:
        try:
            with self.open(path) as response:
                return json.load(response)
        except Refused as error:
            if error.status in (429, 503):
                raise Unreachable(str(error)) from None
            raise Stop(f"The app could not be used: {error}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise Unreachable(str(error)) from None

    @staticmethod
    def blocks(response) -> Iterator[bytes]:
        """The whole answer in pieces. One that ends early is an error, not a short file."""
        try:
            while block := response.read(1 << 20):
                yield block
        except (OSError, http.client.HTTPException) as error:
            raise Unreachable(str(error)) from None
        if response.length:  # What is still to come of the promised length.
            raise Unreachable("the download was cut off")

    def upload(self, file: Path) -> dict:
        size = file.stat().st_size
        try:
            with file.open("rb") as body, self.open(f"/jobs?filename={quote(file.name, safe='')}", body, size) as response:
                return json.load(response)["jobs"][0]
        except (OSError, ValueError, KeyError, IndexError, http.client.HTTPException) as error:
            raise Unreachable(str(error)) from None

    def save(self, path: str, target: Path) -> None:
        """Written beside the target first, so a cut-off download never looks finished."""
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        try:
            with self.open(path) as response, partial.open("wb") as out:
                for block in self.blocks(response):
                    out.write(block)
        except Refused as error:
            if error.status in (429, 503):
                raise Unreachable(str(error)) from None
            raise
        partial.replace(target)


def listed_name(name: str) -> str:
    """A file's name as the app lists it (safeFilename in worker/src/http.ts)."""
    return name.replace("\\", "/").rsplit("/", 1)[-1].strip()


def digest(file: Path) -> str:
    sha = hashlib.sha256()
    with file.open("rb") as body:
        for block in iter(lambda: body.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


class Batch:
    def __init__(self, service: Service, folder: Path, out: Path, at_once: int) -> None:
        self.service = service
        self.folder = folder
        self.out = out
        self.at_once = at_once
        self.state_path = out / STATE_FILE
        self.stopped = ""  # Why no more PDFs are sent in this run.
        self.files: dict[str, dict] = {}

    def load(self, retry: bool) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        known: dict[str, dict] = {}
        if self.state_path.exists():
            known = json.loads(self.state_path.read_text("utf-8"))["files"]
        for file in sorted(self.folder.rglob("*")):
            if file.suffix.lower() != ".pdf" or not file.is_file() or self.out in file.parents:
                continue
            name = file.relative_to(self.folder).as_posix()
            sha = digest(file)
            entry = known.get(name)
            again = retry and entry is not None and entry.get("status") in ("failed", "refused", "gone")
            if entry is None or entry["sha256"] != sha or again:
                entry = {"sha256": sha, "size": file.stat().st_size}
            self.files[name] = entry
        if not self.files:
            raise Stop(f"No PDFs found in {self.folder}")
        self.store()

    def store(self) -> None:
        partial = self.state_path.with_name(STATE_FILE + ".partial")
        partial.write_text(json.dumps({"files": self.files}, indent=1), "utf-8")
        partial.replace(self.state_path)

    def end(self, name: str, status: str, why: str = "") -> None:
        entry = self.files[name]
        entry["status"] = status
        if why:
            entry["why"] = why
        entry.pop("sending", None)
        self.store()
        left = sum(1 for other in self.files.values() if "status" not in other)
        print(f"{name}: {LABELS[status]}{'. ' + why if why else ''} ({left} left)", flush=True)

    def collect(self, jobs: dict[str, dict]) -> None:
        """Saves what has finished since the last look."""
        for name, entry in self.files.items():
            if "status" in entry or "id" not in entry:
                continue
            job = jobs.get(entry["id"])
            if job is None:
                self.end(name, "gone")
            elif job["status"] == "failed":
                self.end(name, "failed", job.get("error") or "")
            elif job["status"] in READY:
                path = f"/jobs/{entry['id']}/download"
                try:
                    self.service.save(path, self.out / name)
                except Refused:
                    self.end(name, "gone")
                    continue
                self.extra(f"{path}/report.html", self.out / f"{name}.report.html")
                if job.get("has_html"):
                    self.extra(f"{path}/document.html", self.out / f"{name}.html")
                self.end(name, job["status"])

    def extra(self, path: str, target: Path) -> None:
        try:
            self.service.save(path, target)
        except Refused:
            pass  # Not every PDF has one.

    def adopt(self, jobs: dict[str, dict]) -> None:
        """An upload whose answer was lost may still have arrived; don't pay for it twice."""
        ours = {entry.get("id") for entry in self.files.values()}
        for name, entry in self.files.items():
            before = entry.pop("sending", None)
            if before is None:
                continue
            for job_id, job in jobs.items():
                new = job_id not in ours and job_id not in before
                same = (job["original_filename"], job["file_size_bytes"]) == (listed_name(Path(name).name), entry["size"])
                if new and same:
                    entry["id"] = job_id
                    ours.add(job_id)
                    break
        self.store()

    def send(self, jobs: dict[str, dict]) -> None:
        waiting = [name for name, entry in self.files.items() if "status" not in entry and "id" not in entry]
        active = sum(1 for job in jobs.values() if job["status"] in ("queued", "processing"))
        if not waiting or self.stopped or active >= self.at_once:
            return
        left = self.service.read("/budget").get("remaining_usd")
        if left is not None and left <= 0:
            self.stopped = "Your model budget is used up. Run the same command once it resets."
            return
        for name in waiting[: self.at_once - active]:
            entry = self.files[name]
            if entry["size"] > MAX_BYTES:
                self.end(name, "refused", "It is over 100 MB.")
                continue
            entry["sending"] = list(jobs)
            self.store()
            try:
                job = self.service.upload(self.folder / name)
            except Refused as error:
                del entry["sending"]
                self.store()
                if error.status in (429, 503):
                    return  # The line is full; there is room again as PDFs finish.
                self.end(name, "refused", str(error))
                continue
            entry["id"] = job["id"]
            del entry["sending"]
            jobs[job["id"]] = job
            self.store()
            print(f"{name}: sent", flush=True)

    def unfinished(self) -> bool:
        """Whether waiting any longer can still finish something."""
        return any(
            "status" not in entry and ("id" in entry or "sending" in entry or not self.stopped)
            for entry in self.files.values()
        )

    def run(self) -> None:
        trouble = 0
        while self.unfinished():
            try:
                # Asking also keeps waiting PDFs signed in, so keep this running or run it daily.
                jobs = {job["id"]: job for job in self.service.read("/jobs")["jobs"]}
                self.adopt(jobs)
                self.collect(jobs)
                self.send(jobs)
                trouble = 0
            except Unreachable as error:
                trouble += 1
                print(f"The app did not answer ({error}). Trying again.", file=sys.stderr, flush=True)
            if self.unfinished():
                time.sleep(min(POLL_SECONDS * 2**min(trouble, 5), LONGEST_WAIT_SECONDS))

    def summary(self) -> int:
        counts: dict[str, int] = {}
        for entry in self.files.values():
            label = LABELS.get(entry.get("status", ""), "not finished")
            counts[label] = counts.get(label, 0) + 1
        print("\n" + "\n".join(f"{count} {label}" for label, count in counts.items()))
        print(f"Saved in {self.out}")
        if self.stopped:
            print(self.stopped, file=sys.stderr)
            return 2
        return 0 if set(counts) == {LABELS["complete"]} else 1


def at_once(value: str) -> int:
    number = int(value)
    if not 1 <= number <= MAX_AT_ONCE:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_AT_ONCE}")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Make a folder of PDFs accessible. Set CAIL_API_KEY to your personal key first.",
        epilog="Exit status: 0 every PDF is ready; 1 some need review or could not be finished; 2 it stopped early.",
    )
    parser.add_argument("folder", type=Path, help="folder of PDFs; folders inside it are included")
    parser.add_argument("--out", type=Path, required=True, help="where results go")
    parser.add_argument("--at-once", type=at_once, default=20, help="PDFs in the app's line at a time (default 20)")
    parser.add_argument("--retry", action="store_true", help="send PDFs that failed before again")
    parser.add_argument("--service", default=SERVICE, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    try:
        key = os.environ.get("CAIL_API_KEY", "").strip()
        if not key:
            raise Stop("Set CAIL_API_KEY to your personal key first.")
        folder, out = options.folder.resolve(), options.out.resolve()
        if not folder.is_dir():
            raise Stop(f"There is no folder {folder}")
        if folder == out:
            raise Stop("Choose an --out folder other than the one with your PDFs, so they are not replaced.")
        batch = Batch(Service(options.service, key), folder, out, options.at_once)
        batch.load(options.retry)
        batch.run()
        return batch.summary()
    except Stop as error:
        print(error, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. PDFs already sent keep going; the same command carries on.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
