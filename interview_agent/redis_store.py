"""OfferPilot 统一 Redis 协同与缓存适配层（支持无外部依赖的透明内存降级与熔断恢复）。

架构定位：
- SQLite 与 LangGraph Checkpoint 仍是业务事实与正式简历版本的唯一权威账本（Source of Truth）；
- Redis 负责多实例共享的分布式原子限流、会话分布式锁、请求幂等护栏、不可变知识库/GitHub 热读缓存、
  SSE 实时状态广播、KV-Cache 命中率实时指标聚合与可选只读 LLM 精确响应缓存；
- 当 OFFERPILOT_REDIS_URL 未配置、未安装 redis 客户端或 Redis 节点临时故障时，
  自动熔断并透明降级至进程内线程安全 MemoryRedisLike，保障本机零配置启动与单测零外部依赖。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid


# 双维度限流原子 Lua 脚本：同时检查单来源上限与全站上限，任一超限则拒绝且不自增计数。
LUA_RATE_LIMIT = """
local c = tonumber(redis.call('GET', KEYS[1]) or '0')
local g = tonumber(redis.call('GET', KEYS[2]) or '0')
if c >= tonumber(ARGV[1]) or g >= tonumber(ARGV[2]) then
  return 0
end
local nc = redis.call('INCR', KEYS[1])
if nc == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3])) end
local ng = redis.call('INCR', KEYS[2])
if ng == 1 then redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3])) end
return 1
""".strip()

# 安全释放分布式锁 Lua 脚本：仅当锁内 token 与当前持有者一致时才删除，防超时后误删他人锁。
LUA_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
""".strip()

_ALLOWED_SCHEMES = frozenset({"redis", "rediss", "unix"})


class IdempotencyConflictError(RuntimeError):
    """同一 event_id 携带了不同请求载荷时抛出，调用方可映射为 HTTP 409。"""


def _hash_text(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sanitize_redis_url(url: str) -> str:
    """脱敏 Redis URL 中的用户名与密码，确保日志与健康检查永不泄露凭据。"""
    if not url:
        return ""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = "***@" if (parsed.username or parsed.password) else ""
    path = parsed.path or ""
    return f"{parsed.scheme}://{auth}{host}{port}{path}"


@dataclass(frozen=True)
class RedisConfig:
    """Redis 连接与降级策略配置。"""

    url: str = ""
    prefix: str = "op:local"
    timeout_seconds: float = 0.5
    cooldown_seconds: float = 30.0

    def __post_init__(self) -> None:
        if self.url:
            parsed = urlsplit(self.url)
            if parsed.scheme not in _ALLOWED_SCHEMES:
                raise ValueError("Redis URL 仅支持 redis://、rediss:// 或 unix:// 协议")
            if parsed.scheme in {"redis", "rediss"} and not parsed.hostname:
                raise ValueError("Redis URL 缺少主机地址")
        if self.timeout_seconds <= 0:
            raise ValueError("Redis timeout_seconds 必须大于 0")
        if self.cooldown_seconds < 0:
            raise ValueError("Redis cooldown_seconds 不能为负数")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "RedisConfig":
        source = os.environ if env is None else env
        url = (source.get("OFFERPILOT_REDIS_URL") or "").strip()
        default_prefix = "op:deploy" if (source.get("OFFERPILOT_DEPLOY") or "").strip() == "1" else "op:local"
        prefix = (source.get("OFFERPILOT_REDIS_PREFIX") or default_prefix).strip().rstrip(":") or default_prefix
        raw_timeout = (source.get("OFFERPILOT_REDIS_TIMEOUT_MS") or "500").strip()
        timeout_ms = int(raw_timeout) if raw_timeout.isdigit() and int(raw_timeout) > 0 else 500
        raw_cooldown = (source.get("OFFERPILOT_REDIS_COOLDOWN_SECONDS") or "30").strip()
        cooldown = float(raw_cooldown) if raw_cooldown.replace(".", "", 1).isdigit() else 30.0
        return cls(url=url, prefix=prefix, timeout_seconds=timeout_ms / 1000.0, cooldown_seconds=cooldown)

    def safe_url(self) -> str:
        return _sanitize_redis_url(self.url)


class MemoryRedisLike:
    """线程安全的进程内 Redis 语义等价实现，用作零依赖默认后端与故障降级兜底。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._strings: dict[str, tuple[str, float | None]] = {}
        self._hashes: dict[str, tuple[dict[str, int], float | None]] = {}
        self._channels: dict[str, list[Callable[[str], None]]] = {}

    def _expired(self, expires_at: float | None) -> bool:
        return expires_at is not None and self._clock() >= expires_at

    def _get_live_string(self, key: str) -> str | None:
        entry = self._strings.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if self._expired(expires_at):
            self._strings.pop(key, None)
            return None
        return value

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._get_live_string(key)

    def set(self, key: str, value: str, *, ex: int | float | None = None, px: int | None = None, nx: bool = False) -> bool:
        with self._lock:
            if nx and self._get_live_string(key) is not None:
                return False
            expires_at: float | None = None
            if px is not None:
                expires_at = self._clock() + max(0.0, px / 1000.0)
            elif ex is not None:
                expires_at = self._clock() + max(0.0, float(ex))
            self._strings[key] = (str(value), expires_at)
            return True

    def delete(self, *keys: str) -> int:
        removed = 0
        with self._lock:
            for key in keys:
                if key in self._strings:
                    self._strings.pop(key, None)
                    removed += 1
                if key in self._hashes:
                    self._hashes.pop(key, None)
                    removed += 1
        return removed

    def incr(self, key: str) -> int:
        with self._lock:
            current = self._get_live_string(key)
            expires_at = self._strings[key][1] if key in self._strings else None
            nxt = (int(current) if current is not None else 0) + 1
            self._strings[key] = (str(nxt), expires_at)
            return nxt

    def expire(self, key: str, seconds: int | float) -> bool:
        with self._lock:
            ttl = self._clock() + max(0.0, float(seconds))
            if self._get_live_string(key) is not None:
                val, _ = self._strings[key]
                self._strings[key] = (val, ttl)
                return True
            entry = self._hashes.get(key)
            if entry is not None and not self._expired(entry[1]):
                self._hashes[key] = (entry[0], ttl)
                return True
            return False

    def hincrby(self, name: str, field: str, amount: int = 1) -> int:
        with self._lock:
            entry = self._hashes.get(name)
            if entry is None or self._expired(entry[1]):
                mapping: dict[str, int] = {}
                expires_at: float | None = None
            else:
                mapping, expires_at = entry
            nxt = int(mapping.get(field, 0)) + int(amount)
            mapping[field] = nxt
            self._hashes[name] = (mapping, expires_at)
            return nxt

    def hgetall(self, name: str) -> dict[str, str]:
        with self._lock:
            entry = self._hashes.get(name)
            if entry is None or self._expired(entry[1]):
                self._hashes.pop(name, None)
                return {}
            return {k: str(v) for k, v in entry[0].items()}

    def eval_rate_limit(self, client_key: str, global_key: str, per_client: int, total: int, ttl: int) -> bool:
        with self._lock:
            c = int(self._get_live_string(client_key) or "0")
            g = int(self._get_live_string(global_key) or "0")
            if c >= per_client or g >= total:
                return False
            nc = self.incr(client_key)
            if nc == 1:
                self.expire(client_key, ttl)
            ng = self.incr(global_key)
            if ng == 1:
                self.expire(global_key, ttl)
            return True

    def eval_release_lock(self, lock_key: str, token: str) -> bool:
        with self._lock:
            if self._get_live_string(lock_key) == token:
                self._strings.pop(lock_key, None)
                return True
            return False

    def publish(self, channel: str, message: str) -> int:
        with self._lock:
            subscribers = list(self._channels.get(channel, ()))
        for callback in subscribers:
            try:
                callback(message)
            except Exception:
                pass
        return len(subscribers)

    def subscribe(self, channel: str, callback: Callable[[str], None]) -> None:
        with self._lock:
            listeners = self._channels.setdefault(channel, [])
            if callback not in listeners:
                listeners.append(callback)

    def unsubscribe(self, channel: str, callback: Callable[[str], None]) -> None:
        with self._lock:
            listeners = self._channels.get(channel)
            if not listeners:
                return
            if callback in listeners:
                listeners.remove(callback)
            if not listeners:
                self._channels.pop(channel, None)


class RedisService:
    """统一 Redis 门面：支持真实 Redis、测试桩注入与熔断自动降级。"""

    def __init__(
        self,
        config: RedisConfig | None = None,
        *,
        client: Any = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or RedisConfig.from_env()
        self._clock = clock
        self._wall_clock = wall_clock
        self._memory = MemoryRedisLike(clock=clock)
        self._state_lock = threading.Lock()
        self._local_async_locks: dict[str, asyncio.Lock] = {}
        self._client = client
        self._owns_client = False
        self._degraded_until = 0.0
        self._last_error: str | None = None
        self._fallback_count = 0
        self._tracked_kv_stages: set[str] = set()

        if self._client is None and self.config.url:
            self._init_real_client()

    def _init_real_client(self) -> None:
        try:
            import redis  # type: ignore[import-not-found]
        except ImportError:
            self._last_error = "redis_package_not_installed"
            return
        try:
            self._client = redis.Redis.from_url(
                self.config.url,
                decode_responses=True,
                socket_connect_timeout=self.config.timeout_seconds,
                socket_timeout=self.config.timeout_seconds,
                health_check_interval=30,
            )
            self._owns_client = True
        except Exception as exc:
            self._client = None
            self._last_error = type(exc).__name__

    def _can_try_redis(self) -> bool:
        if self._client is None:
            return False
        with self._state_lock:
            return self._clock() >= self._degraded_until

    def _mark_degraded(self, exc: Exception) -> None:
        with self._state_lock:
            self._degraded_until = self._clock() + self.config.cooldown_seconds
            self._last_error = type(exc).__name__
            self._fallback_count += 1

    def _mark_healthy(self) -> None:
        with self._state_lock:
            self._degraded_until = 0.0
            self._last_error = None

    def _run(self, redis_fn: Callable[[Any], Any], fallback_fn: Callable[[MemoryRedisLike], Any]) -> Any:
        if self._can_try_redis():
            try:
                result = redis_fn(self._client)
                self._mark_healthy()
                return result
            except Exception as exc:
                self._mark_degraded(exc)
        return fallback_fn(self._memory)

    # ------------------------------------------------------------------
    # 统一 Keyspace 规范（全部基于前缀与哈希隔离，不泄露明文敏感字段）
    # ------------------------------------------------------------------

    @staticmethod
    def owner_hash(owner: str) -> str:
        return _hash_text(owner or "anonymous", 16)

    def _k(self, *parts: str) -> str:
        return ":".join((self.config.prefix, *parts))

    def rate_limit_keys(self, client_id: str, window_seconds: int) -> tuple[str, str]:
        bucket = str(int(self._wall_clock() // max(1, int(window_seconds))))
        client_hash = _hash_text(client_id or "unknown", 16)
        return (
            self._k("rl", "c", client_hash, bucket),
            self._k("rl", "g", bucket),
        )

    def lock_key(self, owner: str, scope: str, session_id: str) -> str:
        return self._k("lock", self.owner_hash(owner), scope, session_id)

    def idempotency_key(self, owner: str, scope: str, session_id: str, event_id: str) -> str:
        return self._k("idem", self.owner_hash(owner), scope, session_id, event_id)

    def kb_snapshot_key(self, owner: str, snapshot_id: str) -> str:
        return self._k("kb", self.owner_hash(owner), "snap", snapshot_id)

    def kb_search_key(
        self,
        owner: str,
        snapshot_ids: list[str],
        query: str,
        top_k: int,
        source_kind: str | None = None,
    ) -> str:
        sig = _hash_text(
            _canonical_json({
                "snapshot_ids": sorted(snapshot_ids),
                "query": query.strip(),
                "top_k": top_k,
                "source_kind": source_kind,
            }),
            32,
        )
        return self._k("kb", self.owner_hash(owner), "search", sig)

    def github_file_key(self, owner: str, repository: str, commit: str, path: str) -> str:
        return self._k("gh", self.owner_hash(owner), "file", _hash_text(repository.lower(), 12), commit[:16], _hash_text(path, 16))

    def github_tree_key(self, owner: str, repository: str, page: int) -> str:
        return self._k("gh", self.owner_hash(owner), "tree", _hash_text(repository.lower(), 12), str(page))

    def sse_channel_key(self, owner: str, sid: str) -> str:
        return self._k("sse", "ch", self.owner_hash(owner), sid)

    def sse_live_key(self, owner: str, sid: str) -> str:
        return self._k("sse", "live", self.owner_hash(owner), sid)

    def sse_version_key(self, owner: str, sid: str) -> str:
        return self._k("sse", "ver", self.owner_hash(owner), sid)

    def kv_metrics_key(self, stage: str) -> str:
        return self._k("metrics", "kv", stage)

    def llm_cache_key(self, stage: str, provider: str, model: str, prompt_hash: str) -> str:
        model_hash = _hash_text(f"{provider}:{model}", 12)
        return self._k("llm", stage, model_hash, prompt_hash)

    # ------------------------------------------------------------------
    # 1. 分布式原子限流（单来源 + 全站双维度）
    # ------------------------------------------------------------------

    def rate_limit_allow(self, client_id: str, *, per_client: int, total: int, window_seconds: int) -> bool:
        client_key, global_key = self.rate_limit_keys(client_id, window_seconds)
        ttl = max(1, int(window_seconds))

        def _redis_op(r: Any) -> bool:
            res = r.eval(LUA_RATE_LIMIT, 2, client_key, global_key, int(per_client), int(total), ttl)
            return bool(int(res))

        return bool(
            self._run(
                _redis_op,
                lambda mem: mem.eval_rate_limit(client_key, global_key, int(per_client), int(total), ttl),
            )
        )

    # ------------------------------------------------------------------
    # 2. 分布式会话互斥锁（防并发写 + 防超时误释放）
    # ------------------------------------------------------------------

    def acquire_lock(self, owner: str, scope: str, session_id: str, *, ttl_seconds: float = 60.0) -> str | None:
        key = self.lock_key(owner, scope, session_id)
        token = uuid.uuid4().hex
        px = max(100, int(ttl_seconds * 1000))
        acquired = self._run(
            lambda r: bool(r.set(key, token, px=px, nx=True)),
            lambda mem: mem.set(key, token, px=px, nx=True),
        )
        return token if acquired else None

    def release_lock(self, owner: str, scope: str, session_id: str, token: str) -> bool:
        key = self.lock_key(owner, scope, session_id)
        return bool(
            self._run(
                lambda r: bool(int(r.eval(LUA_RELEASE_LOCK, 1, key, token))),
                lambda mem: mem.eval_release_lock(key, token),
            )
        )

    @asynccontextmanager
    async def session_lock(
        self,
        owner: str,
        scope: str,
        session_id: str,
        *,
        ttl_seconds: float = 60.0,
        wait_timeout: float = 10.0,
        poll_interval: float = 0.05,
    ):
        """异步会话锁：进程内协程先排队，再竞争分布式锁，退出时保证原子释放。"""
        local_key = f"{owner}:{scope}:{session_id}"
        local_lock = self._local_async_locks.setdefault(local_key, asyncio.Lock())
        async with local_lock:
            deadline = self._clock() + max(0.0, wait_timeout)
            token = self.acquire_lock(owner, scope, session_id, ttl_seconds=ttl_seconds)
            while token is None:
                if self._clock() >= deadline:
                    raise TimeoutError(f"获取会话分布式锁超时: {scope}:{session_id}")
                await asyncio.sleep(poll_interval)
                token = self.acquire_lock(owner, scope, session_id, ttl_seconds=ttl_seconds)
            try:
                yield token
            finally:
                self.release_lock(owner, scope, session_id, token)

    # ------------------------------------------------------------------
    # 3. 请求幂等护栏（O(1) 重复拦截 + 载荷不可变冲突检测）
    # ------------------------------------------------------------------

    def check_idempotency(
        self,
        owner: str,
        scope: str,
        session_id: str,
        event_id: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        key = self.idempotency_key(owner, scope, session_id, event_id)
        saved = self.cache_get_json(key)
        if not isinstance(saved, dict):
            return None
        if saved.get("payload_sha256") != payload_hash:
            raise IdempotencyConflictError("同一 event_id 的请求内容不可修改")
        return saved

    def record_idempotency(
        self,
        owner: str,
        scope: str,
        session_id: str,
        event_id: str,
        payload_hash: str,
        *,
        status: str = "settled",
        ref: dict[str, Any] | None = None,
        ttl: int = 86400,
    ) -> dict[str, Any]:
        key = self.idempotency_key(owner, scope, session_id, event_id)
        record = {"event_id": event_id, "payload_sha256": payload_hash, "status": status}
        if ref is not None:
            record["ref"] = ref
        self.cache_set_json(key, record, ttl=ttl)
        return record

    # ------------------------------------------------------------------
    # 4. 通用 JSON 热读缓存（知识库 / GitHub / 白名单只读 LLM 缓存）
    # ------------------------------------------------------------------

    def cache_get_json(self, key: str) -> Any | None:
        raw = self._run(lambda r: r.get(key), lambda mem: mem.get(key))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return None

    def cache_set_json(self, key: str, value: Any, *, ttl: int = 1800) -> bool:
        encoded = _canonical_json(value)
        ex = max(1, int(ttl))
        return bool(
            self._run(
                lambda r: bool(r.set(key, encoded, ex=ex)),
                lambda mem: mem.set(key, encoded, ex=ex),
            )
        )

    def cache_delete(self, key: str) -> int:
        return int(self._run(lambda r: int(r.delete(key)), lambda mem: mem.delete(key)))

    # ------------------------------------------------------------------
    # 5. SSE 实时流状态与事件广播（仅存放脱敏公开文本与版本号）
    # ------------------------------------------------------------------

    def set_live_text(self, owner: str, sid: str, payload: dict[str, Any] | None, *, ttl: int = 300) -> None:
        key = self.sse_live_key(owner, sid)
        if payload is None:
            self.cache_delete(key)
        else:
            self.cache_set_json(key, payload, ttl=ttl)

    def get_live_text(self, owner: str, sid: str) -> dict[str, Any] | None:
        data = self.cache_get_json(self.sse_live_key(owner, sid))
        return data if isinstance(data, dict) else None

    def bump_version(self, owner: str, sid: str, *, ttl: int = 86400) -> int:
        key = self.sse_version_key(owner, sid)
        ex = max(1, int(ttl))

        def _redis_op(r: Any) -> int:
            val = int(r.incr(key))
            r.expire(key, ex)
            return val

        def _mem_op(mem: MemoryRedisLike) -> int:
            val = mem.incr(key)
            mem.expire(key, ex)
            return val

        return int(self._run(_redis_op, _mem_op))

    def get_version(self, owner: str, sid: str) -> int:
        raw = self._run(lambda r: r.get(self.sse_version_key(owner, sid)), lambda mem: mem.get(self.sse_version_key(owner, sid)))
        try:
            return int(raw) if raw is not None else 0
        except (ValueError, TypeError):
            return 0

    def publish_event(self, owner: str, sid: str, payload: dict[str, Any]) -> int:
        channel = self.sse_channel_key(owner, sid)
        encoded = _canonical_json(payload)
        delivered = int(self._run(lambda r: int(r.publish(channel, encoded)), lambda mem: mem.publish(channel, encoded)))
        # 当使用外部 Redis 时，仍同步通知本进程订阅者以减少本地环回延迟
        if self._client is not None:
            self._memory.publish(channel, encoded)
        return delivered

    def subscribe_local(self, owner: str, sid: str, callback: Callable[[str], None]) -> None:
        self._memory.subscribe(self.sse_channel_key(owner, sid), callback)

    def unsubscribe_local(self, owner: str, sid: str, callback: Callable[[str], None]) -> None:
        self._memory.unsubscribe(self.sse_channel_key(owner, sid), callback)

    # ------------------------------------------------------------------
    # 6. KV-Cache 指标实时聚合
    # ------------------------------------------------------------------

    def record_kv_metrics(self, stage: str, metrics: dict[str, Any], *, ttl: int = 604800) -> None:
        if not isinstance(metrics, dict):
            return
        self._tracked_kv_stages.add(stage)
        increments = {
            "calls": 1,
            "response_cache_hits": 1 if metrics.get("response_cache_hit") else 0,
            "prompt_tokens": int(metrics.get("prompt_tokens") or 0),
            "cached_tokens": int(metrics.get("cached_tokens") or 0),
            "completion_tokens": int(metrics.get("completion_tokens") or 0),
            "stable_prefix_chars": int(metrics.get("system_chars") or 0) + int(metrics.get("stable_chars") or 0),
            "total_prompt_chars": int(metrics.get("total_chars") or 0),
        }
        keys = (self.kv_metrics_key("total"), self.kv_metrics_key(stage))
        ex = max(60, int(ttl))

        def _redis_op(r: Any) -> None:
            for key in keys:
                for field, delta in increments.items():
                    if delta:
                        r.hincrby(key, field, delta)
                r.expire(key, ex)

        def _mem_op(mem: MemoryRedisLike) -> None:
            for key in keys:
                for field, delta in increments.items():
                    if delta:
                        mem.hincrby(key, field, delta)
                mem.expire(key, ex)

        self._run(_redis_op, _mem_op)

    def get_kv_metrics(self, stages: list[str] | None = None) -> dict[str, Any]:
        def _decode_hash(raw: dict[str, str]) -> dict[str, Any]:
            parsed = {k: int(v) for k, v in raw.items() if str(v).lstrip("-").isdigit()}
            prompt = parsed.get("prompt_tokens", 0)
            cached = parsed.get("cached_tokens", 0)
            stable = parsed.get("stable_prefix_chars", 0)
            total_chars = parsed.get("total_prompt_chars", 0)
            return {
                "calls": parsed.get("calls", 0),
                "response_cache_hits": parsed.get("response_cache_hits", 0),
                "prompt_tokens": prompt,
                "cached_tokens": cached,
                "completion_tokens": parsed.get("completion_tokens", 0),
                "cache_hit_ratio": round(cached / prompt, 4) if prompt > 0 else None,
                "avg_prefix_ratio": round(stable / total_chars, 4) if total_chars > 0 else 0.0,
            }

        def _fetch(key: str) -> dict[str, str]:
            raw = self._run(lambda r: r.hgetall(key), lambda mem: mem.hgetall(key))
            return raw if isinstance(raw, dict) else {}

        stage_list = sorted(set(stages) if stages is not None else self._tracked_kv_stages)
        return {
            "total": _decode_hash(_fetch(self.kv_metrics_key("total"))),
            "by_stage": {stage: _decode_hash(_fetch(self.kv_metrics_key(stage))) for stage in stage_list},
        }

    # ------------------------------------------------------------------
    # 7. 健康状态与生命周期管理（安全脱敏，绝不暴露凭据）
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        configured = bool(self.config.url or self._client is not None)
        connected = False
        if self._client is not None and self._can_try_redis():
            try:
                connected = bool(self._client.ping())
                if connected:
                    self._mark_healthy()
            except Exception as exc:
                self._mark_degraded(exc)
                connected = False
        with self._state_lock:
            degraded = bool(self._client is not None and not connected) or (
                bool(self.config.url) and self._client is None
            )
            return {
                "configured": configured,
                "backend": "redis" if connected else "memory_fallback",
                "connected": connected,
                "degraded": degraded,
                "fallback_count": self._fallback_count,
                "prefix": self.config.prefix,
                "url": self.config.safe_url(),
                "last_error": self._last_error,
            }

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            close_fn = getattr(self._client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            self._client = None


_default_service: RedisService | None = None
_default_lock = threading.Lock()


def get_redis_service(env: dict[str, str] | None = None) -> RedisService:
    """进程级共享默认 RedisService（未配置 URL 时自动工作在 memory_fallback 模式）。"""
    global _default_service
    if env is not None:
        return RedisService(RedisConfig.from_env(env))
    with _default_lock:
        if _default_service is None:
            _default_service = RedisService(RedisConfig.from_env())
        return _default_service
