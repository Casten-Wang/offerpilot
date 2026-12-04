"""KV-Cache 四层前缀分层、Cache-Aligned 分片窗口、Provider 协议自适应与 Langfuse 观测测试。"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import httpx

from interview_agent.comprehensive_contracts import (
    Blueprint,
    BlueprintQuestion,
    BlueprintSection,
    BriefClaim,
    BriefProject,
    InterviewBrief,
    JobContextInput,
)
from interview_agent.comprehensive_policy import build_sliding_window_context, create_timer_state, open_candidate_window
from interview_agent.kv_cache import (
    KVCacheConfig,
    build_cached_messages,
    compute_epoch_window,
    extract_usage_metrics,
)
from interview_agent.model_adapter import ModelAdapter


ENV = {"STEP_API_KEY": "synthetic-kv-cache-key"}


def _sse_frame(payload: dict) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


class KVCachePrefixLayoutTests(unittest.TestCase):
    def test_workbench_react_steps_share_byte_identical_static_and_append_only_prefix(self):
        tools = ["workspace_summary", "search_jobs", "draft_application"]
        caps = [{"id": "jobs", "label": "岗位池"}, {"id": "application", "label": "申请材料"}]
        base = {
            "turn_context": {"instruction": "帮我准备申请材料", "job_id": "job1", "material_id": "mat1"},
            "messages": [{"role": "user", "text": "帮我准备申请材料"}],
            "job": {"id": "job1", "company": "虚构科技", "title": "后端开发", "raw_text": "负责 Python 与 Redis 缓存优化"},
            "material_id": "mat1",
            "profile_confirmed": True,
            "tools": tools,
            "capabilities": caps,
            "artifacts": [],
            "workspace_progress": {"step": 1, "artifact_count": 0},
            "observations": [],
        }
        step1 = build_cached_messages(
            "workbench_decide",
            base,
            role="你是 OfferPilot 工作台 Agent。",
            instruction="只选择一个下一步动作。",
            submission="只输出 JSON。",
        )
        # Step 2：追加 1 条 observation，同时易变字段 workspace_progress 与 artifacts 发生变化
        step2_input = {
            **base,
            "observations": [{"tool": "workspace_summary", "result": {"jobs": 3}}],
            "artifacts": [{"id": "art_1", "kind": "resume", "revision": 1}],
            "workspace_progress": {"step": 2, "artifact_count": 1},
        }
        step2 = build_cached_messages(
            "workbench_decide",
            step2_input,
            role="你是 OfferPilot 工作台 Agent。",
            instruction="只选择一个下一步动作。",
            submission="只输出 JSON。",
        )
        # Step 3：再追加 1 条 observation
        step3_input = {
            **step2_input,
            "observations": [
                {"tool": "workspace_summary", "result": {"jobs": 3}},
                {"tool": "job_detail", "result": {"id": "job1"}},
            ],
            "workspace_progress": {"step": 3, "artifact_count": 1},
        }
        step3 = build_cached_messages(
            "workbench_decide",
            step3_input,
            role="你是 OfferPilot 工作台 Agent。",
            instruction="只选择一个下一步动作。",
            submission="只输出 JSON。",
        )

        # Tier 0：全局静态 system（含前置的 tools 与 capabilities）在 3 步间字节级 100% 相同
        self.assertEqual(step1.messages[0]["content"], step2.messages[0]["content"])
        self.assertEqual(step2.messages[0]["content"], step3.messages[0]["content"])
        self.assertIn("[STATIC_CATALOG]", step1.messages[0]["content"])
        self.assertIn("workspace_summary", step1.messages[0]["content"])
        # Tier 1：会话级前缀哈希在 3 步间 100% 相同
        self.assertEqual(step1.session_prefix_hash, step2.session_prefix_hash)
        self.assertEqual(step2.session_prefix_hash, step3.session_prefix_hash)
        self.assertEqual(step1.cache_key, step3.cache_key)

        # Tier 2：Step 2 与 Step 3 的公共前缀覆盖完整 Tier 1 + messages + turn_context + observations[0]
        u2, u3 = step2.messages[1]["content"], step3.messages[1]["content"]
        # 用户消息始终是合法 JSON，确保任意调用方/解析器零破坏
        parsed_u3 = json.loads(u3)
        self.assertEqual(parsed_u3["job"]["id"], "job1")
        shared = _common_prefix_len(u2, u3)
        obs0_end = u2.index('{"result":{"jobs":3},"tool":"workspace_summary"}') + len('{"result":{"jobs":3},"tool":"workspace_summary"}')
        self.assertGreaterEqual(shared, obs0_end)
        # 严格键序：Tier 1 (job) < Tier 2 (messages < observations) < Tier 3 (artifacts < workspace_progress)
        self.assertLess(u3.index('"job"'), u3.index('"messages"'))
        self.assertLess(u3.index('"messages"'), u3.index('"observations"'))
        self.assertLess(u3.index('"observations"'), u3.index('"workspace_progress"'))

    def test_ci_next_move_timer_ticks_do_not_break_static_or_history_prefix(self):
        brief = InterviewBrief(
            brief_id="brief_kv_1",
            session_id="ci_kv_1",
            created_at="2026-12-03T10:00:00Z",
            resume_binding="immutable_version",
            role_family="engineering",
            round="first",
            duration_minutes=30,
            job=JobContextInput(company="虚构大厂", role="后端开发实习生", jd="熟悉 Python、Redis、KV-Cache 与高并发系统设计。"),
            projects=[
                BriefProject(
                    project_id="p1",
                    name="分布式缓存引擎",
                    claims=[BriefClaim(claim_id="c1", project_id="p1", project_name="分布式缓存引擎", text="实现前缀缓存分层与降级机制。")],
                )
            ],
            has_project_evidence=True,
        )
        sec = BlueprintSection(section_id="project_deep_dive", title="项目深挖", weight_percent=40)
        q1 = BlueprintQuestion(question_id="ci_q1", section_id="project_deep_dive", origin_type="resume_deep_dive", focus="聊聊缓存设计")
        blueprint = Blueprint(brief_id="brief_kv_1", sections=[sec], main_questions=[q1], overflow_questions=[])
        timer = open_candidate_window(create_timer_state(30), 1000.0)
        turns_t1 = [
            {"role": "interviewer", "question_id": "ci_q1", "text": "先聊聊你在缓存项目里解决的核心问题。"},
            {"role": "user", "question_id": "ci_q1", "text": "我主要做了前缀分层与 Redis 熔断降级。"},
        ]
        turns_t2 = turns_t1 + [
            {"role": "interviewer", "question_id": "ci_q1", "text": "如果 Redis 超时怎么避免雪崩？"},
            {"role": "user", "question_id": "ci_q1", "text": "采用短超时配合 30 秒冷却窗口自动切换本地内存。"},
        ]

        ctx1 = build_sliding_window_context(
            brief=brief, blueprint=blueprint, current_question=q1, turns=turns_t1,
            section_summaries={}, retrieved_chunks=[], question_states={}, timer_state=timer, now=1025.0,
        )
        ctx2 = build_sliding_window_context(
            brief=brief, blueprint=blueprint, current_question=q1, turns=turns_t2,
            section_summaries={}, retrieved_chunks=[], question_states={}, timer_state=timer, now=1185.0,
        )
        # Python 字典仍保持原有 session 字段向后兼容
        self.assertEqual(ctx1["session"]["active_elapsed_seconds"], 25)
        self.assertEqual(ctx2["session"]["active_elapsed_seconds"], 185)

        plan1 = build_cached_messages("ci_next_move", ctx1, role="面试官", instruction="追问", submission="输出 JSON")
        plan2 = build_cached_messages("ci_next_move", ctx2, role="面试官", instruction="追问", submission="输出 JSON")

        # 计时器走了 160 秒，但 Tier 0 + Tier 1 静态前缀与 cache_key 字节级 100% 保持一致！
        self.assertEqual(plan1.messages[0]["content"], plan2.messages[0]["content"])
        self.assertEqual(plan1.session_prefix_hash, plan2.session_prefix_hash)
        self.assertEqual(plan1.cache_key, plan2.cache_key)

        # 秒级计时字段被自动剥离至最末尾的 session_timer，且消息仍是合法 JSON
        u1, u2 = plan1.messages[1]["content"], plan2.messages[1]["content"]
        parsed_u1 = json.loads(u1)
        self.assertEqual(parsed_u1["session_static"]["session_id"], "ci_kv_1")
        self.assertEqual(parsed_u1["session_timer"]["active_elapsed_seconds"], 25)
        self.assertLess(u1.index('"session_static"'), u1.index('"job_summary"'))
        self.assertLess(u1.index('"claims_index"'), u1.index('"recent_turns"'))
        self.assertLess(u1.index('"recent_turns"'), u1.index('"session_timer"'))
        # 第 1 轮完整对话文本全部落在公共前缀内
        shared = _common_prefix_len(u1, u2)
        first_turn_marker = "我主要做了前缀分层与 Redis 熔断降级。"
        self.assertGreater(shared, u1.index(first_turn_marker) + len(first_turn_marker))

    def test_canonical_serialization_eliminates_dict_key_order_cache_misses(self):
        v1 = {"job": {"b": 2, "a": 1}, "confirmed_claims": [{"text": "t", "claim_id": "c1"}], "instruction": "润色"}
        v2 = {"instruction": "润色", "confirmed_claims": [{"claim_id": "c1", "text": "t"}], "job": {"a": 1, "b": 2}}
        p1 = build_cached_messages("workbench_draft", v1, role="r", instruction="i", submission="s")
        p2 = build_cached_messages("workbench_draft", v2, role="r", instruction="i", submission="s")
        self.assertEqual(p1.messages, p2.messages)
        self.assertEqual(p1.prompt_hash, p2.prompt_hash)

    def test_cache_aligned_epoch_window_keeps_history_append_only_within_stride(self):
        # window_turns=6, cache_stride=4 -> max_window=10
        starts = [compute_epoch_window(n, window_turns=6, cache_stride=4) for n in range(1, 19)]
        # 1..10 轮起点恒为 0（连续 10 轮 100% Append-Only）
        self.assertEqual(starts[:10], [0] * 10)
        # 11..14 轮起点恒为 4（1 次规划压缩后连续 4 轮 100% Append-Only）
        self.assertEqual(starts[10:14], [4, 4, 4, 4])
        # 15..18 轮起点恒为 8
        self.assertEqual(starts[14:18], [8, 8, 8, 8])
        # cache_stride=1 退化为传统滑动窗口
        self.assertEqual(compute_epoch_window(10, window_turns=6, cache_stride=1), 4)
        self.assertEqual(compute_epoch_window(11, window_turns=6, cache_stride=1), 5)


class KVCacheAdapterProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_extracts_usage_from_openai_deepseek_and_anthropic_formats(self):
        plan = build_cached_messages("intent", {"question": "q1"}, role="r", instruction="i", submission="s")
        openai_m = extract_usage_metrics(
            {"usage": {"prompt_tokens": 1000, "completion_tokens": 120, "prompt_tokens_details": {"cached_tokens": 800}}},
            plan,
        )
        self.assertEqual(openai_m.cache_source, "openai")
        self.assertEqual(openai_m.cached_tokens, 800)
        self.assertEqual(openai_m.cache_hit_ratio, 0.8)

        deepseek_m = extract_usage_metrics(
            {"usage": {"prompt_tokens": 1000, "completion_tokens": 80, "prompt_cache_hit_tokens": 750, "prompt_cache_miss_tokens": 250}},
            plan,
        )
        self.assertEqual(deepseek_m.cache_source, "deepseek")
        self.assertEqual(deepseek_m.cached_tokens, 750)
        self.assertEqual(deepseek_m.cache_creation_tokens, 250)
        self.assertEqual(deepseek_m.cache_hit_ratio, 0.75)

        anthropic_m = extract_usage_metrics(
            {"usage": {"input_tokens": 2000, "output_tokens": 100, "cache_read_input_tokens": 1500, "cache_creation_input_tokens": 500}},
            plan,
        )
        self.assertEqual(anthropic_m.cache_source, "anthropic")
        self.assertEqual(anthropic_m.cached_tokens, 1500)
        self.assertEqual(anthropic_m.cache_creation_tokens, 500)
        self.assertEqual(anthropic_m.cache_hit_ratio, 0.75)

    async def test_stream_usage_frame_is_captured_and_400_falls_back_cleanly(self):
        requests = []
        raw_json = json.dumps({"decision": {"action": "reply", "message": "已收到缓存统计", "arguments": {}}}, ensure_ascii=False)

        def handler(request):
            payload = json.loads(request.content)
            requests.append(payload)
            if len(requests) == 1:
                # 首次模拟不支持 stream_options 返回 400 -> 无损降级，不消耗校验重试次数
                return httpx.Response(400, json={"error": {"message": "stream_options unsupported"}})
            wire = (
                _sse_frame({"choices": [{"index": 0, "delta": {"content": raw_json}, "finish_reason": "stop"}]})
                + _sse_frame({"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 400}}})
                + b"data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire)

        texts = []
        adapter = await ModelAdapter(ENV, transport=httpx.MockTransport(handler)).start()
        try:
            result = await adapter.decide_stream("workbench_decide", {"messages": [{"role": "user", "text": "你好"}]}, lambda t: _async_append(texts, t))
            self.assertEqual(result["message"], "已收到缓存统计")
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0].get("stream_options"), {"include_usage": True})
            self.assertNotIn("stream_options", requests[1])
            self.assertTrue(adapter.stream_options_fallback)
            self.assertEqual(adapter.last_cache_metrics["cached_tokens"], 400)
            self.assertEqual(adapter.last_cache_metrics["cache_hit_ratio"], 0.8)
            stats = adapter.cache_stats()
            self.assertEqual(stats["total"]["calls"], 1)
            self.assertEqual(stats["total"]["cached_tokens"], 400)
            self.assertEqual(stats["by_stage"]["workbench_decide"]["cache_hit_ratio"], 0.8)
        finally:
            await adapter.close()

    async def test_prompt_cache_key_and_anthropic_cache_control_fallback_on_400(self):
        # 1. OpenAI 模式发送脱敏 prompt_cache_key，遇 400 自动降级移除
        requests_oai = []
        decision = {"action": "reply", "message": "完成", "arguments": {}}

        def handler_oai(request):
            payload = json.loads(request.content)
            requests_oai.append(payload)
            if "prompt_cache_key" in payload:
                return httpx.Response(400, json={"error": {"message": "unknown field prompt_cache_key"}})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"decision": decision})}}]})

        env_oai = {**ENV, "INTERVIEW_KV_CACHE_MODE": "openai"}
        adapter = await ModelAdapter(env_oai, transport=httpx.MockTransport(handler_oai)).start()
        try:
            res = await adapter.decide("workbench_decide", {"job": {"title": "绝密私有项目名"}})
            self.assertEqual(res["action"], "reply")
            self.assertEqual(len(requests_oai), 2)
            self.assertTrue(requests_oai[0]["prompt_cache_key"].startswith("op:workbench_decide:"))
            self.assertNotIn("绝密私有项目名", requests_oai[0]["prompt_cache_key"])
            self.assertNotIn("prompt_cache_key", requests_oai[1])
            self.assertTrue(adapter.cache_key_fallback)
        finally:
            await adapter.close()

        # 2. Anthropic 模式为 Tier 0 与 Tier 1 注入 cache_control，遇 400 自动降级为纯文本
        requests_ant = []

        def handler_ant(request):
            payload = json.loads(request.content)
            requests_ant.append(payload)
            if isinstance(payload["messages"][0]["content"], list):
                return httpx.Response(400, json={"error": {"message": "cache_control unsupported"}})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"decision": decision})}}]})

        env_ant = {**ENV, "INTERVIEW_KV_CACHE_MODE": "anthropic"}
        adapter = await ModelAdapter(env_ant, transport=httpx.MockTransport(handler_ant)).start()
        try:
            res = await adapter.decide("workbench_decide", {"job": {"id": "j1"}})
            self.assertEqual(res["action"], "reply")
            self.assertEqual(len(requests_ant), 2)
            self.assertEqual(requests_ant[0]["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
            self.assertEqual(requests_ant[0]["messages"][1]["content"][0]["cache_control"], {"type": "ephemeral"})
            self.assertIsInstance(requests_ant[1]["messages"][0]["content"], str)
            self.assertTrue(adapter.cache_control_fallback)
        finally:
            await adapter.close()

    async def test_langfuse_reports_kv_cache_scores_without_leaking_private_text(self):
        private = "PRIVATE_KV_CACHE_RESUME_秘密内容"

        class FakeSpan:
            def __init__(self, **kwargs):
                self.events = [kwargs]
                self.ended = False
            def update(self, **kwargs):
                self.events.append(kwargs)
            def score(self, **kwargs):
                self.events.append(kwargs)
            def end(self):
                self.ended = True

        class FakeClient:
            def start_observation(self, **kwargs):
                self.span = FakeSpan(**kwargs)
                return self.span

        lf_client = FakeClient()
        intent_resp = {"intent": "answer", "reason": private, "clarification": ""}

        def handler(request):
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [{
                                "type": "function",
                                "function": {"name": "submit_intent", "arguments": json.dumps(intent_resp, ensure_ascii=False)},
                            }]
                        },
                    }],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "prompt_cache_hit_tokens": 600},
                },
            )

        with patch("interview_agent.langfuse_monitor.client", return_value=lf_client):
            adapter = await ModelAdapter(ENV, transport=httpx.MockTransport(handler)).start()
            try:
                await adapter.decide("intent", {"question": private})
            finally:
                await adapter.close()

        serialized = json.dumps(lf_client.span.events, ensure_ascii=False)
        self.assertNotIn(private, serialized)
        self.assertIn({"name": "kv_cache_hit_ratio", "value": 0.6}, lf_client.span.events)
        self.assertTrue(any(e.get("name") == "kv_prefix_ratio" for e in lf_client.span.events if isinstance(e, dict)))
        self.assertIn('"cached_tokens": 600', serialized)


async def _async_append(target: list[str], value: str) -> None:
    target.append(value)


if __name__ == "__main__":
    unittest.main()
