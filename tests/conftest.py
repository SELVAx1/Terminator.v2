"""Shared pytest fixtures for Terminator v2 tests."""

from __future__ import annotations

import functools
import http.server
import threading
from pathlib import Path
from typing import Iterator

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture(scope="session")
def local_fixture_url() -> Iterator[str]:
    """Serve fixtures/ on an ephemeral localhost port for deterministic browser tests."""
    handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/test_page.html"
    finally:
        server.shutdown()
        server.server_close()
