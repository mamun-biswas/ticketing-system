"""Re-audit step 5 (Dec 2026): PERF-006 limit on simultaneous LibreOffice previews, SEC-007 request body limit of the
Waitress server. LibreOffice is replaced by a stand-in; invented data only."""
import http.client
import io
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from apps.common import previews
from apps.operations.management.commands import serve as serve_command
from tests.test_tickets_attachment_preview import PreviewCase, xlsx_bytes


class SlotsReset:
    def reset_slots(self):
        previews._conversion_slots = None
        self.addCleanup(setattr, previews, "_conversion_slots", None)


class FakeLibreOffice:
    """Writes source.pdf after `seconds`, counting how many conversions run at the same time."""

    def __init__(self, seconds=0.2, gate=None):
        self.seconds, self.gate = seconds, gate
        self.lock = threading.Lock()
        self.running = self.most = self.calls = 0

    def __call__(self, cmd, **kwargs):
        with self.lock:
            self.calls += 1
            self.running += 1
            self.most = max(self.most, self.running)
        try:
            if self.gate is not None:
                self.gate.wait(5)
            time.sleep(self.seconds)
            Path(cmd[cmd.index("--outdir") + 1], "source.pdf").write_bytes(b"%PDF-1.4\n% example\n%%EOF")
        finally:
            with self.lock:
                self.running -= 1
        return mock.Mock(returncode=0)


class ConversionLimitTests(SlotsReset, SimpleTestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        self.source = Path(self.media, "plan.docx")
        self.source.write_bytes(b"example")
        self.reset_slots()

    def convert_in_threads(self, keys, fake):
        results, errors = {}, []

        def work(key):
            try:
                results[key] = previews.office_to_pdf(self.source, key)
            except previews.PreviewError as exc:
                errors.append(str(exc))

        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=fake):
            threads = [threading.Thread(target=work, args=(k,)) for k in keys]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        return results, errors

    @override_settings(PREVIEW_MAX_CONVERSIONS=2, PREVIEW_QUEUE_WAIT=30)
    def test_at_most_the_configured_number_run_at_once(self):
        with override_settings(MEDIA_ROOT=self.media):
            fake = FakeLibreOffice(seconds=0.2)
            results, errors = self.convert_in_threads([f"example-{i}" for i in range(6)], fake)
        self.assertEqual((len(results), errors), (6, []))
        self.assertEqual(fake.calls, 6)
        self.assertEqual(fake.most, 2)
        self.assertFalse(list(Path(self.media, "previews").glob("*.part")))  # no temporary files left

    @override_settings(PREVIEW_MAX_CONVERSIONS=1, PREVIEW_QUEUE_WAIT=30)
    def test_same_file_waiting_is_converted_only_once(self):
        with override_settings(MEDIA_ROOT=self.media):
            fake = FakeLibreOffice(seconds=0.2)
            results, errors = self.convert_in_threads(["same-file"] * 4, fake)
        self.assertEqual((errors, fake.calls), ([], 1))
        self.assertEqual(Path(results["same-file"]).read_bytes()[:8], b"%PDF-1.4")

    @override_settings(PREVIEW_MAX_CONVERSIONS=1, PREVIEW_QUEUE_WAIT=0)
    def test_busy_server_says_so_instead_of_starting_another_conversion(self):
        gate = threading.Event()
        fake = FakeLibreOffice(seconds=0, gate=gate)
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=fake):
            first = threading.Thread(target=previews.office_to_pdf, args=(self.source, "first"))
            first.start()
            for _ in range(100):
                if fake.running:
                    break
                time.sleep(0.01)
            with self.assertRaisesMessage(previews.PreviewError, "busy"):
                previews.office_to_pdf(self.source, "second")
            gate.set()
            first.join(10)
            self.assertTrue(previews.office_to_pdf(self.source, "second").is_file())  # free again
        self.assertEqual(fake.calls, 2)

    @override_settings(PREVIEW_MAX_CONVERSIONS=1, PREVIEW_QUEUE_WAIT=0)
    def test_cached_preview_needs_no_slot(self):
        with override_settings(MEDIA_ROOT=self.media):
            target = previews.cached_pdf_path("ready")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-1.4 cached")
            slots = previews.conversion_slots()
            slots.acquire()
            try:
                with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"):
                    self.assertEqual(previews.office_to_pdf(self.source, "ready"), target)
            finally:
                slots.release()


@override_settings(PREVIEW_MAX_CONVERSIONS=1, PREVIEW_QUEUE_WAIT=0)
class BusyPreviewPageTests(SlotsReset, PreviewCase):
    def test_busy_server_shows_the_built_in_preview_with_a_note(self):
        self.reset_slots()
        attachment = self.attach("faults.xlsx", xlsx_bytes())
        slots = previews.conversion_slots()
        slots.acquire()  # another conversion is running
        try:
            with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                    mock.patch.object(previews.subprocess, "run") as run:
                response = self.preview(attachment)
        finally:
            slots.release()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "busy converting other documents")
        run.assert_not_called()


class ServeBodyLimitTests(TestCase):
    def run_serve(self, env=None, **options):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        err = io.StringIO()
        with override_settings(DEBUG=False, STATIC_ROOT=tmp), mock.patch("waitress.serve") as serve, \
                mock.patch.dict("os.environ", env or {}, clear=False):
            call_command("serve", stdout=io.StringIO(), stderr=err, **options)
        return serve.call_args.kwargs, err.getvalue()

    def test_default_is_the_documented_proxy_limit(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("SERVER_MAX_REQUEST_BODY_MB", None)
            kwargs, err = self.run_serve()
        self.assertEqual(kwargs["max_request_body_size"], 256 * 1024 * 1024)
        self.assertNotIn("smaller than the largest upload", err)

    def test_environment_and_option(self):
        kwargs, _ = self.run_serve(env={"SERVER_MAX_REQUEST_BODY_MB": "300"})
        self.assertEqual(kwargs["max_request_body_size"], 300 * 1024 * 1024)
        kwargs, _ = self.run_serve(max_body_mb=280)
        self.assertEqual(kwargs["max_request_body_size"], 280 * 1024 * 1024)

    def test_warns_when_smaller_than_the_largest_allowed_upload(self):
        largest = serve_command.largest_submission_bytes()
        self.assertEqual(largest, settings.TICKET_ATTACHMENT_MAX_FILES * settings.TICKET_ATTACHMENT_MAX_BYTES)
        _, err = self.run_serve(max_body_mb=50)
        self.assertIn("smaller than the largest upload", err)

    def test_refuses_nonsense(self):
        with self.assertRaisesMessage(CommandError, "at least 1"):
            self.run_serve(max_body_mb=0)


class WaitressRejectsLargeBodiesTests(SimpleTestCase):
    """The real Waitress server with the limit passed by `serve`: too large = 413 before the application runs."""

    def test_limit_enforced(self):
        from waitress.server import create_server

        reached = []

        def app(environ, start_response):
            reached.append(int(environ.get("CONTENT_LENGTH") or 0))
            environ["wsgi.input"].read()
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        server = create_server(app, host="127.0.0.1", port=0, max_request_body_size=1024 * 1024, threads=1)
        port = server.effective_port
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(server.close)

        def post(size):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("POST", "/", body=b"x" * size, headers={"Content-Type": "application/octet-stream"})
                return conn.getresponse().status
            except (ConnectionResetError, BrokenPipeError):
                return "reset"
            finally:
                conn.close()

        def announce(size):  # send only the headers: Waitress answers from Content-Length before reading the body
            with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                sock.sendall(f"POST / HTTP/1.1\r\nHost: example.test\r\nContent-Length: {size}\r\n\r\n".encode())
                return sock.recv(200).split(b"\r\n", 1)[0]

        self.assertEqual(post(512 * 1024), 200)
        self.assertEqual(announce(2 * 1024 * 1024), b"HTTP/1.1 413 Request Entity Too Large")
        self.assertIn(post(2 * 1024 * 1024), (413, "reset"))  # a client sending the whole body is cut off
        self.assertEqual(reached, [512 * 1024])  # the large request never reached the application
