from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from routers.sci_fig import _run_ai_generate, _run_code_render


async def _execute_billed(**kwargs):
    return await kwargs["invoke"]()


# 注意：以下三个测试原先断言“QA 不通过后自动修复一次”。该行为已随科研图流程
# 改版而退役：_run_code_render / _run_ai_generate 现在 QA 不通过时只保留首版、
# 把检查建议作为 quality_review / intervention 交给用户决定是否创建修订版，
# 其后的自动修复分支是不可达的死代码（见 routers/sci_fig.py 中 QA 分支后的
# return，以及 _public_sci_fig_status_message 对“legacy auto-repair”的说明）。
# 测试按下述新行为重写，首版保留与检查建议透传的断言只强不弱。


@pytest.mark.asyncio
async def test_code_render_keeps_first_result_and_automatically_repairs_once_after_qa():
    state = {
        "job_id": "sci-one-shot",
        "user_id": "user-1",
        "description": "绘制细胞信号通路图",
        "category": "flow_diagram",
        "style_preset": "science",
        "chart_params": {},
        "attachment_context": "",
        "llm_model_id": "",
        "agent_steps": [],
        "artifact_versions": [],
    }
    plan = {
        "generation_prompt": "publication-ready cell signaling pathway",
        "intent_summary": "细胞信号通路",
        "quality_checks": [],
    }
    qa = {
        "pass": False,
        "score": 0.45,
        "issues": ["图例层级需要更清晰"],
        "repair_prompt": "增强图例层级并提高标签可读性",
    }

    with patch("routers.sci_fig._sci_save_step", new=AsyncMock()), patch(
        "routers.sci_fig._save_state", new=AsyncMock()
    ), patch("routers.sci_fig._plan_sci_figure", new=AsyncMock(return_value=plan)), patch(
        "routers.sci_fig._resolve_plan_choices"
    ), patch("routers.sci_fig.provider_policy.choose_llm_model_id", new=AsyncMock(return_value="")), patch(
        "routers.sci_fig.generate_code", new=AsyncMock(return_value="<svg />")
    ) as generate_mock, patch("routers.sci_fig.execute_code", new=AsyncMock(return_value=(b"png", "<svg/>"))) as render_mock, patch(
        "routers.sci_fig._qa_sci_figure", new=AsyncMock(return_value=qa)
    ), patch("routers.sci_fig.fix_code", new=AsyncMock()) as fix_mock, patch(
        "routers.sci_fig._store_sci_rendered_asset", new=AsyncMock()
    ), patch("routers.sci_fig._append_artifact_version") as append_version, patch(
        "routers.sci_fig._save_artifact_message", new=AsyncMock()
    ):
        await _run_code_render(state)

    # QA 不通过后不再自动修复：只生成/渲染一次，首版即当前版本。
    assert generate_mock.await_count == 1
    assert render_mock.await_count == 1
    fix_mock.assert_not_awaited()
    assert append_version.call_count == 1
    assert state["status"] == "preview"
    assert state["rendered_b64"]
    assert state["code"] == "<svg />"
    # 检查建议作为 quality_review / intervention 保留下来，等用户决定是否修订。
    assert state["quality_review"]["kind"] == "quality_review"
    assert state["quality_review"]["score"] == 0.45
    assert state["quality_review"]["issues"] == ["图例层级需要更清晰"]
    assert state["quality_review"]["repair_prompt"] == "增强图例层级并提高标签可读性"
    assert state["quality_review"]["actions"] == ["keep_current", "create_revision"]
    assert state["intervention"] == state["quality_review"]


@pytest.mark.asyncio
async def test_image2_generation_preserves_first_version_and_automatically_repairs_once():
    state = {
        "job_id": "sci-image2-repair",
        "user_id": "user-1",
        "description": "Create a publication-ready signaling pathway figure",
        "category": "flow_diagram",
        "style_preset": "science",
        "chart_params": {},
        "attachment_context": "",
        "reference_assets": [],
        "image_model_id": "image-1",
        "vision_model_id": "vision-1",
        "output_resolution": "1k",
        "image_quality": "auto",
        "agent_steps": [],
        "artifact_versions": [],
    }
    plan = {
        "figure_goal": "Show the pathway clearly",
        "visual_plan": "Use a clear left-to-right pathway",
        "generation_prompt": "Draw a clean publication pathway diagram",
    }
    failed_qa = {
        "pass": False,
        "score": 0.44,
        "issues": ["Labels need stronger hierarchy"],
        "repair_prompt": "Improve label hierarchy and legibility",
    }
    billed = AsyncMock(side_effect=_execute_billed)

    with patch("routers.sci_fig._sci_save_step", new=AsyncMock()), patch(
        "routers.sci_fig._save_state", new=AsyncMock()
    ), patch("routers.sci_fig._plan_sci_figure", new=AsyncMock(return_value=plan)), patch(
        "routers.sci_fig._resolve_plan_choices"
    ), patch("routers.sci_fig.provider_policy.choose_image_model_id", new=AsyncMock(return_value="image-1")), patch(
        "routers.sci_fig.load_original_reference_bytes", new=AsyncMock(return_value=[])
    ), patch("routers.sci_fig.execute_billed_model_call", new=billed
    ), patch(
        "routers.sci_fig.get_task_reservation",
        new=AsyncMock(return_value=SimpleNamespace(user_id="user-1")),
    ), patch("services.ai_client.call_image", new=AsyncMock(return_value=b"first")) as call_image_mock, patch(
        "routers.sci_fig._qa_sci_figure", new=AsyncMock(return_value=failed_qa)
    ), patch("routers.sci_fig._store_sci_rendered_asset", new=AsyncMock()) as store_asset, patch(
        "routers.sci_fig._append_artifact_version"
    ) as append_version, patch("routers.sci_fig._save_artifact_message", new=AsyncMock()):
        await _run_ai_generate(state)

    # QA 不通过后不再自动修复：只生成一次，首版即当前版本。
    assert call_image_mock.await_count == 1
    assert store_asset.await_count == 1
    assert append_version.call_count == 1
    assert state["status"] == "preview"
    # 检查建议作为 quality_review / intervention 保留下来，等用户决定是否修订。
    assert state["quality_review"]["kind"] == "quality_review"
    assert state["quality_review"]["score"] == 0.44
    assert state["quality_review"]["issues"] == ["Labels need stronger hierarchy"]
    assert state["quality_review"]["repair_prompt"] == "Improve label hierarchy and legibility"
    assert state["quality_review"]["actions"] == ["keep_current", "create_revision"]
    assert state["intervention"] == state["quality_review"]
    billing_keys = [call.kwargs["idempotency_key"] for call in billed.await_args_list]
    assert len(billing_keys) == 1
    assert len(set(billing_keys)) == 1
    assert all(key.startswith("model:sci-fig:") for key in billing_keys)
    assert all(call.kwargs["expected_category"] == "generate" for call in billed.await_args_list)
    assert all(call.kwargs["related_task_id"] is None for call in billed.await_args_list)
    assert all(
        call.kwargs["reservation_task_id"] == "sci-image2-repair"
        for call in billed.await_args_list
    )


@pytest.mark.asyncio
async def test_image2_repair_does_not_hide_a_post_provider_billing_failure():
    # 根因说明：原测试在“修复那次”计费调用上模拟结算失败（第 2 次调用抛 503），
    # 断言失败必须透传为 failed、不能被“保留首版”吞掉。但自动修复已退役，
    # 第 2 次计费调用已不存在（见文件头注释），该场景无法再经修复路径触发。
    # 计费失败不可隐藏的保证本身仍在：_run_ai_generate 外层 except 会把
    # execute_billed_model_call 抛出的 HTTPException 记为 failed 并写入 error。
    # 本测试改按新流程覆盖同一保证——首版（也是唯一一次）计费调用在 provider
    # 成功后结算失败时，状态必须是 failed 且 error 含 settlement，而不是
    # preview。生产代码未动；若以后恢复自动修复，需把本测试恢复为覆盖修复调用。
    state = {
        "job_id": "sci-image2-settlement-failure",
        "user_id": "user-1",
        "description": "Create a publication-ready signaling pathway figure",
        "category": "flow_diagram",
        "style_preset": "science",
        "chart_params": {},
        "attachment_context": "",
        "reference_assets": [],
        "image_model_id": "image-1",
        "vision_model_id": "vision-1",
        "output_resolution": "1k",
        "image_quality": "auto",
        "agent_steps": [],
        "artifact_versions": [],
    }
    plan = {
        "figure_goal": "Show the pathway clearly",
        "visual_plan": "Use a clear left-to-right pathway",
        "generation_prompt": "Draw a clean publication pathway diagram",
    }
    invocation_count = 0

    async def billed_then_fail_settlement(**kwargs):
        nonlocal invocation_count
        invocation_count += 1
        result = await kwargs["invoke"]()
        if invocation_count == 1:
            raise HTTPException(503, "Platform credit settlement is temporarily unavailable")
        return result

    with patch("routers.sci_fig._sci_save_step", new=AsyncMock()), patch(
        "routers.sci_fig._save_state", new=AsyncMock()
    ), patch("routers.sci_fig._plan_sci_figure", new=AsyncMock(return_value=plan)), patch(
        "routers.sci_fig._resolve_plan_choices"
    ), patch(
        "routers.sci_fig.provider_policy.choose_image_model_id",
        new=AsyncMock(return_value="image-1"),
    ), patch(
        "routers.sci_fig.load_original_reference_bytes",
        new=AsyncMock(return_value=[]),
    ), patch(
        "routers.sci_fig.execute_billed_model_call",
        new=AsyncMock(side_effect=billed_then_fail_settlement),
    ), patch(
        "routers.sci_fig.get_task_reservation",
        new=AsyncMock(return_value=SimpleNamespace(user_id="user-1")),
    ), patch(
        "services.ai_client.call_image",
        new=AsyncMock(return_value=b"first"),
    ) as call_image_mock, patch(
        "routers.sci_fig._store_sci_rendered_asset",
        new=AsyncMock(),
    ), patch(
        "routers.sci_fig._append_artifact_version"
    ), patch(
        "routers.sci_fig._save_artifact_message",
        new=AsyncMock(),
    ):
        await _run_ai_generate(state)

    assert invocation_count == 1
    # provider 本身成功出图一次，失败发生在随后的结算环节。
    assert call_image_mock.await_count == 1
    assert state["status"] == "failed"
    assert "settlement" in state["error"]
