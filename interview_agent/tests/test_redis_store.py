"""Redis 协同与缓存适配层、熔断降级、原子限流、分布式锁、幂等护栏与知识库/LLM 缓存测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

from fastapi.testclient import TestClient
import httpx

from interview_agent.api import create_app
from interview_agent.knowledge import KnowledgeService
from interview_agent.model_adapter import ModelAdapter
from interview_agent.redis_store import (
    IdempotencyConflictError,
    LUA_RATE_LIMIT,
    LUA_RELEASE_LOCK,
    MemoryRedisLike,
    RedisConfig,
    RedisService,
)
from interview_hub.store import Store


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeRedisClient:
    """模拟 redis.Redis 客户端（含 Lua 脚本执行与故障注入），无需外部 Redis 服务。"""

    def __init__(self, *, clock: FakeClock) -> None:
        self.inner = MemoryRedisLike(clock=clock)
        self.fail = False
        self.ops: list[str] = []

    def _guard(self, op: str) -> None:
        self.ops.append(op)
        if self.fail:
            raise ConnectionError("synthetic redis connection refused")

    def ping(self) -> bool:
        self._guard("ping")
        return True

    def get(self, key: str):
        self._guard("get")
        return self.inner.get(key)

    def set(self, key: str, value: str, *, ex=None, px=None, nx: bool = False):
        self._guard("set")
        return self.inner.set(key, value, ex=ex, px=px, nx=nx)

    def delete(self, *keys: str) -> int:
        self._guard("delete")
        return self.inner.delete(*keys)

    def incr(self, key: str) -> int:
        self._guard("incr")
        return self.inner.incr(key)

    def expire(self, key: str, seconds: int) -> bool:
        self._guard("expire")
        return self.inner.expire(key, seconds)

    def hincrby(self, name: str, field: str, amount: int = 1) -> int:
        self._guard("hincrby")
        return self.inner.hincrby(name, field, amount)

    def hgetall(self, name: str) -> dict[str, str]:
        self._guard("hgetall")
        return self.inner.hgetall(name)

    def publish(self, channel: str, message: str) -> int:
        self._guard("publish")
        return self.inner.publish(channel, message)

    def eval(self, script: str, numkeys: int, *args):
        self._guard("eval")
        if script == LUA_RATE_LIMIT:
            client_key, global_key, per_client, total, ttl = args
            return 1 if self.inner.eval_rate_limit(client_key, global_key, int(per_client), int(total), int(ttl)) else 0
        if script == LUA_RELEASE_LOCK:
            lock_key, token = args
            return 1 if self.inner.eval_release_lock(lock_key, str(token)) else 0
        raise ValueError("Unexpected Lua script")


class RedisConfigAndFallbackTests(unittest.TestCase):
    def test_url_validation_and_credential_redaction(self):
        with self.assertRaises(ValueError):
            RedisConfig(url="http://127.0.0.1:6379/0")
        with self.assertRaises(ValueError):
            RedisConfig(url="redis:///0")

        cfg = RedisConfig(url="redis://alice:SUPER_SECRET_PASSWORD@127.0.0.1:6379/2", prefix="op:test")
        self.assertNotIn("SUPER_SECRET_PASSWORD", cfg.safe_url())
        self.assertEqual(cfg.safe_url(), "redis://***@127.0.0.1:6379/2")

        svc = RedisService(cfg, client=FakeRedisClient(clock=FakeClock()))
        health = svc.health()
        self.assertEqual(health["backend"], "redis")
        self.assertTrue(health["connected"])
        self.assertFalse(health["degraded"])
        self.assertNotIn("SUPER_SECRET_PASSWORD", json.dumps(health))

    def test_circuit_breaker_falls_back_to_memory_and_recovers_after_cooldown(self):
        clock = FakeClock(100.0)
        fake = FakeRedisClient(clock=clock)
        svc = RedisService(RedisConfig(prefix="op:cb", cooldown_seconds=30.0), client=fake, clock=clock, wall_clock=clock)

        self.assertTrue(svc.cache_set_json("k1", {"v": 1}, ttl=60))
        self.assertEqual(svc.cache_get_json("k1"), {"v": 1})

        # 注入 Redis 断连故障：自动熔断降级至内存兜底，且冷却期内不再重复撞故障节点
        fake.fail = True
        self.assertTrue(svc.cache_set_json("k2", {"v": 2}, ttl=60))
        self.assertEqual(svc.cache_get_json("k2"), {"v": 2})
        ops_during_cooldown = len(fake.ops)
        self.assertEqual(svc.cache_get_json("k2"), {"v": 2})
        self.assertEqual(len(fake.ops), ops_during_cooldown)

        degraded_health = svc.health()
        self.assertEqual(degraded_health["backend"], "memory_fallback")
        self.assertTrue(degraded_health["degraded"])
        self.assertEqual(degraded_health["fallback_count"], 1)

        # 30s 冷却结束后 Redis 恢复，自动切回 Redis
        fake.fail = False
        clock.advance(31.0)
        recovered = svc.health()
        self.assertEqual(recovered["backend"], "redis")
        self.assertTrue(recovered["connected"])
        self.assertFalse(recovered["degraded"])

    def test_atomic_rate_limit_and_deploy_mode_integration(self):
        clock = FakeClock(600.0)
        fake = FakeRedisClient(clock=clock)
        svc = RedisService(RedisConfig(prefix="op:rl"), client=fake, clock=clock, wall_clock=clock)

        # 接入 web/deploy_mode.py 的 RateLimiter
        web_dir = str(Path(__file__).resolve().parents[2] / "web")
        if web_dir not in sys.path:
            sys.path.insert(0, web_dir)
        import deploy_mode

        limiter = deploy_mode.RateLimiter(per_client=2, total=3, window=60, redis_service=svc)
        self.assertTrue(limiter.allow("10.0.0.1"))
        self.assertTrue(limiter.allow("10.0.0.1"))
        # 单来源超限拒绝，且不消耗全站额度！
        self.assertFalse(limiter.allow("10.0.0.1"))
        self.assertTrue(limiter.allow("10.0.0.2"))
        # 此时全站 3 次已满，新来源也被拒绝
        self.assertFalse(limiter.allow("10.0.0.3"))

        # 进入下一个时间窗自动重置
        clock.advance(61.0)
        self.assertTrue(limiter.allow("10.0.0.1"))

    def test_idempotency_guard_detects_payload_conflict(self):
        svc = RedisService(RedisConfig(prefix="op:idem"))
        self.assertIsNone(svc.check_idempotency("alice", "ci_turn", "s1", "ev1", "hash_a"))
        svc.record_idempotency("alice", "ci_turn", "s1", "ev1", "hash_a", status="settled")
        hit = svc.check_idempotency("alice", "ci_turn", "s1", "ev1", "hash_a")
        self.assertEqual(hit["status"], "settled")
        with self.assertRaises(IdempotencyConflictError):
            svc.check_idempotency("alice", "ci_turn", "s1", "ev1", "hash_tampered")

    def test_sse_live_text_version_and_pubsub_and_kv_metrics_aggregation(self):
        clock = FakeClock(1000.0)
        fake = FakeRedisClient(clock=clock)
        svc = RedisService(RedisConfig(prefix="op:sse"), client=fake, clock=clock, wall_clock=clock)

        received = []
        svc.subscribe_local("alice", "wb_1", received.append)
        self.assertEqual(svc.bump_version("alice", "wb_1"), 1)
        self.assertEqual(svc.bump_version("alice", "wb_1"), 2)
        self.assertEqual(svc.get_version("alice", "wb_1"), 2)
        svc.set_live_text("alice", "wb_1", {"id": "m1", "text": "草稿生成中"})
        self.assertEqual(svc.get_live_text("alice", "wb_1")["text"], "草稿生成中")
        svc.publish_event("alice", "wb_1", {"type": "update", "cursor": 5})
        self.assertEqual(len(received), 1)
        self.assertEqual(json.loads(received[0])["cursor"], 5)
        svc.set_live_text("alice", "wb_1", None)
        self.assertIsNone(svc.get_live_text("alice", "wb_1"))
        svc.unsubscribe_local("alice", "wb_1", received.append)

        # KV-Cache 指标聚合
        svc.record_kv_metrics("ci_next_move", {"prompt_tokens": 1000, "cached_tokens": 750, "completion_tokens": 100, "system_chars": 400, "stable_chars": 600, "total_chars": 1200})
        svc.record_kv_metrics("workbench_decide", {"prompt_tokens": 2000, "cached_tokens": 1650, "completion_tokens": 150, "system_chars": 500, "stable_chars": 1000, "total_chars": 1800})
        agg = svc.get_kv_metrics()
        self.assertEqual(agg["total"]["calls"], 2)
        self.assertEqual(agg["total"]["prompt_tokens"], 3000)
        self.assertEqual(agg["total"]["cached_tokens"], 2400)
        self.assertEqual(agg["total"]["cache_hit_ratio"], 0.8)
        self.assertEqual(agg["by_stage"]["ci_next_move"]["cache_hit_ratio"], 0.75)


class RedisAsyncAndIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_distributed_lock_prevents_foreign_release_and_supports_timeout(self):
        clock = FakeClock(500.0)
        fake = FakeRedisClient(clock=clock)
        svc = RedisService(RedisConfig(prefix="op:lock"), client=fake, clock=clock, wall_clock=clock)

        token1 = svc.acquire_lock("alice", "workbench", "wb_1", ttl_seconds=10.0)
        self.assertIsNotNone(token1)
        # 二次抢锁失败
        self.assertIsNone(svc.acquire_lock("alice", "workbench", "wb_1", ttl_seconds=10.0))
        # 错误 token 无法释放他人锁
        self.assertFalse(svc.release_lock("alice", "workbench", "wb_1", "forged-token"))
        # 正确 token 成功释放
        self.assertTrue(svc.release_lock("alice", "workbench", "wb_1", token1))

        # 异步上下文锁互斥
        async with svc.session_lock("alice", "workbench", "wb_2", ttl_seconds=10.0, wait_timeout=0.5):
            # 外部持锁未释放，另一实例（不共享本地锁）超时
            other = RedisService(RedisConfig(prefix="op:lock"), client=fake, clock=clock, wall_clock=clock)
            with self.assertRaises(TimeoutError):
                async with other.session_lock("alice", "workbench", "wb_2", ttl_seconds=10.0, wait_timeout=0.0):
                    pass

    async def test_knowledge_search_uses_redis_cache_for_immutable_snapshots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db_path = root / "business.db"
            Store(db_path)
            cache = RedisService(RedisConfig(prefix="op:kb"))
            kb = KnowledgeService(db_path, "alice", root / "career", cache=cache)
            try:
                # 写入一个不可变快照与索引块
                snap_id = "ksnap_test_immutable_01"
                chunk = {
                    "evidence_id": "kev_1",
                    "snapshot_id": snap_id,
                    "path": "cache/redis.py",
                    "sha256": "a" * 64,
                    "source_kind": "source_text",
                    "source_url": "urn:test:1",
                    "source_commit": "b" * 40,
                    "line_start": 1,
                    "line_end": 10,
                    "text": "实现 Redis 分布式锁与 KV-Cache 前缀优化",
                    "personal_contribution": "unconfirmed",
                }
                with kb.connection() as db, db:
                    db.execute("INSERT INTO snapshots VALUES(?,?)", (snap_id, json.dumps({"snapshot_id": snap_id, "repository": "demo/repo", "source_commit": "b" * 40})))
                    cur = db.execute("INSERT INTO chunks(snapshot,payload) VALUES(?,?)", (snap_id, json.dumps(chunk, ensure_ascii=False)))
                    db.execute("INSERT INTO search(rowid,terms) VALUES(?,?)", (cur.lastrowid, "redis 分布 式锁 kv cache 前缀 优化"))

                # 首次查询走 SQLite FTS5，回填 Redis 缓存
                first = kb.search({"snapshot_ids": [snap_id], "query": "Redis 前缀优化", "top_k": 3})
                self.assertEqual(len(first["items"]), 1)
                self.assertNotIn("cache_hit", first)

                # 二次查询直接命中缓存
                second = kb.search({"snapshot_ids": [snap_id], "query": "Redis 前缀优化", "top_k": 3})
                self.assertTrue(second.get("cache_hit"))
                self.assertEqual(second["items"][0]["evidence_id"], "kev_1")
            finally:
                await kb.close()

    async def test_readonly_llm_response_cache_only_caches_allowlisted_stages(self):
        svc = RedisService(RedisConfig(prefix="op:llm"))
        calls = {"jd": 0, "decide": 0}

        def handler(request):
            payload = json.loads(request.content)
            sys_prompt = payload["messages"][0]["content"]
            if "分析或总结 reference_material" in sys_prompt:
                calls["jd"] += 1
                return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"message": "该岗位侧重缓存与检索优化。"}, ensure_ascii=False)}}],
                                                 "usage": {"prompt_tokens": 300, "completion_tokens": 30}})
            calls["decide"] += 1
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"decision": {"action": "reply", "message": "好的", "arguments": {}}}, ensure_ascii=False)}}]})

        adapter = await ModelAdapter({"STEP_API_KEY": "synthetic"}, transport=httpx.MockTransport(handler), redis_service=svc, llm_cache=True).start()
        try:
            jd_payload = {"turn_context": {"instruction": "总结岗位"}, "reference_material": "负责后端缓存与检索优化"}
            r1 = await adapter.decide("workbench_jd_summary", jd_payload)
            r2 = await adapter.decide("workbench_jd_summary", jd_payload)
            self.assertEqual(r1, r2)
            # 白名单只读阶段第二次直接命中缓存，上游仅调用 1 次
            self.assertEqual(calls["jd"], 1)
            self.assertTrue(adapter.last_cache_metrics["response_cache_hit"])

            # 非白名单阶段（含状态决策 workbench_decide）永不命中响应缓存
            await adapter.decide("workbench_decide", {"messages": [{"role": "user", "text": "你好"}]})
            await adapter.decide("workbench_decide", {"messages": [{"role": "user", "text": "你好"}]})
            self.assertEqual(calls["decide"], 2)
        finally:
            await adapter.close()

    async def test_fastapi_health_exposes_kv_cache_and_redacted_redis_status(self):
        clock = FakeClock(1000.0)
        fake = FakeRedisClient(clock=clock)
        svc = RedisService(RedisConfig(url="redis://u:SECRET_PWD@127.0.0.1:6379/0", prefix="op:health"), client=fake, clock=clock, wall_clock=clock)

        class DummyAgent:
            generation = {"provider": "test", "model": "dummy", "kind": "unit"}
            def cache_stats(self):
                return {"mode": "auto", "total": {"calls": 3, "cached_tokens": 900, "prompt_tokens": 1000, "cache_hit_ratio": 0.9}, "by_stage": {}}

        token = "local-health-check-token-2026"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = create_app(root / "biz.db", root / "cp.db", "alice", token, agent=DummyAgent(), redis_service=svc)
            with TestClient(app) as client:
                resp = client.get("/health", headers={"Authorization": "Bearer " + token})
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(body["kv_cache"]["total"]["cache_hit_ratio"], 0.9)
                self.assertEqual(body["redis"]["backend"], "redis")
                self.assertNotIn("SECRET_PWD", json.dumps(body))


if __name__ == "__main__":
    unittest.main()
