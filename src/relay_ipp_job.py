"""Relay an ippeveprinter command's PDF and sides to the local IPP daemon."""

from __future__ import annotations

import argparse
import os
import sys
from http.client import HTTPConnection, HTTPException
from itertools import chain
from pathlib import Path

from ipp_util import VALID_SIDES
from mobility_print_client import (
  MobilityPrintError,
  build_print_job_request,
  parse_ipp_status,
)


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("document", type=Path)
  args = parser.parse_args()
  connection = None
  try:
    port = int(os.environ["MTU_PRINT_BACKEND_PORT"])
    # CUPS exports IPP_SIDES_DEFAULT separately. Leave defaulting to the daemon.
    sides = os.environ.get("IPP_SIDES")
    path = "/printer"
    print_job = build_print_job_request(
      printer_uri=f"ipp://127.0.0.1:{port}{path}",
      pdf_data=b"",
      sides=sides if sides in VALID_SIDES else None,
    )
    connection = HTTPConnection("127.0.0.1", port, timeout=300)
    with args.document.open("rb") as document:
      # ippserver reads the document to EOF; chunking delimits the request
      # body so it can respond without waiting for the socket to close.
      body = chain((print_job,), iter(lambda: document.read(65536), b""))
      connection.request(
        "POST", path, body=body,
        headers={"Content-Type": "application/ipp", "Transfer-Encoding": "chunked"},
        encode_chunked=True,
      )
    with connection.getresponse() as response:
      if response.status != 200:
        raise MobilityPrintError(f"local daemon returned HTTP {response.status}")
      status, _ = parse_ipp_status(response.read())
      if status != 0:
        raise MobilityPrintError(f"local daemon returned IPP status {status:#06x}")
  except (KeyError, ValueError, OSError, HTTPException, MobilityPrintError) as exc:
    print(f"ERROR: Unable to relay print job: {exc}", file=sys.stderr)
    return 1
  finally:
    if connection is not None:
      connection.close()
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
