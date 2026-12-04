"""工作台 Agent 的三项 Reflection 机制测试：工具失败反思步、写前轻量自审与会话级经验记录。"""

from __future__ import annotations

from copy import deepcopy
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import test_workbench
from interview_agent.kv_cache import build_cached_messages
from interview_agent.model_adapter import ModelError
from interview_agent.workbench import MAX_SESSION_LESSONS, WorkbenchWorkflow, record_lesson


class WorkbenchReflectionTests(test_workbench.WorkbenchTests):
    def patch_agent(self, handler):
        original = self.agent.decide

        async def wrapped(stage, value):
            override = await handler(stage, value, original)
            return override if override is not None else await original(stage, value)

        self.agent.decide = wrapped

    # ------------------------------------------------------------------
    # 1. 工具失败反思步（workbench_reflect）
    # ------------------------------------------------------------------

    async def test_empty_search_triggers_reflection_and_recovers_with_adjusted_query(self):
        seen_reflect = []

        async def handler(stage, value, original):
            if stage == "workbench_decide":
                if not value["observations"]:
                    return {"action": "search_jobs", "arguments": {"query": "Rust 后端", "city": "上海", "limit": 3}}
                if any(o.get("tool") == "_reflection" for o in value["observations"]) and len(value["observations"]) == 2:
                    return {"action": "search_jobs", "arguments": {"query": "后端", "city": "上海", "limit": 3}}
                return {"action": "reply", "message": "已放宽关键词为你找到上海后端开发岗位。", "arguments": {}}
            if stage == "workbench_reflect":
                seen_reflect.append(deepcopy(value))
                return {
                    "diagnosis": "关键词 Rust 后端在当前岗位池无匹配，条件过窄。",
                    "verdict": "retry_adjusted",
                    "next_guidance": "去掉 Rust 修饰词，改用 query='后端' 重新搜索。",
                    "user_question": "",
                    "lesson": "当前岗位池未命中细分语言词时，先用通用岗位方向词检索。",
                }
            return None

        self.patch_agent(handler)
        view = await self.send("帮我搜上海的 Rust 后端岗位")
        self.assertEqual(view["status"], "completed")
        self.assertIn("放宽关键词", view["messages"][-1]["text"])
        self.assertEqual(len(seen_reflect), 1)
        self.assertEqual(seen_reflect[0]["failed_action"], "search_jobs")
        self.assertEqual(seen_reflect[0]["failure"]["kind"], "empty_search")

        events = self.workflow.get(self.sid)["events"]
        reflected = [e for e in events if e["type"] == "tool_reflected"]
        self.assertEqual(len(reflected), 1)
        self.assertEqual(reflected[0]["verdict"], "retry_adjusted")
        self.assertEqual(len(view["lessons"]), 1)
        self.assertEqual(view["lessons"][0]["source"], "tool_reflection")
        self.assertIn("通用岗位方向词", view["lessons"][0]["lesson"])

    async def test_reflection_cap_prevents_infinite_retry_and_ask_user_returns_clarification(self):
        reflect_calls = 0

        async def handler(stage, value, original):
            nonlocal reflect_calls
            if stage == "workbench_decide":
                # 即使反思建议换词，第二次依然搜索不到 -> 受 tool_reflections=1 约束，不再继续反思，直接转交用户
                query = "Rust" if not value["observations"] else "Golang"
                return {"action": "search_jobs", "arguments": {"query": query, "city": "上海", "limit": 3}}
            if stage == "workbench_reflect":
                reflect_calls += 1
                return {
                    "diagnosis": "未命中关键词，尝试换相近方向检索。",
                    "verdict": "retry_adjusted",
                    "next_guidance": "尝试使用 Golang 检索。",
                    "user_question": "",
                    "lesson": "",
                }
            return None

        self.patch_agent(handler)
        view = await self.send("搜一下 Rust 或 Golang 岗位")
        self.assertEqual(view["status"], "waiting_input")
        self.assertEqual(reflect_calls, 1)
        self.assertIn("未找到符合条件", view["messages"][-1]["text"])

    async def test_business_http_error_reflection_ask_user_and_403_no_reflect(self):
        reflect_calls = []

        async def handler(stage, value, original):
            if stage == "workbench_decide":
                return {"action": "parse_hr_mail", "arguments": {"text": "虚构邮件内容", "received_date": ""}}
            if stage == "workbench_reflect":
                reflect_calls.append(deepcopy(value))
                return {
                    "diagnosis": "邮件正文缺少明确面试时间或发件日期，服务端解析失败。",
                    "verdict": "ask_user",
                    "next_guidance": "",
                    "user_question": "这封 HR 邮件缺少收件日期，请补充具体日期后再试。",
                    "lesson": "整理 HR 邮件遇到缺少日期报错时，需请用户补充收件日期。",
                }
            return None

        self.patch_agent(handler)
        # 1) HTTP 400 可恢复 -> 触发反思并输出反思后的清晰提问
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            client = factory.return_value.__aenter__.return_value
            client.post = AsyncMock(return_value=httpx.Response(400, json={"error": "缺少有效日期格式"}))
            view = await self.send("帮我整理这封 HR 邮件")
        self.assertEqual(view["status"], "waiting_input")
        self.assertEqual(len(reflect_calls), 1)
        self.assertIn("补充具体日期", view["messages"][-1]["text"])

        # 2) HTTP 403 权限拒绝不可通过换参数自愈 -> 不触发反思
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            client = factory.return_value.__aenter__.return_value
            client.post = AsyncMock(return_value=httpx.Response(403, json={"error": "当前模式无权执行该操作"}))
            view_403 = await self.send("再整理这封 HR 邮件")
        self.assertEqual(view_403["status"], "waiting_input")
        self.assertEqual(len(reflect_calls), 1)
        self.assertIn("无权执行", view_403["messages"][-1]["text"])

    async def test_reflection_model_failure_falls_back_to_original_needs_input(self):
        async def handler(stage, value, original):
            if stage == "workbench_decide":
                return {"action": "search_jobs", "arguments": {"query": "不存在的方向", "city": "火星", "limit": 3}}
            if stage == "workbench_reflect":
                raise ModelError("synthetic_reflect_outage")
            return None

        self.patch_agent(handler)
        view = await self.send("找火星的岗位")
        self.assertEqual(view["status"], "waiting_input")
        self.assertIn("未找到符合条件", view["messages"][-1]["text"])

    # ------------------------------------------------------------------
    # 2. 写操作前的轻量自审（确定性护栏 + workbench_precheck）
    # ------------------------------------------------------------------

    async def test_deterministic_write_precheck_blocks_deferred_intent_risky_job_and_missing_version(self):
        # 1) 用户明确说“暂不执行/先别”，拦截 record_job
        async def decide_record(stage, value, original):
            if stage == "workbench_decide":
                return {"action": "record_job", "arguments": {"text": "虚构岗位"}}
            return None

        self.patch_agent(decide_record)
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            view = await self.send("这个岗位先别录入，我再看一下要求")
            factory.assert_not_called()
        self.assertEqual(view["status"], "waiting_input")
        self.assertIn("暂不执行", view["messages"][-1]["text"])
        self.assertTrue(any(e["type"] == "write_precheck_blocked" and e["problem"] == "deferred_by_user"
                            for e in self.workflow.get(self.sid)["events"]))

        # 2) 风险阻断岗位禁止直接 enqueue_jobs
        self.source["coverage"] = {"loaded_jobs": 1, "total_jobs": 1, "complete": True}
        self.source["jobs"][0]["risk"] = {"level": "high", "blocks_queue": True}

        async def decide_enqueue(stage, value, original):
            if stage == "workbench_decide":
                return {"action": "enqueue_jobs", "arguments": {"ids": ["job1"]}}
            return None

        self.patch_agent(decide_enqueue)
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            view_risk = await self.send("把这个岗位加入申请队列")
            factory.assert_not_called()
        self.assertEqual(view_risk["status"], "waiting_input")
        self.assertIn("风险拦截", view_risk["messages"][-1]["text"])

        # 3) 不存在的简历版本禁止调用 start_version_interview
        async def decide_version(stage, value, original):
            if stage == "workbench_decide":
                return {"action": "start_version_interview", "arguments": {"resume_version_id": "resume_missing"}}
            return None

        self.patch_agent(decide_version)
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            view_ver = await self.send("基于简历版本 resume_missing 开始模拟面试")
            factory.assert_not_called()
        self.assertEqual(view_ver["status"], "waiting_input")
        self.assertIn("未找到对应的已保存简历版本", view_ver["messages"][-1]["text"])

    async def test_model_write_precheck_blocks_or_allows_and_fails_closed(self):
        await self.workflow.close()
        self.workflow = WorkbenchWorkflow(self.repo, self.agent, self.saver, career=self.career, mode="user",
                                          write_precheck=True)
        self.sid = self.workflow.create("写前自审测试")["id"]
        precheck_mode = {"state": "block"}
        precheck_calls = []

        async def handler(stage, value, original):
            if stage == "workbench_decide":
                if value["observations"]:
                    return {"action": "reply", "message": "已录入岗位。", "arguments": {}}
                return {"action": "record_job", "arguments": {"text": "虚构岗位说明"}}
            if stage == "workbench_precheck":
                precheck_calls.append(deepcopy(value))
                if precheck_mode["state"] == "block":
                    return {
                        "allow": False,
                        "reason": "用户只是在讨论岗位，没有要求写入岗位池。",
                        "ask_message": "你是否确认要将这段内容录入到岗位池中？",
                        "lesson": "用户未明确要求录入时，先询问再调用录入岗位。",
                    }
                if precheck_mode["state"] == "error":
                    raise ModelError("synthetic_precheck_error")
                return {"allow": True, "reason": "用户明确要求录入岗位且正文齐全。", "ask_message": "", "lesson": ""}
            return None

        self.patch_agent(handler)

        # 1) allow=False -> 拦截写入，降级为 waiting_input，沉淀教训
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            blocked = await self.send("这段岗位说明看着怎么样")
            factory.assert_not_called()
        self.assertEqual(blocked["status"], "waiting_input")
        self.assertIn("是否确认", blocked["messages"][-1]["text"])
        self.assertTrue(any(item["source"] == "write_precheck" for item in blocked["lessons"]))

        # 2) 模型自审异常 -> Fail-Closed 拦截写入，绝不放行未审写操作
        precheck_mode["state"] = "error"
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            errored = await self.send("帮我录入这段岗位说明")
            factory.assert_not_called()
        self.assertEqual(errored["status"], "waiting_input")
        self.assertIn("安全复核暂未完成", errored["messages"][-1]["text"])

        # 3) allow=True -> 放行并正常提交写入
        precheck_mode["state"] = "allow"
        with patch("interview_agent.workbench.httpx.AsyncClient") as factory:
            client = factory.return_value.__aenter__.return_value
            client.post = AsyncMock(return_value=httpx.Response(200, json={"result": {"ok": True, "id": "job_new"}, "source": self.source}))
            passed = await self.send("确认帮我录入这个岗位")
            client.post.assert_awaited_once()
        self.assertEqual(passed["status"], "completed")
        self.assertTrue(any(e["type"] == "write_precheck_passed" for e in self.workflow.get(self.sid)["events"]))

    async def test_write_precheck_auto_enables_for_live_model_only(self):
        # contract_test 默认不开启模型写前自审
        self.assertFalse(self.workflow.model_write_precheck_enabled())
        # live_model 自动开启模型写前自审
        self.agent.generation = {"provider": "stepfun-plan", "model": "step-5-preview", "kind": "live_model"}
        self.assertTrue(self.workflow.model_write_precheck_enabled())

    # ------------------------------------------------------------------
    # 3. 会话级经验记录（脱敏、有界、跨轮注入与 KV-Cache 兼容）
    # ------------------------------------------------------------------

    async def test_session_lessons_redact_dedup_cap_and_flow_into_next_turn_with_stable_kv_prefix(self):
        # 1) 脱敏、去重与上限 8 条验证
        bag = {}
        self.assertTrue(record_lesson(bag, source="tool_reflection", action="search_jobs", problem="empty_search",
                                      lesson="联系 test@example.invalid 或 13800138000，sk-secret123456 不可入库"))
        self.assertNotIn("test@example.invalid", bag["lessons"][0]["lesson"])
        self.assertNotIn("13800138000", bag["lessons"][0]["lesson"])
        self.assertNotIn("sk-secret123456", bag["lessons"][0]["lesson"])
        # 重复条目去重
        self.assertFalse(record_lesson(bag, source="tool_reflection", action="search_jobs", problem="empty_search",
                                       lesson="联系 test@example.invalid 或 13800138000，sk-secret123456 不可入库"))
        for i in range(12):
            record_lesson(bag, source="draft_review", action="draft_application", problem=f"p{i}", lesson=f"第 {i} 条避坑经验")
        self.assertEqual(len(bag["lessons"]), MAX_SESSION_LESSONS)
        self.assertEqual(bag["lessons"][-1]["problem"], "p11")

        # 2) 第 1 轮草稿触发 unsupported_number 自动改稿，将教训沉淀到会话；第 2 轮决策与改稿自动携带 session_lessons
        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                if "revision_feedback" not in value and "session_lessons" not in value:
                    result["bullets"][0]["text"] = "参与实现 Python 输入校验，效率提高 50%。"
                else:
                    result["bullets"][0]["text"] = "参与实现 Python 输入校验与失败处理。"
                return result
            return None

        self.patch_agent(handler)
        first = await self.prepare()
        self.assertEqual(first["status"], "completed")
        self.assertEqual(len(first["lessons"]), 1)
        self.assertEqual(first["lessons"][0]["source"], "draft_review")
        self.assertEqual(first["lessons"][0]["problem"], "unsupported_number")

        # 第 2 轮修改草稿：decide 与 draft 均自动携带上一轮沉淀的 session_lessons
        before_calls = len(self.agent.calls)
        second = await self.send("修改草稿")
        self.assertEqual(second["status"], "completed")
        turn2_calls = self.agent.calls[before_calls:]
        decide_input = next(v for s, v in turn2_calls if s == "workbench_decide")
        draft_input = next(v for s, v in turn2_calls if s == "workbench_draft")
        self.assertEqual(decide_input["session_lessons"], first["lessons"])
        self.assertEqual(draft_input["session_lessons"], first["lessons"])

        # 验证 KV-Cache 键序：Tier 1 (job) < Tier 2 (session_lessons < messages < observations) < Tier 3 (workspace_progress)
        plan = build_cached_messages("workbench_decide", decide_input, role="r", instruction="i", submission="s")
        user_json = plan.messages[1]["content"]
        self.assertEqual(json.loads(user_json)["session_lessons"], first["lessons"])
        self.assertLess(user_json.index('"job"'), user_json.index('"session_lessons"'))
        self.assertLess(user_json.index('"session_lessons"'), user_json.index('"messages"'))
        self.assertLess(user_json.index('"messages"'), user_json.index('"workspace_progress"'))


for _name in list(vars(test_workbench.WorkbenchTests)):
    if _name.startswith("test_") and _name not in vars(WorkbenchReflectionTests):
        setattr(WorkbenchReflectionTests, _name, None)


if __name__ == "__main__":
    unittest.main()
