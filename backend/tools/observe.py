"""Accessibility-tree flattening, pruning, stable refs, and DOM-drift detection.

This is the heart of Terminator v2's tool surface:
- Flattens Chromium's real Accessibility Tree via CDP Accessibility.getFullAXTree.
- Keeps interactive elements, landmarks/structure, and meaningful text.
- Drops empty containers, presentation wrappers, and hidden/ignored nodes.
- Assigns deterministic stable refs with zero CSS/XPath exposure.
- Verifies target node identity AND pruned tree integrity before click/type,
  failing loudly with StaleRefError whenever the DOM drifted after observe().
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from backend.tools.models import ElementNode, ObserveResult, StaleRefError

INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "option",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "spinbutton",
        "tab",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "treeitem",
    }
)

LANDMARK_ROLES = frozenset(
    {
        "banner",
        "navigation",
        "main",
        "complementary",
        "contentinfo",
        "region",
        "search",
        "form",
        "dialog",
        "alertdialog",
        "article",
        "list",
        "listitem",
        "table",
        "row",
        "columnheader",
        "rowheader",
        "gridcell",
        "heading",
        "alert",
        "status",
    }
)

# Roles whose visible StaticText descendants are already represented by the element's accessible name.
NAME_ABSORBING_ROLES = frozenset(
    {
        "button",
        "link",
        "heading",
        "option",
        "tab",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "checkbox",
        "radio",
        "switch",
        "columnheader",
        "rowheader",
    }
)

# Wrapper roles dropped when unnamed (children are still traversed).
CONTAINER_ROLES = frozenset(
    {
        "generic",
        "none",
        "presentation",
        "group",
        "paragraph",
        "Section",
        "section",
        "Iframe",
        "IframePresentational",
        "LabelText",
        "Legend",
        "LineBreak",
        "InlineTextBox",
        "RootWebArea",
        "WebArea",
        "LayoutTable",
        "LayoutTableRow",
        "LayoutTableCell",
    }
)

TRACKED_STATE_PROPERTIES = (
    "disabled",
    "checked",
    "expanded",
    "selected",
    "pressed",
    "required",
    "readonly",
    "focused",
    "modal",
    "level",
    "multiselectable",
    "invalid",
)


@dataclass(frozen=True)
class InternalRefEntry:
    """Internal snapshot record used to verify DOM stability before actions."""

    ref: str
    index: int
    backend_dom_node_id: int | None
    role: str
    name: str
    state: dict[str, Any]
    url: str
    snapshot_hash: str
    in_dialog: bool = False
    parent_path: str = ""
    subtree_hash: str = ""


@dataclass
class ObserveSnapshot:
    """Complete result of an observe() call including internal verification index."""

    result: ObserveResult
    entries_by_ref: dict[str, InternalRefEntry]
    dialog_refs: frozenset[str] = frozenset()


def _ax_value(node: dict[str, Any], field: str) -> Any:
    raw = node.get(field)
    if isinstance(raw, dict):
        return raw.get("value")
    return raw


def _normalize_text(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(str(text).split())


def _extract_state(node: dict[str, Any], role: str) -> dict[str, Any]:
    state: dict[str, Any] = {}
    props = node.get("properties") or []
    for prop in props:
        prop_name = prop.get("name")
        if prop_name not in TRACKED_STATE_PROPERTIES:
            continue
        val_obj = prop.get("value") or {}
        val = val_obj.get("value")
        # Only emit meaningful non-default states to keep output crisp and stable.
        if prop_name in ("disabled", "selected", "pressed", "required", "readonly", "focused", "modal", "multiselectable"):
            if val is True:
                state[prop_name] = True
        elif prop_name == "expanded":
            if isinstance(val, bool):
                state[prop_name] = val
        elif prop_name == "checked":
            if val in (True, "true"):
                state[prop_name] = True
            elif val in (False, "false"):
                state[prop_name] = False
            elif val == "mixed":
                state[prop_name] = "mixed"
        elif prop_name == "invalid":
            if val and val != "false":
                state[prop_name] = val
        elif prop_name == "level" and val is not None:
            state[prop_name] = val

    # Include current value for value-bearing controls.
    if role in ("textbox", "searchbox", "combobox", "spinbutton", "slider"):
        val = _ax_value(node, "value")
        if val is not None and str(val) != "":
            state["value"] = str(val)

    return state


def _stable_ref(parent_path: str, role: str, name: str, occurrence: int) -> str:
    payload = f"{parent_path}|{role}|{name}|{occurrence}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]
    return f"r{digest}"


def _snapshot_hash(url: str, title: str, entries: list[tuple[str, str, str, dict[str, Any], int | None]]) -> str:
    hasher = hashlib.sha256()
    hasher.update(url.encode("utf-8"))
    hasher.update(b"\n")
    hasher.update(title.encode("utf-8"))
    hasher.update(b"\n")
    for ref, role, name, state, backend_id in entries:
        state_items = ",".join(f"{k}={state[k]!r}" for k in sorted(state))
        hasher.update(f"{ref}|{role}|{name}|{state_items}|{backend_id}\n".encode("utf-8"))
    return hasher.hexdigest()[:16]


def build_observe_snapshot(ax_nodes: list[dict[str, Any]], *, url: str, title: str) -> ObserveSnapshot:
    """Flatten and prune a CDP Accessibility.getFullAXTree node list into an ObserveSnapshot."""
    nodes_by_id: dict[str, dict[str, Any]] = {}
    has_parent: set[str] = set()

    for node in ax_nodes:
        node_id = str(node.get("nodeId", ""))
        nodes_by_id[node_id] = node
        for child_id in node.get("childIds") or []:
            has_parent.add(str(child_id))

    roots = [nid for nid in nodes_by_id if nid not in has_parent]
    if not roots and ax_nodes:
        roots = [str(ax_nodes[0].get("nodeId", ""))]

    raw_items: list[tuple[str, str, str, dict[str, Any], int, int | None, bool, str]] = []
    sibling_counts: dict[tuple[str, str, str], int] = {}

    def walk(
        node_id: str,
        depth: int,
        parent_path: str,
        absorbed_ancestor_name: str | None,
        in_dialog: bool = False,
    ) -> None:
        node = nodes_by_id.get(node_id)
        if not node:
            return

        role = str(_ax_value(node, "role") or "").strip()
        role_lower = role.lower()
        name = _normalize_text(_ax_value(node, "name"))
        ignored = bool(node.get("ignored", False))
        child_ids = [str(cid) for cid in (node.get("childIds") or [])]

        # Explicit hidden check in properties (defensive in case Chromium keeps a node).
        props = node.get("properties") or []
        is_hidden_prop = any(
            p.get("name") == "hidden" and (p.get("value") or {}).get("value") is True
            for p in props
        )
        if is_hidden_prop:
            return

        # Skip Chromium-ignored nodes EXCEPT still inspect their children, because
        # Blink often flags layout wrappers ignored while child controls remain accessible.
        if ignored:
            for cid in child_ids:
                walk(cid, depth, parent_path, absorbed_ancestor_name, in_dialog)
            return

        # Drop purely structural/inline-box leaves.
        if role_lower in ("inlinetextbox", "linebreak"):
            return

        # If this node is StaticText, keep it unless its text duplicates an absorbing ancestor.
        if role_lower == "statictext":
            if not name:
                return
            if absorbed_ancestor_name and name == absorbed_ancestor_name:
                return
            if absorbed_ancestor_name and name in absorbed_ancestor_name:
                return
            key = (parent_path, "text", name)
            occ = sibling_counts.get(key, 0)
            sibling_counts[key] = occ + 1
            ref = _stable_ref(parent_path, "text", name, occ)
            raw_items.append((ref, "text", name, {}, depth, node.get("backendDOMNodeId"), in_dialog, parent_path))
            return

        # Interactive elements: ALWAYS keep (even with empty name, for icon-only controls!).
        if role_lower in INTERACTIVE_ROLES:
            state = _extract_state(node, role_lower)
            key = (parent_path, role_lower, name)
            occ = sibling_counts.get(key, 0)
            sibling_counts[key] = occ + 1
            ref = _stable_ref(parent_path, role_lower, name, occ)
            raw_items.append((ref, role_lower, name, state, depth, node.get("backendDOMNodeId"), in_dialog, parent_path))

            # Recurse into children only for composite interactive widgets like combobox/listbox
            # so options remain observable; skip redundant StaticText inside simple buttons/links.
            if role_lower in ("combobox", "listbox", "radiogroup"):
                next_path = f"{parent_path}/{ref}"
                for cid in child_ids:
                    walk(cid, depth + 1, next_path, name or absorbed_ancestor_name, in_dialog)
            else:
                next_absorbed = name if role_lower in NAME_ABSORBING_ROLES else absorbed_ancestor_name
                if role_lower not in NAME_ABSORBING_ROLES:
                    next_path = f"{parent_path}/{ref}"
                    for cid in child_ids:
                        walk(cid, depth + 1, next_path, next_absorbed, in_dialog)
            return

        # Landmarks & meaningful semantic containers: keep if they have content (name or emitted child).
        if role_lower in LANDMARK_ROLES:
            state = _extract_state(node, role_lower)
            # Headings with empty text are empty containers — drop them.
            if role_lower == "heading" and not name and not child_ids:
                return
            key = (parent_path, role_lower, name)
            occ = sibling_counts.get(key, 0)
            sibling_counts[key] = occ + 1
            ref = _stable_ref(parent_path, role_lower, name, occ)
            child_in_dialog = in_dialog or role_lower in ("dialog", "alertdialog")

            insert_at = len(raw_items)
            # Placeholder to preserve pre-order; removed if landmark turns out completely empty.
            raw_items.append((ref, role_lower, name, state, depth, node.get("backendDOMNodeId"), child_in_dialog, parent_path))
            child_start = len(raw_items)

            next_path = f"{parent_path}/{ref}"
            next_absorbed = name if (role_lower in NAME_ABSORBING_ROLES and name) else absorbed_ancestor_name
            for cid in child_ids:
                walk(cid, depth + 1, next_path, next_absorbed, child_in_dialog)

            has_emitted_children = len(raw_items) > child_start
            if not name and not has_emitted_children:
                # Drop empty landmark/container!
                del raw_items[insert_at]
            return

        # Generic/presentation/paragraph/root containers: transparent — never emit themselves,
        # just traverse children at the same depth so empty containers vanish completely.
        if role in CONTAINER_ROLES or role_lower in {r.lower() for r in CONTAINER_ROLES}:
            for cid in child_ids:
                walk(cid, depth, parent_path, absorbed_ancestor_name, in_dialog)
            return

        # Unknown semantic role (e.g., figure, time, img): keep only if named or has visible children.
        if name:
            state = _extract_state(node, role_lower)
            key = (parent_path, role_lower, name)
            occ = sibling_counts.get(key, 0)
            sibling_counts[key] = occ + 1
            ref = _stable_ref(parent_path, role_lower, name, occ)
            raw_items.append((ref, role_lower, name, state, depth, node.get("backendDOMNodeId"), in_dialog, parent_path))
            if role_lower not in ("img", "image"):
                next_path = f"{parent_path}/{ref}"
                for cid in child_ids:
                    walk(cid, depth + 1, next_path, name, in_dialog)
        else:
            for cid in child_ids:
                walk(cid, depth, parent_path, absorbed_ancestor_name, in_dialog)

    for root_id in roots:
        walk(root_id, 0, "", None, False)

    snap_hash = _snapshot_hash(
        url,
        title,
        [(r, role, name, state, bid) for r, role, name, state, _, bid, _, _ in raw_items],
    )

    # Wave 5 (5.4): compute scoped subtree hash per kept element (element + kept descendants only).
    subtree_hashes: dict[str, str] = {}
    for i, (ref, role, name, state, depth, bid, _in_dlg, _ppath) in enumerate(raw_items):
        h = hashlib.sha256()
        state_items = ",".join(f"{k}={state[k]!r}" for k in sorted(state))
        h.update(f"{ref}|{role}|{name}|{state_items}|{bid}\n".encode("utf-8"))
        for j in range(i + 1, len(raw_items)):
            c_ref, c_role, c_name, c_state, c_depth, c_bid, _c_dlg, _c_ppath = raw_items[j]
            if c_depth <= depth:
                break
            c_state_items = ",".join(f"{k}={c_state[k]!r}" for k in sorted(c_state))
            h.update(f"{c_depth - depth}:{c_ref}|{c_role}|{c_name}|{c_state_items}|{c_bid}\n".encode("utf-8"))
        subtree_hashes[ref] = h.hexdigest()[:16]

    elements: list[ElementNode] = []
    entries_by_ref: dict[str, InternalRefEntry] = {}
    dialog_refs: set[str] = set()
    for idx, (ref, role, name, state, depth, backend_id, in_dlg, ppath) in enumerate(raw_items, start=1):
        if role in ("dialog", "alertdialog"):
            dialog_refs.add(ref)
        elements.append(
            ElementNode(
                index=idx,
                ref=ref,
                role=role,
                name=name,
                state=state,
                depth=depth,
            )
        )
        entries_by_ref[ref] = InternalRefEntry(
            ref=ref,
            index=idx,
            backend_dom_node_id=backend_id,
            role=role,
            name=name,
            state=state,
            url=url,
            snapshot_hash=snap_hash,
            in_dialog=in_dlg,
            parent_path=ppath,
            subtree_hash=subtree_hashes[ref],
        )

    lines = [
        f"URL: {url}",
        f"Title: {title}",
        f"Snapshot: {snap_hash} ({len(elements)} elements)",
        "",
    ]
    lines.extend(el.format_line() for el in elements)

    return ObserveSnapshot(
        result=ObserveResult(
            url=url,
            title=title,
            snapshot_hash=snap_hash,
            element_count=len(elements),
            elements=elements,
            formatted="\n".join(lines),
        ),
        entries_by_ref=entries_by_ref,
        dialog_refs=frozenset(dialog_refs),
    )


def verify_ref_against_snapshot(
    ref: str,
    previous_snapshot: ObserveSnapshot | None,
    current_snapshot: ObserveSnapshot,
) -> InternalRefEntry:
    """Verify loudly that `ref` still refers to the exact unchanged element and page state.

    Raises StaleRefError if:
    - observe() has never been called
    - ref does not exist in the previous snapshot
    - URL changed since observe()
    - the pruned accessibility tree changed since observe() (insertions, removals,
      reordering, unexpected dialogs, renamed labels, state changes)
    - the underlying backend DOM node ID changed (element replaced in place)
    - the element index/slot changed
    """
    if previous_snapshot is None:
        raise StaleRefError(
            f"Cannot act on ref '{ref}': observe() has not been called yet.",
            ref=ref,
            reasons=["no_prior_observe"],
        )

    prev_entry = previous_snapshot.entries_by_ref.get(ref)
    if prev_entry is None:
        raise StaleRefError(
            f"Unknown ref '{ref}': not present in the last observe() snapshot.",
            ref=ref,
            reasons=["unknown_ref"],
        )

    reasons: list[str] = []
    if current_snapshot.result.url != prev_entry.url:
        reasons.append(f"url_changed ({prev_entry.url} -> {current_snapshot.result.url})")

    curr_entry = current_snapshot.entries_by_ref.get(ref)
    if curr_entry is None:
        reasons.append("element_missing_from_current_tree")
    else:
        if curr_entry.backend_dom_node_id != prev_entry.backend_dom_node_id:
            reasons.append(
                f"dom_node_replaced ({prev_entry.backend_dom_node_id} -> {curr_entry.backend_dom_node_id})"
            )
        if curr_entry.role != prev_entry.role:
            reasons.append(f"role_changed ({prev_entry.role} -> {curr_entry.role})")
        if curr_entry.name != prev_entry.name:
            reasons.append(f"name_changed ({prev_entry.name!r} -> {curr_entry.name!r})")
        if curr_entry.state != prev_entry.state:
            reasons.append(f"state_changed ({prev_entry.state!r} -> {curr_entry.state!r})")
        if curr_entry.parent_path != prev_entry.parent_path:
            reasons.append(f"path_changed ({prev_entry.parent_path!r} -> {curr_entry.parent_path!r})")
        if curr_entry.subtree_hash != prev_entry.subtree_hash:
            reasons.append(f"subtree_changed ({prev_entry.subtree_hash} -> {curr_entry.subtree_hash})")

    # Wave 5 (5.4): unrelated feed churn elsewhere on the page must NOT block clicks,
    # but a newly appearing dialog/alertdialog still intercepts interaction.
    new_dialogs = current_snapshot.dialog_refs - previous_snapshot.dialog_refs
    if new_dialogs and not (curr_entry and curr_entry.in_dialog):
        reasons.append(f"unexpected_dialog ({', '.join(sorted(new_dialogs))})")

    if reasons:
        raise StaleRefError(
            f"DOM changed since observe() — refusing to act on ref '{ref}' "
            f"({prev_entry.role} {prev_entry.name!r}). Reasons: {'; '.join(reasons)}. "
            "Call observe() again before retrying.",
            ref=ref,
            reasons=reasons,
        )

    return curr_entry
