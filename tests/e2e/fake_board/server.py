"""A tiny job board and ATS application form served on 127.0.0.1 (test-only).

Routes:
    GET  /jobs/<id>               job posting with an "Apply" link
    GET  /apply/<id>              generic ATS form (name, email, phone,
                                  experience, motivation, resume upload)
    POST /apply/<id>              records the submission, then redirects to
                                  /apply/<id>/confirmation ("Thank you for applying")
    GET  /closed/<id>             a posting that no longer accepts applications
    GET  /redirect-out            redirects off the machine (must be blocked)

``FakeBoard.reject`` makes every POST answer with a validation error instead,
to exercise the failure path.
"""

from __future__ import annotations

import html
import re
import threading
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_FORM = """<!doctype html>
<html><head><title>Apply: {title}</title></head>
<body>
<h1>Apply for {title}</h1>
<form method="post" action="/apply/{job_id}" enctype="multipart/form-data">
  <div class="field">
    <label for="full_name">Full name</label>
    <input id="full_name" name="full_name" type="text" required>
  </div>
  <div class="field">
    <label for="email">Email</label>
    <input id="email" name="email" type="email" required>
  </div>
  <div class="field">
    <label for="phone">Phone</label>
    <input id="phone" name="phone" type="tel">
  </div>
  <div class="field">
    <label for="years">Years of experience</label>
    <select id="years" name="years" required>
      <option value="">Select...</option>
      <option>0-2</option><option>3-5</option><option>6+</option>
    </select>
  </div>
  <div class="field">
    <label for="why">Why do you want to work here?</label>
    <textarea id="why" name="why"></textarea>
  </div>
  <div class="field">
    <label for="resume">Resume</label>
    <input id="resume" name="resume" type="file" required>
  </div>
  <button type="submit">Submit Application</button>
</form>
</body></html>"""


@dataclass
class Submission:
    job_id: str
    fields: dict[str, str]
    files: dict[str, tuple[str, bytes]] = field(default_factory=dict)


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict, dict]:
    msg = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
    )
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, payload)
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


class FakeBoard:
    """Threaded HTTP server; use as a context manager or call start/stop."""

    def __init__(self, port: int = 0) -> None:
        self.submissions: list[Submission] = []
        self.reject = False
        self.titles: dict[str, str] = {}
        self._lock = threading.Lock()
        board = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep test output quiet
                pass

            def _send(self, code: int, body: str, headers: dict | None = None):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                path = self.path.split("?", 1)[0]
                m = re.fullmatch(r"/jobs/([\w-]+)", path)
                if m:
                    jid = m.group(1)
                    title = html.escape(board.titles.get(jid, f"Job {jid}"))
                    return self._send(
                        200,
                        f"<h1>{title}</h1><p>A fake posting.</p>"
                        f'<a id="apply" href="/apply/{jid}">Apply on company site</a>',
                    )
                m = re.fullmatch(r"/apply/([\w-]+)/confirmation", path)
                if m:
                    return self._send(
                        200, "<h1>Thank you for applying!</h1><p>We got it.</p>"
                    )
                m = re.fullmatch(r"/apply/([\w-]+)", path)
                if m:
                    jid = m.group(1)
                    title = html.escape(board.titles.get(jid, f"Job {jid}"))
                    return self._send(200, _FORM.format(title=title, job_id=jid))
                if path == "/redirect-out":  # a loopback URL that leaves the machine
                    return self._send(302, "", {"Location": "http://example.com/"})
                m = re.fullmatch(r"/closed/([\w-]+)", path)
                if m:
                    return self._send(
                        200, "<h1>This job is no longer accepting applications</h1>"
                    )
                self._send(404, "<h1>Not found</h1>")

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                m = re.fullmatch(r"/apply/([\w-]+)", self.path)
                if not m:
                    return self._send(404, "<h1>Not found</h1>")
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                if board.reject:
                    return self._send(
                        422, "<h1>Please fix the errors below</h1><p>Invalid.</p>"
                    )
                fields, files = _parse_multipart(
                    self.headers.get("Content-Type", ""), body
                )
                with board._lock:
                    board.submissions.append(Submission(m.group(1), fields, files))
                self._send(303, "", {"Location": f"/apply/{m.group(1)}/confirmation"})

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def job_url(self, job_id: str, title: str = "") -> str:
        if title:
            self.titles[job_id] = title
        return f"{self.url}/jobs/{job_id}"

    def start(self) -> FakeBoard:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self) -> FakeBoard:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
