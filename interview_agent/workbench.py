"""Owner-scoped, checkpointed workbench agent. Business writes require approval."""

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
import re
import uuid
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from typing import TypedDict

from interview_hub.career_store import CareerRecords
from interview_hub.store import ConflictError, NotFoundError
from .career import digest
from .langfuse_monitor import trace_workbench_run
from .model_adapter import ModelError
from .workbench_contracts import (
    INPUTS, Decision, Recommendations, ApplicationDraft, DraftReview, DraftReviewReason,
    Attachment, ProjectScenarioEvidence, ToolReflection, WritePrecheck,
)
from .workbench_catalog import BUSINESS_TOOLS, CAPABILITIES
from .workbench_routing import RoutingContext, collection_keywords, observe_shadow, rule_decision, shadow_candidate, split_message


def now():
    return datetime.now(timezone.utc).isoformat()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def delivered_draft(data):
    return next((o["result"] for o in reversed(data.get("observations", []))
                 if o["tool"] in {"draft_application", "revise_application"} and o["result"].get("artifacts")), None)


def readable_reason(text):
    text = text.strip().lstrip("> ").strip()
    if text.startswith(("{", "[", "```")) or text.casefold() in {"null", "none", "n/a", "unknown"}:
        return ""
    return text if re.search(r"[\u3400-\u9fff]{2}|[a-zA-Z]{2,}\s+[a-zA-Z]{2,}", text) else ""


def job_scenario_in_experience(text, support, jd):
    for clause in re.split(r"[，,。；;！？\n]", text):
        for match in re.finditer(r"(?:围绕|面向|针对|在)(.{2,36}?)场景(?:中|下)?(?:开展|完成|实现|执行|积累)"
                                 r"|(实习|兼职|全职|任职)(?:经历|期间)", clause):
            scenario = (match[1] or match[2]).removesuffix("的").strip()
            if scenario and scenario in jd and scenario not in support and not re.search(
                r"希望|期待|意向|计划|将来|岗位要求|职位要求", clause[:match.start()]
            ):
                return match[0]
    return None


def redact(value):
    """Only professional data reaches the model, including free-text inputs."""
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items() if key.lower() not in {
            "private_profile", "basic", "phone", "email", "wechat", "links", "token", "authorization",
            "credentials", "api_key", "access_token", "secret", "device_code", "source_quote"}}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)", "[已隐藏联系方式]", value)
        value = re.sub(r"(?i)(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{8,}|(?:api[_ -]?key|token|password|密钥|微信)\s*[:：=]\s*\S+", "[已隐藏敏感信息]", value)
    return value


class GraphState(TypedDict, total=False):
    data: dict
    decision: dict
    approval: dict
    route: str


def draft_issue(section, problem, message, *, excerpt="", claim_ids=None, detail="", revisable=True):
    """事实核对的结构化结论：message 面向用户，其余字段供改稿闭环使用。"""
    return {"section": section, "problem": problem, "message": message, "excerpt": excerpt,
            "claim_ids": list(claim_ids or []), "detail": detail, "revisable": revisable}


# 每类问题给生成模型的修改指引；只允许收紧表述，绝不鼓励补充新事实。
_REVISION_GUIDANCE = {
    "unknown_claim": "只能引用 confirmed_claims 中真实存在的 claim_id，并让正文只写该 claim 能支持的内容。",
    "unsupported_number": "删除所引经历原文中没有的数字；需要量化时只能使用原文已有的数字。",
    "contact_info": "删除联系方式、链接、账号等敏感信息，只保留专业事实。",
    "role_inflation": "不要使用“主导、独立、牵头”等超出原文的职责表述，按所引经历原句描述实际分工。",
    "job_scenario": "该场景只出现在岗位要求中，不能写成个人项目的业务场景；改用所引经历原句能证明的场景，或直接删掉场景描述。",
    "job_only": "该表述只能由岗位要求推出，不能作为个人经历；删掉或改回所引经历原句。",
    "unsupported": "该表述缺少所引经历支持；删掉无依据的部分，或直接使用所引经历原句。",
    "uncertain": "该表述无法由所引经历确认；收紧为原句能明确证明的内容。",
    "job_mismatch": "招呼语中关于岗位的描述必须与岗位原文一致；删掉或改写与岗位原文不符的部分。",
    "unverified_excerpt": "核对器无法确认该表述；改为所引经历原句的等义表达。",
}


def revision_guidance(issue):
    """把核对结论转成改稿反馈；只包含草稿片段与修改方向，不含新事实。"""
    return {"section": issue["section"], "problem": issue["problem"], "excerpt": issue["excerpt"],
            "claim_ids": issue["claim_ids"], "reviewer_note": issue["detail"][:300],
            "guidance": _REVISION_GUIDANCE.get(issue["problem"], "逐条对照 confirmed_claims 收紧表述，无法佐证的内容改回原句。")}


MAX_SESSION_LESSONS = 8
_DEFER_WRITE = re.compile(
    r"(?:先别|暂不|暂时不要|先不要|不要|别)(?:直接)?(?:帮我)?(?:执行|提交|录入|导入|加入|入队|生成|收藏|订阅|导出|保存|停止|发送|开始)"
)


def sanitize_lesson_text(text):
    """清洗并脱敏单条会话经验，控制长度且不携带联系方式、凭据或换行噪声。"""
    cleaned = redact(re.sub(r"\s+", " ", str(text or "")).strip())
    return cleaned[:160]


def draft_lesson_summary(issue):
    """将草稿核对问题提炼为可跨轮复用的脱敏避坑提醒（不回灌原文或 JD 文本）。"""
    guidance = _REVISION_GUIDANCE.get(issue["problem"], "")
    if not guidance:
        return ""
    section = issue["section"] or "草稿"
    return sanitize_lesson_text(f"{section}曾触发 {issue['problem']}：{guidance}")


def record_lesson(data, *, source, action, problem, lesson):
    """把脱敏后的经验沉淀进会话状态（去重、有界滑动，未满上限时严格尾部追加以复用 KV-Cache）。"""
    cleaned = sanitize_lesson_text(lesson)
    if not cleaned:
        return False
    entry = {"source": source, "action": action, "problem": problem, "lesson": cleaned}
    lessons = data.setdefault("lessons", [])
    if entry in lessons:
        return False
    lessons.append(entry)
    if len(lessons) > MAX_SESSION_LESSONS:
        data["lessons"] = lessons[-MAX_SESSION_LESSONS:]
    return True


class WorkbenchWorkflow:
    def __init__(self, repo, agent, saver, *, career=None, token="", mode="demo", notes=None, redis_service=None,
                 draft_revisions=1, tool_reflections=1, write_precheck=None, session_lessons=True):
        self.repo, self.agent, self.career, self.token, self.mode = repo, agent, career, token, mode
        self.notes = notes
        self.redis = redis_service
        # 事实核对未通过时，按结构化核对意见自动改稿的最大次数（0 表示关闭改稿闭环）
        self.draft_revisions = max(0, int(draft_revisions))
        # 可恢复工具失败时，每轮最多触发的反思步次数（0 表示关闭；受原有 12 步上限约束）
        self.tool_reflections = max(0, int(tool_reflections))
        # 写类业务工具的模型级轻量自审：None 表示按环境/真实模型自动启用，True/False 为显式开关
        self._write_precheck = write_precheck
        # 会话级脱敏经验记录开关
        self.session_lessons_enabled = bool(session_lessons)
        self.records = CareerRecords(repo.store.db_path, repo.owner)
        self.tasks, self.locks = {}, {}
        self.live_text, self.signals, self.versions = {}, {}, {}
        for row in self.records.list("wb_conversation"):
            if row["status"] in {"queued", "running", "committing", "stopping"}:
                row.update(status="failed" if row["status"] == "committing" else "waiting_input", error_code="process_interrupted")
                if row.get("material_run") and row["material_run"]["status"] in {"queued", "preparing", "validating", "saving"}:
                    row["material_run"].update(status="failed", error_code="process_interrupted",
                                               message="服务重启中断了整理；原材料已保留，可重新整理。")
                self.emit(row, "interrupted", "服务已重启，已完成结果保留；请继续或重试。")
                self.put(row)
        graph = StateGraph(GraphState)
        for name in ("decide", "execute", "approval_gate", "commit"):
            graph.add_node(name, getattr(self, name))
        graph.add_edge(START, "decide")
        graph.add_conditional_edges("decide", lambda s: s["route"], {"execute": "execute", "end": END})
        graph.add_conditional_edges("execute", lambda s: s["route"],
                                    {"decide": "decide", "approval": "approval_gate", "end": END})
        graph.add_edge("approval_gate", "commit")
        graph.add_edge("commit", END)
        self.graph = graph.compile(checkpointer=saver)

    async def close(self):
        for task in list(self.tasks.values()):
            task.cancel()
        await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)

    def put(self, data):
        data["updated_at"] = now()
        self.records.put("wb_conversation", data["id"], data, replace=True)
        self.versions[data["id"]] = self.versions.get(data["id"], 0) + 1
        if self.redis is not None:
            try:
                self.redis.bump_version(self.repo.owner, data["id"])
                self.redis.publish_event(self.repo.owner, data["id"], {"type": "update", "cursor": len(data.get("events", []))})
            except Exception:
                pass
        self.notify(data["id"])

    def notify(self, sid):
        for signal in self.signals.get(sid, ()):
            signal.set()

    def text_callback(self, data, stage):
        sid, run_id, message_id = data["id"], data["run_id"], "text_" + uuid.uuid4().hex
        async def receive(text):
            payload = {"id": message_id, "run_id": run_id, "stage": stage, "text": redact(text)}
            self.live_text[sid] = payload
            if self.redis is not None:
                try:
                    self.redis.set_live_text(self.repo.owner, sid, payload)
                except Exception:
                    pass
            self.notify(sid)
        return receive

    async def model_decide(self, stage, value, data):
        if hasattr(self.agent, "decide_stream") and not (stage == "workbench_decide" and delivered_draft(data)):
            return await self.agent.decide_stream(stage, value, self.text_callback(data, stage))
        return await self.agent.decide(stage, value)

    def preserve_partial(self, data, state):
        partial = self.live_text.pop(data["id"], None)
        if self.redis is not None:
            try:
                self.redis.set_live_text(self.repo.owner, data["id"], None)
            except Exception:
                pass
        if partial and partial["text"]:
            data["messages"].append({"role": "assistant", "text": partial["text"], "state": state})

    async def stream(self, sid, after=0):
        signal = asyncio.Event()
        self.signals.setdefault(sid, set()).add(signal)
        version, previous, status = -1, None, None
        def frame(kind, payload, cursor=None):
            return (f"id: {cursor}\n" if cursor is not None else "") + f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        try:
            while True:
                signal.clear()
                current_version = self.versions.get(sid, 0)
                if version != current_version:
                    try:
                        data = self.get(sid)
                    except NotFoundError:
                        return
                    view = self.view(data)
                    yield frame("snapshot", {"events": [e for e in data["events"] if e["cursor"] > after], "view": view}, view["cursor"])
                    version, after, status = current_version, view["cursor"], view["status"]
                    previous = view["streaming_message"]
                else:
                    current = deepcopy(self.live_text.get(sid))
                    if current != previous:
                        if current and previous and current["id"] == previous["id"] and current["text"].startswith(previous["text"]):
                            yield frame("text_delta", {"id": current["id"], "run_id": current["run_id"],
                                "offset": len(previous["text"]), "delta": current["text"][len(previous["text"]):]})
                        else:
                            yield frame("text_reset", {"streaming_message": current})
                        previous = current
                if status not in {"queued", "running", "committing", "stopping"}:
                    yield frame("settled", {})
                    return
                try:
                    await asyncio.wait_for(signal.wait(), 15)
                except TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            self.signals[sid].discard(signal)
            if not self.signals[sid]:
                self.signals.pop(sid)

    def get(self, sid):
        data = self.records.get("wb_conversation", sid)
        saved = data.get("saved_versions") or []
        selected_version = data.get("resume_version_id")
        version_ids = {item["resume_version_id"] for item in saved}
        if selected_version:
            version_ids.add(selected_version)
        if version_ids:
            existing = self.records.existing("resume", version_ids)
            if selected_version and selected_version not in existing:
                data["resume_version_id"] = None
            data["saved_versions"] = [item for item in saved if item["resume_version_id"] in existing]
        return data

    def lock(self, sid):
        return self.locks.setdefault(sid, asyncio.Lock())

    def config(self, data):
        return {"configurable": {"thread_id": f"{self.repo.owner}:workbench:{data['id']}:{data['run_id']}"}, "recursion_limit": 64}

    def emit(self, data, kind, message, **extra):
        data["events"].append({"cursor": len(data["events"]) + 1, "type": kind, "message": message,
                               "run_id": data.get("run_id"), "at": now(), **extra})

    def workspace_progress(self, data):
        """生成当前会话关联工作区的只读进度摘要，供对话主线引导与前端建议卡片使用。"""
        source = data.get("source") or {}
        profile = source.get("private_profile") or {}
        job, material = self.selected(data)
        materials = self.materials(public=True)
        artifacts = data.get("artifacts") or []
        binding = self.binding(data, selection=(job, material)) if job and material else None
        latest = {a["kind"]: a for a in artifacts}
        current_artifacts = {kind: a["id"] for kind, a in latest.items() if binding and a.get("binding") == binding}
        matching_resumes = {a["id"] for a in artifacts if binding and a["kind"] == "resume" and a.get("binding") == binding}
        saved_versions = [v for v in data.get("saved_versions", []) if v.get("artifact_id") in matching_resumes]
        sent = bool(job and job["id"] in source.get("sent_job_ids", []))
        profile_confirmed = bool(profile.get("truth_confirmed"))
        has_profile_name = bool(((profile.get("basic") or {}).get("name") or "").strip())
        needs_profile_setup = not profile_confirmed or (not has_profile_name and not (job and material))
        job_count = int(source.get("job_count", len(source.get("jobs") or [])))
        material_count = len(materials)
        has_resume = "resume" in current_artifacts
        has_greeting = "greeting" in current_artifacts
        pending_queue_count = int(source.get("approval_queue_count", 0))
        mail_count = len(source.get("mails") or [])
        interview_count = len(source.get("interviews") or [])
        comprehensive_session_id = None
        comprehensive_recap_ready = False
        try:
            comprehensive_session_id = self.records.get("ci_task_session", data["id"])["session_id"]
            comprehensive_recap_ready = bool(self.records.get("ci_debrief", comprehensive_session_id))
        except NotFoundError:
            pass
        goal = self.task_goal(data)
        if comprehensive_session_id:
            next_step = "查看本轮面试复盘" if comprehensive_recap_ready else "继续本轮模拟面试"
        elif goal == "notes":
            next_step = "围绕本次面经目标查看收藏正文或提炼问题"
        elif goal == "interview" or sent:
            next_step = "围绕当前岗位准备面试、练习或查看复盘"
        elif needs_profile_setup:
            next_step = "先导入简历或填写个人资料，并确认资料真实性"
        elif job_count == 0:
            next_step = "还没有目标岗位，可直接在对话中粘贴 JD 录入，或打开平台采集向导"
        elif not job and data.get("recommendations"):
            next_step = "已经推荐候选岗位，先对比职责和经验要求，再选定目标"
        elif material_count == 0:
            next_step = "还没有已确认的项目或工作经历，可在对话里上传/粘贴经历材料，或核验 GitHub 项目"
        elif not job or not material:
            next_step = "请从已有岗位和已确认经历中各选定一项，随后即可生成定制简历与招呼语"
        elif not has_resume or not has_greeting:
            next_step = "目标岗位与经历已就绪，可直接生成定制简历与招呼语草稿"
        elif not saved_versions:
            next_step = "已有最新草稿，可继续微调、核对保存正式简历版本，或同步招呼语到发送队列"
        else:
            next_step = "简历版本已保存，可复核并同步招呼语投递，或基于该简历开始模拟面试"
        return {
            "profile_confirmed": profile_confirmed,
            "has_profile_name": has_profile_name,
            "needs_profile_setup": needs_profile_setup,
            "job_count": job_count,
            "selected_job": bool(job),
            "job_title": (job or {}).get("title") or "",
            "material_count": material_count,
            "materials": [{"material_id": m["material_id"], "name": m.get("name") or "已确认经历"} for m in materials[:10]],
            "selected_material": bool(material),
            "artifact_count": len(artifacts),
            "has_resume_artifact": has_resume,
            "has_greeting_artifact": has_greeting,
            "greeting_artifact_id": current_artifacts.get("greeting"),
            "draft_check_failed": data["draft_check_binding"] == binding if "draft_check_binding" in data else None,
            "saved_version_count": len(saved_versions),
            "saved_resume_version_id": saved_versions[-1]["resume_version_id"] if saved_versions else None,
            "application_sent": sent,
            "task_goal": goal,
            "pending_queue_count": pending_queue_count,
            "mail_count": mail_count,
            "interview_count": interview_count,
            "comprehensive_session_id": comprehensive_session_id,
            "comprehensive_recap_ready": comprehensive_recap_ready,
            "recommended_next_step": next_step,
        }

    @staticmethod
    def task_goal(data):
        first = next((m for m in data.get("messages", []) if m["role"] == "user"
                      and not m["text"].startswith("补充材料：")), {})
        goal, _ = split_message(first.get("text", data.get("title", "")), first.get("reference_material"))
        application = re.search(r"找岗位|搜岗位|推荐.{0,8}岗位|筛选岗位|投递|申请材料|准备申请|招呼语|定制简历", goal)
        if (not application or goal.startswith(("只", "仅", "/面经"))) and re.search(r"面经|小红书.{0,8}笔记", goal):
            return "notes"
        if not application and re.search(r"模拟面试|练.{0,2}面试|面试复盘|复盘面试|面试题单|准备面试", goal):
            return "interview"
        return "application"

    def guidance(self, data, progress):
        """按任务目标和已确认的进度排列下一步动作。"""
        if data.get("status") in {"queued", "running", "committing", "stopping", "waiting_approval"}:
            return []

        def guide(id, label, kind, **params):
            return {"id": id, "label": label, "kind": kind, **params}

        role = "「" + progress["job_title"] + "」" if progress["job_title"] else "当前岗位"
        results = {r["tool"] for r in data.get("business_results", []) if r.get("result", {}).get("ok") is not False}
        if progress["comprehensive_session_id"]:
            ready = progress["comprehensive_recap_ready"]
            actions = [
                guide("guide_interview_review" if ready else "guide_interview_resume",
                      "查看本轮面试复盘" if ready else "继续本轮模拟面试", "capability", capability="interview",
                      interview_kind="comprehensive", interview_id=progress["comprehensive_session_id"], show_recap=ready),
                guide("guide_interview_questions", "准备面试题单", "capability", capability="worksheet"),
            ]
        elif progress["task_goal"] == "notes":
            notes = guide("guide_notes", "打开面经收藏", "capability", capability="notes")
            if results & {"collect_note", "read_note"}:
                actions = [guide("guide_note_digest", "提炼面经里的高频问题", "prompt",
                                 text="根据本任务刚阅读或收藏的面经，提炼高频问题。若正文还未读到，请先读取，再按原文归纳。"), notes]
            else:
                actions = [notes, guide("guide_note_link", "粘贴面经链接", "compose", prefill="请帮我收藏这条面经：")]
        elif progress["task_goal"] == "interview" or progress["application_sent"]:
            review = bool(results & {"finish_mock_interview", "review_transcript"})
            session = (data.get("source") or {}).get("interview_session") or {}
            if data.get("interview_id") and data["interview_id"] == session.get("id"):
                review = review or session.get("user_status") in {"debriefed", "drilling"}
            actions = [
                guide("guide_interview_review", "查看本轮面试复盘", "capability", capability="debrief") if review else
                guide("guide_interview", f"为{role}准备面试", "capability", capability="interview", interview_kind="comprehensive"),
                guide("guide_interview_questions", "准备面试题单", "capability", capability="worksheet"),
            ]
        elif progress["needs_profile_setup"]:
            actions = [guide("guide_profile_import", "上传简历自动提取资料", "capability", capability="profile_import"),
                       guide("guide_profile_form", "手动填写并确认资料", "capability", capability="profile")]
        elif progress["job_count"] == 0:
            actions = [
                guide("guide_paste_jd", "在对话中粘贴 JD 录入", "compose", prefill="请帮我录入这个目标岗位 JD：\n"),
                guide("guide_collect_jobs", "打开平台采集向导", "capability", capability="collect"),
            ]
        elif not progress["selected_job"]:
            recommendations = data.get("recommendations") or []
            if recommendations:
                names = "、".join(f"{r['job'].get('company') or ''} {r['job'].get('title') or ''}".strip()
                                 for r in recommendations)
                actions = [guide("guide_compare_jobs", "对比推荐岗位", "prompt",
                                 text=f"对比刚推荐的岗位（{names}），按核心职责、匹配经历和待核实要求给出差异。"),
                           guide("guide_adjust_filters", "调整推荐条件", "compose", prefill="请按这些条件重新推荐岗位：")]
            else:
                actions = [guide("guide_recommend_jobs", "推荐匹配岗位", "prompt",
                                 text="从已有岗位中结合本任务目标和我的资料，推荐最多 3 个匹配岗位，并说明理由和缺口。")]
            actions.append(guide("guide_select_job", "去岗位池选择岗位", "capability", capability="jobs"))
        elif not progress["selected_material"]:
            add = guide("guide_add_material", f"补充{role}所需经历", "material")
            actions = [
                guide("guide_pick_material", f"为{role}选择经历", "capability", capability="application", select_material=True),
                add,
            ] if progress["material_count"] else [add, guide("guide_exp_details", "按类型录入经历", "capability", capability="experience_details")]
        elif not progress["has_resume_artifact"] or not progress["has_greeting_artifact"]:
            actions = [
                guide("guide_draft_app", f"为{role}生成申请草稿", "prompt",
                      text="为当前选定的岗位和已确认经历生成定制简历与招呼语草稿。"),
                guide("guide_job_detail", "核对岗位要求和差距", "prompt",
                      text="查看当前目标岗位的详细要求，并对比我为这个岗位选定的已确认经历。"),
            ]
        else:
            actions = [
                guide("guide_review_greeting", f"复核{role}的招呼语", "greeting_review",
                      artifact_id=progress["greeting_artifact_id"]),
                guide("guide_revise_draft", "修改简历要点", "compose", prefill="请调整当前岗位的简历要点：",
                      placeholder="说明要调整的重点或表达，沿用已确认的经历。"),
            ]
            saved_id = progress["saved_resume_version_id"]
            if saved_id:
                actions.append(guide("guide_version_interview", "基于这份简历模拟面试", "prompt",
                                     text=f"基于简历版本 {saved_id} 开始一场模拟面试"))
            else:
                actions.append(guide("guide_save_resume", "保存当前简历版本", "prompt", text="请帮我保存当前最新简历版本"))
        last_ui = (data.get("ui_actions") or [])[-1:]
        if len(actions) < 3 and last_ui and last_ui[0].get("run_id") == data.get("run_id"):
            cap = last_ui[0].get("capability")
            if cap and not any(a.get("capability") == cap for a in actions):
                label = dict((r[0], r[1]) for r in CAPABILITIES).get(cap, "对应表单")
                actions.append(guide(f"guide_ui_{cap}", f"打开「{label}」", "capability", capability=cap))
        actions[0]["primary"] = True
        return actions

    def view(self, data):
        progress = self.workspace_progress(data)
        return {key: deepcopy(data.get(key)) for key in ("id", "title", "mode", "status", "run_id", "job_id",
            "material_id", "messages", "artifacts", "recommendations", "pending", "saved_versions",
            "error_code", "updated_at", "material_run", "resume_version_id", "interview_id", "business_results", "ui_actions")} | {"cursor": len(data["events"]),
                "lessons": deepcopy(data.get("lessons") or []),
                "materials": self.materials(public=True), "generation": self.agent.generation,
                # 会话创建时的模型与当前设置不同：引擎不再接受新消息，前端据此改为新建会话。
                "model_changed": bool(data.get("generation")) and data.get("generation") != self.agent.generation,
                "streaming_message": deepcopy(self.live_text.get(data["id"])),
                "progress": progress, "guidance": self.guidance(data, progress)}

    def create(self, title):
        data = {"id": "wb_" + uuid.uuid4().hex, "title": title, "mode": self.mode,
                "status": "idle", "messages": [], "artifacts": [], "recommendations": [],
                "pending": None, "saved_versions": [], "events": [], "processed": {}, "approvals": {},
                "job_id": None, "material_id": None, "run_id": None, "source": {}, "lessons": [],
                "generation": self.agent.generation}
        self.put(data)
        return self.view(data)

    def listing(self):
        return [{key: row.get(key) for key in ("id", "title", "mode", "status", "updated_at")}
                for row in self.records.list("wb_conversation")]

    async def delete(self, sid):
        async with self.lock(sid):
            data = self.get(sid)
            task = self.tasks.get(sid)
            if data["status"] in {"queued", "running", "committing", "stopping"} or (task and not task.done()):
                raise ConflictError("Stop the running conversation before deleting it")
            run_ids = {event.get("run_id") for event in data["events"]} | {data.get("run_id")}
            for run_id in sorted(run_ids - {None}):
                config = self.config({"id": sid, "run_id": run_id})
                await self.graph.checkpointer.adelete_thread(config["configurable"]["thread_id"])
            self.records.delete("wb_conversation", sid, related_kinds=("ci_task_session",))
            self.tasks.pop(sid, None)
            self.live_text.pop(sid, None)
            self.versions.pop(sid, None)
            if self.redis is not None:
                try:
                    self.redis.set_live_text(self.repo.owner, sid, None)
                except Exception:
                    pass
            self.notify(sid)

    def overview(self):
        def all_records(kind):
            rows, offset = [], 0
            while True:
                page = self.records.list(kind, offset=offset)
                rows.extend(page)
                if len(page) < 100:
                    return rows
                offset += 100
        rows = all_records("wb_conversation")
        return {"materials": self.materials(public=True),
                "versions": [{k: r.get(k) for k in ("resume_version_id", "created_at", "job_snapshot")}
                             for r in all_records("resume")],
                "tasks": [{"id": r["id"], "title": r["title"], "status": r["status"],
                           "capability": "application", "conversation_id": r["id"]}
                          for r in rows if r["status"] in {"queued", "running", "committing", "stopping"}],
                "pending": [{"id": r["pending"]["id"], "title": r["title"], "capability": "application", "conversation_id": r["id"]}
                            for r in rows if r.get("pending")],
                "results": [{"id": a["id"], "title": r["title"], "kind": "简历草稿" if a["kind"] == "resume" else "招呼语草稿",
                             "capability": "application", "conversation_id": r["id"], "artifact_id": a["id"]}
                            for r in rows[:10] for a in r.get("artifacts", [])[-2:]]}

    def validate_context(self, data):
        job, material = self.selected(data)
        if data.get("job_id") and job is None or data.get("material_id") and material is None:
            raise ValueError("Unknown context reference")
        if data.get("resume_version_id"):
            self.records.get("resume", data["resume_version_id"])
        if data.get("interview_id") and data["interview_id"] != data["source"].get("interview_session", {}).get("id"):
            self.repo.context(data["interview_id"])

    def greeting_for_sync(self, sid, artifact_id, source):
        data = self.get(sid)
        data["source"] = deepcopy(source)
        self.validate_context(data)
        artifact = next((a for a in data["artifacts"] if a["id"] == artifact_id and a["kind"] == "greeting"), None)
        latest = next((a for a in reversed(data["artifacts"]) if a["kind"] == "greeting"), None)
        if not artifact or artifact != latest or artifact["binding"] != self.binding(data):
            raise ConflictError("Greeting source changed; regenerate the draft")
        return {"job_id": data["job_id"], "text": artifact["text"], "revision": artifact["revision"]}

    async def context(self, sid, context, source):
        async with self.lock(sid):
            data = self.get(sid)
            if sid in self.tasks and not self.tasks[sid].done():
                raise ConflictError("Stop the current task before switching context")
            previous = self.binding(data)
            data["source"] = deepcopy(source)
            for key, value in context.model_dump(exclude_none=True).items():
                data[key] = value or None
            self.validate_context(data)
            changed = previous != self.binding(data)
            if changed and "draft_check_binding" not in data:
                data["draft_check_binding"] = ""
            if data.get("pending") and changed:
                data["approvals"][data["pending"]["id"]] = "invalidated"
                data.update(pending=None, status="waiting_input")
            self.put(data)
            return self.view(data)

    def materials(self, public=False):
        rows, offset = [], 0
        while True:
            page = self.repo.store.list_materials(self.repo.owner, limit=100, offset=offset)
            rows.extend(row["payload"] for row in page)
            if len(page) < 100:
                break
            offset += 100
        rows = [row for row in rows if row.get("resume_version_id") is None and row.get("is_demo") == (self.mode == "demo")
                and row.get("claims") and all(c.get("personal_contribution") == "confirmed" for c in row["claims"])]
        if public:
            return [{"material_id": m["material_id"], "name": m.get("project_name") or m.get("source_repository"),
                     "claims": [{"claim_id": c["claim_id"], "text": c["text"]} for c in m["claims"]]} for m in rows]
        return rows

    def selected(self, data):
        job = next((j for j in data["source"].get("jobs", []) if j["id"] == data.get("job_id")), None)
        material = next((m for m in self.materials() if m["material_id"] == data.get("material_id")), None)
        return job, material

    def binding(self, data, *, selection=None):
        job, material = self.selected(data) if selection is None else selection
        extra = {key: data[key] for key in ("resume_version_id", "interview_id") if data.get(key)}
        return fingerprint({"job": job, "material": material,
                            "profile": data["source"].get("private_profile"), "generation": self.agent.generation, **extra})

    async def turn(self, sid, event, source, attachment=None, *, retry_run=None):
        async with self.lock(sid):
            data = self.get(sid)
            payload = attachment.model_dump(exclude_none=True) if attachment else event.model_dump()
            if not attachment and payload.get("reference_material") is None:
                payload.pop("reference_material", None)  # Preserve existing event fingerprints.
            key, hashed = payload["event_id"], fingerprint(payload)
            old = data["processed"].get(key)
            if old:
                if old != hashed:
                    raise ConflictError("Event payload cannot change")
                return self.view(data)
            if retry_run and (data.get("material_run", {}).get("run_id") != retry_run
                              or data["material_run"]["status"] not in {"failed", "stopped"}
                              or data.get("pending")):
                raise ConflictError("Material retry is stale; review the current result")
            if sid in self.tasks and not self.tasks[sid].done():
                raise ConflictError("One active run per conversation")
            if data["generation"] != self.agent.generation:
                raise ConflictError("Create a new conversation for another model")
            if attachment and not attachment.model_consent:
                raise ValueError("Confirm model processing first")
            if attachment:
                if bool(attachment.text.strip()) == bool(attachment.material_id):
                    raise ValueError("Choose material text or one existing material")
                if attachment.material_id:
                    material = next((m for m in self.materials() if m["material_id"] == attachment.material_id), None)
                    if self.mode != "user" or attachment.kind != "experience" or material is None:
                        raise ValueError("Choose a confirmed material from this workspace")
                    # Only confirmed personal statements become input, not team/source-code claims.
                    payload["text"] = "\n".join(c["text"] for c in material["claims"])
                    if len(payload["text"]) > 20000:
                        raise ValueError("Selected material exceeds the text limit")
                    payload["name"] = attachment.name.strip() or str(material.get("project_name") or material.get("source_repository") or "已有项目")[:120]
                    payload["source_material_sha256"] = fingerprint(material)
            data["source"] = deepcopy(source)
            if not attachment:
                links = data.setdefault("note_links", {})
                instruction, _ = split_message(event.text, event.reference_material)
                for match in re.findall(r"https://[^\s<>\"'，。；、（）【】]+", instruction):
                    url = match.rstrip('.,;!?)')
                    host = urlsplit(url).hostname or ""
                    if host in {"xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com", "www.xhslink.com"}:
                        links["note_link_" + fingerprint(url)[:10]] = url
                data["note_links"] = dict(list(links.items())[-10:])
                if event.job_id is not None:
                    data["job_id"] = event.job_id or None
                if event.material_id is not None:
                    data["material_id"] = event.material_id or None
                for field in ("resume_version_id", "interview_id"):
                    if getattr(event, field) is not None:
                        data[field] = getattr(event, field) or None
                self.validate_context(data)
            if data.get("pending"):
                data["approvals"][data["pending"]["id"]] = "invalidated"
                if data.get("material_run", {}).get("status") == "waiting_approval":
                    data["material_run"].update(status="invalidated", message="要求已变化，请重新整理并核对。")
            data.update(previous_status=data["status"], pending=None, status="queued", error_code=None, steps=0,
                        reflections=0, observations=[], first_step_routing={}, draft_check_binding="",
                        run_lessons=deepcopy(data.get("lessons") or []),
                        run_id="run_" + uuid.uuid4().hex, attachment=payload if attachment else None, business_calls={})
            if attachment:
                data["material_attachment"] = deepcopy(payload)
                data["material_run"] = {"run_id": data["run_id"], "kind": attachment.kind,
                    "name": payload.get("name", ""), "role": payload.get("role", ""),
                    "status": "queued", "message": "材料已收到，等待整理。"}
            self.live_text.pop(sid, None)
            message = {"role": "user", "text": "补充材料：" + attachment.kind if attachment else event.text}
            if not attachment and event.reference_material is not None:
                message["reference_material"] = event.reference_material
            data["messages"].append(message)
            data["processed"][key] = hashed
            self.emit(data, "queued", "任务已受理")
            self.put(data)
            self.tasks[sid] = asyncio.create_task(self.run(sid))
            return self.view(data)

    async def retry_material(self, sid, event_id, run_id, source):
        data = self.get(sid)
        if self.mode != "user" or not data.get("material_attachment"):
            raise ConflictError("No retained material to retry; submit the source again")
        payload = {k: v for k, v in data["material_attachment"].items() if k in Attachment.model_fields}
        payload["event_id"] = event_id
        if payload.get("material_id"):
            payload["text"] = ""
        return await self.turn(sid, None, source, Attachment.model_validate(payload), retry_run=run_id)

    def material_progress(self, data, status, message, **extra):
        if status in {"failed", "stopped"}:
            extra["failed_at"] = data["material_run"]["status"]
        data["material_run"].update(status=status, message=message, **extra)
        self.emit(data, "material_" + status, message)
        self.put(data)

    async def run(self, sid, resume=None):
        data = self.get(sid)
        try:
            config = self.config(data)
            snapshot = await self.graph.aget_state(config) if resume is not None else None
            value = None if snapshot and snapshot.next == ("commit",) else Command(resume=resume) if resume is not None else {"data": data}
            with trace_workbench_run():
                await self.graph.ainvoke(value, config)
        except asyncio.CancelledError:
            data = self.get(sid)
            self.preserve_partial(data, "stopped")
            data.update(status="stopped", pending=None)
            if data.get("material_run", {}).get("run_id") == data["run_id"]:
                self.material_progress(data, "stopped", "已停止整理，原材料已保留，可重新整理。")
            self.emit(data, "stopped", "已停止；已完成的草稿和保存结果保留。")
            self.put(data)
        except Exception as error:
            data = self.get(sid)
            self.preserve_partial(data, "failed")
            data.update(status="failed", error_code=error.code if isinstance(error, ModelError) else "invalid_tool_or_result")
            if data.get("material_run", {}).get("run_id") == data["run_id"]:
                code = data["error_code"]
                reason = {"model_timeout": "模型响应超时", "model_transport_failed": "连接模型服务失败",
                    "invalid_model_decision": "模型结果未通过格式、原文引用或事实校验",
                    "material_validation_failed": "整理内容未通过原文引用或事实校验",
                    "model_output_truncated": "模型输出不完整", "invalid_model_stream": "模型返回的数据不完整",
                    "missing_model_credential": "模型凭据尚未配置"}.get(code, "本次整理或保存未完成")
                if code.startswith("provider_http_"):
                    reason = "模型服务返回错误（HTTP " + code.removeprefix("provider_http_") + "）"
                self.material_progress(data, "failed", reason + "；原材料已保留。请检查后重试。", error_code=code)
            self.emit(data, "failed", "执行未完成，已完成结果保留；请修改要求或重试。")
            self.put(data)

    async def stop(self, sid):
        async with self.lock(sid):
            data = self.get(sid)
            task = self.tasks.get(sid)
            if data["status"] == "committing" and task and not task.done():
                # A submitted domain write cannot be undone by cancelling its HTTP acknowledgement.
                await asyncio.gather(task, return_exceptions=True)
                return self.view(self.get(sid))
            if task and not task.done():
                data["status"] = "stopping"
                self.emit(data, "stopping", "正在停止当前请求")
                self.put(data)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                data = self.get(sid)
                if data["status"] == "stopping":
                    data.update(status="stopped", pending=None)
                    self.emit(data, "stopped", "已停止；已完成结果保留。")
                    self.put(data)
            else:
                if data.get("pending"):
                    data["approvals"][data["pending"]["id"]] = "rejected"
                data.update(status="stopped", pending=None)
                if data.get("material_run", {}).get("run_id") == data["run_id"]:
                    self.material_progress(data, "stopped", "已停止，整理预览与原材料保留。")
                self.put(data)
            return self.view(self.get(sid))

    async def approve(self, sid, request, source):
        async with self.lock(sid):
            data = self.get(sid)
            previous = data["approvals"].get(request.approval_id)
            if previous in {"approved", "rejected"}:
                if previous != ("approved" if request.approved else "rejected"):
                    raise ConflictError("Approval decision is immutable")
                if data.get("approval_in_flight") != request.model_dump():
                    raise ConflictError("Approval payload is immutable")
                return self.view(data)
            if sid in self.tasks and not self.tasks[sid].done():
                if data["status"] == "waiting_approval":
                    # The preview is visible before the interrupt checkpoint finishes flushing.
                    await asyncio.shield(self.tasks[sid])
                    data = self.get(sid)
                elif data.get("approval_in_flight") == request.model_dump():
                    return self.view(data)
                else:
                    raise ConflictError("A decision is already executing")
            pending = data.get("pending")
            if not pending or pending["id"] != request.approval_id or data["status"] not in {"waiting_approval", "failed"}:
                raise ConflictError("Approval is stale")
            if request.claim_ids is not None and (pending["kind"] != "confirm_material" or not request.claim_ids
                    or not set(request.claim_ids).issubset(pending["payload"]["claim_ids"])):
                raise ValueError("Select known project claims explicitly")
            recovering_profile = pending["kind"] == "save_profile" and data["status"] == "failed" and data.get("approval_in_flight") == request.model_dump()
            if not recovering_profile:
                data["source"] = deepcopy(source)
            if pending["binding"] != self.binding(data):
                data["approvals"][pending["id"]] = "invalidated"
                data.update(pending=None, status="waiting_input")
                self.put(data)
                raise ConflictError("Source changed; regenerate the preview")
            data["approval_in_flight"] = request.model_dump()
            data["status"] = "queued"
            self.put(data)
            self.tasks[sid] = asyncio.create_task(self.run(sid, request.model_dump()))
            return self.view(data)

    def finish(self, data, message, status="completed"):
        self.live_text.pop(data["id"], None)
        if self.redis is not None:
            try:
                self.redis.set_live_text(self.repo.owner, data["id"], None)
            except Exception:
                pass
        data["status"] = status
        data["messages"].append({"role": "assistant", "text": redact(message)})
        self.emit(data, status, redact(message))
        self.put(data)
        return {"data": data, "route": "end"}

    async def decide(self, state):
        data = deepcopy(state["data"])
        data["status"] = "running"
        self.emit(data, "deciding", "正在选择下一步")
        self.put(data)
        if data["steps"] >= 12:
            return self.finish(data, "本轮已达到 12 次工具调用，已有结果保留；可继续任务。", "waiting_input")
        if data.get("attachment"):
            return {"data": data, "decision": {"action": "attachment", "arguments": {}}, "route": "execute"}
        current = data["messages"][-1]
        text = current["text"]
        instruction, document = split_message(text, current.get("reference_material"))
        context = RoutingContext(instruction, data.get("job_id"), data.get("material_id"), bool(document),
                                 data.get("previous_status", "idle"), data.get("resume_version_id"), data.get("interview_id"))
        if not document and "\n" not in text.strip() and instruction.startswith("/面经"):
            if self.mode != "user" or self.notes is None:
                return self.finish(data, "面经收藏和订阅仅在我的 user 模式开放。", "waiting_input")
            try:
                message = await self.notes.command(text)
            except (ValueError, NotFoundError, ConflictError):
                message = "面经操作未完成：请检查链接、周期（1至168小时）或编号；输入 /面经 查看用法。"
            return self.finish(data, message)
        first_step = data["steps"] == 0
        rule = rule_decision(context) if first_step else None
        if first_step:
            layer = "rule" if rule else "llm"
            shadow = asyncio.get_running_loop().run_in_executor(None, shadow_candidate, context)
        selected = "failed"
        try:
            decision = Decision.model_validate(rule or await self.language_decision(data, context, document)).model_dump(exclude_none=True)
            if not context.permits_document_action(decision["action"]):
                decision = {"action": "ask", "message": "你希望我重点解读这份资料的哪一部分？", "arguments": {}}
            if decision["action"] == "collect_jobs":
                args = decision["arguments"]
                args["keywords"] = collection_keywords(context.instruction, args["keywords"])
            selected = decision["action"]
        finally:
            if first_step:
                shadow.add_done_callback(lambda result: observe_shadow(result, data["run_id"], layer, selected))
        if first_step:
            data["first_step_routing"] = {"layer": layer, "action": decision["action"]}
        delivered = delivered_draft(data)
        if delivered and decision["action"] in {"reply", "draft_application", "revise_application"}:
            return self.finish(data, delivered["notice"])
        if delivered and decision["action"] == "ask":
            return self.finish(data, delivered["notice"] + "\n\n后续操作还需要补充信息，请说明接下来要处理的具体事项。", "waiting_input")
        if decision["action"] in {"ask", "reply"}:
            return self.finish(data, decision["message"] or "请补充本次求职目标。",
                               "waiting_input" if decision["action"] == "ask" else "completed")
        INPUTS[decision["action"]].model_validate(decision["arguments"])
        return {"data": data, "decision": decision, "route": "execute"}

    def model_write_precheck_enabled(self):
        """判断是否启用写操作前的模型轻量自审（默认真实模型开启，测试桩可通过参数或环境变量控制）。"""
        if self._write_precheck is not None:
            return bool(self._write_precheck)
        flag = os.getenv("OFFERPILOT_WORKBENCH_PRECHECK", "").strip().lower()
        if flag in {"0", "false", "no", "off"}:
            return False
        if flag in {"1", "true", "yes", "on"}:
            return True
        generation = getattr(self.agent, "generation", None)
        return isinstance(generation, dict) and generation.get("kind") == "live_model"

    def active_lessons(self, data):
        """返回本轮冻结的脱敏会话经验，保证同一轮内 KV-Cache Tier 2 前缀稳定。"""
        if not self.session_lessons_enabled:
            return []
        lessons = data.get("run_lessons") if "run_lessons" in data else (data.get("lessons") or [])
        return list(lessons[-MAX_SESSION_LESSONS:])

    def _current_turn_context(self, data):
        current = next((m for m in reversed(data.get("messages", [])) if m.get("role") == "user"), {"text": ""})
        instruction, document = split_message(current.get("text", ""), current.get("reference_material"))
        return RoutingContext(instruction, data.get("job_id"), data.get("material_id"), bool(document),
                              data.get("previous_status", "idle"), data.get("resume_version_id"), data.get("interview_id"))

    async def precheck_write(self, data, action, args):
        """写类业务工具执行前两层自审：确定性前置护栏 + 可选轻量模型自审。通过返回 None，拦截返回详情。"""
        if action not in BUSINESS_TOOLS or BUSINESS_TOOLS[action][2] != "write":
            return None
        resolved_args = args
        if action in {"collect_note", "subscribe_note"}:
            link = data.get("note_links", {}).get(args.get("url"))
            if not link:
                return {"problem": "missing_note_link", "reason": "缺少用户提供的本地小红书笔记链接引用。",
                        "ask_message": "请粘贴你要收藏或订阅的单条小红书笔记链接。", "lesson": ""}
            resolved_args = {**args, "url": link}
        # 本轮已执行过的完全相同写操作走幂等复用，不重复触发写前自审。
        if fingerprint({"action": action, "args": resolved_args}) in data.get("business_calls", {}):
            return None

        label = BUSINESS_TOOLS[action][0]
        source = data.get("source") or {}
        context = self._current_turn_context(data)

        # 第一层：确定性前置护栏（0 模型开销）
        if _DEFER_WRITE.search(context.instruction) and "确认执行" not in context.instruction:
            return {"problem": "deferred_by_user", "reason": "用户当前话语明确表示暂不执行写入操作。",
                    "ask_message": f"你刚才提到暂不执行「{label}」，本次未提交写入。确认需要执行时告诉我即可。",
                    "lesson": f"用户表达暂不执行时，不要直接调用「{label}」，应先确认或打开对应界面。"}

        if action in {"enqueue_jobs", "prepare_greetings"} and (source.get("coverage") or {}).get("complete"):
            jobs_by_id = {j["id"]: j for j in source.get("jobs", [])}
            unknown = [jid for jid in args.get("ids", []) if jid not in jobs_by_id]
            if unknown:
                return {"problem": "unknown_job_id", "reason": "目标岗位编号不在当前岗位池中。",
                        "ask_message": f"执行「{label}」前发现所选岗位不在当前岗位池中，请先查看岗位池并确认要处理的岗位。",
                        "lesson": f"调用「{label}」前须先确认岗位编号来自当前岗位池。"}
            if action == "enqueue_jobs":
                blocked_jobs = [jobs_by_id[jid] for jid in args.get("ids", []) if jobs_by_id[jid].get("risk", {}).get("blocks_queue")]
                if blocked_jobs:
                    names = "、".join(f"{j.get('company') or ''} {j.get('title') or ''}".strip() or "目标岗位" for j in blocked_jobs[:3])
                    return {"problem": "risk_blocked_job", "reason": "所选岗位已被风险规则阻断入队。",
                            "ask_message": f"「{names}」触发了岗位风险拦截规则，无法直接加入申请队列。请先在岗位池核实风险或改选其他岗位。",
                            "lesson": "不要将触发风险阻断（blocks_queue）的岗位直接加入申请队列。"}

        if action == "start_version_interview":
            vid = args.get("resume_version_id")
            if vid and vid not in self.records.existing("resume", {vid}):
                return {"problem": "unknown_resume_version", "reason": "指定的正式简历版本不存在。",
                        "ask_message": "未找到对应的已保存简历版本，请先列出已有简历版本并选择要练习的版本。",
                        "lesson": "基于简历版本开始面试前，须先用 resume_versions 核实真实版本编号。"}

        if action == "export_calendar":
            mails = source.get("mails") or []
            if mails and len(mails) < 30 and args.get("mail_id") not in {m.get("id") for m in mails}:
                return {"problem": "unknown_mail_id", "reason": "指定的 HR 邮件记录不存在。",
                        "ask_message": "未在当前 HR 记录中找到对应邮件，请先查看 HR 记录后确认要生成日历的面试邀请。",
                        "lesson": "生成面试日历前须先核实 mail_id 来自当前 HR 记录。"}

        # 第二层：可选轻量模型自审（仅在真实模型或显式开启时执行；异常按 fail-closed 降级为 ask）
        if not self.model_write_precheck_enabled():
            return None
        known_ids = {
            "job_ids": [j["id"] for j in source.get("jobs", [])[:30]],
            "mail_ids": [m.get("id") for m in source.get("mails", [])[:20] if m.get("id")],
            "resume_version_ids": [r.get("resume_version_id") for r in self.records.list("resume")[:20] if r.get("resume_version_id")],
            "note_link_references": list(data.get("note_links", {})),
            "interview_id": data.get("interview_id"),
        }
        recent_messages = [m for m in data.get("messages", []) if not m.get("state")][-4:]
        precheck_input = {
            "turn_context": context.model_fields(),
            "action": action,
            "action_label": label,
            "arguments": args,
            "known_ids": known_ids,
            "recent_messages": recent_messages,
            "workspace_progress": self.workspace_progress(data),
        }
        lessons = self.active_lessons(data)
        if lessons:
            precheck_input["session_lessons"] = lessons
        try:
            verdict = WritePrecheck.model_validate(await self.agent.decide("workbench_precheck", redact(precheck_input)))
        except (ModelError, ValidationError):
            return {"problem": "precheck_unavailable", "reason": "写操作前置复核服务暂不可用。",
                    "ask_message": f"执行「{label}」前的安全复核暂未完成，本次未提交写入。请确认是否继续执行该操作。",
                    "lesson": ""}
        if verdict.allow:
            self.emit(data, "write_precheck_passed", f"已通过「{label}」写前自审", tool=action)
            return None
        ask = verdict.ask_message.strip() or f"执行「{label}」前需要你先确认：{verdict.reason.strip()}"
        return {"problem": "precheck_rejected", "reason": verdict.reason.strip(), "ask_message": ask,
                "lesson": verdict.lesson.strip() or f"执行「{label}」前需确认：{verdict.reason.strip()}"}

    async def reflect_tool_failure(self, data, action, args, result):
        """对可恢复的工具失败/空结果执行一次受限反思，返回结构化裁决或 None（失败安全回退）。"""
        context = self._current_turn_context(data)
        reflect_input = {
            "turn_context": context.model_fields(),
            "failed_action": action,
            "failed_arguments": args,
            "failure": {
                "kind": result.get("failure_kind", "tool_error"),
                "message": result.get("needs_input", ""),
                "http_status": result.get("http_status"),
            },
            "recent_observations": data.get("observations", [])[-4:],
            "available_tools": list(INPUTS),
            "workspace_progress": self.workspace_progress(data),
        }
        lessons = self.active_lessons(data)
        if lessons:
            reflect_input["session_lessons"] = lessons
        try:
            return ToolReflection.model_validate(
                await self.agent.decide("workbench_reflect", redact(reflect_input))
            ).model_dump()
        except (ModelError, ValidationError):
            return None

    async def language_decision(self, data, context, document):
        if context.requests_jd_summary():
            result = await self.model_decide("workbench_jd_summary", redact({
                "turn_context": context.model_fields(), "reference_material": document,
            }), data)
            return {"action": "reply", "message": result["message"], "arguments": {}}
        job, _ = self.selected(data)
        progress = self.workspace_progress(data)
        if progress["selected_job"] and progress["selected_material"]:
            progress.pop("has_profile_name")
        messages = []
        for message in [m for m in data["messages"] if not m.get("state")][-12:]:
            if message["role"] == "user":
                instruction, document = split_message(message["text"], message.get("reference_material"))
                message = {**message, "text": instruction}
                if document:
                    message["reference_material"] = document
            messages.append(message)
        payload = {
            "turn_context": context.model_fields(), "messages": messages, "job": job, "material_id": context.material_id,
            "profile_confirmed": progress["profile_confirmed"],
            "workspace_progress": progress,
            "artifacts": [{"id": a["id"], "kind": a["kind"], "revision": a["revision"]} for a in data["artifacts"][-2:]],
            "tools": list(INPUTS), "capabilities": [{"id": r[0], "label": r[1]} for r in CAPABILITIES],
            "resume_version_id": data.get("resume_version_id"), "interview_id": data.get("interview_id"),
            "note_link_references": list(data.get("note_links", {})),
            "observations": data["observations"],
        }
        lessons = self.active_lessons(data)
        if lessons:
            payload["session_lessons"] = lessons
        return await self.model_decide("workbench_decide", redact(payload), data)

    async def execute(self, state):
        data, decision = deepcopy(state["data"]), state["decision"]
        action, args = decision["action"], decision["arguments"]
        data["steps"] += 1
        blocked = await self.precheck_write(data, action, args)
        if blocked is not None:
            data["observations"].append({"tool": action, "blocked_by": "write_precheck", "reason": redact(blocked["reason"])})
            self.emit(data, "write_precheck_blocked", f"写前自审拦截了 {action}：{redact(blocked['reason'])}",
                      tool=action, problem=blocked["problem"])
            if self.session_lessons_enabled and blocked.get("lesson"):
                record_lesson(data, source="write_precheck", action=action, problem=blocked["problem"], lesson=blocked["lesson"])
            delivered = delivered_draft(data)
            message = (delivered["notice"] + "\n\n" if delivered else "") + blocked["ask_message"]
            return self.finish(data, message, "waiting_input")
        self.emit(data, "tool_started", "正在执行 " + action, tool=action)
        self.put(data)
        result = await self.tool(data, action, args)
        self.live_text.pop(data["id"], None)
        data["observations"].append({"tool": action, "result": redact(result)})
        self.emit(data, "tool_completed", "已完成 " + action, tool=action)
        if data.get("pending"):
            delivered = delivered_draft(data)
            if delivered:
                data["messages"].append({"role": "assistant", "text": redact(delivered["notice"])})
            data["status"] = "waiting_approval"
            self.emit(data, "waiting_approval", "请核对具体内容后确认")
            self.put(data)
            return {"data": data, "route": "approval"}
        if result.get("needs_input"):
            if (result.get("recoverable") is True and self.tool_reflections > 0
                    and data.get("reflections", 0) < self.tool_reflections and data["steps"] < 12):
                reflection = await self.reflect_tool_failure(data, action, args, result)
                if reflection is not None:
                    data["reflections"] = data.get("reflections", 0) + 1
                    self.emit(data, "tool_reflected", f"已复盘 {action}：{redact(reflection['diagnosis'])}",
                              tool=action, verdict=reflection["verdict"])
                    if self.session_lessons_enabled and reflection.get("lesson"):
                        record_lesson(data, source="tool_reflection", action=action,
                                      problem=result.get("failure_kind", "tool_error"), lesson=reflection["lesson"])
                    if reflection["verdict"] in {"retry_adjusted", "switch_strategy"}:
                        data["observations"].append({
                            "tool": "_reflection",
                            "after_tool": action,
                            "failed_arguments": redact(args),
                            "verdict": reflection["verdict"],
                            "diagnosis": redact(reflection["diagnosis"]),
                            "next_guidance": redact(reflection["next_guidance"]),
                        })
                        self.put(data)
                        return {"data": data, "route": "decide"}
                    delivered = delivered_draft(data)
                    ask_text = reflection["user_question"].strip() or result["needs_input"]
                    message = (delivered["notice"] + "\n\n" if delivered else "") + ask_text
                    return self.finish(data, message, "waiting_input")
            delivered = delivered_draft(data)
            message = (delivered["notice"] + "\n\n" if delivered else "") + result["needs_input"]
            return self.finish(data, message, "waiting_input")
        if action in {"draft_application", "revise_application"} and result.get("artifacts") and not args.get("continue_after_draft"):
            return self.finish(data, result["notice"])
        self.put(data)
        return {"data": data, "route": "decide"}

    def pending(self, data, kind, preview, payload):
        data["pending"] = {"id": "approval_" + uuid.uuid4().hex, "kind": kind,
                           "binding": self.binding(data), "preview": preview, "payload": payload}

    async def approval_gate(self, state):
        # This node has no side effects before interrupt; resume executes it again.
        decision = interrupt({"type": "workbench_approval", "approval": state["data"]["pending"]})
        return {"approval": decision}

    async def commit(self, state):
        data = self.get(state["data"]["id"])
        pending, approval = data["pending"], state["approval"]
        if pending is None or pending["id"] != approval["approval_id"] or pending["binding"] != self.binding(data):
            raise ConflictError("Stale commit")
        if not approval["approved"]:
            data["approvals"][pending["id"]] = "rejected"
            data["pending"] = None
            if data.get("material_run", {}).get("run_id") == data["run_id"]:
                self.material_progress(data, "rejected", "本次预览未保存，仍可查看；可修改原文后重新整理。")
            return self.finish(data, "已拒绝本次提交，现有资料和正式版本未修改。")
        if self.mode != "user" or self.career is None:
            raise ValueError("Demo cannot commit personal data")
        data["status"] = "committing"
        if data.get("material_run", {}).get("run_id") == data["run_id"]:
            self.material_progress(data, "saving", "正在保存你确认的内容。")
        self.emit(data, "committing", "正在提交已确认的内容")
        self.put(data)
        if pending["kind"] == "save_resume":
            artifact = next(a for a in data["artifacts"] if a["id"] == pending["payload"]["artifact_id"])
            if artifact["binding"] != self.binding(data):
                raise ConflictError("Draft source changed")
            base = self.career.draft({"material_id": data["material_id"], "profile": data["source"]["private_profile"]})
            draft = {**base, "markdown": artifact["text"], "job_snapshot": artifact["job_snapshot"],
                     "markdown_sha256": fingerprint(artifact["text"]), "workbench_artifact_id": artifact["id"],
                     "generation": artifact["generation"], "source_map": artifact["source_map"], "semantic_review": artifact["review"]}
            draft["markdown_sha256"] = hashlib.sha256(draft["markdown"].encode()).hexdigest()
            draft["draft_id"] = digest({k: v for k, v in draft.items() if k != "draft_id"}, "draft_")
            self.career.records.put("draft", draft["draft_id"], draft)
            version = self.career.save_version(draft["draft_id"], True)
            data["saved_versions"].append({"resume_version_id": version["resume_version_id"], "artifact_id": artifact["id"]})
            message = "简历正式版本已保存：" + version["resume_version_id"]
        elif pending["kind"] == "confirm_material":
            project = self.career.records.get("project", pending["payload"]["project_id"])
            if fingerprint(project) != pending["payload"]["project_hash"]:
                raise ConflictError("Project statements changed")
            selected = approval["claim_ids"] if approval.get("claim_ids") is not None else pending["payload"]["claim_ids"]
            if not selected or not set(selected).issubset(pending["payload"]["claim_ids"]):
                raise ValueError("Unknown claims")
            result = self.career.confirm(pending["payload"]["project_id"], {"claim_ids": selected, "confirmed": True})
            data["material_id"] = result["material_id"]
            message = "这些经历已确认并保存，可以用来生成简历和招呼语。"
        elif pending["kind"] == "save_profile":
            profile = {**pending["payload"]["profile"], "truth_confirmed": True}
            async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
                response = await client.post("http://127.0.0.1:" + os.getenv("OFFERPILOT_WORKBENCH_PORT", "8766") + "/api/workbench-agent/internal/profile",
                    headers={"Authorization": "Bearer " + self.token},
                    json={"mode": self.mode, "operation_id": pending["id"],
                          "expected": fingerprint(data["source"]["private_profile"]), "profile": profile})
                if response.status_code != 200:
                    raise ConflictError("Profile changed or could not be saved")
                saved = response.json()["profile"]
            data["source"]["private_profile"] = saved
            data["source"]["profile"] = redact(saved)
            message = "确认后的个人资料已保存，可继续选择项目材料。"
        else:
            raise ValueError("Unknown commit type")
        data["approvals"][pending["id"]] = "approved"
        data["pending"] = None
        if data.get("material_run", {}).get("run_id") == data["run_id"]:
            self.material_progress(data, "confirmed", message, material_id=data.get("material_id"))
        return self.finish(data, message)

    async def tool(self, data, action, args):
        source = data["source"]
        if action == "open_workspace_tool":
            ui = {"id": "ui_" + uuid.uuid4().hex, "run_id": data.get("run_id"), "capability": args["capability"]}
            data.setdefault("ui_actions", []).append(ui)
            label = dict((r[0], r[1]) for r in CAPABILITIES).get(args["capability"], "对应操作区")
            return {"needs_input": f"已在工作区为你打开「{label}」，完成操作后可直接在对话里告诉我继续下一步。", "ui_action": ui}
        if action in BUSINESS_TOOLS:
            if action in {"collect_note", "subscribe_note"}:
                link = data.get("note_links", {}).get(args["url"])
                if not link:
                    return {"needs_input": "请粘贴你要收藏或订阅的单条小红书笔记链接。"}
                args = {**args, "url": link}
            signature = fingerprint({"action": action, "args": args})
            if signature in data.setdefault("business_calls", {}):
                return data["business_calls"][signature]
            operation_id = "wb_" + fingerprint({"conversation": data["id"], "run": data["run_id"], "signature": signature})
            if BUSINESS_TOOLS[action][2] == "write":
                data["status"] = "committing"
                self.emit(data, "committing", "正在提交业务操作，请等待真实结果")
                self.put(data)
            port = int(os.getenv("OFFERPILOT_WORKBENCH_PORT", "8766"))
            async with httpx.AsyncClient(trust_env=False, timeout=150) as client:
                response = await client.post(f"http://127.0.0.1:{port}/api/workbench/internal/business",
                    headers={"Authorization": "Bearer " + self.token},
                    json={"mode": self.mode, "tool": action, "arguments": args, "operation_id": operation_id})
            if response.status_code != 200:
                try:
                    error_msg = response.json().get("error", "业务未完成，请在工作区查看状态后继续。")
                except Exception:
                    error_msg = "业务未完成，请在工作区查看状态后继续。"
                return {
                    "needs_input": error_msg,
                    "tool_error": True,
                    "failure_kind": "business_http_error",
                    "http_status": response.status_code,
                    "recoverable": response.status_code not in {401, 403},
                }
            value = response.json()
            result = value["result"]
            data["source"] = value["source"]
            if result.get("ui_action"):
                data.setdefault("ui_actions", []).append({"id": "ui_" + uuid.uuid4().hex, "run_id": data.get("run_id"), **result["ui_action"]})
            else:
                data.setdefault("business_results", []).append({"id": operation_id, "tool": action,
                    "title": BUSINESS_TOOLS[action][0], "result": result, "created_at": now()})
                data["business_results"] = data["business_results"][-40:]
            data["business_calls"][signature] = result
            return result
        if action == "attachment":
            attachment = data.pop("attachment")
            if self.mode != "user" or self.career is None:
                return {"needs_input": "演示模式不接收真实材料，请切换到我的 user。"}
            if attachment["kind"] == "profile":
                from .resume_profile import extract_profile
                self.material_progress(data, "preparing", "正在从简历提取个人资料，完成后请核对。")
                result = await extract_profile(self.agent, redact(attachment["text"]))
                profile = {**source["private_profile"], **result["profile"],
                           "basic": {**source["private_profile"].get("basic", {}),
                                     **({"name": attachment["name"]} if attachment["name"] else {})}}
                self.pending(data, "save_profile", profile, {"profile": profile})
                self.material_progress(data, "waiting_approval", "资料提取成功，请核对后保存。")
                return {"proposal": "profile", "warnings": result["warnings"]}
            if not attachment["name"] or not attachment["role"]:
                return {"needs_input": "请填写经历名称和目标岗位，再提交经历材料。"}
            self.material_progress(data, "preparing", "正在生成项目背景、岗位匹配方向和核心贡献。")
            async def validating():
                self.material_progress(data, "validating", "模型已返回，正在校验原文引用、数字和职责表述。")
            before = set(self.career.tasks)
            project = await self.career.prepare_experience({"kind": "project", "name": attachment["name"],
                "role": attachment["role"], "context": "用户自主补充的经历材料", "contribution": redact(attachment["text"])[:4000],
                "source_text": redact(attachment["text"]), "confirmed": True, "model_consent": True},
                on_text=self.text_callback(data, "prepare_experience"), on_validating=validating)
            await asyncio.gather(*(set(self.career.tasks) - before))
            project = self.career.records.get("project", project["project_id"])
            if project["status"] != "ready":
                raise ModelError(project.get("error_code", "experience_preparation_failed"))
            if attachment.get("material_id"):
                project.update(source_material_id=attachment["material_id"],
                               source_material_sha256=attachment["source_material_sha256"])
                self.career.records.put("project", project["project_id"], project, replace=True)
            ids = [c["claim_id"] for c in project["claims"]]
            preview = {k: deepcopy(project.get(k, "")) for k in ("summary", "project_overview", "positioning", "claims")}
            preview.update(name=attachment["name"], role=attachment["role"], evidence=deepcopy(project["evidence"]))
            self.pending(data, "confirm_material", preview,
                         {"project_id": project["project_id"], "claim_ids": ids, "project_hash": fingerprint(project)})
            self.material_progress(data, "waiting_approval", f"整理成功，生成 {len(ids)} 条核心贡献；请逐条核对后保存。",
                                   project_id=project["project_id"], preview=preview)
            return {"proposal": "material"}
        if action == "workspace_summary":
            return {"jobs": source.get("job_count", 0), "coverage": source.get("coverage"),
                    "materials": len(self.materials()), "profile_confirmed": source.get("profile", {}).get("truth_confirmed", False),
                    "hr_records": len(source.get("mails", [])), "interview_records": len(source.get("interviews", []))}
        if action == "professional_profile":
            return source.get("profile", {})
        if action == "materials":
            return {"items": self.materials(public=True)}
        if action == "resume_versions":
            return {"items": [{k: r.get(k) for k in ("resume_version_id", "job_snapshot", "created_at")}
                              for r in self.records.list("resume")]}
        if action in {"hr_records", "interview_records", "task_status"}:
            key = {"hr_records": "mails", "interview_records": "interviews", "task_status": "tasks"}[action]
            return {"items": source.get(key, [])}
        if action == "job_detail":
            job = next((j for j in source.get("jobs", []) if j["id"] == args["job_id"]), None)
            if job is None:
                raise ValueError("Unknown job")
            return job
        if action in {"search_jobs", "recommend_jobs"}:
            query, city = args.get("query", "").lower(), args.get("city", "")
            jobs = [j for j in source.get("jobs", []) if (not query or query in json.dumps(j, ensure_ascii=False).lower())
                    and (not city or city in str(j.get("city", "")))]
            if not jobs:
                return {
                    "needs_input": "已有岗位中未找到符合条件的结果。可调整条件，或前往求职主线录入/采集岗位。",
                    "tool_error": True,
                    "failure_kind": "empty_search" if action == "search_jobs" else "empty_recommend",
                    "recoverable": True,
                }
            candidates = jobs[:30]
            if action == "search_jobs":
                return {"items": candidates[:args.get("limit", 3)], "matched": len(jobs)}
            candidates = [j for j in candidates if not j.get("risk", {}).get("blocks_queue")]
            if not candidates:
                return {
                    "needs_input": "符合条件的候选岗位均被现有风险规则拦截，请核实或选择其他岗位。",
                    "tool_error": True,
                    "failure_kind": "risk_filtered_recommend",
                    "recoverable": True,
                }
            result = Recommendations.model_validate(await self.model_decide("workbench_recommend", redact({
                "candidates": candidates, "profile": source.get("profile"), "limit": args.get("limit", 3)}), data)).model_dump()
            by_id = {j["id"]: j for j in candidates}
            if len({r["job_id"] for r in result["items"]}) != len(result["items"]) or any(r["job_id"] not in by_id for r in result["items"]):
                raise ValueError("Unknown recommendation reference")
            data["recommendations"] = [{**r, "job": by_id[r["job_id"]]} for r in result["items"][:args.get("limit", 3)]]
            return {"items": data["recommendations"], "coverage": source.get("coverage"), "matched": len(jobs), "reviewed_candidates": len(candidates)}
        if action in {"draft_application", "revise_application"}:
            return await self.draft(data, args)
        if action == "request_save":
            artifact = next((a for a in data["artifacts"] if a["id"] == args["artifact_id"] and a["kind"] == "resume"), None)
            latest = next((a for a in reversed(data["artifacts"]) if a["kind"] == "resume"), None)
            if artifact is None or artifact != latest or artifact["binding"] != self.binding(data):
                raise ValueError("Only the current source-bound revision may be saved")
            if self.mode != "user":
                return {"needs_input": "演示草稿不能保存为个人简历版本。"}
            basic = (source.get("private_profile") or {}).get("basic") or {}
            if not (basic.get("name") or "").strip():
                return {"needs_input": "草稿已保留。保存正式简历版本前，请在个人资料中补充姓名，再重新生成并核对署名版本。"}
            self.pending(data, "save_resume", {"artifact_id": artifact["id"], "revision": artifact["revision"], "text": artifact["text"]},
                         {"artifact_id": artifact["id"]})
            return {"proposal": "save_resume"}
        raise ValueError("Tool is not allowed")

    async def draft_review_reason(self, review_input):
        # An invalid review cannot authorize delivery. Locate the uncertain text for the user.
        try:
            detail = DraftReviewReason.model_validate(await self.agent.decide("workbench_review_reason", review_input))
        except (ModelError, ValidationError):
            detail = None
        if detail and detail.excerpt.strip() and readable_reason(detail.reason):
            excerpt = detail.excerpt.strip()
            draft = review_input["draft"]
            sections = [(f"简历要点第 {i} 条", b["text"]) for i, b in enumerate(draft["bullets"], 1)]
            for section, text in [*sections, ("招呼语", draft["greeting"])]:
                if excerpt in text:
                    return draft_issue(section, "unverified_excerpt",
                                       f"{section}中的「{excerpt}」未能取得有效的事实核对结论，请对照原始经历核实。",
                                       excerpt=excerpt, detail=detail.reason.strip())
        # 核对器没有给出可定位的意见：没有可执行的改稿依据，不做盲目重写。
        return draft_issue("", "unlocated", "核对器没有给出可核实的具体原因。请对照已确认的经历，核实简历要点和招呼语中的表述后重试。",
                           revisable=False)

    async def check_draft(self, review_input, sections):
        """语义事实核对；通过返回 None，否则返回结构化问题（供改稿闭环与用户提示共用）。"""
        facts = {c["claim_id"]: c["text"] for c in review_input["confirmed_claims"]}
        evidence = {}
        for ref, fact in facts.items():
            for span in re.findall(r"[^。！？\n]+[。！？]?", fact):
                if span.strip():
                    evidence[f"E{len(evidence) + 1}"] = {"claim_id": ref, "text": span.strip()}
        review_input = {**review_input, "evidence": evidence}
        for _ in range(2):
            try:
                review = DraftReview.model_validate(await self.agent.decide("workbench_review", review_input))
            except ModelError:
                return draft_issue("", "review_unavailable", "核对服务未能返回有效结论。请稍后重试事实核对。", revisable=False)
            except ValidationError:
                continue
            if len(review.bullets) != len(sections) - 1:
                continue
            verified = 0
            for (section, text, refs), check in zip(sections, [*review.bullets, review.greeting]):
                if check.verdict == "supported":
                    if all(key in evidence for key in check.evidence_ids):
                        verified += {evidence[key]["claim_id"] for key in check.evidence_ids} == set(refs)
                    continue
                quote = check.excerpt.strip()
                if re.search(r"[^\W_]", quote) and quote in text:
                    if check.verdict == "job_mismatch":
                        return draft_issue(section, "job_mismatch", f"{section}中的「{quote}」与所选岗位资料不符，请核对岗位原文。",
                                           excerpt=quote)
                    support = "；".join(facts[ref] for ref in refs)
                    gap = {"job_only": "岗位要求无法证明这段个人经历", "unsupported": "缺少所引经历的支持",
                           "uncertain": "无法由所引经历确认"}[check.verdict]
                    return draft_issue(section, check.verdict, f"{section}中的「{quote}」{gap}。所引经历为「{support}」。",
                                       excerpt=quote, claim_ids=list(refs))
            if verified == len(sections):
                return None
        return await self.draft_review_reason(review_input)

    async def verify_draft(self, value, by_id, job, claims):
        """确定性闸门 + 场景核验 + 语义核对；返回第一个问题或 None。"""
        sections = [(f"简历要点第 {i} 条", b["text"], b["claim_ids"]) for i, b in enumerate(value["bullets"], 1)]
        sections.append(("招呼语", value["greeting"], value["greeting_claim_ids"]))
        job_context = "\n".join(filter(None, [job.get("title"), job.get("raw_text")]))
        numbers = lambda s: set(re.findall(r"\d+(?:[.,]\d+)*(?:\s*(?:%|％|倍|万|亿))?", s))
        for section, text, refs in sections:
            if not refs or not set(refs).issubset(by_id):
                return draft_issue(section, "unknown_claim", f"{section}引用的经历在本次已确认材料中找不到。请核对该条经历的来源。")
            support = "\n".join(by_id[ref]["text"] for ref in refs)
            extra_numbers = numbers(text) - numbers(support)
            if extra_numbers:
                return draft_issue(section, "unsupported_number", f"{section}包含已引用经历未能佐证的数字。请核对原始数据或去掉该数字。",
                                   excerpt="、".join(sorted(extra_numbers)), claim_ids=list(refs))
            if redact(text) != text:
                return draft_issue(section, "contact_info", f"{section}包含联系方式或敏感信息。请移除后再生成。")
            inflated = [word for word in ("主导", "独立", "牵头") if word in text and word not in support]
            if inflated:
                return draft_issue(section, "role_inflation", f"{section}对个人职责的描述超出了已引用的经历。请核对实际分工。",
                                   excerpt="、".join(inflated), claim_ids=list(refs))
            misplaced = job_scenario_in_experience(text, support, job_context)
            if misplaced:
                cited_facts = [by_id[ref]["text"] for ref in refs]
                try:
                    evidence = ProjectScenarioEvidence.model_validate(await self.agent.decide("workbench_project_scenario",
                        redact({"scenario": misplaced, "cited_facts": cited_facts}))).quote.strip()
                except (ValidationError, ModelError):
                    return draft_issue(section, "scenario_check_unavailable",
                                       f"未能完成{section}中「{misplaced}」的项目来源核对，请稍后重试。", revisable=False)
                if not re.search(r"[^\W_]", evidence) or not any(evidence in fact for fact in cited_facts):
                    return draft_issue(section, "job_scenario",
                                       f"{section}中的「{misplaced}」把岗位场景写成了个人实践。请使用所引项目经历能够证明的场景。",
                                       excerpt=misplaced, claim_ids=list(refs))
        review_input = redact({"confirmed_claims": claims, "job": job, "draft": value})
        return await self.check_draft(review_input, sections)

    async def draft(self, data, args):
        job, material = self.selected(data)
        profile = data["source"].get("private_profile", {})
        if not job:
            return {"needs_input": "请先选择一个目标岗位。"}
        if not material:
            return {"needs_input": "请选择已确认材料，或在当前对话上传/粘贴经历并确认。"}
        if not profile.get("truth_confirmed"):
            return {"needs_input": "请先确认个人资料的真实性，再生成申请草稿。"}
        previous = next((a for a in reversed(data["artifacts"]) if a["kind"] == "resume"), None)
        previous_greeting = next((a for a in reversed(data["artifacts"]) if a["kind"] == "greeting"), None)
        claims = [{k: c[k] for k in ("claim_id", "text")} for c in material["claims"]]
        by_id = {c["claim_id"]: c for c in claims}
        # 保持与改稿轮次完全一致的稳定前缀（job / confirmed_claims / profile / previous_bullets / session_lessons），便于复用 KV-Cache
        base_request = {"job": job, "confirmed_claims": claims, "instruction": args.get("instruction", ""),
                        "profile": data["source"].get("profile"), "previous_bullets": previous.get("bullets") if previous else None}
        lessons = self.active_lessons(data)
        if lessons:
            base_request["session_lessons"] = lessons

        def persist_draft_lessons(records):
            if not self.session_lessons_enabled:
                return
            for item in records:
                summary = draft_lesson_summary(item["issue"])
                if summary:
                    record_lesson(data, source="draft_review", action="draft_application",
                                  problem=item["issue"]["problem"], lesson=summary)

        def rejected(issue, revisions):
            persist_draft_lessons(trace)
            data["draft_check_binding"] = self.binding(data)
            state = "已保留上一版草稿。" if previous else "本次未生成草稿。"
            note = f"已按核对意见自动修改 {revisions} 次仍未通过，" if revisions else ""
            return {"needs_input": "事实核对未通过。" + note + state + "\n" + issue["message"]}

        feedback, trace, value = [], [], None
        for round_index in range(self.draft_revisions + 1):
            request = dict(base_request)
            if round_index:
                request.update(rejected_draft={"bullets": value["bullets"], "greeting": value["greeting"],
                                               "greeting_claim_ids": value["greeting_claim_ids"]},
                               revision_feedback=list(feedback), revision_round=round_index)
            value = ApplicationDraft.model_validate(await self.model_decide("workbench_draft", redact(request), data)).model_dump()
            if value["new_facts"]:
                if round_index == 0:
                    return {"needs_input": "以下内容需要补充原始材料并确认，当前草稿未修改：" + "；".join(value["new_facts"])}
                # 改稿只能收紧表述；改稿时冒出新事实视为改稿失败，沿用上一轮核对结论。
                return rejected(trace[-1]["issue"], round_index)
            issue = await self.verify_draft(value, by_id, job, claims)
            if issue is None:
                break
            trace.append({"round": round_index, "issue": issue})
            if not issue["revisable"] or round_index >= self.draft_revisions:
                return rejected(issue, round_index)
            feedback.append(revision_guidance(issue))
            label = issue["section"] or "草稿"
            self.emit(data, "draft_revising", f"事实核对发现{label}存在问题，正在按核对意见自动修改（第 {round_index + 1} 次）",
                      section=issue["section"], problem=issue["problem"])
            self.put(data)
        persist_draft_lessons(trace)
        if self.career is None:
            raise ValueError("Personal draft service is unavailable")
        base = self.career.draft({"material_id": material["material_id"], "profile": profile}, allow_unnamed=True)
        original_lines = {"- " + (c.get("pillar", "") + "：" if material.get("project_name") and c.get("pillar") else "") + c["text"] for c in material["claims"]}
        lines, inserted = [], False
        for line in base["markdown"].splitlines():
            if line in original_lines:
                if not inserted:
                    lines.extend("- " + b["text"] for b in value["bullets"])
                    inserted = True
            else:
                lines.append(line)
        if not inserted:
            raise ValueError("Source draft structure changed")
        markdown = "\n".join(lines).strip() + "\n"
        revision = 1 + sum(a["kind"] == "resume" for a in data["artifacts"])
        review = {"supported": True, "issues": [], "scope": "model_semantic_check_pending_human_review",
                  "self_revisions": len(trace),
                  "revision_trace": [{"round": t["round"], "section": t["issue"]["section"], "problem": t["issue"]["problem"]}
                                     for t in trace]}
        shared = {"revision": revision, "binding": self.binding(data), "job_snapshot": {**deepcopy(job), "role": job.get("title", ""), "jd": job.get("raw_text", "")},
                  "material_id": material["material_id"], "generation": deepcopy(self.agent.generation),
                  "review": review, "created_at": now()}
        data["artifacts"].extend([
            {**shared, "id": "artifact_" + uuid.uuid4().hex, "kind": "resume", "text": markdown,
             "bullets": value["bullets"], "source_map": value["bullets"],
             "diff": "\n".join(difflib.unified_diff((previous["text"] if previous else base["markdown"]).splitlines(), markdown.splitlines(), fromfile="修改前", tofile="当前草稿", lineterm=""))},
            {**shared, "id": "artifact_" + uuid.uuid4().hex, "kind": "greeting", "text": value["greeting"],
             "source_map": value["greeting_claim_ids"], "delivery_status": "not_synced_not_sent",
             "diff": "\n".join(difflib.unified_diff((previous_greeting["text"] if previous_greeting else "").splitlines(),
                 value["greeting"].splitlines(), fromfile="修改前", tofile="当前草稿", lineterm=""))}])
        resume, greeting = data["artifacts"][-2:]
        points = "\n".join("- " + bullet["text"] for bullet in resume["bullets"])
        revised = f"已按事实核对意见自动修改 {len(trace)} 次，修改后重新核对通过。\n" if trace else ""
        notice = f"简历要点\n{points}\n\n招呼语\n{greeting['text']}\n\n{revised}草稿已生成，待你核对。"
        return {"artifacts": [{"id": a["id"], "kind": a["kind"], "revision": revision} for a in (resume, greeting)],
                "notice": notice}
