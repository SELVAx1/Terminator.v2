"""Interactive helper to connect a throwaway social account for Phase 3.

Opens a visible Chromium window, waits for the user to log in manually and press
Enter, encrypts Playwright storage_state using TERMINATOR_ENCRYPTION_KEY, and
upserts the account into Supabase (fails loudly if env vars are missing).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db.crypto import encrypt_session_state
from backend.db.models import AccountRecord
from backend.db.repository import SupabaseRepository
from backend.tools.browser import BrowserSession


async def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
    if len(sys.argv) < 4:
        print("Usage: python scripts/connect_account.py <platform> <label> <login_url>")
        raise SystemExit(2)

    platform, label, login_url = sys.argv[1], sys.argv[2], sys.argv[3]
    repo = SupabaseRepository()

    async with BrowserSession(headless=False) as session:
        await session.page.goto(login_url, wait_until="domcontentloaded")
        input(
            f"\nLog into your throwaway {platform} account in the opened browser window.\n"
            "Press ENTER here once logged in to encrypt and store the session state... "
        )
        state = await session.export_storage_state()

    encrypted = encrypt_session_state(state)
    saved = repo.upsert_account(
        AccountRecord(platform=platform, label=label, status="connected"),
        encrypted_session_state=encrypted,
    )
    print(f"Saved encrypted account session: id={saved.id}, platform={saved.platform}, status={saved.status}")


if __name__ == "__main__":
    asyncio.run(main())
