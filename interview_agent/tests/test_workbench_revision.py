"""核验 → 改稿闭环：事实核对意见结构化回传给生成模型，限次自动改稿，确定性闸门始终兜底。"""

import unittest

from interview_agent.kv_cache import build_cached_messages
from interview_agent.model_adapter import ModelError
from interview_agent.workbench import WorkbenchWorkflow
import test_workbench

CLEAN = "参与实现 Python 输入校验与失败处理。"


# 通过模块属性继承基类（不在本模块绑定基类名），避免 unittest 重复发现并执行全部基础用例。
class DraftRevisionLoopTests(test_workbench.WorkbenchTests):
    def draft_calls(self):
        return [value for stage, value in self.agent.calls if stage == "workbench_draft"]

    def patch(self, handler):
        original = self.agent.decide

        async def wrapped(stage, value):
            override = await handler(stage, value, original)
            return override if override is not None else await original(stage, value)

        self.agent.decide = wrapped

    async def test_deterministic_issue_is_fed_back_and_revised_draft_is_delivered(self):
        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                if "revision_feedback" not in value:
                    result["bullets"][0]["text"] = "参与实现 Python 输入校验与失败处理，效率提高 50%。"
                else:
                    result["bullets"][0]["text"] = CLEAN
                return result
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "completed")
        self.assertEqual(len(view["artifacts"]), 2)
        resume = view["artifacts"][0]
        self.assertEqual(resume["bullets"][0]["text"], CLEAN)
        self.assertEqual(resume["review"]["self_revisions"], 1)
        self.assertEqual(resume["review"]["revision_trace"],
                         [{"round": 0, "section": "简历要点第 1 条", "problem": "unsupported_number"}])

        first, second = self.draft_calls()
        self.assertNotIn("revision_feedback", first)
        feedback = second["revision_feedback"]
        self.assertEqual(len(feedback), 1)
        self.assertEqual(feedback[0]["section"], "简历要点第 1 条")
        self.assertEqual(feedback[0]["problem"], "unsupported_number")
        self.assertIn("50%", feedback[0]["excerpt"])
        self.assertIn("数字", feedback[0]["guidance"])
        self.assertIn("50%", second["rejected_draft"]["bullets"][0]["text"])
        self.assertEqual(second["revision_round"], 1)
        # 改稿轮的稳定上下文与首轮完全一致
        for key in ("job", "confirmed_claims", "profile", "instruction", "previous_bullets"):
            self.assertEqual(first[key], second[key])

        events = self.workflow.get(self.sid)["events"]
        revising = [e for e in events if e["type"] == "draft_revising"]
        self.assertEqual(len(revising), 1)
        self.assertEqual(revising[0]["problem"], "unsupported_number")
        self.assertIn("自动修改 1 次", view["messages"][-1]["text"])

    async def test_semantic_reviewer_excerpt_drives_revision(self):
        reviews = []

        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                result["bullets"][0]["text"] = (CLEAN if "revision_feedback" in value
                                                else "参与实现 Python 输入校验与失败处理，保障线上稳定。")
                return result
            if stage == "workbench_review":
                reviews.append(value)
                text = value["draft"]["bullets"][0]["text"]
                if "线上稳定" in text:
                    return {"bullets": [{"verdict": "unsupported", "excerpt": "保障线上稳定"}],
                            "greeting": {"verdict": "supported", "evidence_ids": ["E1"]}}
                return {"bullets": [{"verdict": "supported", "evidence_ids": ["E1"]}],
                        "greeting": {"verdict": "supported", "evidence_ids": ["E1"]}}
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "completed")
        self.assertEqual(len(reviews), 2)
        feedback = self.draft_calls()[1]["revision_feedback"][0]
        self.assertEqual(feedback["problem"], "unsupported")
        self.assertEqual(feedback["excerpt"], "保障线上稳定")
        self.assertEqual(feedback["claim_ids"], ["c1"])

    async def test_persisting_issue_is_rejected_after_bounded_revisions(self):
        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                result["bullets"][0]["text"] = "独立实现输入校验与失败处理。"
                return result
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "waiting_input")
        self.assertFalse(view["artifacts"])
        self.assertEqual(len(self.draft_calls()), 2)
        message = view["messages"][-1]["text"]
        self.assertTrue(message.startswith("事实核对未通过。已按核对意见自动修改 1 次仍未通过，本次未生成草稿。\n"))
        self.assertIn("简历要点第 1 条", message)
        self.assertIn("个人职责", message)
        self.assertFalse(view["progress"]["draft_check_failed"] is False)

    async def test_service_failures_are_not_blindly_regenerated(self):
        async def handler(stage, value, original):
            if stage == "workbench_review":
                raise ModelError("synthetic_review_outage")
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "waiting_input")
        self.assertEqual(len(self.draft_calls()), 1)
        self.assertIn("核对服务未能返回有效结论", view["messages"][-1]["text"])
        self.assertNotIn("自动修改", view["messages"][-1]["text"])

    async def test_revision_that_invents_new_facts_keeps_the_original_rejection(self):
        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                if "revision_feedback" in value:
                    result["new_facts"] = ["性能提升 80%"]
                else:
                    result["bullets"][0]["text"] = "参与实现 Python 输入校验，效率提高 50%。"
                return result
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "waiting_input")
        self.assertFalse(view["artifacts"])
        message = view["messages"][-1]["text"]
        self.assertIn("数字", message)
        self.assertNotIn("80%", message)

    async def test_zero_revisions_disables_the_loop(self):
        await self.workflow.close()
        self.workflow = WorkbenchWorkflow(self.repo, self.agent, self.saver, career=self.career, mode="user",
                                          draft_revisions=0)
        self.sid = self.workflow.create("关闭改稿闭环")["id"]

        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                result["bullets"][0]["text"] = "独立实现输入校验。"
                return result
            return None

        self.patch(handler)
        view = await self.prepare()
        self.assertEqual(view["status"], "waiting_input")
        self.assertEqual(len(self.draft_calls()), 1)
        self.assertTrue(view["messages"][-1]["text"].startswith("事实核对未通过。本次未生成草稿。\n"))

    async def test_revision_request_reuses_first_round_kv_cache_prefix(self):
        async def handler(stage, value, original):
            if stage == "workbench_draft":
                result = await original(stage, value)
                result["bullets"][0]["text"] = CLEAN if "revision_feedback" in value else "独立实现输入校验。"
                return result
            return None

        self.patch(handler)
        await self.prepare()
        first, second = self.draft_calls()
        kwargs = {"role": "r", "instruction": "i", "submission": "s"}
        p1 = build_cached_messages("workbench_draft", first, **kwargs)
        p2 = build_cached_messages("workbench_draft", second, **kwargs)
        self.assertEqual(p1.session_prefix_hash, p2.session_prefix_hash)
        u1, u2 = p1.messages[1]["content"], p2.messages[1]["content"]
        # 首轮请求去掉结尾 "}" 后是改稿请求的严格前缀：反馈字段只追加在末尾
        self.assertTrue(u2.startswith(u1[:-1]))
        self.assertLess(u2.index('"instruction"'), u2.index('"revision_feedback"'))


# 只运行本文件新增的用例，避免重复执行继承来的基础测试。
for _name in list(vars(test_workbench.WorkbenchTests)):
    if _name.startswith("test_") and _name not in vars(DraftRevisionLoopTests):
        setattr(DraftRevisionLoopTests, _name, None)


if __name__ == "__main__":
    unittest.main()
