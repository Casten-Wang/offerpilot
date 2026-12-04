"""Direct Python Chat Completions adapter; no subprocess or agent harness."""

import asyncio
from contextvars import ContextVar
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from .decisions import INSTRUCTIONS, OUTPUTS
from .kv_cache import (
    KVCacheConfig,
    KVCacheStats,
    READONLY_CACHEABLE_STAGES,
    build_cached_messages,
    canonical_json,
    extract_usage_metrics,
)
from .observability import AgentTrace
from .project_writing import writing_issues
from .experience import experience_issues
from .model_stream import public_text, read_completion
from .comprehensive_contracts import Blueprint


ROOT = Path(__file__).resolve().parents[1]
_call_cache_metrics: ContextVar[list[dict] | None] = ContextVar("model_call_cache_metrics", default=None)


class ModelError(RuntimeError):
    def __init__(self, code="model_execution_failed", status=None):
        super().__init__("Model execution failed; no provider body or credential is exposed")
        self.code, self.status = code, status


def parse_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("Duplicate JSON keys")
            result[key] = item
        return result

    def constant(value):
        raise ValueError("Non-finite JSON value")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=constant)


def strict_response_schema(model):
    """Make required nullable fields explicit for the provider's strict JSON schema."""
    def visit(value):
        if isinstance(value, list):
            return [visit(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {key: visit(item) for key, item in value.items() if key != "default"}
        if result.get("type") == "object":
            result["additionalProperties"] = False
            result["required"] = list(result.get("properties", {}))
        return result
    return visit(model.model_json_schema())


class ModelAdapter:
    def __init__(self, env=None, *, transport=None, timeout=None, redis_service=None, kv_cache_config=None, llm_cache=None):
        env = os.environ if env is None else env
        config = parse_json((Path(__file__).parent / "provider.json").read_text(encoding="utf-8"))
        self.provider = env.get("INTERVIEW_PROVIDER") or config["provider"]
        self.model = env.get("INTERVIEW_MODEL") or config["model"]
        self.base_url = (env.get("INTERVIEW_BASE_URL") or config["base_url"]).rstrip("/")
        parsed = urlsplit(self.base_url)
        if (parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname
                or parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname == "127.0.0.1")):
            raise ValueError("Use an HTTPS base URL without credentials or query parameters")
        self._key = env.get("INTERVIEW_API_KEY") or env.get("STEP_API_KEY") or env.get("STEPFUN_API_KEY")
        if not self._key or not self._key.strip():
            raise ModelError("missing_model_credential")
        self.timeout = 120 if timeout is None else timeout
        self.profile_timeout = 180 if timeout is None else timeout
        self.transport = transport
        self.client = None
        self.last_failure = None
        self.schema_fallback = False
        self.stream_options_fallback = False
        self.cache_key_fallback = False
        self.cache_control_fallback = False
        self.kv_cache_config = kv_cache_config or KVCacheConfig.from_env(env, base_url=self.base_url)
        self.kv_stats = KVCacheStats()
        self.last_cache_metrics = None
        self.redis_service = redis_service
        if llm_cache is None:
            self.llm_cache_enabled = (env.get("OFFERPILOT_LLM_CACHE", "").strip().lower() in {"1", "true", "yes", "on"})
        else:
            self.llm_cache_enabled = bool(llm_cache)
        raw_ttl = str(env.get("OFFERPILOT_LLM_CACHE_TTL", "3600")).strip()
        self.llm_cache_ttl = int(raw_ttl) if raw_ttl.isdigit() and int(raw_ttl) > 0 else 3600
        # Keep the same provenance shape so existing checkpoints and plans can be restored.
        self.generation = {"provider": self.provider, "model": self.model, "kind": "live_model"}

    def cache_stats(self):
        """返回无隐私的 KV-Cache 配置状态与累计命中统计。"""
        return {
            "mode": self.kv_cache_config.mode,
            "prompt_cache_key_enabled": self.kv_cache_config.enable_prompt_cache_key and not self.cache_key_fallback,
            "stream_usage_enabled": self.kv_cache_config.enable_stream_usage and not self.stream_options_fallback,
            "cache_control_enabled": self.kv_cache_config.enable_cache_control and not self.cache_control_fallback,
            "llm_response_cache_enabled": bool(self.llm_cache_enabled and self.redis_service is not None),
            **self.kv_stats.snapshot(),
        }

    def _record_metrics(self, stage, metrics):
        public = metrics.to_public_dict()
        self.kv_stats.record(metrics)
        self.last_cache_metrics = public
        holder = _call_cache_metrics.get()
        if holder is not None:
            holder.append(public)
        if self.redis_service is not None:
            try:
                self.redis_service.record_kv_metrics(stage, public)
            except Exception:
                pass

    async def start(self):
        self.client = httpx.AsyncClient(headers={"Authorization": "Bearer " + self._key},
            timeout=httpx.Timeout(self.timeout, connect=min(20, self.timeout)),
            follow_redirects=False, transport=self.transport,
            trust_env=False)
        self._key = None
        return self

    async def decide(self, stage, value, *, on_text=None):
        trace = AgentTrace(stage, value, self.generation)
        await trace.start()
        holder = []
        token = _call_cache_metrics.set(holder)
        try:
            result = await self._decide_untraced(stage, value, on_text=on_text)
        except (Exception, asyncio.CancelledError) as error:
            await trace.finish(error=error)
            raise
        finally:
            _call_cache_metrics.reset(token)
        await trace.finish(output=result, cache_metrics=holder[-1] if holder else None)
        return result

    async def decide_stream(self, stage, value, on_text):
        return await self.decide(stage, value, on_text=on_text)

    async def _decide_untraced(self, stage, value, *, on_text=None):
        if stage not in OUTPUTS:
            raise ValueError("Unknown decision stage")
        if self.client is None or self.client.is_closed:
            raise ModelError("model_client_closed")
        timeout = self.profile_timeout if stage == "profile_extract" else self.timeout
        output = OUTPUTS[stage]
        tool_name = "submit_" + stage
        comprehensive_json = stage in {"ci_plan", "ci_debrief"}
        structured = stage.startswith("workbench_") or comprehensive_json
        role = "你是 OfferPilot 工作台 Agent。本次只执行一个受限阶段。" if stage.startswith("workbench_") else "你是定制简历服务的面试编排 Agent。本次只执行一个阶段。"
        submission = "只输出符合 response_format 的 JSON 对象，不输出工具调用或 Markdown。" if structured else f"只调用 {tool_name} 一次。"
        use_json_mode = structured and (self.schema_fallback or comprehensive_json)

        def build_plan(*, json_mode, cache_control):
            return build_cached_messages(
                stage,
                value,
                role=role,
                instruction=INSTRUCTIONS[stage],
                submission=submission,
                schema_json=canonical_json(output.model_json_schema()) if json_mode else None,
                config=self.kv_cache_config,
                use_cache_control=cache_control,
            )

        active_cache_control = self.kv_cache_config.enable_cache_control and not self.cache_control_fallback
        plan = build_plan(json_mode=use_json_mode, cache_control=active_cache_control)
        messages = list(plan.messages)

        # 可选只读白名单阶段的精确响应缓存（默认关闭，仅在启用 OFFERPILOT_LLM_CACHE=1 且配置 RedisService 时生效）
        llm_cache_key = None
        if self.llm_cache_enabled and self.redis_service is not None and stage in READONLY_CACHEABLE_STAGES:
            llm_cache_key = self.redis_service.llm_cache_key(stage, self.provider, self.model, plan.prompt_hash)
            try:
                cached = self.redis_service.cache_get_json(llm_cache_key)
            except Exception:
                cached = None
            if isinstance(cached, dict):
                try:
                    validated = output.model_validate(cached).model_dump(exclude_none=True)
                except ValidationError:
                    validated = None
                if validated is not None:
                    if on_text is not None:
                        await on_text("")
                        preview = public_text(stage, json.dumps(validated, ensure_ascii=False))
                        if preview:
                            await on_text(preview)
                    self._record_metrics(stage, extract_usage_metrics(None, plan, response_cache_hit=True))
                    return validated

        payload = {"model": self.model, "messages": messages, "stream": on_text is not None,
            "max_tokens": 16384 if stage in {"prepare", "prepare_experience", "profile_extract"} else 8192, "reasoning_effort": "low",
            "tools": [{"type": "function", "function": {"name": tool_name,
                "description": "提交本次唯一的结构化决策；普通文本不会触发动作。", "parameters": output.model_json_schema()}}],
            # Step Plan currently returns plain text for forced named tools; validate auto output strictly.
            "tool_choice": "auto"}
        if on_text is not None and self.kv_cache_config.enable_stream_usage and not self.stream_options_fallback:
            payload["stream_options"] = {"include_usage": True}
        if self.kv_cache_config.enable_prompt_cache_key and not self.cache_key_fallback:
            payload["prompt_cache_key"] = plan.cache_key
        if structured:
            payload.pop("tools")
            payload.pop("tool_choice")
            if use_json_mode:
                payload["response_format"] = {"type": "json_object"}
            else:
                payload["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": stage, "strict": True, "schema": strict_response_schema(output)}}

        def switch_to_json_object():
            nonlocal plan, messages, use_json_mode
            use_json_mode = True
            plan = build_plan(json_mode=True, cache_control=active_cache_control)
            messages = list(plan.messages)
            payload["messages"] = messages
            payload["response_format"] = {"type": "json_object"}
            if "prompt_cache_key" in payload:
                payload["prompt_cache_key"] = plan.cache_key

        try:
            async with asyncio.timeout(timeout):
                attempt = -1
                while attempt < 1:
                    attempt += 1
                    try:
                        body = None
                        if on_text is not None:
                            status, body = await read_completion(self.client, self.base_url + "/chat/completions", payload, stage, on_text)
                        else:
                            response = await self.client.post(self.base_url + "/chat/completions", json=payload,
                                timeout=httpx.Timeout(timeout, connect=min(20, timeout)))
                            status = response.status_code
                    except httpx.TransportError:
                        if attempt == 0:
                            await asyncio.sleep(0.25)
                            continue
                        raise ModelError("model_transport_failed") from None
                    except (ValueError, TypeError, KeyError):
                        raise ModelError("invalid_model_stream") from None
                    if status == 400 and "stream_options" in payload and not self.stream_options_fallback:
                        self.stream_options_fallback = True
                        payload.pop("stream_options", None)
                        attempt -= 1
                        continue
                    if status == 400 and "prompt_cache_key" in payload and not self.cache_key_fallback:
                        self.cache_key_fallback = True
                        payload.pop("prompt_cache_key", None)
                        attempt -= 1
                        continue
                    if status == 400 and active_cache_control and not self.cache_control_fallback:
                        self.cache_control_fallback = True
                        active_cache_control = False
                        plan = build_plan(json_mode=use_json_mode, cache_control=False)
                        messages = list(plan.messages)
                        payload["messages"] = messages
                        attempt -= 1
                        continue
                    if status == 400 and structured and payload["response_format"]["type"] == "json_schema" and not self.schema_fallback:
                        self.schema_fallback = True
                        switch_to_json_object()
                        attempt -= 1
                        continue
                    if status != 200:
                        if attempt == 0 and status in {429, 500, 502, 503, 504}:
                            await asyncio.sleep(0.25)
                            continue
                        raise ModelError(f"provider_http_{status}", status)
                    try:
                        choice = None
                        reference_failure = False
                        plan_reference_failure = False
                        style_fields = []
                        if body is None:
                            body = parse_json(response.content)
                        choices = body["choices"]
                        if len(choices) != 1:
                            raise ValueError("Expected one decision")
                        choice = choices[0]
                        if choice["finish_reason"] == "length":
                            raise ModelError("model_output_truncated")
                        if structured:
                            if choice["finish_reason"] != "stop" or choice["message"].get("tool_calls"):
                                raise ValueError("Expected a single schema-constrained JSON response")
                            decision = output.model_validate(parse_json(choice["message"]["content"]))
                        else:
                            calls = choice["message"]["tool_calls"]
                            if choice["finish_reason"] != "tool_calls" or len(calls) != 1 or calls[0]["type"] != "function" or calls[0]["function"]["name"] != tool_name:
                                raise ValueError("Expected the stage's sole decision tool")
                            decision = output.model_validate(parse_json(calls[0]["function"]["arguments"]))
                        if stage in {"prepare", "prepare_experience"}:
                            allowed = {item["evidence_id"] for item in value["evidence"]}
                            if any(not set(claim.evidence_ids).issubset(allowed) for claim in decision.claims):
                                reference_failure = True
                                raise ValueError("Unknown project evidence reference")
                            style_fields = writing_issues(decision.model_dump())
                            if stage == "prepare_experience":
                                style_fields += experience_issues(decision.model_dump(), value["evidence"])
                            if style_fields:
                                raise ValueError("Keep source details in evidence_ids, rewrite readable prose")
                        self.last_failure = None
                        result = decision.model_dump(exclude_none=True)
                        if stage == "ci_plan":
                            blueprint = Blueprint.model_validate(value["blueprint"]).model_dump()
                            questions = blueprint["main_questions"] + blueprint["overflow_questions"]
                            focuses = {q.question_id: q.focus for q in decision.questions}
                            if len(focuses) != len(decision.questions) or set(focuses) != {q["question_id"] for q in questions}:
                                plan_reference_failure = True
                                raise ValueError("Expected each existing blueprint question exactly once")
                            for question in questions:
                                question["focus"] = focuses[question["question_id"]]
                            result = Blueprint.model_validate(blueprint).model_dump(exclude_none=True)
                        self._record_metrics(stage, extract_usage_metrics(body, plan))
                        if llm_cache_key is not None and self.redis_service is not None:
                            try:
                                self.redis_service.cache_set_json(llm_cache_key, result, ttl=self.llm_cache_ttl)
                            except Exception:
                                pass
                        return result["decision"] if stage == "workbench_decide" else result
                    except (ValueError, TypeError, KeyError, ValidationError) as error:
                        if reference_failure:
                            self.last_failure = {"reason": "unknown_evidence_ids", "allowed_evidence_ids": sorted(allowed)}
                        elif plan_reference_failure:
                            self.last_failure = {"reason": "blueprint_question_coverage",
                                "required_question_ids": [q["question_id"] for q in questions]}
                        elif style_fields:
                            self.last_failure = {"reason": "resume_style", "fields": style_fields,
                                                 "repair": "正文写问题、动作和具体交付，移除内部代码标识；自主材料的引文须逐字来自对应原文，不添加原文未提供的数字。"}
                        elif isinstance(error, ValidationError):
                            self.last_failure = {"reason": "schema", "fields": [
                                {"path": ".".join(map(str, item["loc"])), "type": item["type"]}
                                for item in error.errors(include_input=False, include_context=False)]}
                        else:
                            self.last_failure = {"reason": "tool_contract", "exception": type(error).__name__}
                            if isinstance(choice, dict):
                                finish = choice.get("finish_reason")
                                self.last_failure["finish_reason"] = finish if finish in {"stop", "length", "tool_calls"} else "other"
                                message = choice.get("message")
                                raw_calls = message.get("tool_calls") if isinstance(message, dict) else None
                                self.last_failure["tool_count"] = len(raw_calls) if isinstance(raw_calls, list) else None
                        if attempt == 0:
                            contract = ("\n请重新构造整个参数对象；array 字段必须使用 JSON 数组，不能返回普通字符串或 JSON 字符串。"
                                "不添加 Schema 之外的字段。精确参数 Schema：" + json.dumps(output.model_json_schema(), ensure_ascii=False)) if stage.startswith("workbench_") else ""
                            repair = "请重新输出符合 Schema 的单个 JSON 对象。" if structured else f"请按工具 Schema 调用 {tool_name} 一次；只提供该阶段需要的字段。"
                            if stage.startswith("profile_") and isinstance(error, ValidationError):
                                contract += "精确参数 Schema（JSON）：" + json.dumps(output.model_json_schema(), ensure_ascii=False)
                            messages.append({"role": "user", "content": f"上次响应未通过校验：{json.dumps(self.last_failure, ensure_ascii=False)}。{repair}{contract}"})
                            continue
                        raise ModelError("invalid_model_decision") from None
        except TimeoutError:
            raise ModelError("model_timeout") from None
        raise ModelError("model_execution_failed")

    async def close(self):
        if self.client:
            await self.client.aclose()
