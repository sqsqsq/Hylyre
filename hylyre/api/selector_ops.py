"""Agent helpers: rich selector touch, wait, scroll-until-visible."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from hylyre.api.exceptions import AssertionMismatch, SelectorResolutionError
from hylyre.api.selector_resolve import (
    ResolvedHit,
    candidates_summary,
    has_rich_selector_fields,
    node_for_hit,
    resolve_action_one,
    resolve_scroll_target,
    resolve_targets,
)

if False:  # TYPE_CHECKING
    from hylyre.api.agent import HylyreAgent

_INPUT_SKIP_KEYS = frozenset(
    {
        "text",
        "into",
        "mode",
        "value",
        "prefer_native_text",
        "focus_wait",
    }
)


def tree_from_dump(payload: dict[str, Any]) -> dict[str, Any]:
    tree = payload.get("tree")
    if not isinstance(tree, dict):
        raise SelectorResolutionError("dump_ui payload missing tree dict")
    return tree


def pred_from_touch_block(touch: dict[str, Any]) -> dict[str, Any]:
    """Build resolver predicate from a touch block (strip touch-only keys)."""
    skip = frozenset({"x", "y", "wait_time", "scroll_into_view", "prefer_native_text", "mode", "press_time"})
    return {k: v for k, v in touch.items() if k not in skip and v is not None}


def uses_resolver(touch: dict[str, Any]) -> bool:
    if touch.get("prefer_native_text") is True:
        return False
    if touch.get("by_key") is not None:
        return True
    if touch.get("by_text") is not None:
        return True
    if has_rich_selector_fields(touch):
        return True
    return False


def uses_native_only(touch: dict[str, Any]) -> bool:
    if touch.get("x") is not None and touch.get("y") is not None:
        return True
    if touch.get("by_id") is not None and not has_rich_selector_fields(touch):
        if touch.get("by_text") is None and touch.get("by_key") is None:
            return True
    if touch.get("prefer_native_text") is True and touch.get("by_text") is not None:
        return True
    return False


def pred_from_input_block(block: dict[str, Any]) -> dict[str, Any]:
    """Build resolver predicate from an input block (``into`` or top-level selectors)."""
    into = block.get("into")
    if isinstance(into, dict):
        return {k: v for k, v in into.items() if v is not None}
    return {
        k: v
        for k, v in block.items()
        if k not in _INPUT_SKIP_KEYS and v is not None
    }


def uses_resolver_for_input(block: dict[str, Any]) -> bool:
    if block.get("prefer_native_text") is True:
        return False
    if block.get("by_text") is not None:
        return True
    if isinstance(block.get("into"), dict):
        return True
    if block.get("by_key") is not None:
        return True
    if block.get("by_type") is not None:
        return True
    if has_rich_selector_fields(block):
        return True
    return False


def uses_native_input_only(block: dict[str, Any]) -> bool:
    if uses_resolver_for_input(block):
        return False
    bt = block.get("by_text")
    bid = block.get("by_id")
    if bt is not None and bid is None:
        return True
    if bid is not None and bt is None:
        return True
    return False


async def resolve_input_hit(agent: Any, block: dict[str, Any]) -> ResolvedHit:
    return await _resolve_point(agent, pred_from_input_block(block))


async def _resolve_point(
    agent: Any, pred: dict[str, Any], *, prefer_visible: bool = False
) -> ResolvedHit:
    try:
        return resolve_action_one(
            tree_from_dump(await agent.dump_ui()), pred, prefer_visible=prefer_visible
        )
    except SelectorResolutionError as exc:
        exc.selector = {**(exc.selector or {}), "predicate": pred}
        raise


def _node_bounds(node: dict[str, Any]) -> str:
    attrs = node.get("attributes")
    if isinstance(attrs, dict):
        return str(attrs.get("bounds") or "")
    return ""


def is_pure_by_text_pred(pred: dict[str, Any]) -> bool:
    if pred.get("by_text") is None:
        return False
    probe = {k: v for k, v in pred.items() if k != "visible"}
    if has_rich_selector_fields(probe):
        return False
    return all(
        probe.get(k) is None
        for k in ("by_id", "by_type", "by_key", "scope", "within", "all", "index")
    )


def _require_unique_container_hit(
    tree: dict[str, Any], pred: dict[str, Any]
) -> ResolvedHit:
    hits = resolve_targets(tree, pred)
    if not hits:
        raise SelectorResolutionError(
            "scroll container not found",
            failure_code="selector_not_found",
            selector={"predicate": pred},
            evidence={"candidate_count": 0, "container": "not_found"},
        )
    if len(hits) > 1:
        raise SelectorResolutionError(
            f"ambiguous scroll container: {len(hits)} candidates",
            candidates_summary=candidates_summary(hits),
            failure_code="selector_ambiguous",
            selector={"predicate": pred},
            evidence={"candidate_count": len(hits), "container": "ambiguous"},
        )
    return hits[0]


async def resolve_touch_hit(agent: Any, touch: dict[str, Any]) -> ResolvedHit:
    return await _resolve_point(
        agent, pred_from_touch_block(touch),
        prefer_visible=touch.get("by_text") is not None and not has_rich_selector_fields(touch),
    )


async def wait_rich_selector(
    agent: Any,
    block: dict[str, Any],
    *,
    timeout: float,
    want_gone: bool,
    poll_interval: float = 0.4,
):
    """Rich-selector presence/absence assertion as a typed outcome.

    A timeout is not a selector failure: the resolver ran to completion and
    observed the target absent (or still present). That is an assertion that
    executed and did not match, so it reports ``assertion.mismatch`` with the
    observation attached — reporting ``selector.not_found`` here is the
    ``role=assertion + observed_present=false + failure_kind=selector``
    contradiction the protocol exists to remove.
    """

    from hylyre.api.outcome import (
        Failure,
        OperationFailed,
        OperationPassed,
        SelectorEvidence,
        SelectorResolution,
        absence_observed,
        presence_observed,
    )
    from hylyre.api.selector_contract import selector_request
    from hylyre.api.component_properties import BOOLEAN_PROPERTIES, has_boolean_filters, property_value

    pred = {
        k: v
        for k, v in block.items()
        if k not in ("timeout",) and v is not None
    }
    request = selector_request(pred)
    lift_text = not has_boolean_filters(pred, properties=frozenset({"checked", "checkable", "focused"}))
    deadline = time.monotonic() + float(timeout)
    hits: list[Any] = []
    property_facts: dict[str, Any] = {}
    while True:
        payload = await agent.dump_ui()
        tree = tree_from_dump(payload)
        hits = resolve_targets(tree, pred, lift_text=lift_text, allow_empty=True)

        names: set[str] = set()

        def identity_only(value: Any) -> Any:
            if isinstance(value, dict):
                names.update(k for k in value if k in BOOLEAN_PROPERTIES)
                return {k: identity_only(v) for k, v in value.items() if k not in BOOLEAN_PROPERTIES}
            if isinstance(value, list):
                return [identity_only(v) for v in value]
            return value

        identity = identity_only(pred)
        if names:
            # Diagnostic identity candidates must not reapply an index to a different predicate.
            identity.pop("index", None)
            observed_hits = hits or resolve_targets(tree, identity, lift_text=lift_text, allow_empty=True)
            property_facts = {"property_observations": [
                {"id": hit.id or None, "properties": {name: property_value(hit.attrs, name) for name in names}}
                for hit in observed_hits
            ]}
        present = len(hits) > 0
        if want_gone and not present:
            return OperationPassed(
                observation=absence_observed(False, candidate_count=0, **property_facts),
                selector=SelectorEvidence(request, SelectorResolution.not_found()),
            )
        if not want_gone and present:
            first = hits[0]
            return OperationPassed(
                observation=presence_observed(True, candidate_count=len(hits), **property_facts),
                selector=SelectorEvidence(
                    request,
                    SelectorResolution(
                        "unique" if len(hits) == 1 else "ambiguous",
                        len(hits),
                        (
                            {"id": first.id or None, "bounds": first.tap_bounds}
                            if len(hits) == 1
                            else None
                        ),
                        [
                            {"id": h.id or None, "bounds": h.tap_bounds}
                            for h in hits[: max(len(hits), 1) if len(hits) > 1 else 1]
                        ],
                    ),
                ),
            )
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_interval)

    observed_present = len(hits) > 0
    observation = (
        absence_observed(observed_present, candidate_count=len(hits), **property_facts)
        if want_gone
        else presence_observed(observed_present, candidate_count=len(hits), **property_facts)
    )
    resolution = (
        SelectorResolution.not_found()
        if not hits
        else SelectorResolution(
            "unique" if len(hits) == 1 else "ambiguous",
            len(hits),
            (
                {"id": hits[0].id or None, "bounds": hits[0].tap_bounds}
                if len(hits) == 1
                else None
            ),
            [{"id": h.id or None, "bounds": h.tap_bounds} for h in hits],
        )
    )
    return OperationFailed(
        failure=Failure(
            "assertion",
            "assertion.mismatch",
            {"assertion": "absence" if want_gone else "presence", "timeout_s": float(timeout)},
        ),
        observation=observation,
        selector=SelectorEvidence(request, resolution),
        diagnostic=(
            f"wait_{'gone' if want_gone else 'for'} timed out after {timeout}s"
        ),
    )


async def scroll_until_visible(
    agent: Any,
    *,
    target_pred: dict[str, Any],
    container: dict[str, Any] | None,
    max_scrolls: int = 15,
    swipe_distance: int = 60,
    tap: bool = False,
    request_pred: dict[str, Any] | None = None,
) -> ResolvedHit:
    from hylyre.cli.commands.collect_cmd import _build_swipe_payload, find_scroll_root

    container_selector = dict(container) if container else None
    swipe_area = container_selector or {"by_type": "List"}
    request = target_pred if request_pred is None else request_pred
    scrolls = 0
    limit = max(0, max_scrolls)
    try:
        for attempt in range(limit + 1):
            tree = tree_from_dump(await agent.dump_ui())
            search_root = tree
            if container_selector is not None:
                search_root = node_for_hit(tree, _require_unique_container_hit(tree, container_selector))

            # A target already in view does not require a scrollable container.
            hit = resolve_scroll_target(search_root, target_pred, tap=tap, frame_tree=tree)
            if hit is None and container_selector is not None:
                bounds = _node_bounds(search_root)
                if bounds:
                    hit = resolve_scroll_target(tree, target_pred, tap=tap, container_bounds=bounds)
            if hit is not None:
                return hit
            if attempt == limit:
                break

            # The implicit List probe is a compatibility hint. With no List,
            # require a unique scrollable Scroll instead of picking the first one.
            try:
                _require_unique_container_hit(tree, {**swipe_area, "scrollable": True})
            except SelectorResolutionError as exc:
                if container_selector is not None:
                    exc.selector = {**(exc.selector or {}), "predicate": container_selector}
                    raise
                if attempt or exc.failure_code != "selector_not_found":
                    raise
                swipe_area = {"by_type": "Scroll"}
                try:
                    _require_unique_container_hit(tree, {"by_type": "Scroll", "scrollable": True})
                except SelectorResolutionError as fallback_exc:
                    if fallback_exc.failure_code != "selector_not_found":
                        raise
                    break
            scroll_root = find_scroll_root(search_root, swipe_area)
            if scroll_root is None:
                break
            swipe_payload = _build_swipe_payload("UP", swipe_distance, swipe_area, scroll_root)
            await agent.run_planned_swipe(swipe_payload)
            scrolls += 1
            await asyncio.sleep(0.2)

        if container is None and is_pure_by_text_pred(target_pred):
            # The last frame can expose a real label with a degenerate lifted node.
            # Only an implicit visibility filter is eligible for this fallback on tap.
            fallback = {
                k: v for k, v in target_pred.items()
                if k != "visible" or (tap and k in request)
            }
            hit = resolve_scroll_target(tree, fallback, tap=tap)
            if hit is not None:
                return hit
        raise SelectorResolutionError(f"scroll_until_visible: target not found after {scrolls} scrolls")
    except SelectorResolutionError as exc:
        if not exc.selector or exc.selector.get("predicate") is not container_selector:
            exc.selector = {**(exc.selector or {}), "predicate": request}
        exc.scrolls_performed = scrolls
        raise
