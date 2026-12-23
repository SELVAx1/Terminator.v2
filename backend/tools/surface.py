"""The universal Terminator v2 tool surface.

MUST remain completely platform-agnostic. Never add platform-specific tools,
selectors, or workflows here. Exactly these 11 tools exist:
  1. goto(url)
  2. observe()
  3. click(ref)
  4. type(ref, text)
  5. press(key)
  6. scroll(direction, amount)
  7. wait_for(condition, timeout)
  8. wait(ms)
  9. screenshot()
 10. extract(schema)
 11. request_removal(targets)
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any, Literal

from backend.tools.gating import (
    ACTIVATION_KEYS as _ACTIVATION_KEYS,
    CANCEL_NAME_RE as _CANCEL_NAME_RE,
    DESTRUCTIVE_NAME_RE as _DESTRUCTIVE_NAME_RE,
    SINGLE_CLICK_UNDO_RE as _SINGLE_CLICK_UNDO_RE,
    check_gate_default_deny,
    is_safe_dialog_dismiss,
    is_safe_link_navigation,
)

_ELEMENT_HAS_HREF_JS = """function() {
    const tag = (this.tagName || '').toLowerCase();
    if (tag !== 'a') return false;
    const href = this.getAttribute('href');
    if (!href) return false;
    const trimmed = href.trim();
    return Boolean(trimmed && !trimmed.toLowerCase().startsWith('javascript:'));
}"""

_ELEMENT_HREF_JS = """function() {
    const tag = (this.tagName || '').toLowerCase();
    if (tag !== 'a') return null;
    const raw = this.getAttribute('href');
    if (!raw) return null;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith('#') || trimmed.toLowerCase().startsWith('javascript:')) return null;
    return this.href || trimmed;
}"""

# Walk up from a DOM node to find the owning item permalink (never trusting profile/author links
# when a real item permalink exists inside the same article/listitem/row).
_OWNING_ITEM_URL_JS = """function(fallbackUrl) {
    const pickBestAnchor = (item) => {
        const attrUrl = item.getAttribute('data-item-url');
        if (attrUrl) return attrUrl;
        const explicitAnchor = item.querySelector('a[data-post-anchor][href]');
        if (explicitAnchor && explicitAnchor.href) return explicitAnchor.href;
        const anchors = Array.from(item.querySelectorAll('a[href]')).filter((a) => {
            const h = (a.getAttribute('href') || '').trim().toLowerCase();
            return h && !h.startsWith('#') && !h.startsWith('javascript:');
        });
        const timeAnchor = anchors.find((a) => Boolean(a.querySelector('time')));
        if (timeAnchor && timeAnchor.href) return timeAnchor.href;
        const permalinkAnchor = anchors.find((a) => /\\/(status|statuses|p|reel|reels|tv|comments|posts|photo|video)\\/[^/]+/i.test(a.pathname || ''));
        if (permalinkAnchor && permalinkAnchor.href) return permalinkAnchor.href;
        const deeperAnchor = anchors.find((a) => (a.pathname || '').split('/').filter(Boolean).length >= 2);
        if (deeperAnchor && deeperAnchor.href) return deeperAnchor.href;
        if (anchors[0] && anchors[0].href) return anchors[0].href;
        return null;
    };
    const item = this.closest && this.closest('article, [role="article"], li, [role="listitem"], tr');
    if (item) {
        const best = pickBestAnchor(item);
        if (best) return best;
    }
    if (this.tagName && this.tagName.toLowerCase() === 'a' && this.href) {
        return this.href;
    }
    return fallbackUrl;
}"""

_ACTIVE_ELEMENT_INFO_JS = """(fallbackUrl) => {
    const el = document.activeElement;
    if (!el || el === document.body || el === document.documentElement) {
        return { role: 'body', name: '', in_dialog: false, owner_url: fallbackUrl };
    }
    const role = (el.getAttribute('role') || el.tagName || '').toLowerCase();
    const name = (el.getAttribute('aria-label') || el.innerText || el.textContent || '').trim();
    const inDialog = Boolean(el.closest && el.closest('[role="dialog"], [role="alertdialog"]'));
    let ownerUrl = fallbackUrl;
    const item = el.closest && el.closest('article, [role="article"], li, [role="listitem"], tr');
    if (item) {
        const attrUrl = item.getAttribute('data-item-url');
        if (attrUrl) {
            ownerUrl = attrUrl;
        } else {
            const explicitAnchor = item.querySelector('a[data-post-anchor][href]');
            if (explicitAnchor && explicitAnchor.href) {
                ownerUrl = explicitAnchor.href;
            } else {
                const anchors = Array.from(item.querySelectorAll('a[href]')).filter((a) => {
                    const h = (a.getAttribute('href') || '').trim().toLowerCase();
                    return h && !h.startsWith('#') && !h.startsWith('javascript:');
                });
                const timeAnchor = anchors.find((a) => Boolean(a.querySelector('time')));
                const permalinkAnchor = anchors.find((a) => /\\/(status|statuses|p|reel|reels|tv|comments|posts|photo|video)\\/[^/]+/i.test(a.pathname || ''));
                const deeperAnchor = anchors.find((a) => (a.pathname || '').split('/').filter(Boolean).length >= 2);
                const chosen = timeAnchor || permalinkAnchor || deeperAnchor || anchors[0];
                if (chosen && chosen.href) ownerUrl = chosen.href;
            }
        }
    }
    return { role, name, in_dialog: inDialog, owner_url: ownerUrl };
}"""

from backend.tools.browser import BrowserSession
from backend.tools.gate import ApprovalGate, UnconfiguredApprovalGate
from backend.tools.models import (
    ActionResult,
    ExtractResult,
    ObserveResult,
    RemovalGateResult,
    RemovalTarget,
    ScreenshotResult,
    ToolError,
)
from backend.tools.observe import (
    ObserveSnapshot,
    build_observe_snapshot,
    verify_ref_against_snapshot,
)

TOOL_NAMES: tuple[str, ...] = (
    "goto",
    "observe",
    "click",
    "type",
    "press",
    "scroll",
    "wait_for",
    "wait",
    "screenshot",
    "extract",
    "request_removal",
)

# Generic semantic DOM collector used by extract(schema). Zero platform-specific selectors.
_GENERIC_EXTRACT_JS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
    const style = window.getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
  };
  const headings = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6'))
    .filter(isVisible)
    .map((h) => ({ level: Number(h.tagName.slice(1)), text: clean(h.innerText) }))
    .filter((h) => h.text);
  const links = Array.from(document.querySelectorAll('a[href]'))
    .filter(isVisible)
    .map((a) => ({ text: clean(a.innerText || a.getAttribute('aria-label')), url: a.href }))
    .filter((l) => l.text || l.url);
  const records = Array.from(document.querySelectorAll('article, [role="article"], li, [role="listitem"], tr'))
    .filter(isVisible)
    .map((el) => {
      const headingEl = el.querySelector('h1,h2,h3,h4,h5,h6');
      const timeEl = el.querySelector('time');
      const linkEl = el.querySelector('a[href]');
      const text = clean(el.innerText);
      return {
        tag: el.tagName.toLowerCase(),
        title: headingEl ? clean(headingEl.innerText) : null,
        text,
        date: timeEl ? (timeEl.getAttribute('datetime') || clean(timeEl.innerText)) : null,
        date_text: timeEl ? clean(timeEl.innerText) : null,
        url: linkEl ? linkEl.href : null,
        links: Array.from(el.querySelectorAll('a[href]')).filter(isVisible).map((a) => ({
          text: clean(a.innerText || a.getAttribute('aria-label')),
          url: a.href,
        })),
      };
    })
    .filter((r) => r.text);
  const articles = records.filter((r) => r.tag === 'article');
  const fields = Array.from(document.querySelectorAll('input, textarea, select'))
    .filter(isVisible)
    .map((el) => {
      let label = el.getAttribute('aria-label') || '';
      if (!label && el.id) {
        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lbl) label = clean(lbl.innerText);
      }
      if (!label) label = el.getAttribute('placeholder') || el.name || '';
      return {
        label: clean(label),
        type: el.type || el.tagName.toLowerCase(),
        value: el.type === 'checkbox' || el.type === 'radio' ? Boolean(el.checked) : String(el.value || ''),
      };
    });
  return {
    url: location.href,
    title: document.title || '',
    heading: headings.length ? headings[0].text : null,
    headings,
    links,
    articles,
    records,
    fields,
    text: clean(document.body ? document.body.innerText : ''),
  };
}
"""


def _extract_field_from_record(field_name: str, field_schema: dict[str, Any], record: dict[str, Any]) -> tuple[bool, Any]:
    key = field_name.lower()
    expected_type = field_schema.get("type")

    if key in ("url", "href", "link", "permalink"):
        val = record.get("url")
        return (val is not None, val)
    if key in ("title", "heading", "name", "subject"):
        val = record.get("title") or record.get("text")
        return (val is not None, val)
    if key in ("text", "content", "body", "description", "summary", "message"):
        val = record.get("text")
        return (val is not None, val)
    if key in ("date", "time", "timestamp", "datetime", "created_at", "posted_at"):
        val = record.get("date") or record.get("date_text")
        return (val is not None, val)
    if key == "links" and expected_type == "array":
        return (True, record.get("links") or [])
    return (False, None)


def _extract_from_page_data(schema: dict[str, Any], page_data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        # Return raw structured semantic snapshot when caller supplies an empty/generic schema.
        return (
            {
                "url": page_data["url"],
                "title": page_data["title"],
                "headings": page_data["headings"],
                "articles": page_data["articles"],
                "links": page_data["links"],
            },
            [],
        )

    out: dict[str, Any] = {}
    unmatched: list[str] = []

    for prop_name, prop_schema in properties.items():
        if not isinstance(prop_schema, dict):
            unmatched.append(prop_name)
            out[prop_name] = None
            continue
        key = prop_name.lower()
        prop_type = prop_schema.get("type")

        if prop_type == "array":
            item_schema = prop_schema.get("items") or {}
            if key in ("links",):
                out[prop_name] = page_data["links"]
            elif key in ("headings",):
                out[prop_name] = (
                    [h["text"] for h in page_data["headings"]]
                    if item_schema.get("type") == "string"
                    else page_data["headings"]
                )
            elif key in ("fields", "inputs", "controls"):
                out[prop_name] = page_data["fields"]
            elif key in ("posts", "articles", "items", "entries", "records", "rows"):
                source = page_data["articles"] if page_data["articles"] else page_data["records"]
                item_props = item_schema.get("properties") if isinstance(item_schema, dict) else None
                if isinstance(item_props, dict):
                    rows = []
                    for rec in source:
                        row: dict[str, Any] = {}
                        for ik, isch in item_props.items():
                            matched, val = _extract_field_from_record(ik, isch if isinstance(isch, dict) else {}, rec)
                            row[ik] = val
                            if not matched and ik not in unmatched:
                                unmatched.append(f"{prop_name}[].{ik}")
                        rows.append(row)
                    out[prop_name] = rows
                elif item_schema.get("type") == "string":
                    out[prop_name] = [r["text"] for r in source]
                else:
                    out[prop_name] = source
            else:
                out[prop_name] = []
                unmatched.append(prop_name)
        elif key in ("url", "page_url", "location"):
            out[prop_name] = page_data["url"]
        elif key in ("title", "page_title"):
            out[prop_name] = page_data["title"]
        elif key in ("heading", "h1"):
            out[prop_name] = page_data["heading"]
        elif key in ("text", "body", "content", "page_text"):
            out[prop_name] = page_data["text"]
        elif key in ("count", "total", "post_count", "article_count", "item_count"):
            source = page_data["articles"] if page_data["articles"] else page_data["records"]
            out[prop_name] = len(source)
        else:
            out[prop_name] = None
            unmatched.append(prop_name)

    return out, unmatched


class UniversalToolSurface:
    """Platform-agnostic browser tool surface driven by an LLM agent."""

    def __init__(
        self,
        session: BrowserSession,
        *,
        approval_gate: ApprovalGate | None = None,
    ) -> None:
        self._session = session
        self._approval_gate: ApprovalGate = approval_gate or UnconfiguredApprovalGate()
        self._last_snapshot: ObserveSnapshot | None = None
        self._last_opened_item_url: str | None = None

    def tool_names(self) -> tuple[str, ...]:
        """Return the exact invariant list of universal tool names."""
        return TOOL_NAMES

    async def _capture_snapshot(self, *, include_hrefs: bool = False) -> ObserveSnapshot:
        page = self._session.page
        ax_nodes = await self._session.get_full_ax_tree()
        title = await page.title()
        snapshot = build_observe_snapshot(ax_nodes, url=page.url, title=title)
        if include_hrefs:
            await self._enrich_link_hrefs(snapshot)
        return snapshot

    async def _enrich_link_hrefs(self, snapshot: ObserveSnapshot) -> None:
        targets = [
            el
            for el in snapshot.result.elements
            if el.role in ("link", "tab")
            and snapshot.entries_by_ref.get(el.ref) is not None
            and snapshot.entries_by_ref[el.ref].backend_dom_node_id is not None
        ][:60]
        if not targets:
            return

        async def _read_one(backend_node_id: int) -> str | None:
            try:
                val = await self._session.call_on_backend_node(backend_node_id, _ELEMENT_HREF_JS, [])
                return str(val) if isinstance(val, str) and val.strip() else None
            except Exception:
                return None

        hrefs = await asyncio.gather(
            *(_read_one(snapshot.entries_by_ref[el.ref].backend_dom_node_id) for el in targets)  # type: ignore[arg-type]
        )
        changed = False
        for el, href in zip(targets, hrefs):
            if href:
                el.href = href
                changed = True
        if changed:
            lines = [
                f"URL: {snapshot.result.url}",
                f"Title: {snapshot.result.title}",
                f"Snapshot: {snapshot.result.snapshot_hash} ({len(snapshot.result.elements)} elements)",
                "",
            ]
            lines.extend(el.format_line() for el in snapshot.result.elements)
            snapshot.result.formatted = "\n".join(lines)

    # 1. goto(url)
    async def goto(self, url: str) -> ActionResult:
        """Navigate the browser to a URL and invalidate any previous observe snapshot."""
        if not url or not isinstance(url, str):
            raise ToolError("goto(url) requires a non-empty URL string.")
        page = self._session.page
        self._last_snapshot = None
        self._last_opened_item_url = None
        response = await page.goto(url, wait_until="domcontentloaded")
        status = response.status if response is not None else None
        return ActionResult(
            ok=True,
            action="goto",
            url=page.url,
            details={"status": status, "title": await page.title()},
        )

    # 2. observe()
    async def observe(self) -> ObserveResult:
        """Capture and return the pruned accessibility tree with stable refs and real link hrefs."""
        snapshot = await self._capture_snapshot(include_hrefs=True)
        self._last_snapshot = snapshot
        return snapshot.result

    async def _resolve_owner_url(self, backend_node_id: int, fallback_url: str) -> str:
        try:
            owner = await self._session.call_on_backend_node(
                backend_node_id, _OWNING_ITEM_URL_JS, [fallback_url]
            )
            if isinstance(owner, str) and owner:
                return owner
        except Exception:
            pass
        return fallback_url

    async def _element_has_href(self, backend_node_id: int) -> bool:
        try:
            res = await self._session.call_on_backend_node(
                backend_node_id, _ELEMENT_HAS_HREF_JS, []
            )
            return bool(res)
        except Exception:
            return False

    def _check_gate_default_deny(
        self,
        *,
        action: str,
        ref: str | None,
        role: str,
        name: str,
        in_dialog: bool,
        owner_url: str,
        page_url: str,
        has_href: bool = False,
    ) -> str:
        """Wave 1 (1.1, 1.2, 1.3): default-deny keyed to owning item permalink URL."""
        return check_gate_default_deny(
            self._approval_gate,
            action=action,
            ref=ref,
            role=role,
            name=name,
            in_dialog=in_dialog,
            owner_url=owner_url,
            page_url=page_url,
            has_href=has_href,
        )

    # 3. click(ref)
    async def click(self, ref: str) -> ActionResult:
        """Click the element identified by `ref`, enforcing default-deny item-scoped approval."""
        current = await self._capture_snapshot()
        entry = verify_ref_against_snapshot(ref, self._last_snapshot, current)

        if entry.state.get("disabled"):
            raise ToolError(
                f"Cannot click ref '{ref}' ({entry.role} {entry.name!r}): element is disabled."
            )
        if entry.backend_dom_node_id is None:
            raise ToolError(
                f"Cannot click ref '{ref}': element has no resolvable DOM node."
            )

        current_url = current.result.url
        owner_url = await self._resolve_owner_url(entry.backend_dom_node_id, current_url)
        role_l = entry.role.lower()
        # Portal menus/dialogs attach to document.body outside <article>; reuse the exact
        # approved item whose menu/options control was just opened (never any unapproved item).
        if (
            owner_url == current_url
            and self._last_opened_item_url
            and (role_l in ("menuitem", "menuitemcheckbox", "menuitemradio") or entry.in_dialog)
            and self._approval_gate.is_url_approved(self._last_opened_item_url)
            and self._approval_gate.approval_state(self._last_opened_item_url) not in (None, "acted")
        ):
            owner_url = self._last_opened_item_url
        has_href = (
            await self._element_has_href(entry.backend_dom_node_id)
            if role_l == "tab"
            else False
        )
        target_key = self._check_gate_default_deny(
            action="click",
            ref=ref,
            role=entry.role,
            name=entry.name,
            in_dialog=entry.in_dialog,
            owner_url=owner_url,
            page_url=current_url,
            has_href=has_href,
        )
        target_state = self._approval_gate.approval_state(target_key)
        name_matches_destructive = bool(_DESTRUCTIVE_NAME_RE.search(entry.name or ""))
        is_single_undo = bool(_SINGLE_CLICK_UNDO_RE.search(entry.name or "")) and not entry.in_dialog

        is_dialog_commit = (
            entry.in_dialog
            and not _CANCEL_NAME_RE.search(entry.name or "")
            and target_state == "armed"
        )
        is_menu_arm = name_matches_destructive and not is_single_undo and target_state == "unarmed"

        is_safe_bypass = is_safe_link_navigation(
            action="click",
            role=entry.role,
            name=entry.name,
            has_href=has_href,
        ) or is_safe_dialog_dismiss(
            action="click",
            role=entry.role,
            name=entry.name,
            in_dialog=entry.in_dialog,
        )
        if not is_safe_bypass:
            if (is_dialog_commit and target_state == "armed") or (
                is_single_undo and target_state in ("unarmed", "armed")
            ):
                self._approval_gate.mark_url_acted(target_key)
                if self._last_opened_item_url == target_key:
                    self._last_opened_item_url = None
            elif is_menu_arm and target_state == "unarmed":
                self._approval_gate.arm_approved_url(target_key)
                if target_key != current_url:
                    self._last_opened_item_url = target_key
            elif target_key != current_url and self._approval_gate.is_url_approved(target_key):
                self._last_opened_item_url = target_key

        await self._session.call_on_backend_node(
            entry.backend_dom_node_id,
            """function() {
                if (!this.isConnected) { throw new Error('Element is detached from DOM'); }
                this.scrollIntoView({ block: 'center', inline: 'nearest' });
                if (typeof this.focus === 'function') { this.focus(); }
                if (typeof this.click === 'function') {
                    this.click();
                } else {
                    this.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
                }
            }""",
        )
        self._last_snapshot = None
        return ActionResult(
            ok=True,
            action="click",
            url=self._session.page.url,
            details={"ref": ref, "role": entry.role, "name": entry.name, "item_url": target_key},
        )

    # 4. type(ref, text)
    async def type(self, ref: str, text: str) -> ActionResult:
        """Type text into the element identified by `ref`, failing loudly if the DOM changed since observe()."""
        current = await self._capture_snapshot()
        entry = verify_ref_against_snapshot(ref, self._last_snapshot, current)

        if entry.state.get("disabled"):
            raise ToolError(
                f"Cannot type into ref '{ref}' ({entry.role} {entry.name!r}): element is disabled."
            )
        if entry.state.get("readonly"):
            raise ToolError(
                f"Cannot type into ref '{ref}' ({entry.role} {entry.name!r}): element is readonly."
            )
        if entry.backend_dom_node_id is None:
            raise ToolError(
                f"Cannot type into ref '{ref}': element has no resolvable DOM node."
            )

        # Wave 1 (1.2): refuse focusing destructive/button/menuitem controls without live approval.
        if entry.role in ("button", "menuitem", "menuitemcheckbox", "menuitemradio") or _DESTRUCTIVE_NAME_RE.search(
            entry.name or ""
        ):
            current_url = current.result.url
            owner_url = await self._resolve_owner_url(entry.backend_dom_node_id, current_url)
            self._check_gate_default_deny(
                action="type",
                ref=ref,
                role=entry.role,
                name=entry.name,
                in_dialog=entry.in_dialog,
                owner_url=owner_url,
                page_url=current_url,
            )

        await self._session.call_on_backend_node(
            entry.backend_dom_node_id,
            """function(value) {
                if (!this.isConnected) { throw new Error('Element is detached from DOM'); }
                this.scrollIntoView({ block: 'center', inline: 'nearest' });
                if (typeof this.focus === 'function') { this.focus(); }
                if ('value' in this) {
                    const proto = Object.getPrototypeOf(this);
                    const desc = proto && Object.getOwnPropertyDescriptor(proto, 'value');
                    if (desc && desc.set) {
                        desc.set.call(this, '');
                    } else {
                        this.value = '';
                    }
                    this.dispatchEvent(new Event('input', { bubbles: true }));
                } else if (this.isContentEditable) {
                    this.textContent = '';
                }
            }""",
            [text],
        )
        await self._session.page.keyboard.type(text)
        self._last_snapshot = None
        return ActionResult(
            ok=True,
            action="type",
            url=self._session.page.url,
            details={"ref": ref, "role": entry.role, "name": entry.name, "length": len(text)},
        )

    # 5. press(key)
    async def press(self, key: str) -> ActionResult:
        """Press a keyboard key; activation keys (Enter/Space) enforce the same approval gate."""
        if not key or not isinstance(key, str):
            raise ToolError("press(key) requires a non-empty key name.")
        if key.strip().lower() in _ACTIVATION_KEYS:
            page_url = self._session.page.url
            active = await self._session.page.evaluate(_ACTIVE_ELEMENT_INFO_JS, page_url)
            role = str(active.get("role") or "").lower()
            name = str(active.get("name") or "")
            if role in ("button", "menuitem", "a", "link") or _DESTRUCTIVE_NAME_RE.search(name):
                self._check_gate_default_deny(
                    action=f"press({key})",
                    ref=None,
                    role=role,
                    name=name,
                    in_dialog=bool(active.get("in_dialog")),
                    owner_url=str(active.get("owner_url") or page_url),
                    page_url=page_url,
                )
        await self._session.page.keyboard.press(key)
        self._last_snapshot = None
        return ActionResult(
            ok=True,
            action="press",
            url=self._session.page.url,
            details={"key": key},
        )

    # 6. scroll(direction, amount)
    async def scroll(
        self,
        direction: Literal["up", "down", "left", "right"] = "down",
        amount: int = 500,
    ) -> ActionResult:
        """Scroll the viewport in a cardinal direction by `amount` pixels."""
        if direction not in ("up", "down", "left", "right"):
            raise ToolError(f"Invalid scroll direction '{direction}'. Use up, down, left, or right.")
        if amount < 0:
            raise ToolError("scroll amount must be non-negative.")

        dx = amount if direction == "right" else (-amount if direction == "left" else 0)
        dy = amount if direction == "down" else (-amount if direction == "up" else 0)
        page = self._session.page
        pos = await page.evaluate(
            """([dx, dy]) => {
                window.scrollBy(dx, dy);
                return { scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY) };
            }""",
            [dx, dy],
        )
        return ActionResult(
            ok=True,
            action="scroll",
            url=page.url,
            details={"direction": direction, "amount": amount, **pos},
        )

    # 7. wait_for(condition, timeout)
    async def wait_for(self, condition: str, timeout: int = 5000) -> ActionResult:
        """Wait until a generic condition holds on the current page.

        Supported semantic conditions (no platform coupling):
        - "text:<substring>"  -> wait until visible text appears in the pruned AX tree
        - "role:<role>:<name>" -> wait until an element with role (and optional name substring) appears
        - "url:<substring>"   -> wait until page URL contains substring
        - "<plain text>"      -> shorthand for "text:<plain text>"
        - "idle"              -> wait for networkidle
        """
        if not condition or not isinstance(condition, str):
            raise ToolError("wait_for(condition, timeout) requires a non-empty condition string.")
        if timeout <= 0:
            raise ToolError("wait_for timeout must be positive milliseconds.")

        page = self._session.page
        if condition == "idle":
            await page.wait_for_load_state("networkidle", timeout=timeout)
            return ActionResult(ok=True, action="wait_for", url=page.url, details={"condition": condition})

        deadline = time.monotonic() + (timeout / 1000.0)
        while True:
            if condition.startswith("url:"):
                needle = condition[4:]
                if needle in page.url:
                    return ActionResult(ok=True, action="wait_for", url=page.url, details={"condition": condition})
            elif condition.startswith("role:"):
                parts = condition.split(":", 2)
                target_role = parts[1].strip().lower()
                target_name = parts[2].strip().lower() if len(parts) > 2 else ""
                snap = await self._capture_snapshot()
                for el in snap.result.elements:
                    if el.role == target_role and (not target_name or target_name in el.name.lower()):
                        return ActionResult(
                            ok=True,
                            action="wait_for",
                            url=page.url,
                            details={"condition": condition, "matched_ref": el.ref, "matched_name": el.name},
                        )
            else:
                needle = condition[5:] if condition.startswith("text:") else condition
                needle_l = needle.lower()
                snap = await self._capture_snapshot()
                if any(needle_l in el.name.lower() for el in snap.result.elements):
                    return ActionResult(ok=True, action="wait_for", url=page.url, details={"condition": condition})

            if time.monotonic() >= deadline:
                raise ToolError(f"wait_for timed out after {timeout}ms waiting for condition: {condition!r}")
            await asyncio.sleep(0.05)

    # 8. wait(ms)
    async def wait(self, ms: int) -> ActionResult:
        """Pause execution for `ms` milliseconds."""
        if ms < 0:
            raise ToolError("wait(ms) must be non-negative.")
        await asyncio.sleep(ms / 1000.0)
        return ActionResult(
            ok=True,
            action="wait",
            url=self._session.page.url,
            details={"ms": ms},
        )

    # 9. screenshot()
    async def screenshot(self) -> ScreenshotResult:
        """Capture a PNG screenshot of the current viewport for controls without accessible names."""
        page = self._session.page
        raw_bytes = await page.screenshot(type="png", full_page=False)
        viewport = page.viewport_size or {"width": 0, "height": 0}
        return ScreenshotResult(
            url=page.url,
            mime_type="image/png",
            width=int(viewport.get("width", 0)),
            height=int(viewport.get("height", 0)),
            byte_length=len(raw_bytes),
            data_base64=base64.b64encode(raw_bytes).decode("ascii"),
        )

    # 10. extract(schema)
    async def extract(self, schema: dict[str, Any]) -> ExtractResult:
        """Extract structured data matching `schema` deterministically from the current page."""
        if not isinstance(schema, dict):
            raise ToolError("extract(schema) requires a JSON schema dict.")
        page = self._session.page
        page_data = await page.evaluate(_GENERIC_EXTRACT_JS)
        data, unmatched = _extract_from_page_data(schema, page_data)
        return ExtractResult(
            url=page_data["url"],
            title=page_data["title"],
            data=data,
            unmatched_fields=unmatched,
        )

    # 11. request_removal(targets)
    async def request_removal(self, targets: list[RemovalTarget | dict[str, Any]]) -> RemovalGateResult:
        """Propose explicit targets for user approval. NEVER deletes directly."""
        if not targets:
            raise ToolError("request_removal(targets) requires at least one explicit target.")
        parsed = [
            t if isinstance(t, RemovalTarget) else RemovalTarget.model_validate(t)
            for t in targets
        ]
        return await self._approval_gate.request_removal(parsed)
