"""Tests for hdc force-stop argv and agent rich touch."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hylyre.api.agent import HylyreAgent
from hylyre.api.exceptions import StepSkipped
from hylyre.api.selector_ops import is_pure_by_text_pred, scroll_until_visible
from hylyre.api.step_dispatch import dispatch_planned_step
from hylyre.cli.__main__ import app
from hylyre.cli.commands import steps_cmd
from hylyre.contracts import validate_against
from hylyre.drivers.hypium import hdc_cli
from hylyre.harness.runner import verify_report
from hylyre.scenario.runner import resolved_outcome, ScenarioRunResult
from hylyre.scenario.plan_parse import ParsedPlan, TestCase
from hylyre.scenario.runner import CaseResult
from tests.contract.fakes.fake_ui_driver import FakeUiDriver


def test_build_force_stop_argv_positional() -> None:
    argv = hdc_cli.build_force_stop_argv(
        hdc_bin="hdc",
        bundle="com.example.app",
        serial="SN001",
    )
    assert argv == ["hdc", "-t", "SN001", "shell", "aa", "force-stop", "com.example.app"]


@pytest.mark.asyncio
async def test_by_text_uses_resolver_coordinate_tap() -> None:
    tree = {
        "attributes": {"type": "Root", "bounds": "[0,0][500,500]"},
        "children": [
            {
                "attributes": {"type": "Sheet", "bounds": "[0,200][500,500]"},
                "children": [
                    {
                        "attributes": {
                            "type": "Button",
                            "text": "下一步",
                            "bounds": "[0,300][100,350]",
                            "clickable": "true",
                        },
                        "children": [],
                    }
                ],
            },
            {
                "attributes": {
                    "type": "Button",
                    "text": "下一步",
                    "bounds": "[0,0][100,50]",
                    "clickable": "true",
                },
                "children": [],
            },
        ],
    }
    ui = FakeUiDriver(dump_tree=tree, fail_touch_by_text={"下一步"})
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_tap(
        {"touch": {"by_text": "下一步", "scope": "top_overlay"}}
    )
    touches = [e for e in ui.events if e[0] == "touch"]
    assert len(touches) == 1
    assert touches[0][1]["x"] == 50
    assert touches[0][1]["y"] == 325


@pytest.mark.asyncio
async def test_legacy_action_touch_scope() -> None:
    tree = {
        "attributes": {"type": "Root", "bounds": "[0,0][500,600]"},
        "children": [
            {
                "attributes": {"type": "Sheet", "bounds": "[0,200][500,600]"},
                "children": [
                    {
                        "attributes": {
                            "type": "Button",
                            "text": "下一步",
                            "bounds": "[0,400][100,450]",
                            "clickable": "true",
                        },
                        "children": [],
                    }
                ],
            }
        ],
    }
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_action(
        {"action": {"type": "touch", "by_text": "下一步", "scope": "top_overlay"}}
    )
    touches = [e for e in ui.events if e[0] == "touch"]
    assert touches[0][1]["y"] == 425


@pytest.mark.asyncio
async def test_step_skipped_in_batch() -> None:
    class SkipUi(FakeUiDriver):
        async def assert_toast(
            self,
            text: str,
            *,
            timeout: float = 3.0,
            fuzzy: str = "equal",
            poll_interval: float = 0.3,
            on_unsupported: str = "error",
        ) -> None:
            if on_unsupported == "skip":
                raise StepSkipped("toast unsupported")
            await super().assert_toast(
                text,
                timeout=timeout,
                fuzzy=fuzzy,
                poll_interval=poll_interval,
                on_unsupported=on_unsupported,
            )

    agent = HylyreAgent(ui=SkipUi())
    batch = await steps_cmd.run_steps_on_agent(
        agent,
        [{"assert_toast": {"text": "x", "on_unsupported": "skip"}}],
    )
    assert batch["results"][0]["status"] == "skipped"


def test_resolved_outcome_skips_not_failed() -> None:
    tc = TestCase(
        case_id="T",
        name="n",
        preconditions="",
        steps="",
        expected="",
        priority="P0",
        ac_ref="",
    )
    result = ScenarioRunResult(
        feature="f",
        plan=ParsedPlan(path=Path("p.md"), cases=(tc,)),
        case_results=(CaseResult(case=tc, status="跳过", notes=""),),
        use_fakes=False,
    )
    assert resolved_outcome(result) == "partial"


@pytest.mark.asyncio
async def test_failure_dir_captures_failure_boundary_artifacts(tmp_path: Path) -> None:
    """A selector root failure inside a device session owes screen evidence."""

    tree = {
        "attributes": {"type": "Root", "bounds": "[0,0][100,100]"},
        "children": [],
    }
    agent = HylyreAgent(ui=FakeUiDriver(dump_tree=tree))
    batch = await steps_cmd.run_steps_on_agent(
        agent,
        [{"touch": {"by_text": "no such target"}}],
        failure_dir=tmp_path,
    )
    row = batch["results"][0]
    assert row["status"] == "error"
    step = row["step_result"]
    assert step["outcome"]["failure"]["domain"] == "selector"

    kinds = {a["kind"] for a in step["artifacts"]}
    assert {"ui_dump", "screenshot"} <= kinds
    for artifact in step["artifacts"]:
        # A reference is only ever produced from a file that exists, and its
        # digest is computed from the bytes actually written.
        written = tmp_path / Path(artifact["path"]).name
        assert written.is_file()
        assert artifact["sha256"] == hashlib.sha256(written.read_bytes()).hexdigest()
        assert not Path(artifact["path"]).is_absolute()


@pytest.mark.asyncio
async def test_failure_boundary_obligation_does_not_spread(tmp_path: Path) -> None:
    """Only selector/assertion root failures capture; the rule must stay narrow."""

    tree = {
        "attributes": {"type": "Root", "bounds": "[0,0][100,100]"},
        "children": [],
    }

    class FailUi(FakeUiDriver):
        async def touch(self, **kwargs: object) -> None:
            raise RuntimeError("tap failed")

    agent = HylyreAgent(ui=FailUi(dump_tree=tree))
    batch = await steps_cmd.run_steps_on_agent(
        agent, [{"touch": {"x": 1, "y": 2}}], failure_dir=tmp_path
    )
    step = batch["results"][0]["step_result"]
    assert step["outcome"]["failure"]["code"] == "internal.unexpected_exception"
    assert step["artifacts"] == []
    assert not list(tmp_path.glob("*.png"))


def _tree_node(attrs: dict, *children: dict) -> dict:
    return {"attributes": attrs, "children": list(children)}


@pytest.mark.asyncio
async def test_scroll_until_visible_only_searches_inside_list() -> None:
    outside = _tree_node({"type": "Text", "text": "招商银行", "bounds": "[0,0][100,30]"})
    list_only_other = _tree_node(
        {
            "type": "List",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        },
        _tree_node({"type": "Text", "text": "工商银行", "bounds": "[0,120][100,150]"}),
    )
    tree_before = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        outside,
        list_only_other,
    )
    list_with_target = _tree_node(
        {
            "type": "List",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        },
        _tree_node({"type": "Text", "text": "工商银行", "bounds": "[0,120][100,150]"}),
        _tree_node({"type": "Text", "text": "招商银行", "bounds": "[0,400][100,430]"}),
    )
    tree_after = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        outside,
        list_with_target,
    )

    class SeqAgent:
        def __init__(self) -> None:
            self.dumps = [tree_before, tree_before, tree_after]
            self.i = 0
            self.swipes = 0

        async def dump_ui(self) -> dict:
            t = self.dumps[min(self.i, len(self.dumps) - 1)]
            self.i += 1
            return {"tree": t}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = SeqAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "招商银行"},
        container={"by_type": "List"},
        max_scrolls=5,
    )
    assert agent.swipes >= 1
    assert hit.center == (50, 415)


@pytest.mark.asyncio
async def test_input_by_type_focuses_then_types_at_cursor() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,600]"},
        _tree_node(
            {"type": "Sheet", "bounds": "[0,200][500,600]"},
            _tree_node(
                {
                    "type": "TextInput",
                    "text": "",
                    "bounds": "[50,300][450,360]",
                    "clickable": "true",
                }
            ),
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_input(
        {
            "input": {
                "by_type": "TextInput",
                "scope": "top_overlay",
                "text": "123456",
            }
        }
    )
    touches = [e for e in ui.events if e[0] == "touch"]
    inputs = [e for e in ui.events if e[0] == "input_text"]
    assert len(touches) == 1
    assert touches[0][1]["x"] == 250
    assert touches[0][1]["y"] == 330
    assert len(inputs) == 1
    assert inputs[0][1]["text"] == "123456"
    assert inputs[0][1]["by_text"] is None
    assert inputs[0][1]["by_id"] is None


@pytest.mark.asyncio
async def test_input_into_one_step() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][400,400]"},
        _tree_node(
            {
                "type": "TextInput",
                "text": "",
                "bounds": "[10,10][110,60]",
                "clickable": "true",
            }
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_input(
        {"input": {"into": {"by_type": "TextInput"}, "text": "abc"}}
    )
    assert any(e[0] == "touch" for e in ui.events)
    inp = next(e for e in ui.events if e[0] == "input_text")
    assert inp[1]["text"] == "abc"
    assert inp[1]["by_text"] is None


@pytest.mark.asyncio
async def test_legacy_action_input_rich_selector() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][400,400]"},
        _tree_node(
            {
                "type": "TextInput",
                "text": "",
                "bounds": "[10,10][110,60]",
                "clickable": "true",
            }
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_action(
        {"action": {"type": "input", "by_type": "TextInput", "text": "xyz"}}
    )
    assert any(e[0] == "touch" for e in ui.events)
    inp = next(e for e in ui.events if e[0] == "input_text")
    assert inp[1]["text"] == "xyz"


@pytest.mark.asyncio
async def test_input_by_text_scope_keeps_text_in_predicate() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,600]"},
        _tree_node(
            {
                "type": "TextInput",
                "text": "验证码",
                "bounds": "[0,0][100,40]",
                "clickable": "true",
            }
        ),
        _tree_node(
            {"type": "Sheet", "bounds": "[0,200][500,600]"},
            _tree_node(
                {
                    "type": "TextInput",
                    "text": "",
                    "bounds": "[50,280][450,340]",
                    "clickable": "true",
                }
            ),
            _tree_node(
                {
                    "type": "TextInput",
                    "text": "验证码",
                    "bounds": "[50,400][450,460]",
                    "clickable": "true",
                }
            ),
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_input(
        {
            "input": {
                "by_text": "验证码",
                "scope": "top_overlay",
                "text": "123456",
            }
        }
    )
    touches = [e for e in ui.events if e[0] == "touch"]
    assert len(touches) == 1
    assert touches[0][1]["x"] == 250
    assert touches[0][1]["y"] == 430


@pytest.mark.asyncio
async def test_input_by_id_within_keeps_id_in_predicate() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,600]"},
        _tree_node(
            {
                "type": "TextInput",
                "id": "sms_field",
                "bounds": "[0,0][100,40]",
                "clickable": "true",
            }
        ),
        _tree_node(
            {"type": "Column", "bounds": "[0,100][500,600]"},
            _tree_node(
                {"type": "Text", "text": "短信验证", "bounds": "[0,120][100,150]"},
                _tree_node(
                    {
                        "type": "TextInput",
                        "text": "",
                        "bounds": "[0,160][100,200]",
                        "clickable": "true",
                    }
                ),
                _tree_node(
                    {
                        "type": "TextInput",
                        "id": "sms_field",
                        "bounds": "[0,220][100,260]",
                        "clickable": "true",
                    }
                ),
            ),
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_input(
        {
            "input": {
                "by_id": "sms_field",
                "within": {"by_text": "短信验证"},
                "text": "1234",
            }
        }
    )
    touches = [e for e in ui.events if e[0] == "touch"]
    assert len(touches) == 1
    assert touches[0][1]["x"] == 50
    assert touches[0][1]["y"] == 240
    inp = next(e for e in ui.events if e[0] == "input_text")
    assert inp[1]["text"] == "1234"
    assert inp[1]["by_id"] is None


@pytest.mark.asyncio
async def test_input_by_id_stays_native() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][400,400]"},
        _tree_node(
            {
                "type": "TextInput",
                "id": "sms_field",
                "text": "",
                "bounds": "[10,10][110,60]",
            }
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_input({"input": {"by_id": "sms_field", "text": "99"}})
    assert not any(e[0] == "touch" for e in ui.events)
    inp = next(e for e in ui.events if e[0] == "input_text")
    assert inp[1]["by_id"] == "sms_field"


@pytest.mark.asyncio
async def test_scroll_until_visible_immediate_in_container() -> None:
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        },
        _tree_node(
            {"type": "Text", "text": "华为支付", "bounds": "[0,200][100,230]"}
        ),
    )
    tree = _tree_node({"type": "Root", "bounds": "[0,0][500,800]"}, scroll)

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "华为支付"},
        container={"by_type": "Scroll"},
    )
    assert agent.swipes == 0
    assert hit.center == (50, 215)


@pytest.mark.asyncio
async def test_scroll_bounds_fallback_when_target_sibling_of_scroll() -> None:
    """Target visible inside scroll bounds but not under scroll_root subtree."""
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        }
    )
    target = _tree_node(
        {"type": "Text", "text": "华为支付", "bounds": "[50,200][150,230]"}
    )
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        scroll,
        target,
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "华为支付"},
        container={"by_type": "Scroll"},
    )
    assert agent.swipes == 0
    assert hit.center == (100, 215)


@pytest.mark.asyncio
async def test_scroll_visible_when_container_not_scrollable() -> None:
    """TC-013: Scroll reports scrollable=false but target is visible inside."""
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "false",
            "bounds": "[0,285][1320,2036]",
        },
        _tree_node(
            {
                "type": "Row",
                "clickable": "true",
                "enabled": "true",
                "bounds": "[48,1667][1272,1819]",
            },
            _tree_node(
                {
                    "type": "Text",
                    "text": "华为支付",
                    "bounds": "[96,1715][1199,1771]",
                }
            ),
        ),
    )
    tree = _tree_node({"type": "Root", "bounds": "[0,0][1320,2800]"}, scroll)

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "华为支付"},
        container={"by_type": "Scroll"},
    )
    assert agent.swipes == 0
    assert hit.center == (660, 1743)


@pytest.mark.asyncio
async def test_scroll_pre_lift_bounds_when_target_sibling_of_croot() -> None:
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "false",
            "bounds": "[0,100][500,600]",
        }
    )
    target = _tree_node(
        {"type": "Text", "text": "华为支付", "bounds": "[50,200][150,230]"}
    )
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        scroll,
        target,
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "华为支付"},
        container={"by_type": "Scroll"},
    )
    assert agent.swipes == 0
    assert hit.center == (100, 215)


@pytest.mark.asyncio
async def test_scroll_pre_lift_bounds_when_lifted_center_outside() -> None:
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "false",
            "bounds": "[0,285][1320,2036]",
        }
    )
    row = _tree_node(
        {
            "type": "Row",
            "clickable": "true",
            "enabled": "true",
            "bounds": "[0,1700][1320,2500]",
        },
        _tree_node(
            {
                "type": "Text",
                "text": "华为支付",
                "bounds": "[96,1715][1199,1771]",
            }
        ),
    )
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][1320,2800]"},
        scroll,
        row,
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "华为支付"},
        container={"by_type": "Scroll"},
    )
    assert agent.swipes == 0
    assert hit.center == (647, 1743)


@pytest.mark.asyncio
async def test_scroll_visible_when_container_none() -> None:
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        _tree_node(
            {"type": "Text", "text": "已可见", "bounds": "[10,10][110,40]"}
        ),
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "已可见"},
        container=None,
    )
    assert agent.swipes == 0
    assert hit.center == (60, 25)


@pytest.mark.asyncio
async def test_scroll_native_fallback_gate_with_container() -> None:
    from hylyre.api.exceptions import SelectorResolutionError

    outside = _tree_node(
        {"type": "Text", "text": "同名", "bounds": "[0,0][100,30]"}
    )
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "false",
            "bounds": "[0,100][500,600]",
        },
        _tree_node({"type": "Text", "text": "其他", "bounds": "[0,120][100,150]"}),
    )
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        outside,
        scroll,
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    with pytest.raises(SelectorResolutionError):
        await scroll_until_visible(
            agent,
            target_pred={"by_text": "同名"},
            container={"by_type": "Scroll"},
            max_scrolls=2,
        )
    assert agent.swipes == 0


@pytest.mark.asyncio
async def test_scroll_list_fallback_to_scroll() -> None:
    scroll_only_before = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        },
        _tree_node({"type": "Text", "text": "工商银行", "bounds": "[0,120][100,150]"}),
    )
    scroll_with_target = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "true",
            "bounds": "[0,100][500,600]",
        },
        _tree_node({"type": "Text", "text": "工商银行", "bounds": "[0,120][100,150]"}),
        _tree_node({"type": "Text", "text": "招商银行", "bounds": "[0,400][100,430]"}),
    )
    tree_before = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        scroll_only_before,
    )
    tree_after = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        scroll_with_target,
    )

    class SeqAgent:
        def __init__(self) -> None:
            self.dumps = [tree_before, tree_before, tree_after]
            self.i = 0
            self.swipes = 0

        async def dump_ui(self) -> dict:
            t = self.dumps[min(self.i, len(self.dumps) - 1)]
            self.i += 1
            return {"tree": t}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = SeqAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "招商银行"},
        container=None,
        max_scrolls=5,
    )
    assert agent.swipes >= 1
    assert hit.center == (50, 415)


def test_is_pure_by_text_pred_ignores_visible() -> None:
    assert is_pure_by_text_pred({"by_text": "x", "visible": True}) is True
    assert is_pure_by_text_pred({"by_text": "x", "by_type": "Button"}) is False


@pytest.mark.asyncio
async def test_scroll_by_text_fallback_with_visible_pred() -> None:
    """visible=True filters zero-area nodes in-loop; fallback resolves without visible."""
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        _tree_node(
            {
                "type": "Text",
                "text": "回退目标",
                "bounds": "[10,10][10,10]",
                "clickable": "true",
            }
        ),
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "回退目标", "visible": True},
        container=None,
    )
    assert agent.swipes == 0
    assert hit.center == (10, 10)


@pytest.mark.asyncio
async def test_scroll_to_block_triggers_by_text_fallback_with_visible() -> None:
    """Production path: _apply_scroll_to_block injects visible=True before scroll_until_visible."""
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        _tree_node(
            {
                "type": "Text",
                "text": "回退目标",
                "bounds": "[10,10][10,10]",
                "clickable": "true",
            }
        ),
    )
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    await agent.run_planned_scroll_to({"scroll_to": {"by_text": "回退目标"}})
    assert not any(e[0] == "swipe" for e in ui.events)


@pytest.mark.asyncio
async def test_scroll_degenerate_clickable_falls_back_to_text_center() -> None:
    """Zero-area clickable lift yields (0,0); tap falls back to Text node center."""
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        _tree_node(
            {
                "type": "Row",
                "clickable": "true",
                "enabled": "true",
                "bounds": "[0,0][0,0]",
            },
            _tree_node(
                {"type": "Text", "text": "目标", "bounds": "[50,50][150,80]"}
            ),
        ),
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    hit = await scroll_until_visible(
        agent,
        target_pred={"by_text": "目标", "visible": True},
        container=None,
    )
    assert agent.swipes == 0
    assert hit.center == (100, 65)
    assert hit.center != (0, 0)


@pytest.mark.asyncio
async def test_scroll_pre_lift_prefers_clickable_ranked_hit() -> None:
    scroll = _tree_node(
        {
            "type": "Scroll",
            "scrollable": "false",
            "bounds": "[0,100][500,600]",
        }
    )
    plain = _tree_node(
        {"type": "Text", "text": "项", "bounds": "[50,150][80,180]"}
    )
    clickable = _tree_node(
        {
            "type": "Row",
            "clickable": "true",
            "enabled": "true",
            "bounds": "[50,300][200,340]",
        },
        _tree_node({"type": "Text", "text": "项", "bounds": "[60,310][90,330]"}),
    )
    tree = _tree_node(
        {"type": "Root", "bounds": "[0,0][500,800]"},
        scroll,
        plain,
        clickable,
    )

    class OneDumpAgent:
        swipes = 0

        async def dump_ui(self) -> dict:
            return {"tree": tree}

        async def run_planned_swipe(self, _payload: dict) -> None:
            self.swipes += 1

    agent = OneDumpAgent()
    with pytest.raises(Exception, match="ambiguous"):
        await scroll_until_visible(
            agent,
            target_pred={"by_text": "项"},
            container={"by_type": "Scroll"},
        )
    assert agent.swipes == 0


@pytest.mark.asyncio
async def test_scroll_native_by_text_locate_when_dump_empty() -> None:
    tree = _tree_node({"type": "Root", "bounds": "[0,0][500,800]"})
    ui = FakeUiDriver(
        dump_tree=tree,
        native_locate_by_text={"仅原生": (200, 300)},
    )
    agent = HylyreAgent(ui=ui)
    with pytest.raises(Exception, match="not found"):
        await scroll_until_visible(
            agent,
            target_pred={"by_text": "仅原生", "visible": True},
            container=None,
        )


@pytest.mark.asyncio
async def test_scroll_to_block_native_touch_when_all_resolve_misses() -> None:
    tree = _tree_node({"type": "Root", "bounds": "[0,0][500,800]"})
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    with pytest.raises(Exception, match="not found"):
        await agent.run_planned_scroll_to(
            {"scroll_to": {"by_text": "原生点击", "tap": True}}
        )
    assert not [e for e in ui.events if e[0] == "touch"]


def _adjacent_controls(*, enabled=False, clickable_row=False, label="Undo") -> dict:
    undo = _tree_node({
        "id": "undo", "type": "Button", "text": label, "bounds": "[1091,261][1272,369]",
        "enabled": enabled, "clickable": enabled,
    })
    add = _tree_node({
        "id": "add", "type": "Button", "bounds": "[639,261][862,369]",
        "enabled": True, "clickable": True,
    })
    row = _tree_node({
        "id": "row", "type": "Row", "bounds": "[0,249][1320,393]",
        "enabled": True, "clickable": clickable_row,
    }, _tree_node({"type": "Wrapper"}, add), undo)
    return _tree_node({"type": "Root", "bounds": "[0,0][1320,2400]"}, row)


@pytest.mark.parametrize("operation", ["touch", "input", "scroll_to", "drag_start", "drag_end"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_adjacent_control_dispatch(operation, enabled):
    pred = {"by_text": "Undo", "match": "exact"}
    coordinate = {"x": 80, "y": 200}
    steps = {
        "touch": {"touch": pred},
        "input": {"input": {"into": pred, "text": "sample"}},
        "scroll_to": {"scroll_to": {"by_text": "Undo", "tap": True}},
        "drag_start": {"drag": {"start": pred, "end": coordinate}},
        "drag_end": {"drag": {"start": coordinate, "end": pred}},
    }
    ui = FakeUiDriver(dump_tree=_adjacent_controls(enabled=enabled))
    result = await dispatch_planned_step(HylyreAgent(ui=ui), steps[operation])
    request = result.selector.request.to_dict()
    assert request == {
        "kind": "by_text", "value": "Undo",
        "match": None if operation == "scroll_to" else "exact", "constraints": {},
    }
    actions = [(name, payload) for name, payload in ui.events if name not in {"connect", "dump_ui"}]
    assert [name for name, _ in ui.events].count("dump_ui") == 1
    resolution = result.selector.resolution.to_dict()
    if enabled:
        assert result.outcome_dict()["status"] == "passed"
        assert resolution["selected"] == {"id": "undo", "bounds": "[1091,261][1272,369]"}
        if operation.startswith("drag"):
            assert [name for name, _ in actions] == ["drag"]
            assert actions[0][1][operation.removeprefix("drag_")] == (1181, 315)
        else:
            assert [name for name, _ in actions] == (["touch", "input_text"] if operation == "input" else ["touch"])
            assert (actions[0][1]["x"], actions[0][1]["y"]) == (1181, 315)
            assert result.observation.facts["center"] == [1181, 315]
    else:
        assert actions == []
        assert result.failure.code == "selector.x_hylyre.unsafe_action_target"
        assert result.observation.performed is False
        assert "center" not in result.observation.facts
        assert resolution == {
            "state": "unresolvable", "candidate_count": 1, "selected": None,
            "candidates": [{"id": "undo", "bounds": "[1091,261][1272,369]"}],
            "reason_code": "selector.x_hylyre.conflicting_hit",
            "facts": {"dump_status": "available", "request_complete": True,
                      "resolver_entered": True, "candidate_countable": True},
        }


@pytest.mark.parametrize("in_subtree", [False, True])
async def test_container_tap_checks_last_scroll_frame(in_subtree):
    conflict = _adjacent_controls(clickable_row=True)
    row = conflict["children"].pop()
    container = _tree_node({
        "type": "Scroll", "id": "region", "scrollable": True, "bounds": "[0,0][1320,800]",
    })
    conflict["children"].append(container)
    (container["children"] if in_subtree else conflict["children"]).append(row)

    class ScrollingDriver(FakeUiDriver):
        async def swipe(self, **kwargs):
            await super().swipe(**kwargs)
            self.dump_tree = conflict

    ui = ScrollingDriver(dump_tree=_tree_node(conflict["attributes"], _tree_node(container["attributes"])))
    result = await dispatch_planned_step(HylyreAgent(ui=ui), {"scroll_to": {
        "by_text": "Undo", "in": {"by_id": "region"}, "max_scrolls": 1, "tap": True,
    }})
    assert result.failure.code == "selector.x_hylyre.unsafe_action_target"
    assert result.observation.performed is False
    assert result.observation.facts["scrolls_performed"] == 1
    assert [name for name, _ in ui.events if name in {"swipe", "touch"}] == ["swipe"]


async def test_conflict_does_not_change_locating_or_structured_actions():
    tree = _adjacent_controls()
    root_row = tree["children"][0]
    add = root_row["children"][0]["children"][0]
    add["attributes"]["key"] = add["attributes"].pop("id")
    ui = FakeUiDriver(dump_tree=tree)
    agent = HylyreAgent(ui=ui)
    located = await dispatch_planned_step(agent, {"scroll_to": {"by_text": "Undo"}})
    assert located.selector.resolution.selected["id"] == "row"
    assert not [name for name, _ in ui.events if name in {"touch", "swipe"}]

    scoped = await dispatch_planned_step(agent, {"touch": {
        "by_text": "Undo", "within": {"by_id": "row"},
    }})
    assert scoped.selector.resolution.selected["id"] == "undo"
    assert scoped.observation.facts["center"] == [1181, 315]
    native = await dispatch_planned_step(agent, {"touch": {"by_id": "undo"}})
    assert native.selector.resolution.selected["id"] == "undo"
    assert native.observation.facts == {"engine": "native"}
    drag = await dispatch_planned_step(agent, {"drag": {
        "start": {"x": 1, "y": 1}, "end": {"by_key": "add"},
    }})
    assert drag.selector.resolution.selected["id"] == "add"
    assert ui.events[-1][1]["end"] == (750, 315)


@pytest.mark.parametrize("bounds", [None, "[1091,261][1091,261]"])
async def test_inactive_text_target_requires_usable_original_bounds(bounds):
    tree = _adjacent_controls()
    undo = tree["children"][0]["children"][1]["attributes"]
    undo["bounds"] = bounds
    ui = FakeUiDriver(dump_tree=tree)
    result = await dispatch_planned_step(HylyreAgent(ui=ui), {"touch": {"by_text": "Undo"}})
    assert result.failure.code == "selector.x_hylyre.unsafe_action_target"
    assert result.selector.resolution.candidates[0] == {"id": "undo", "bounds": bounds}
    assert not [name for name, _ in ui.events if name == "touch"]


@pytest.mark.parametrize("capture_available", [True, False])
def test_cli_conflict_trace_uses_failure_boundary(tmp_path, monkeypatch, capture_available):
    private_text = "account:6222021234567890"

    class CaptureDriver(FakeUiDriver):
        async def dump_ui(self):
            if not capture_available and any(name == "dump_ui" for name, _ in self.events):
                raise RuntimeError("device transport closed")
            return await super().dump_ui()

        async def screenshot(self):
            if not capture_available:
                raise RuntimeError("device transport closed")
            return await super().screenshot()

    ui = CaptureDriver(dump_tree=_adjacent_controls(label=private_text))

    async def with_driver(**kwargs):
        return await kwargs["fn"](HylyreAgent(ui=ui))

    monkeypatch.setattr(steps_cmd, "_with_hypium_agent", with_driver)
    steps_path = tmp_path / "steps.json"
    steps_path.write_text(json.dumps([
        {"touch": {"x": 4, "y": 6}},
        {"input": {"into": {"by_text": private_text}, "text": "secret input"}},
        {"touch": {"x": 9, "y": 11}},
    ]), encoding="utf-8")
    report = tmp_path / "report.md"
    trace = tmp_path / "trace.json"
    result = CliRunner().invoke(app, [
        "run", "--steps-file", str(steps_path), "--feature", "unsafe-target",
        "--report-out", str(report), "--trace-out", str(trace),
    ])
    assert trace.is_file(), result.output
    trace_text = trace.read_text(encoding="utf-8")
    assert "6222021234567890" not in trace_text
    assert "secret input" not in trace_text
    assert "6222021234567890" not in report.read_text(encoding="utf-8")
    run_case = json.loads(trace_text)["cases"][0]
    first, failed, subsequent = run_case["steps"]
    assert [step["index"] for step in (first, failed, subsequent)] == [0, 1, 2]
    assert [step["outcome"]["status"] for step in (first, failed, subsequent)] == ["passed", "failed", "blocked"]
    assert failed["device_session"]
    assert failed["outcome"]["failure"]["code"] == "selector.x_hylyre.unsafe_action_target"
    assert failed["outcome"]["observation"]["performed"] is False
    assert failed["selector"]["request"]["constraints"] == {}
    assert failed["selector"]["resolution"]["candidates"] == [{"id": "undo", "bounds": "[1091,261][1272,369]"}]
    assert not validate_against("/$defs/stepResultV1", failed)
    assert verify_report(report, trace)
    assert run_case["evidence"] == ("complete" if capture_available else "incomplete")
    if capture_available:
        assert {ref["kind"] for ref in failed["artifacts"]} == {"ui_dump", "screenshot"}
        for ref in failed["artifacts"]:
            assert ref["sha256"] == hashlib.sha256((trace.parent / ref["path"]).read_bytes()).hexdigest()
    else:
        assert not failed["artifacts"]
        assert failed["extensions"]["hylyre.capture"]["screen"] == "unavailable"
    assert [name for name, _ in ui.events if name in {"touch", "input_text"}] == ["touch"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_adjacent_control_waits_keep_observed_node_identity(enabled):
    agent = HylyreAgent(ui=FakeUiDriver(dump_tree=_adjacent_controls(enabled=enabled)))
    for pred, observed in (({"by_text": "Undo", "match": "exact"}, True), ({"by_id": "undo"}, enabled)):
        expected_id = "undo" if enabled or "by_id" in pred else "row"
        for expected in (False, True):
            result = await dispatch_planned_step(agent, {"wait_for": {
                **pred, "enabled": expected, "timeout": 0.001,
            }})
            matching = expected == observed
            assert result.outcome_dict()["status"] == ("passed" if matching else "failed")
            assert result.selector.resolution.state == ("unique" if matching else "not_found")
            assert result.observation.facts["property_observations"] == [
                {"id": expected_id, "properties": {"enabled": observed}},
            ]

    gone = await dispatch_planned_step(agent, {"wait_gone": {
        "by_id": "missing", "enabled": True, "timeout": 0.001,
    }})
    assert gone.outcome_dict()["status"] == "passed"
    assert gone.observation.facts["property_observations"] == []


async def test_indexed_tap_fallback_keeps_the_original_scoped_match():
    def button(button_id, label_id, y):
        return _tree_node({
            "type": "Button", "id": button_id, "bounds": "[0,0][0,0]", "clickable": True,
        }, _tree_node({
            "type": "Text", "id": label_id, "text": "Label", "bounds": f"[50,{y}][150,{y + 30}]",
        }))

    overlay = _tree_node({"type": "Sheet", "bounds": "[0,0][500,800]"},
                         button("first", "label-first", 100), button("second", "label-second", 300))
    root = _tree_node({"type": "Root", "bounds": "[0,0][500,800]"}, button("back", "hidden", 500), overlay)
    ui = FakeUiDriver(dump_tree=root)
    agent = HylyreAgent(ui=ui)
    pred = {"all": [{"by_text": "Label", "match": "exact"}, {"by_type": "Button"}], "scope": "top_overlay"}
    ambiguous = await dispatch_planned_step(agent, {"scroll_to": {**pred, "tap": True}})
    assert ambiguous.failure.code == "selector.ambiguous"
    assert not [event for event in ui.events if event[0] == "touch"]

    result = await dispatch_planned_step(agent, {"scroll_to": {**pred, "tap": True, "index": 1}})
    assert result.selector.resolution.selected == {"id": "label-second", "bounds": "[50,300][150,330]"}
    assert result.observation.facts["center"] == [100, 315]
    assert ui.events[-1][1]["y"] == 315


async def test_labels_of_clickable_owner_deduplicate_with_inactive_sibling():
    tree = _adjacent_controls(clickable_row=True)
    row = tree["children"][0]
    row["children"][0]["attributes"]["enabled"] = False
    row["children"].append(_tree_node({
        "type": "Text", "text": "Undo", "bounds": "[1100,325][1200,350]",
    }))
    ui = FakeUiDriver(dump_tree=tree)
    result = await dispatch_planned_step(HylyreAgent(ui=ui), {"touch": {
        "all": [{"by_text": "Undo", "match": "exact"}, {"by_id": "row"}],
    }})
    assert result.selector.resolution.selected == {"id": "row", "bounds": "[0,249][1320,393]"}
    assert result.observation.facts["center"] == [660, 321]
    assert [name for name, _ in ui.events if name == "touch"] == ["touch"]


@pytest.mark.parametrize("operation", ["touch", "scroll_to"])
@pytest.mark.parametrize("cover", ["background_mask", "foreground_mask", "overlapping_control"])
async def test_mask_order_for_text_in_clickable_panel(operation, cover):
    mask = _tree_node({
        "id": "mask", "type": "Column", "clickable": True, "enabled": True,
        "bounds": "[640,1060][680,1140]" if cover == "overlapping_control" else "[0,0][1320,2400]",
    })
    label = _tree_node({"type": "Text", "text": "Bank", "bounds": "[40,1060][300,1140]"})
    item = _tree_node({
        "id": "item", "type": "Row", "clickable": True, "enabled": True,
        "bounds": "[0,1000][1320,1200]",
    }, label)
    panel = _tree_node({"type": "Column", "bounds": "[0,800][1320,2400]"}, item)
    branches = (panel, mask) if cover == "foreground_mask" else (mask, panel)
    stack = _tree_node({"type": "Stack"}, *branches)
    tree = _tree_node({"type": "Root", "bounds": "[0,0][1320,2400]"}, stack)
    ui = FakeUiDriver(dump_tree=tree)
    pred = {"by_text": "Bank", "match": "exact"}
    if operation == "scroll_to":
        pred["tap"] = True
    result = await dispatch_planned_step(HylyreAgent(ui=ui), {operation: pred})
    clicks = [(event["x"], event["y"]) for name, event in ui.events if name == "touch"]
    if cover == "background_mask":
        assert result.selector.resolution.selected == {"id": "item", "bounds": "[0,1000][1320,1200]"}
        assert clicks == [(660, 1100)]
    else:
        assert result.failure.code == "selector.x_hylyre.unsafe_action_target"
        assert not clicks


@pytest.mark.parametrize("constraint", ["text_only", "within", "host_type", "host_and_fragment", "incorrect_type"])
async def test_dispatch_inline_uses_host_identity_and_real_fragment_bounds(constraint):
    def rich_host(kind, host_id, fragment_id, top):
        return _tree_node({
            "id": host_id, "type": kind, "text": "agree Terms", "bounds": f"[0,{top}][1000,{top + 100}]",
            "spans": [{
                "id": fragment_id, "text": "Terms", "clickable": True,
                "bounds": f"[600,{top}][900,{top + 100}]",
            }],
        })

    host = rich_host("Text", "host", "terms", 100)
    other = rich_host("Button", "other-host", "other-terms", 300)
    text = {"by_text": "Terms", "match": "exact"}
    if constraint == "text_only":
        nodes = (host,)
        pred = text
    elif constraint == "within":
        nodes = (other, host)
        pred = {**text, "within": {"by_id": "host"}}
    else:
        nodes = (other, host)
        kind = "Row" if constraint == "incorrect_type" else "Text"
        pred = {"all": [text, {"by_type": kind}], "enabled": True}
        if constraint == "host_and_fragment":
            pred["all"].extend([{"by_id": "host"}, {"by_id": "terms"}])

    ui = FakeUiDriver(dump_tree=_tree_node({"type": "Root", "bounds": "[0,0][1320,2400]"}, *nodes))
    result = await dispatch_planned_step(HylyreAgent(ui=ui), {"touch": pred})
    clicks = [(event["x"], event["y"]) for name, event in ui.events if name == "touch"]
    if constraint == "incorrect_type":
        assert result.failure.code == "selector.not_found"
        assert not clicks
    else:
        assert clicks == [(750, 150)]
        assert result.selector.resolution.selected == {"id": "terms", "bounds": "[600,100][900,200]"}
        assert result.observation.facts["resolution_kind"] == "span_bounds"
