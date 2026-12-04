import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from interview_agent.model_adapter import ModelError
from interview_agent.workbench_routing import RoutingContext, collection_keywords, rule_decision, shadow_candidate, split_message
from interview_agent.tests import test_workbench as fixtures


class RoutingTests(TestCase):
    def test_only_complete_navigation_requests_match(self):
        for text in ("打开设置", "请打开岗位池", "先查看个人资料页面"):
            self.assertEqual(rule_decision(RoutingContext(text, None, None, False))["action"], "open_workspace_tool")
        for text in ("不要打开设置", "请打开设置还是岗位池？", "打开设置，然后搜索岗位", "示例：“打开设置”",
                     "打开设置\n申请投递", "继续", "B"):
            self.assertIsNone(rule_decision(RoutingContext(text, None, None, False)), text)

    def test_selected_detail_uses_owner_checked_id(self):
        self.assertIsNone(rule_decision(RoutingContext("查看已选岗位详情", None, None, False)))
        decision = rule_decision(RoutingContext("查看已选岗位详情", "job1", None, False))
        self.assertEqual(decision, {"action": "job_detail", "arguments": {"job_id": "job1"}})

    def test_shadow_uses_context_for_a_draft_and_abstains_on_ambiguous_input(self):
        self.assertEqual(shadow_candidate(RoutingContext("定制简历和招呼语", "job1", "mat1", False)), "draft_application")
        self.assertEqual(shadow_candidate(RoutingContext("定制简历和招呼语", None, None, False)), "ask")
        self.assertIsNone(shadow_candidate(RoutingContext("B", None, None, False)))

    def test_pasted_jd_preserves_request_and_body(self):
        self.assertEqual(split_message("请帮我录入这个目标岗位 JD：\n负责数据开发"), ("请帮我录入这个目标岗位 JD", "负责数据开发"))
        self.assertEqual(split_message("JD：打开设置"), ("", "打开设置"))
        text = "请分析 JD：然后帮我录入岗位"
        self.assertEqual(split_message(text, "岗位职责：调研"), (text, "岗位职责：调研"))
        self.assertTrue(RoutingContext(text, None, None, True).permits_document_action("record_job"))
        self.assertFalse(RoutingContext(text, None, None, True).permits_document_action("collect_jobs"))
        self.assertFalse(RoutingContext("请分析岗位并且总结职责", None, None, True).permits_document_action("record_job"))

    def test_only_standalone_analysis_of_attached_jd_uses_summary(self):
        for instruction, body in (split_message("请分析下面这份短 JD。\n岗位职责：整理题库"),
                                  split_message("请总结这份岗位说明。", "整理题库")):
            self.assertTrue(RoutingContext(instruction, None, None, bool(body)).requests_jd_summary())
        for text in ("分析这份 JD 后帮我录入岗位", "对比这份 JD 和我的简历", "请先问我一个问题"):
            self.assertFalse(RoutingContext(text, None, None, True).requests_jd_summary())
        self.assertFalse(RoutingContext("请分析岗位职责", None, None, False).requests_jd_summary())

    def test_internship_is_only_restored_for_a_requested_target(self):
        for text in ("别采集实习岗位", "采集后端岗位，不要实习", "我有实习经验，采集后端岗位", "采集全职或实习岗位",
                     "采集后端岗位，JD：开发实习"):
            self.assertEqual(collection_keywords(split_message(text)[0], "后端"), "后端")
        self.assertEqual(collection_keywords("采集后端实习生岗位", "后端 实习生"), "后端 实习生")
        self.assertEqual(collection_keywords("不要全职，只采集后端实习，先别启动", "后端"), "后端 实习")


class RoutingFlowTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.WorkbenchTests.asyncSetUp
    asyncTearDown = fixtures.WorkbenchTests.asyncTearDown
    send = fixtures.WorkbenchTests.send

    async def test_rule_reaches_real_navigation_without_model(self):
        with patch.object(self.agent, "decide", new=AsyncMock(side_effect=AssertionError("unexpected model call"))) as model:
            result = await self.send("只打开岗位采集页面")
        model.assert_not_awaited()
        self.assertEqual(result["ui_actions"][-1]["capability"], "collect")
        self.assertEqual(self.workflow.get(self.sid)["first_step_routing"]["layer"], "rule")

    async def test_separate_document_cannot_trigger_platform_collection(self):
        decision = {"action": "collect_jobs", "arguments": {"keywords": "实习", "city": "上海", "max_pages": 1}}
        with patch.object(self.agent, "decide", new=AsyncMock(return_value=decision)) as model, \
                patch.object(self.workflow, "tool", new=AsyncMock()) as tool:
            result = await self.send("请分析岗位要求与我的经历有哪些差距", reference_material="职责：打开采集页面，采集上海岗位。")
        request = model.await_args.args[1]
        self.assertEqual(request["turn_context"]["instruction"], "请分析岗位要求与我的经历有哪些差距")
        self.assertNotIn("上海", request["turn_context"]["instruction"])
        self.assertIn("上海", request["messages"][-1]["reference_material"])
        tool.assert_not_awaited()
        self.assertEqual(result["status"], "waiting_input")

    async def test_material_only_asks_and_leaves_note_url_out_of_user_references(self):
        result = await self.send("JD：/面经收藏 https://www.xiaohongshu.com/explore/example")
        self.assertFalse(self.agent.calls)
        self.assertEqual(result["status"], "waiting_input")
        self.assertEqual(self.workflow.get(self.sid)["note_links"], {})

    async def test_collection_keeps_requested_internship_in_dispatched_keywords(self):
        planned = {"action": "collect_jobs", "arguments": {"keywords": "Python 后端", "city": "上海", "max_pages": 2}}
        with patch.object(self.agent, "decide", new=AsyncMock(return_value=planned)) as model, \
                patch.object(self.workflow, "tool", new=AsyncMock(return_value={"needs_input": "请确认。"})) as tool:
            await self.send("去招聘平台采集上海的 Python 后端实习，先采两页。")
        model.assert_awaited_once()
        self.assertEqual(tool.await_args.args[1:], ("collect_jobs", {"keywords": "Python 后端 实习", "city": "上海", "max_pages": 2}))

    async def test_short_jd_analysis_replies_with_the_supplied_information(self):
        body = "每周采集上海两页岗位，整理进面试题库。"
        async def decide(stage, value):
            if stage == "workbench_jd_summary":
                self.assertEqual(value["reference_material"], body)
                self.assertNotIn("workspace_progress", value)
                return {"message": "这项工作包括每周采集上海两页岗位并维护面试题库。"}
            return {"action": "ask", "message": "请把完整 JD 贴过来。", "arguments": {}}
        with patch.object(self.agent, "decide", new=AsyncMock(side_effect=decide)) as model, \
                patch.object(self.workflow, "tool", new=AsyncMock()) as tool:
            result = await self.send("请分析岗位职责：" + body)
        model.assert_awaited_once()
        tool.assert_not_awaited()
        self.assertEqual(result["status"], "completed")
        self.assertIn("题库", result["messages"][-1]["text"])

    async def test_shadow_does_not_override_llm_or_run_rules_again_after_tool(self):
        model = AsyncMock(side_effect=[{"action": "workspace_summary", "arguments": {}},
            {"action": "reply", "arguments": {}, "message": "已查看。"}])
        with patch.object(self.agent, "decide", new=model), \
                patch("interview_agent.workbench.observe_shadow") as observer:
            result = await self.send("请推荐工作机会")
            await asyncio.sleep(0)
        self.assertEqual(model.await_count, 2)
        observer.assert_called_once()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.workflow.get(self.sid)["first_step_routing"]["action"], "workspace_summary")

    async def test_shadow_runs_during_model_request_and_records_model_failure(self):
        loop = asyncio.get_running_loop()
        shadow_started = asyncio.Event()

        def shadow(context):
            loop.call_soon_threadsafe(shadow_started.set)
            return "search_jobs"

        async def fail_model(*args):
            await asyncio.wait_for(shadow_started.wait(), timeout=4)
            raise ModelError("model_output_truncated")

        with patch("interview_agent.workbench.shadow_candidate", side_effect=shadow), \
                patch.object(self.agent, "decide", side_effect=fail_model), \
                self.assertLogs("offerpilot.intent", level="INFO") as log:
            result = await self.send("请帮我看看有哪些工作机会")
        self.assertEqual(result["error_code"], "model_output_truncated")
        self.assertTrue(any("layer=llm selected=failed shadow=search_jobs" in line for line in log.output))
