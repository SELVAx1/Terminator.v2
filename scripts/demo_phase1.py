"""Phase 1 demonstrable walkthrough against fixtures/test_page.html.

Serves the local fixture page, drives real Chromium through UniversalToolSurface,
prints the pruned accessibility tree, demonstrates DOM-drift protection catching
a shifted button, captures a screenshot size, extracts structured posts, and
confirms request_removal() raises loudly without a wired approval gate.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.tools import StaleRefError, UniversalToolSurface
from backend.tools.browser import BrowserSession

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


async def main() -> None:
    handler = functools.partial(_QuietHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/test_page.html"

    try:
        async with BrowserSession(headless=True) as session:
            tools = UniversalToolSurface(session)
            print(f"=== Tools ({len(tools.tool_names())}): {', '.join(tools.tool_names())} ===\n")

            nav = await tools.goto(url)
            print(f"1) goto -> status={nav.details['status']}, title={nav.details['title']!r}\n")

            obs = await tools.observe()
            print("2) observe() pruned accessibility tree:")
            print(obs.formatted)
            print()

            alpha = next(el for el in obs.elements if el.role == "button" and "Post Alpha" in el.name)
            print(f"3) Injecting a new post at the top BEFORE clicking {alpha.ref} ({alpha.name!r})...")
            await session.page.evaluate("window.__testHelpers.insertPostAtTop('p0', 'Post Zero')")
            try:
                await tools.click(alpha.ref)
            except StaleRefError as exc:
                print(f"   CAUGHT StaleRefError as required: {exc}\n")

            extracted = await tools.extract(
                {
                    "type": "object",
                    "properties": {
                        "posts": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "date": {"type": "string"},
                                    "url": {"type": "string"},
                                },
                            },
                        }
                    },
                }
            )
            print(f"4) extract() returned {len(extracted.data['posts'])} live posts:")
            for p in extracted.data["posts"]:
                print(f"   - {p['title']} | date={p['date']} | url={p['url']}")
            print()

            shot = await tools.screenshot()
            print(f"5) screenshot() captured {shot.width}x{shot.height} PNG ({shot.byte_length} bytes)\n")

            try:
                await tools.request_removal(
                    [
                        {
                            "url": "https://example.invalid/posts/p1",
                            "platform": "demo",
                            "description": "Post Alpha",
                        }
                    ]
                )
            except NotImplementedError as exc:
                print(f"6) request_removal() raised as required without live gate: {exc}")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
