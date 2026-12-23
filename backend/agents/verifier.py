"""Post-run deterministic evidence verifier (runs inside server orchestration, never a 12th tool).

Carries the v1 proof rule verbatim:
- Absence ('removed') is proven ONLY when:
  1. the target permalink redirects away or clearly reports not found/deleted, AND
  2. the profile's stated post count is readable and > 0, AND
  3. the number of rendered post anchors equals that stated count, AND
  4. the target URL is absent from those anchors.
- A partial grid, an unreadable count, or a zero count yields 'unknown'.
- A permalink still rendering post content yields 'still_visible'.
Every row written records verified_by='verifier' so provenance is explicit.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from backend.agents.approval_gate import LiveApprovalGate
from backend.agents.events import RunEventBus
from backend.db.models import ResultRecord
from backend.db.repository import RunRepository
from backend.tools.browser import BrowserSession

_NOT_FOUND_MARKERS = (
    "page not found",
    "this post was deleted",
    "this post doesn’t exist",
    "this post doesn't exist",
    "content isn't available",
    "sorry, this page isn't available",
    "sorry, this post was deleted",
    "404",
)

_PROFILE_CHECK_JS = r"""
() => {
  const countEl = document.querySelector('[data-post-count]');
  let statedCount = null;
  if (countEl) {
    const raw = countEl.getAttribute('data-post-count');
    const n = Number(raw);
    if (Number.isInteger(n) && n >= 0) statedCount = n;
  }
  const anchorEls = Array.from(document.querySelectorAll('a[data-post-anchor][href]'));
  const anchors = anchorEls.map((a) => a.href);
  return { statedCount, anchors, anchorCount: anchors.length };
}
"""


def _is_non_item_profile_url(target_url: str, profile_url: str | None) -> bool:
    """Return True when target_url is a profile/root/listing page rather than a post permalink."""
    if profile_url and target_url.rstrip("/") == profile_url.rstrip("/"):
        return True
    parsed = urlparse(target_url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return True
    if host in ("x.com", "twitter.com", "mobile.twitter.com"):
        return "status" not in parts
    if host == "instagram.com":
        return not any(seg in parts for seg in ("p", "reel", "reels", "tv"))
    if host == "reddit.com":
        return "comments" not in parts
    return False


async def _verify_single_target(
    session: BrowserSession,
    target_url: str,
    profile_url: str | None,
) -> tuple[str, str]:
    if _is_non_item_profile_url(target_url, profile_url):
        return (
            "unknown",
            f"Target URL {target_url} is a profile or listing page rather than an individual post permalink; "
            "HTTP 200 cannot prove whether the post is still visible.",
        )

    page = session.page
    try:
        resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
    except Exception as exc:
        return "unknown", f"Could not load target permalink for verification: {exc}"

    status = resp.status if resp is not None else None
    final_url = page.url
    redirected_away = final_url.rstrip("/") != target_url.rstrip("/")
    body_text = (await page.evaluate("() => (document.body ? document.body.innerText : '')") or "").lower()
    has_not_found = (status == 404) or any(m in body_text for m in _NOT_FOUND_MARKERS)

    if not redirected_away and not has_not_found:
        return (
            "still_visible",
            f"Permalink {final_url} responded HTTP {status} without redirect or deletion notice.",
        )

    # Permalink appears gone — now apply the strict v1 profile proof rule.
    if not profile_url:
        return (
            "unknown",
            f"Permalink gone (status={status}, final_url={final_url}) but no profile_url was provided to verify post count.",
        )

    try:
        await page.goto(profile_url, wait_until="domcontentloaded", timeout=15000)
        profile_info = await page.evaluate(_PROFILE_CHECK_JS)
    except Exception as exc:
        return "unknown", f"Permalink gone, but profile check failed: {exc}"

    stated = profile_info.get("statedCount")
    anchors = profile_info.get("anchors") or []
    anchor_count = int(profile_info.get("anchorCount") or 0)

    if stated is None:
        return (
            "unknown",
            "Profile stated post count is unreadable (no [data-post-count] fixture marker; "
            "no real-platform verifier adapter implemented yet); cannot prove absence.",
        )
    if stated == 0:
        return "unknown", "Profile stated post count is zero; cannot prove absence."
    if anchor_count != stated:
        return (
            "unknown",
            f"Partial profile grid: stated count={stated}, rendered anchors={anchor_count}.",
        )
    if any(target_url.rstrip("/") == a.rstrip("/") for a in anchors):
        return "still_visible", f"Target URL still present among {anchor_count} rendered profile anchors."

    return (
        "removed",
        f"Permalink gone (status={status}, final_url={final_url}); profile stated count={stated} "
        f"equals rendered anchors={anchor_count}; target absent from all anchors.",
    )


async def verify_targets(
    *,
    session: BrowserSession,
    repo: RunRepository,
    run_id: str,
    targets: list[dict[str, Any]],
    gate: LiveApprovalGate | None = None,
    event_bus: RunEventBus | None = None,
) -> list[ResultRecord]:
    """Verify each approved target using the same bound BrowserSession before teardown."""
    records: list[ResultRecord] = []
    for t in targets:
        url = str(t["url"])
        platform = str(t.get("platform") or "unknown")
        profile_url = t.get("profile_url")
        approval_id = t.get("approval_id")

        verdict, evidence = await _verify_single_target(session, url, profile_url)
        rec = repo.record_result(
            ResultRecord(
                run_id=run_id,
                approval_id=approval_id,
                target_url=url,
                platform=platform,
                verdict=verdict,  # type: ignore[arg-type]
                evidence=evidence,
                verified_by="verifier",
            )
        )
        records.append(rec)
        if gate is not None:
            gate.record_verification(url, verdict=verdict, evidence=evidence)
        if event_bus is not None:
            await event_bus.publish(run_id, "result", rec.model_dump(mode="json"))
    return records
