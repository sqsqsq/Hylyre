"""Resolve rich selector predicates against a Hypium UI dump tree."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from hylyre.api.exceptions import (
    PlannedStepContractError,
    SelectorContractError,
    SelectorResolutionError,
    UnsafeActionTarget,
)
from hylyre.api.component_properties import BOOLEAN_PROPERTIES, observable_bool, property_value
from hylyre.api.selector_contract import normalize_match, text_matches
from hylyre.ui_dump_hints import parse_bounds_rect

_OVERLAY_TYPE_MARKERS = (
    "Sheet",
    "Dialog",
    "Popup",
    "Menu",
    "ModalWindow",
    "Overlay",
    "BindSheet",
)

_RICH_PREDICATE_KEYS = frozenset(
    {
        "scope",
        "within",
        "below",
        "above",
        "after",
        "before",
        "all",
        "index",
        "match",
        "visible",
        "clickable",
        "enabled",
        "scrollable",
        "checked",
        "checkable",
        "focused",
        "by_type",
        "scroll_into_view",
        "prefer_native_text",
    }
)

_MAX_ENABLED_ANCESTOR_AREA_RATIO = 0.85


@dataclass(frozen=True)
class ResolvedHit:
    center: tuple[int, int]
    tap_bounds: str
    attrs: dict[str, Any]
    overlay_rank: int
    depth: int
    tree_index: int
    type: str = ""
    text: str = ""
    id: str = ""
    key: str = ""
    clickable: bool = False
    enabled: bool = False
    requested_match: str | None = None
    effective_match: str = "contains"
    engine: str = "resolver"
    candidate_count: int = 0
    resolution_kind: str | None = None
    fragment_bounds: str | None = None
    node: dict[str, Any] | None = None

    def summary_row(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "text": self.text,
            "id": self.id,
            "key": self.key,
            "bounds": self.tap_bounds,
            "overlay_rank": self.overlay_rank,
            "center": list(self.center),
            "clickable": self.clickable,
            "enabled": self.enabled,
            "requested_match": self.requested_match,
            "effective_match": self.effective_match,
            "engine": self.engine,
            "candidate_count": self.candidate_count,
            "resolution_kind": self.resolution_kind,
            "fragment_bounds": self.fragment_bounds,
        }


@dataclass
class _FlatNode:
    node: dict[str, Any]
    attrs: dict[str, Any]
    depth: int
    tree_index: int
    overlay_rank: int
    parent_indices: tuple[int, ...]
    path_key: tuple[int, ...]


def has_rich_selector_fields(block: dict[str, Any]) -> bool:
    if not isinstance(block, dict):
        return False
    if block.get("all") is not None:
        return True
    if any(block.get(k) is not None for k in _RICH_PREDICATE_KEYS):
        return True
    base_count = sum(
        1 for k in ("by_text", "by_id", "by_type", "by_key", "x", "y") if block.get(k) is not None
    )
    return base_count > 1


def _attr_bool(attrs: dict[str, Any], key: str) -> bool:
    return str(attrs.get(key, "")).lower() == "true"


def _node_text(attrs: dict[str, Any]) -> str:
    return str(attrs.get("text") or attrs.get("originalText") or "").strip()


def _is_overlay_type(typ: str) -> bool:
    t = str(typ or "")
    return any(m in t for m in _OVERLAY_TYPE_MARKERS)


def _bounds_area(rect: tuple[int, int, int, int] | None) -> int:
    if rect is None:
        return 0
    x1, y1, x2, y2 = rect
    return max(0, x2 - x1) * max(0, y2 - y1)


def _center_of_bounds(bounds_s: str | None) -> tuple[int, int] | None:
    rect = parse_bounds_rect(bounds_s if isinstance(bounds_s, str) else None)
    if rect is None:
        return None
    x1, y1, x2, y2 = rect
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def _center_in_bounds(center: tuple[int, int], bounds_s: str) -> bool:
    rect = parse_bounds_rect(bounds_s if bounds_s else None)
    if rect is None:
        return False
    x, y = center
    x1, y1, x2, y2 = rect
    return x1 <= x <= x2 and y1 <= y <= y2


def _usable_bounds(bounds: str) -> tuple[int, int, int, int] | None:
    rect = parse_bounds_rect(bounds)
    return rect if _bounds_area(rect) else None


def _is_usable_tap_hit(hit: ResolvedHit) -> bool:
    return _usable_bounds(hit.tap_bounds) is not None and _center_in_bounds(
        hit.center, hit.tap_bounds
    )


def _inline_fragments(attrs: dict[str, Any]) -> list[dict[str, Any]]:
    """Read only explicit fragment metadata; never infer it from character ranges."""

    for key in ("inline_fragments", "fragments", "spans", "inline_targets"):
        raw = attrs.get(key)
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
    return []


def _has_explicit_inline_metadata(attrs: dict[str, Any]) -> bool:
    """Return true only for dump metadata that explicitly describes rich text."""

    for key in (
        "rich_text",
        "is_rich_text",
        "inline",
        "is_inline",
        "aggregate_text",
        "inline_text",
        "inline_target",
    ):
        value = attrs.get(key)
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, str) and value.strip().lower() in {"true", "1", "yes"}:
            return True
    return any(
        isinstance(attrs.get(key), list)
        for key in ("inline_fragments", "fragments", "spans", "inline_targets")
    )


def _fragment_hit(
    fn: _FlatNode,
    fragment: dict[str, Any],
    *,
    requested_match: str | None,
    effective_match: str,
) -> ResolvedHit | None:
    text = str(fragment.get("text") or fragment.get("content") or "").strip()
    bounds = str(fragment.get("bounds") or fragment.get("fragment_bounds") or "")
    center = _center_of_bounds(bounds)
    semantic = fragment.get("action") or fragment.get("semantic_action")
    if center is None:
        raw_center = fragment.get("center")
        if isinstance(raw_center, (list, tuple)) and len(raw_center) >= 2:
            center = (int(raw_center[0]), int(raw_center[1]))
    clickable = str(fragment.get("clickable", "false")).lower() == "true"
    if not text or center is None or (not clickable and not semantic):
        return None
    merged = dict(fn.attrs)
    merged.update(fragment)
    merged["type"] = str(fragment.get("type") or "Span")
    return ResolvedHit(
        center=center,
        tap_bounds=bounds,
        attrs=merged,
        overlay_rank=fn.overlay_rank,
        depth=fn.depth,
        tree_index=fn.tree_index,
        type=str(merged.get("type") or "Span"),
        text=text,
        id=str(merged.get("id") or ""),
        key=str(merged.get("key") or ""),
        clickable=clickable,
        enabled=str(merged.get("enabled", "true")).lower() == "true",
        requested_match=requested_match,
        effective_match=effective_match,
        resolution_kind=("semantic_action" if semantic else "span_bounds"),
        fragment_bounds=bounds,
        node=fn.node,
    )


def _inline_hits_for_node(
    fn: _FlatNode,
    pred: dict[str, Any],
    *,
    requested_match: str | None,
    effective_match: str,
) -> list[ResolvedHit]:
    wanted = pred.get("by_text")
    if wanted is None:
        return []
    out: list[ResolvedHit] = []
    for fragment in _inline_fragments(fn.attrs):
        fragment_text = str(fragment.get("text") or fragment.get("content") or "").strip()
        if text_matches(fragment_text, str(wanted), effective_match):
            hit = _fragment_hit(
                fn,
                fragment,
                requested_match=requested_match,
                effective_match=effective_match,
            )
            if hit is not None:
                out.append(hit)
    return out


def _primary_text_predicate(pred: dict[str, Any]) -> dict[str, Any] | None:
    if pred.get("by_text") is not None:
        return pred
    subs = pred.get("all")
    if isinstance(subs, list):
        for sub in subs:
            if isinstance(sub, dict) and sub.get("by_text") is not None:
                return sub
    return None


def _text_predicate_with_inherited_match(
    pred: dict[str, Any], text_pred: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    selected = text_pred or _primary_text_predicate(pred)
    if selected is None:
        return None
    if selected.get("match") is not None or pred.get("match") is None:
        return selected
    inherited = dict(selected)
    inherited["match"] = pred["match"]
    return inherited


def _text_match_for_predicate(
    pred: dict[str, Any], text_pred: dict[str, Any] | None = None
) -> tuple[str | None, str]:
    selected = _text_predicate_with_inherited_match(pred, text_pred)
    source = selected or pred
    return normalize_match(source.get("match"), selector=source)


def _selector_evidence_for_predicate(
    pred: dict[str, Any],
    *,
    engine: str,
    candidate_count: int,
    selected_id: str | None = None,
    bounds: str | None = None,
) -> dict[str, Any]:
    requested, effective = _text_match_for_predicate(pred)
    return {
        "engine": engine,
        "requested_match": requested,
        "effective_match": effective,
        "candidate_count": int(candidate_count),
        "selected_id": selected_id,
        "bounds": bounds,
    }


def _inline_target_is_unresolvable(
    fn: _FlatNode,
    pred: dict[str, Any],
    *,
    text_pred: dict[str, Any] | None = None,
) -> bool:
    """Detect an explicitly inline-looking aggregate Text node with no real target."""

    selected = _text_predicate_with_inherited_match(pred, text_pred)
    if selected is None:
        return False
    wanted = selected.get("by_text")
    if wanted is None:
        return False
    attrs = fn.attrs
    typ = str(attrs.get("type") or "").lower()
    if typ != "text":
        return False
    node_text = _node_text(attrs)
    _requested, effective = _text_match_for_predicate(pred, selected)
    if not text_matches(node_text, str(wanted), effective):
        return False
    # The dump cannot distinguish a dynamic Row label from flattened rich
    # text by ancestor type.  Only an explicit host signal is authoritative.
    return _has_explicit_inline_metadata(attrs)


def _has_real_inline_descendant(
    flat: list[_FlatNode], fn: _FlatNode, pred: dict[str, Any]
) -> bool:
    selected = _text_predicate_with_inherited_match(pred)
    wanted = selected.get("by_text") if selected else None
    if wanted is None:
        return False
    _requested, effective = _text_match_for_predicate(pred, selected)
    for other in flat:
        if fn.tree_index not in other.parent_indices:
            continue
        typ = str(other.attrs.get("type") or "").lower()
        if typ not in {"span", "inline", "inlinetext"}:
            continue
        fragment_text = _node_text(other.attrs)
        if not text_matches(fragment_text, str(wanted), effective):
            continue
        center = _center_of_bounds(str(other.attrs.get("bounds") or ""))
        semantic = other.attrs.get("action") or other.attrs.get("semantic_action")
        if center is not None and (_attr_bool(other.attrs, "clickable") or semantic):
            return True
    return False


def _is_noninteractive_inline_node(fn: _FlatNode) -> bool:
    typ = str(fn.attrs.get("type") or "").lower()
    return typ in {"span", "inline", "inlinetext"} and not _can_handle_touch(fn.attrs)


def pick_best_tap_hit(hits: list[ResolvedHit]) -> ResolvedHit | None:
    ordered = _sort_hits(hits)
    for hit in ordered:
        if _is_usable_tap_hit(hit):
            return hit
    return ordered[0] if ordered else None


def _find_overlay_roots(tree: dict[str, Any]) -> list[dict[str, Any]]:
    overlays: list[dict[str, Any]] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 700 or not isinstance(node, dict):
            return
        attrs = node.get("attributes")
        if isinstance(attrs, dict) and _is_overlay_type(str(attrs.get("type") or "")):
            overlays.append(node)
        for ch in node.get("children") or []:
            if isinstance(ch, dict):
                walk(ch, depth + 1)

    walk(tree)
    return overlays


def _flatten_subtree(
    root: dict[str, Any],
    *,
    overlay_rank_start: int = 0,
    path_prefix: tuple[int, ...] = (),
) -> tuple[list[_FlatNode], int]:
    flat: list[_FlatNode] = []
    screen_area = 1
    root_attrs = root.get("attributes")
    if isinstance(root_attrs, dict):
        rr = parse_bounds_rect(str(root_attrs.get("bounds") or ""))
        if rr:
            screen_area = _bounds_area(rr) or 1

    def walk(
        node: dict[str, Any],
        depth: int,
        overlay_rank: int,
        parent_indices: tuple[int, ...],
        path_key: tuple[int, ...],
    ) -> None:
        if depth > 700:
            return
        attrs = node.get("attributes")
        if not isinstance(attrs, dict):
            attrs = {}
        typ = str(attrs.get("type") or "")
        rank = overlay_rank + (1 if _is_overlay_type(typ) else 0)
        idx = len(flat)
        flat.append(
            _FlatNode(
                node=node,
                attrs=attrs,
                depth=depth,
                tree_index=idx,
                overlay_rank=rank,
                parent_indices=parent_indices,
                path_key=path_key,
            )
        )
        children = node.get("children") or []
        if not isinstance(children, list):
            return
        new_parents = parent_indices + (idx,)
        for i, ch in enumerate(children):
            if isinstance(ch, dict):
                walk(ch, depth + 1, rank, new_parents, path_key + (i,))

    walk(root, 0, overlay_rank_start, (), path_prefix)
    return flat, screen_area


def _lift_tap_target(
    flat: list[_FlatNode],
    match_idx: int,
    *,
    screen_area: int,
) -> _FlatNode:
    fn = flat[match_idx]

    def area_of(node: _FlatNode) -> int:
        return _bounds_area(parse_bounds_rect(str(node.attrs.get("bounds") or "")))

    for anc_idx in reversed(fn.parent_indices + (match_idx,)):
        anc = flat[anc_idx]
        if _attr_bool(anc.attrs, "clickable"):
            return anc

    max_area = int(screen_area * _MAX_ENABLED_ANCESTOR_AREA_RATIO) if screen_area else 0
    for anc_idx in reversed(fn.parent_indices + (match_idx,)):
        anc = flat[anc_idx]
        if not _attr_bool(anc.attrs, "enabled"):
            continue
        if max_area and area_of(anc) > max_area:
            continue
        return anc
    return fn


def _text_matches(text: str, pattern: str, match_mode: str) -> bool:
    return text_matches(text, pattern, match_mode)


def _base_selector_match(
    attrs: dict[str, Any], pred: dict[str, Any], *, host_attrs: dict[str, Any] | None = None
) -> bool:
    _requested, match_mode = normalize_match(
        pred.get("match"), selector=pred
    )
    if pred.get("by_text") is not None:
        if not _text_matches(_node_text(attrs), str(pred["by_text"]), match_mode):
            return False
    for name in ("id", "type", "key"):
        value = pred.get(f"by_{name}")
        if (
            value is not None
            and str(attrs.get(name) or "") != str(value)
            and (host_attrs is None or str(host_attrs.get(name) or "") != str(value))
        ):
            return False
    return True


def _filter_match(attrs: dict[str, Any], pred: dict[str, Any]) -> bool:
    if pred.get("visible") is True:
        rect = parse_bounds_rect(str(attrs.get("bounds") or ""))
        if rect is None or _bounds_area(rect) <= 0:
            return False
    for name in BOOLEAN_PROPERTIES:
        if name in pred:
            if property_value(attrs, name) != pred[name]:
                return False
    return True


def _resolve_anchor_indices(
    flat: list[_FlatNode], anchor: dict[str, Any], *, screen_area: int, lift_text: bool = True
) -> list[int]:
    hits: list[int] = []
    for i, fn in enumerate(flat):
        if not _base_selector_match(fn.attrs, anchor):
            continue
        if _is_dump_container(fn):
            continue
        lifted = _lift_tap_target(flat, i, screen_area=screen_area) if lift_text else fn
        if _filter_match(lifted.attrs, anchor):
            hits.append(lifted.tree_index)
    return hits


def _relative_match(
    flat: list[_FlatNode],
    target_idx: int,
    *,
    anchor_indices: list[int],
    relation: str,
) -> bool:
    if not anchor_indices:
        return False
    tfn = flat[target_idx]
    if relation == "within":
        for a in anchor_indices:
            if target_idx == a or a in tfn.parent_indices:
                return True
        return False
    if relation == "after":
        return any(target_idx > a for a in anchor_indices)
    if relation == "before":
        return any(target_idx < a for a in anchor_indices)
    if relation in ("below", "above"):
        t_rect = parse_bounds_rect(str(tfn.attrs.get("bounds") or ""))
        if t_rect is None:
            return False
        t_y = (t_rect[1] + t_rect[3]) // 2
        for a in anchor_indices:
            a_rect = parse_bounds_rect(str(flat[a].attrs.get("bounds") or ""))
            if a_rect is None:
                continue
            a_y = (a_rect[1] + a_rect[3]) // 2
            if relation == "below" and t_y > a_y:
                return True
            if relation == "above" and t_y < a_y:
                return True
        return False
    return True


def _is_dump_container(fn: _FlatNode) -> bool:
    """The synthetic hierarchy root is a container, not an unobservable control."""
    return (
        fn.depth == 0 and bool(fn.node.get("children"))
        and str(fn.attrs.get("type") or "") in {"", "Root"}
        and not any(fn.attrs.get(name) for name in ("id", "key", "text", "originalText"))
        and all(observable_bool(fn.attrs.get(name)) is None for name in BOOLEAN_PROPERTIES)
    )


def _single_pred_on_flat(
    flat: list[_FlatNode],
    fn: _FlatNode,
    pred: dict[str, Any],
    *,
    screen_area: int,
    lift_text: bool = True,
    host_attrs: dict[str, Any] | None = None,
) -> bool:
    if _is_dump_container(fn):
        return False
    has_base = any(pred.get(k) is not None for k in ("by_text", "by_id", "by_type", "by_key"))
    if has_base and not _base_selector_match(fn.attrs, pred, host_attrs=host_attrs):
        return False

    if lift_text and pred.get("by_text") is not None:
        target = _lift_tap_target(flat, fn.tree_index, screen_area=screen_area)
    else:
        target = fn

    tattrs = target.attrs
    for k in ("by_type", "by_id", "by_key"):
        if pred.get(k) is not None:
            if not _base_selector_match(tattrs, {k: pred[k]}, host_attrs=host_attrs):
                return False
    if not _filter_match(tattrs, pred):
        return False

    for rel in ("within", "below", "above", "after", "before"):
        anchor = pred.get(rel)
        if anchor is None:
            continue
        if not isinstance(anchor, dict):
            return False
        anchor_idx = _resolve_anchor_indices(flat, anchor, screen_area=screen_area, lift_text=lift_text)
        if not _relative_match(
            flat, target.tree_index, anchor_indices=anchor_idx, relation=rel
        ):
            return False
    return True


def _pred_matches_node(
    flat: list[_FlatNode],
    fn: _FlatNode,
    pred: dict[str, Any],
    *,
    screen_area: int,
    lift_text: bool = True,
    host_attrs: dict[str, Any] | None = None,
) -> bool:
    if _is_dump_container(fn):
        return False
    subs = pred.get("all")
    if subs is not None:
        if not isinstance(subs, list) or not subs:
            return False
        text_sub_raw = next(
            (s for s in subs if isinstance(s, dict) and s.get("by_text") is not None),
            None,
        )
        text_sub = _text_predicate_with_inherited_match(pred, text_sub_raw)
        if text_sub is not None and text_sub_raw is not None:
            if not _base_selector_match(fn.attrs, text_sub, host_attrs=host_attrs):
                return False
            target = _lift_tap_target(flat, fn.tree_index, screen_area=screen_area) if lift_text else fn
            tidx = target.tree_index
        else:
            if not _single_pred_on_flat(
                flat, fn, subs[0], screen_area=screen_area, lift_text=lift_text, host_attrs=host_attrs
            ):
                return False
            target = fn
            tidx = fn.tree_index
        for s in subs:
            if not isinstance(s, dict):
                return False
            if s is text_sub_raw:
                if not _filter_match(target.attrs, s):
                    return False
                continue
            sp = dict(_text_predicate_with_inherited_match(pred, s) or s)
            for rel in ("within", "below", "above", "after", "before"):
                sp.pop(rel, None)
            tattrs = target.attrs
            for k in ("by_type", "by_id", "by_key", "by_text"):
                if sp.get(k) is not None:
                    if not _base_selector_match(tattrs, {k: sp[k]}, host_attrs=host_attrs):
                        return False
            if not _filter_match(tattrs, sp):
                return False
        for s in subs:
            if not isinstance(s, dict):
                return False
            for rel in ("within", "below", "above", "after", "before"):
                anchor = s.get(rel)
                if anchor is None:
                    continue
                if not isinstance(anchor, dict):
                    return False
                anchor_idx = _resolve_anchor_indices(flat, anchor, screen_area=screen_area, lift_text=lift_text)
                if not _relative_match(
                    flat, tidx, anchor_indices=anchor_idx, relation=rel
                ):
                    return False
        return _filter_match(target.attrs, pred)
    return _single_pred_on_flat(
        flat, fn, pred, screen_area=screen_area, lift_text=lift_text, host_attrs=host_attrs
    )


def _flat_to_hit(fn: _FlatNode) -> ResolvedHit | None:
    bounds_s = str(fn.attrs.get("bounds") or "")
    center = _center_of_bounds(bounds_s)
    if center is None:
        return None
    return ResolvedHit(
        center=center,
        tap_bounds=bounds_s,
        attrs=dict(fn.attrs),
        overlay_rank=fn.overlay_rank,
        depth=fn.depth,
        tree_index=fn.tree_index,
        type=str(fn.attrs.get("type") or ""),
        text=_node_text(fn.attrs),
        id=str(fn.attrs.get("id") or ""),
        key=str(fn.attrs.get("key") or ""),
        clickable=_attr_bool(fn.attrs, "clickable"),
        enabled=_attr_bool(fn.attrs, "enabled"),
        node=fn.node,
    )


def node_for_hit(tree: dict[str, Any], hit: ResolvedHit) -> dict[str, Any]:
    """Return the exact node selected by a resolver hit, never a first DFS match."""

    if isinstance(hit.node, dict):
        return hit.node
    flat, _screen_area = _flatten_subtree(tree)
    if 0 <= hit.tree_index < len(flat):
        return flat[hit.tree_index].node
    raise SelectorResolutionError(
        "resolver hit does not map to a node",
        selector={
            "engine": hit.engine,
            "requested_match": hit.requested_match,
            "effective_match": hit.effective_match,
            "candidate_count": hit.candidate_count,
            "selected_id": hit.id or None,
            "bounds": hit.tap_bounds or None,
        },
        failure_code="selector_not_found",
    )


def _hit_order(hit: ResolvedHit) -> tuple[int, int, int, int]:
    return -hit.overlay_rank, -int(hit.clickable), -int(hit.enabled), hit.tree_index


def _sort_hits(hits: list[ResolvedHit]) -> list[ResolvedHit]:
    return sorted(hits, key=_hit_order)


def _search_roots(tree: dict[str, Any], pred: dict[str, Any], *, lift_text: bool = True) -> list[dict[str, Any]]:
    for name in BOOLEAN_PROPERTIES | {"visible"}:
        if name in pred and not isinstance(pred[name], bool):
            raise SelectorContractError(f"{name} must be a JSON boolean", selector=pred)

    scope = pred.get("scope")
    within = pred.get("within")
    base_roots: list[dict[str, Any]] | None = None
    if scope == "top_overlay":
        overlays = _find_overlay_roots(tree)
        if overlays:
            base_roots = [overlays[-1]]
        else:
            return []
    if isinstance(within, dict):
        roots_to_search = base_roots if base_roots is not None else [tree]
        roots: list[dict[str, Any]] = []
        for root in roots_to_search:
            flat_all, sa = _flatten_subtree(root)
            for fn in flat_all:
                if _single_pred_on_flat(flat_all, fn, within, screen_area=sa, lift_text=lift_text):
                    roots.append(fn.node)
        return roots
    if base_roots is not None:
        return base_roots
    return [tree]


def _validate_selector_predicate(
    pred: dict[str, Any], *, _seen: set[int] | None = None
) -> None:
    """Validate the whole predicate graph before any candidate search."""

    if not isinstance(pred, dict):
        raise SelectorContractError("selector predicate must be an object", selector={})
    seen = _seen if _seen is not None else set()
    marker = id(pred)
    if marker in seen:
        raise SelectorContractError("selector predicate cannot contain cycles", selector=pred)
    seen.add(marker)
    normalize_match(pred.get("match"), selector=pred)

    for name in BOOLEAN_PROPERTIES | {"visible"}:
        if name in pred and not isinstance(pred[name], bool):
            raise SelectorContractError(f"{name} must be a JSON boolean", selector=pred)

    scope = pred.get("scope")
    if scope is not None and scope != "top_overlay":
        raise SelectorContractError(
            f"unsupported selector scope {scope!r}", selector=pred
        )

    index = pred.get("index")
    if index is not None:
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise SelectorContractError(
                f"selector index must be a non-negative integer; got {index!r}",
                selector=pred,
            )

    for relation in ("within", "below", "above", "after", "before"):
        if relation not in pred:
            continue
        anchor = pred.get(relation)
        if not isinstance(anchor, dict):
            raise SelectorContractError(
                f"selector {relation} anchor must be an object",
                selector=pred,
            )
        _validate_selector_predicate(anchor, _seen=seen)

    subs = pred.get("all")
    if subs is not None:
        if not isinstance(subs, list) or not subs:
            raise SelectorContractError(
                "selector all must be a non-empty array", selector=pred
            )
        for sub in subs:
            if not isinstance(sub, dict):
                raise SelectorContractError(
                    "selector all entries must be objects", selector=pred
                )
            _validate_selector_predicate(sub, _seen=seen)
    seen.remove(marker)


@dataclass
class _Candidate:
    """A selected node or fragment and its matches in the same dump."""

    target: _FlatNode
    hit: ResolvedHit | None
    origins: list[_FlatNode]

    def sort_key(self) -> tuple[int, int, int, int]:
        if self.hit is not None:
            return _hit_order(self.hit)
        attrs = self.target.attrs
        return (
            -self.target.overlay_rank,
            -int(_attr_bool(attrs, "clickable")),
            -int(_attr_bool(attrs, "enabled")),
            self.target.tree_index,
        )

    def target_row(self) -> dict[str, Any]:
        return self.hit.summary_row() if self.hit is not None else _node_candidate(self.target)

    def origin_rows(self) -> list[dict[str, Any]]:
        if self.hit is not None and self.hit.resolution_kind is not None:
            return [{"id": self.hit.id or None, "bounds": self.hit.tap_bounds or None}]
        return [_node_candidate(fn) for fn in self.origins]


def _node_candidate(fn: _FlatNode) -> dict[str, Any]:
    return {
        "id": str(fn.attrs.get("id") or fn.attrs.get("key") or "") or None,
        "bounds": str(fn.attrs.get("bounds") or "") or None,
    }


def _collect_candidates(
    tree: dict[str, Any],
    pred: dict[str, Any],
    *,
    lift_text: bool,
    allow_empty: bool,
    check_point: bool = False,
    container_bounds: str | None = None,
    prefer_visible: bool = False,
    track_inline: bool = False,
) -> tuple[list[_Candidate], bool]:
    if not isinstance(tree, dict):
        raise SelectorResolutionError("tree must be a dict")
    _validate_selector_predicate(pred)
    text_pred = _text_predicate_with_inherited_match(pred)
    requested_match, effective_match = _text_match_for_predicate(pred, text_pred)
    work_pred = {k: v for k, v in pred.items() if k not in ("scope", "within")}

    candidates: list[_Candidate] = []
    seen: dict[tuple[int, int], _Candidate] = {}
    inline_without_target = False
    for root in _search_roots(tree, pred, lift_text=lift_text):
        flat, screen_area = _flatten_subtree(root)
        for fn in flat:
            inline_hits = (
                _inline_hits_for_node(
                    fn,
                    text_pred or work_pred,
                    requested_match=requested_match,
                    effective_match=effective_match,
                ) if lift_text else []
            )
            if inline_hits:
                if check_point:
                    inline_hits = [
                        hit for hit in inline_hits
                        if _pred_matches_node(
                            flat,
                            replace(fn, attrs={
                                **hit.attrs, "text": hit.text, "bounds": hit.tap_bounds,
                                "clickable": hit.clickable, "enabled": hit.attrs.get("enabled", True),
                            }),
                            work_pred, screen_area=screen_area, lift_text=False, host_attrs=fn.attrs,
                        )
                    ]
                candidates.extend(
                    _Candidate(fn, hit, [fn])
                    for hit in inline_hits
                    if container_bounds is None or _center_in_bounds(hit.center, container_bounds)
                )
                continue
            if lift_text and _has_real_inline_descendant(flat, fn, text_pred or work_pred):
                continue
            if track_inline and _inline_target_is_unresolvable(fn, pred, text_pred=text_pred):
                inline_without_target = True
            if not _pred_matches_node(flat, fn, work_pred, screen_area=screen_area, lift_text=lift_text):
                continue
            if container_bounds is not None:
                center = _center_of_bounds(fn.attrs.get("bounds"))
                if center is None or not _center_in_bounds(center, container_bounds):
                    continue
            target = fn
            if lift_text and text_pred is not None and not _is_noninteractive_inline_node(fn):
                target = _lift_tap_target(flat, fn.tree_index, screen_area=screen_area)
            hit = _flat_to_hit(target)
            if hit is None and not lift_text:
                raise PlannedStepContractError("matched component has no usable bounds")
            if hit is None and not (check_point and text_pred is not None):
                continue

            # Within can visit the same physical node through overlapping roots.
            # Action candidates still carry every distinct source of a lifted hit.
            key = (0, id(target.node)) if check_point else (id(root), target.tree_index)
            candidate = seen.get(key)
            if candidate is None:
                candidate = _Candidate(target, hit, [])
                seen[key] = candidate
                candidates.append(candidate)
            if not any(origin.node is fn.node for origin in candidate.origins):
                candidate.origins.append(fn)

    if prefer_visible:
        visible = [
            candidate for candidate in candidates
            if candidate.hit is not None and _is_usable_tap_hit(candidate.hit)
        ]
        candidates = visible or candidates
    ordered = sorted(candidates, key=_Candidate.sort_key)
    for candidate in ordered:
        if candidate.hit is not None:
            candidate.hit = replace(
                candidate.hit,
                requested_match=requested_match,
                effective_match=effective_match,
                candidate_count=len(ordered),
            )
    index = pred.get("index")
    if index is not None and (ordered or not allow_empty):
        if index >= len(ordered):
            raise SelectorResolutionError(
                f"index {index} out of range for {len(ordered)} hit(s)",
                candidates_summary=[candidate.target_row() for candidate in ordered],
            )
        ordered = [ordered[index]]
    return ordered, inline_without_target


def resolve_targets(
    tree: dict[str, Any], pred: dict[str, Any], *, lift_text: bool = True, allow_empty: bool = False
) -> list[ResolvedHit]:
    """Resolve candidates; waits may accept zero matches before applying a valid index."""
    candidates, _ = _collect_candidates(tree, pred, lift_text=lift_text, allow_empty=allow_empty)
    return [candidate.hit for candidate in candidates if candidate.hit is not None]


def resolve_one(tree: dict[str, Any], pred: dict[str, Any], *, lift_text: bool = True) -> ResolvedHit:
    hits = resolve_targets(tree, pred, lift_text=lift_text)
    if not hits:
        raise SelectorResolutionError(
            f"no matching UI target for predicate {pred!r}",
            candidates_summary=[],
            selector=_selector_evidence_for_predicate(
                pred, engine="resolver", candidate_count=0
            ),
        )
    if len(hits) > 1:
        raise SelectorResolutionError(
            f"ambiguous UI target for predicate {pred!r}: {len(hits)} candidates",
            candidates_summary=candidates_summary(hits),
            failure_code="selector_ambiguous",
            selector=_selector_evidence_for_predicate(
                pred, engine="resolver", candidate_count=len(hits)
            ),
            evidence={"candidate_count": len(hits)},
        )
    return hits[0]


def _within_active_branch(flat: list[_FlatNode], node: _FlatNode) -> bool:
    return all(
        observable_bool(flat[index].attrs.get(name)) is not False
        for index in (*node.parent_indices, node.tree_index)
        for name in ("visible", "enabled")
    )


def _can_handle_touch(attrs: dict[str, Any]) -> bool:
    return bool(_attr_bool(attrs, "clickable") or attrs.get("action") or attrs.get("semantic_action"))


def _contains_point(fn: _FlatNode, point: tuple[int, int]) -> bool:
    rect = _usable_bounds(str(fn.attrs.get("bounds") or ""))
    return rect is not None and rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]


def _related(left: _FlatNode, right: _FlatNode) -> bool:
    return (
        left.tree_index == right.tree_index
        or left.tree_index in right.parent_indices
        or right.tree_index in left.parent_indices
    )


def _overlay_branch(flat: list[_FlatNode], node: _FlatNode) -> tuple[int, ...]:
    return tuple(
        index for index in (*node.parent_indices, node.tree_index)
        if _is_overlay_type(str(flat[index].attrs.get("type") or ""))
    )


def _covers_bounds(node: _FlatNode, bounds: str) -> bool:
    outer = _usable_bounds(str(node.attrs.get("bounds") or ""))
    inner = _usable_bounds(bounds)
    return outer is not None and inner is not None and (
        outer[0] <= inner[0] and outer[1] <= inner[1]
        and outer[2] >= inner[2] and outer[3] >= inner[3]
    )


def _conflicting_point(
    tree: dict[str, Any], candidate: _Candidate, hit: ResolvedHit
) -> bool:
    if hit.resolution_kind is not None:
        return False  # The dump supplied an independent fragment target.
    if any(_contains_point(origin, hit.center) for origin in candidate.origins):
        return False
    if not any(_usable_bounds(str(origin.attrs.get("bounds") or "")) for origin in candidate.origins):
        return True

    flat, _ = _flatten_subtree(tree)
    by_node = {id(fn.node): fn for fn in flat}
    origins = [by_node[id(fn.node)] for fn in candidate.origins]
    target = by_node[id(candidate.target.node)]
    active_overlay = max(_overlay_branch(flat, origin) for origin in origins)

    def can_intercept(fn: _FlatNode) -> bool:
        overlay = _overlay_branch(flat, fn)
        if overlay != active_overlay:
            return overlay > active_overlay
        # Treat an earlier covering branch as a backdrop only for an actual
        # clickable owner. Its descendants and ordinary overlapping controls
        # can still intercept the point.
        return not (hit.clickable and fn.tree_index < target.tree_index and _covers_bounds(fn, hit.tap_bounds))

    return any(
        fn is not target
        and not any(_related(fn, origin) for origin in origins)
        and _can_handle_touch(fn.attrs)
        and _contains_point(fn, hit.center)
        and _within_active_branch(flat, fn)
        and can_intercept(fn)
        for fn in flat
    )


def _finalize_tap_hit(
    candidate: _Candidate, container_bounds: str | None
) -> ResolvedHit | None:
    hit = candidate.hit
    if hit is not None and _is_usable_tap_hit(hit) and (
        container_bounds is None or _center_in_bounds(hit.center, container_bounds)
    ):
        return hit
    # A fallback belongs to this candidate, including after applying index.
    # There is no unique fallback when several distinct matched nodes can supply one.
    if len(candidate.origins) == 1 and (hit is None or hit.resolution_kind is None):
        fallback = _flat_to_hit(candidate.origins[0])
        if fallback is not None and _is_usable_tap_hit(fallback):
            return fallback if hit is None else replace(
                fallback,
                requested_match=hit.requested_match,
                effective_match=hit.effective_match,
                candidate_count=hit.candidate_count,
            )
    return None


def _resolve_action_target(
    tree: dict[str, Any],
    pred: dict[str, Any],
    *,
    check_point: bool,
    locating: bool = False,
    container_bounds: str | None = None,
    frame_tree: dict[str, Any] | None = None,
    prefer_visible: bool = False,
) -> ResolvedHit | None:
    candidates, inline_without_target = _collect_candidates(
        tree, pred, lift_text=True, allow_empty=locating,
        check_point=check_point, container_bounds=container_bounds,
        prefer_visible=prefer_visible, track_inline=not locating,
    )
    text_pred = _text_predicate_with_inherited_match(pred)
    if not candidates:
        if locating:
            return None
        if inline_without_target:
            raise _inline_error(pred, candidate_count=0)
        raise SelectorResolutionError(
            "no matching UI target for action predicate",
            selector=_selector_evidence_for_predicate(pred, engine="resolver", candidate_count=0),
        )
    if len(candidates) > 1:
        raise SelectorResolutionError(
            f"ambiguous action target: {len(candidates)} candidates",
            candidates_summary=[candidate.target_row() for candidate in candidates],
            failure_code="selector_ambiguous",
            selector=_selector_evidence_for_predicate(
                pred, engine="resolver", candidate_count=len(candidates)
            ),
        )
    candidate = candidates[0]
    hit = candidate.hit
    if text_pred is not None and (hit is None or hit.resolution_kind is None) and (
        _is_noninteractive_inline_node(candidate.target)
        or any(_inline_target_is_unresolvable(fn, pred, text_pred=text_pred) for fn in candidate.origins)
    ):
        raise _inline_error(pred, candidate_count=1)

    if check_point and text_pred is not None:
        hit = _finalize_tap_hit(candidate, container_bounds)
        if hit is None or _conflicting_point(tree if frame_tree is None else frame_tree, candidate, hit):
            raise UnsafeActionTarget(pred, candidate.origin_rows())
    elif locating:
        # Keep the legacy geometric fallback for scroll-only location.
        hit = _finalize_tap_hit(candidate, container_bounds) or hit
    return hit


def _inline_error(pred: dict[str, Any], *, candidate_count: int) -> SelectorResolutionError:
    return SelectorResolutionError(
        "inline target has no independently clickable bounds or action",
        failure_code="inline_target_unresolvable",
        selector=_selector_evidence_for_predicate(
            pred, engine="resolver", candidate_count=candidate_count
        ),
        evidence={"resolution_kind": "aggregate_text_only"},
    )


def resolve_action_one(
    tree: dict[str, Any], pred: dict[str, Any], *, check_point: bool = True, prefer_visible: bool = False
) -> ResolvedHit:
    """Resolve exactly one action target, validating a text-derived injection point."""
    hit = _resolve_action_target(tree, pred, check_point=check_point, prefer_visible=prefer_visible)
    assert hit is not None
    return hit


def resolve_scroll_target(
    tree: dict[str, Any],
    pred: dict[str, Any],
    *,
    tap: bool,
    container_bounds: str | None = None,
    frame_tree: dict[str, Any] | None = None,
) -> ResolvedHit | None:
    """Locate a candidate in a scroll frame and validate it only when tapping."""
    return _resolve_action_target(
        tree, pred, check_point=tap, locating=True,
        container_bounds=container_bounds, frame_tree=frame_tree,
    )


def resolve_first_hit_match_center_in_container(
    tree: dict[str, Any], pred: dict[str, Any], container_bounds_s: str
) -> ResolvedHit | None:
    """Resolve a target whose original match center is inside the container."""
    if not container_bounds_s:
        return None
    return resolve_scroll_target(tree, pred, tap=False, container_bounds=container_bounds_s)


def candidates_summary(hits: list[ResolvedHit]) -> list[dict[str, Any]]:
    return [h.summary_row() for h in hits]
