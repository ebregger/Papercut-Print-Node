"""Exercise the CUPS print-command boundary with a loopback Mobility Print fake."""

import io
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from ippserver.constants import SectionEnum, TagEnum
from ippserver.request import IppRequest

SRC = Path(__file__).resolve().parent / "src"
sys.path.insert(0, str(SRC))

from daemon import start_printer
from mobility_print_client import build_print_job_request

RELAY = SRC.parent / "scripts" / "relay_ipp_job.sh"
IPPEVEPRINTER = shutil.which("ippeveprinter")
GHOSTSCRIPT = shutil.which("gs")
CASES = (
    ("one-sided", "one-sided", False),
    ("two-sided-long-edge", "two-sided-long-edge", True),
    ("two-sided-short-edge", "two-sided-short-edge", False),
    (None, "two-sided-long-edge", True),
)


class FakeMobilityPrint(BaseHTTPRequestHandler):
    def do_POST(self):
        body = io.BytesIO(self.rfile.read(int(self.headers["Content-Length"])))
        request = IppRequest.from_file(body)
        self.server.jobs.put((self.path, request, body.read()))
        response = IppRequest((1, 1), 0, request.request_id, {}).to_string()
        self.send_response(200)
        self.send_header("Content-Type", "application/ipp")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


@contextmanager
def print_pipeline(directory):
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeMobilityPrint) as server:
        server.jobs = Queue()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            user = {
                "id": "test-user",
                "username": "fixture",
                "password": "fixture",
                "queues": {"bw": "test-bw", "color": "test-color"},
                "default_sides": "two-sided-long-edge",
            }
            settings = {
                "spool_dir": str(directory),
                "default_sides": "one-sided",
                "mobility_print": {
                    "host": "127.0.0.1",
                    "port": server.server_port,
                    "timeout": 5,
                },
            }
            daemon, _ = start_printer(user, settings, 0, "127.0.0.1", "127.0.0.1")
            try:
                with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}):
                    yield daemon.server_address[1], server.jobs
            finally:
                daemon.shutdown()
                daemon.server_close()
        finally:
            server.shutdown()
            thread.join()


def cups_request(port, body):
    connection = HTTPConnection("localhost", port, timeout=2)
    try:
        connection.request("POST", "/ipp/print", body, {"Content-Type": "application/ipp"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"CUPS returned HTTP {response.status}")
            return IppRequest.from_string(response.read())
    finally:
        connection.close()


def query_printer(port, operation, attribute, job_id=None):
    group = SectionEnum.operation
    attributes = {
        (group, b"attributes-charset", TagEnum.charset): [b"utf-8"],
        (group, b"attributes-natural-language", TagEnum.natural_language): [b"en"],
        (group, b"printer-uri", TagEnum.uri): [f"ipp://localhost:{port}/ipp/print".encode()],
        (group, b"requested-attributes", TagEnum.keyword): [attribute],
    }
    if job_id is not None:
        attributes[group, b"job-id", TagEnum.integer] = [job_id]
    return cups_request(port, IppRequest((1, 1), operation, 1, attributes).to_string())


def make_pdf(directory, color):
    document = directory / ("color.pdf" if color else "monochrome.pdf")
    ink = "1 0 0 setrgbcolor" if color else "0 setgray"
    subprocess.run(
        [GHOSTSCRIPT, "-q", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite",
         f"-sOutputFile={document}", "-"],
        input=f"%!PS\n{ink}\n36 36 500 500 rectfill\nshowpage\n".encode(),
        check=True,
        timeout=10,
    )
    return document.read_bytes()


class FrontendDuplexTests(unittest.TestCase):
    def assert_forwarded(self, jobs, expected, color, pdf):
        path, request, payload = jobs.get(timeout=5)
        self.assertEqual(path, "/printers/test-color" if color else "/printers/test-bw")
        self.assertEqual(request.opid_or_status, 0x0002)
        self.assertEqual(
            request.lookup(SectionEnum.job, b"sides", TagEnum.keyword),
            [expected.encode("ascii")],
        )
        self.assertEqual(
            request.lookup(SectionEnum.operation, b"document-format", TagEnum.mime_media_type),
            [b"application/pdf"],
        )
        self.assertEqual(payload, pdf)
        self.assertTrue(jobs.empty())

    def test_print_command_environment(self):
        with tempfile.TemporaryDirectory() as directory, print_pipeline(directory) as (port, jobs):
            document = Path(directory) / "cups-spool.pdf"
            # Exercise multiple local IPP chunks and compare the exact bytes upstream.
            pdf = b"%PDF-1.4\n" + b"% synthetic test data\n" * 4000 + b"%%EOF\n"
            document.write_bytes(pdf)
            env = {
                **os.environ,
                "MTU_PRINT_BACKEND_PORT": str(port),
                # ippeveprinter exports this separately from explicit IPP_SIDES.
                "IPP_SIDES_DEFAULT": "one-sided",
            }
            for incoming, expected, color in CASES:
                with self.subTest(sides=incoming):
                    env.pop("IPP_SIDES", None)
                    if incoming is not None:
                        env["IPP_SIDES"] = incoming
                    with patch("ipp_behaviour.pdf_has_color", return_value=color):
                        result = subprocess.run(
                            [sys.executable, str(SRC / "relay_ipp_job.py"), str(document)],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assert_forwarded(jobs, expected, color, pdf)

    @unittest.skipUnless(
        os.name == "posix" and IPPEVEPRINTER and GHOSTSCRIPT,
        "requires ippeveprinter and Ghostscript on a POSIX host",
    )
    def test_ipp_jobs_through_cups(self):
        with tempfile.TemporaryDirectory() as temporary, print_pipeline(temporary) as (backend, jobs):
            directory = Path(temporary)
            (directory / "scripts").mkdir()
            (directory / "src").symlink_to(SRC, target_is_directory=True)
            (directory / ".venv/bin").mkdir(parents=True)
            python = directory / ".venv/bin/python"
            python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
            python.chmod(0o700)
            command = directory / "scripts" / RELAY.name
            # Replace the Termux-only interpreter path to exercise the same command on Linux.
            command.write_text("#!/usr/bin/env bash\n" + RELAY.read_text().split("\n", 1)[1])
            command.chmod(0o700)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            cups_log = directory / "cups.log"
            env = {**os.environ, "MTU_PRINT_BACKEND_PORT": str(backend)}
            env.pop("IPP_SIDES", None)
            with cups_log.open("wb") as log, subprocess.Popen(
                [IPPEVEPRINTER, "-v", "-n", "localhost", "-2", "-r", "off", "-s", "10,10",
                 "-f", "application/pdf", "-F", "application/pdf", "-c", str(command), "-D", "file:///dev/null",
                 "-d", str(directory), "-p", str(port), "Duplex test"],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            ) as cups:
                try:
                    self.check_cups_jobs(cups, port, directory, jobs)
                except Exception as exc:
                    self.fail(f"{exc}\nCUPS log:\n{cups_log.read_text(errors='replace')}")
                finally:
                    if cups.poll() is None:
                        cups.terminate()
                        try:
                            cups.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            cups.kill()

    def check_cups_jobs(self, cups, port, directory, jobs):
        deadline = time.monotonic() + 5
        while True:
            try:
                supported = query_printer(port, 0x000B, b"sides-supported")
                break
            except ConnectionRefusedError:
                if cups.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(supported.opid_or_status, 0)
        self.assertCountEqual(
            supported.lookup(SectionEnum.printer, b"sides-supported", TagEnum.keyword),
            [sides.encode() for sides, _, _ in CASES if sides],
        )

        for incoming, expected, color in CASES:
            pdf = make_pdf(directory, color)
            response = cups_request(port, build_print_job_request(
                printer_uri=f"ipp://localhost:{port}/ipp/print",
                pdf_data=pdf,
                sides=incoming,
            ))
            self.assertEqual(response.opid_or_status, 0, f"submitting sides={incoming}")
            job_id = response.lookup(SectionEnum.job, b"job-id", TagEnum.integer)[0]
            deadline = time.monotonic() + 10
            while True:
                status = query_printer(port, 0x0009, b"job-state", job_id)
                self.assertEqual(status.opid_or_status, 0)
                state = int.from_bytes(status.lookup(SectionEnum.job, b"job-state", TagEnum.enum)[0])
                if state >= 7 or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            self.assertEqual(state, 9, f"CUPS did not complete sides={incoming}")
            self.assert_forwarded(jobs, expected, color, pdf)
