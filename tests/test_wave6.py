"""Wave 6 red-then-green tests (6.1 - 6.3: docs, dependencies, verifier limitation)."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.agents.verifier import verify_targets
from backend.db.models import RunRecord
from backend.db.repository import MemoryRunRepository
from backend.tools.browser import BrowserSession

ROOT = Path(__file__).resolve().parent.parent


# --- 6.1 ---
@pytest.mark.asyncio
async def test_6_1_verifier_unknown_evidence_states_fixture_attribute_limitation(tmp_path) -> None:
    gone_page = tmp_path / "gone.html"
    gone_page.write_text("<html><body><h1>Page not found</h1><p>This post was deleted</p></body></html>", encoding="utf-8")
    real_like_profile = tmp_path / "profile_no_markers.html"
    real_like_profile.write_text(
        "<html><body><h1>@owner</h1><article>Some other post</article></body></html>",
        encoding="utf-8",
    )
    repo = MemoryRunRepository()
    run = repo.create_run(RunRecord(framework="adk", model_version="test", objective="6.1"))
    async with BrowserSession(headless=True) as session:
        res = await verify_targets(
            session=session,
            repo=repo,
            run_id=run.id,
            targets=[{"url": gone_page.as_uri(), "platform": "x", "profile_url": real_like_profile.as_uri()}],
        )
    assert res[0].verdict == "unknown"
    ev = (res[0].evidence or "").lower()
    assert "data-post-count" in ev or "fixture" in ev or "adapter" in ev, (
        f"Verifier unknown evidence does not state real-platform limitation: {res[0].evidence}"
    )


# --- 6.2 ---
def test_6_2_readme_states_real_test_count_and_sdk_failure_rule() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "all 35 tests" not in readme.lower(), "README still claims stale 'all 35 tests'!"
    assert "fail" in readme.lower() and "skip" in readme.lower()


# --- 6.3 ---
def test_6_3_pyproject_declares_httpx_in_dev_dependencies() -> None:
    pyproj = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "httpx" in pyproj, "pyproject.toml does not declare httpx in dev dependencies!"
