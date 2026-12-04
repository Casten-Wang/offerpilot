"""First-turn routing. Only the current instruction and verified selections enter local matching."""
from dataclasses import asdict, dataclass
import logging
import re

from .workbench_catalog import BUSINESS_TOOLS


logger = logging.getLogger("offerpilot.intent")
# The workbench's JD composer uses “请帮我录入这个目标岗位 JD：\n正文”.
_DOCUMENT = re.compile(r"(?:(?:岗位|职位)(?:描述|职责|说明|要求)|任职要求|JD|简历(?:正文)?|邮件(?:正文)?|逐字稿|资料正文|面经正文)\s*[:：]", re.I)
_JD_SUMMARY = re.compile(
    r"(?:麻烦|请|帮我|给我|我想)*(?:简单|简要)?(?:分析|解读|概括|总结|梳理)(?:一下|下)?\s*"
    r"(?:以下|下面)?(?:的)?(?:这(?:一)?(?:份|段|个)?)?\s*(?:短\s*)?(?:JD|(?:岗位|职位)(?:说明|描述|职责|要求)|任职要求)[。！! ]*", re.I
)


def split_message(text, reference_material=None):
    """Separate explicitly introduced source material, retaining the user's request."""
    if reference_material is not None:
        return text.strip(), reference_material.strip()
    match = _DOCUMENT.search(text)
    if match:
        prefix = text[:match.start()].strip()
        if prefix and text[:match.start()].rstrip(" \t").endswith("\n"):
            return prefix, text[match.start():].strip()
        instruction = text[:match.end() - 1].strip() if prefix else ""
        return instruction, text[match.end():].strip()
    return text.strip(), ""


@dataclass(frozen=True)
class RoutingContext:
    instruction: str
    job_id: str | None
    material_id: str | None
    has_document: bool
    previous_status: str = "idle"
    resume_version_id: str | None = None
    interview_id: str | None = None

    def model_fields(self):
        return asdict(self)

    def requests_jd_summary(self):
        return self.has_document and bool(_JD_SUMMARY.fullmatch(self.instruction))

    def permits_document_action(self, action):
        # A request to read supplied material cannot acquire write authority from its body.
        if not (self.has_document or self.job_id or self.material_id) or not re.match(
            r"^(?:麻烦|帮我|请|我想|先|只想|只)*(?:看(?:看|一下|下|这)|阅读|解读|分析|总结|概括|解释|翻译)", self.instruction
        ):
            return True
        # A second clause may explicitly request a catalog action. A conjunction alone grants nothing.
        followup = re.search(r"(?:然后|并且|并帮我|再帮我|同时帮我)[，,\s]*(?:请|再|帮我|把这个|这个)*(.+)", self.instruction)
        if followup and action in BUSINESS_TOOLS and followup[1].startswith(BUSINESS_TOOLS[action][0]):
            return True
        return action in {"ask", "reply", "open_workspace_tool", "recommend_jobs", "materials", "professional_profile", "job_detail", "search_jobs",
                          "workspace_summary", "resume_versions", "task_status", "interview_records", "hr_records"} or (
            action in BUSINESS_TOOLS and BUSINESS_TOOLS[action][2] == "read"
        )


_PAGES = {
    "岗位池": "jobs", "岗位采集": "collect", "平台采集": "collect", "个人资料": "profile",
    "信息推送预览": "push", "信息推送的预览": "push", "设置": "settings", "任务统计": "overview",
}
_OPEN_PAGE = re.compile(
    r"(?:我(?:想|要)?|请|麻烦|帮我)*(?:先|只)?(?:打开|查看|看一下|看看)"
    r"(?P<page>" + "|".join(map(re.escape, _PAGES)) + r")(?:页面|界面|页)?"
    r"(?:[，,](?:我想|我)?(?:先)?填表)?"
    r"(?:[，,](?:先别|不要|暂不)(?:开始采集|执行|生成预览内容))?[。！!]?"
)
_READ_COMMANDS = {
    "查看采集状态": "collection_status", "列出简历版本": "resume_versions",
    "查看面经订阅列表": "note_subscriptions", "列出已确认材料": "materials",
}


def collection_keywords(instruction, keywords):
    """Restore an explicit internship target if the planner dropped its employment type."""
    if "实习" in keywords or "实习" not in instruction:
        return keywords
    clauses = re.split(r"[，,。；;！？!?\n]", instruction)
    requests_internship = any(
        re.search(r"(?:采集|抓取|搜集|收集).*实习(?:生)?(?:的?(?:岗位|职位|机会|岗))?\s*$", clause)
        and not re.search(r"[不别非]|排除|除了|全职|兼职|经历|经验|或", clause)
        for clause in clauses
    )
    if not requests_internship or re.search(r"(?:改为|改成|换成|(?:不要|排除|不考虑)\s*实习)", instruction):
        return keywords
    candidate = keywords.rstrip() + " 实习"
    maximum = BUSINESS_TOOLS["collect_jobs"][3]["keywords"][2]
    return candidate if len(candidate) <= maximum else keywords


def rule_decision(context):
    text = context.instruction
    if context.has_document:
        if not text:
            return {"action": "ask", "message": "你想如何处理这份资料？", "arguments": {}}
        return None
    page = _OPEN_PAGE.fullmatch(text)
    if page:
        return {"action": "open_workspace_tool", "arguments": {"capability": _PAGES[page["page"]]}}
    command = text.rstrip("。！!")
    if command in _READ_COMMANDS:
        return {"action": _READ_COMMANDS[command], "arguments": {}}
    if command in {"查看当前岗位详情", "查看已选岗位详情"} and context.job_id:
        return {"action": "job_detail", "arguments": {"job_id": context.job_id}}
    return None


# Short intent descriptions and synonyms. Scores rank hypotheses; they are not probabilities.
_EXAMPLES = {
    "search_jobs": ("搜索已有岗位", "岗位池里查找职位", "有没有实习机会"),
    "recommend_jobs": ("按我的经验匹配岗位", "根据技能推荐职位"),
    "collect_jobs": ("从招聘平台采集岗位", "抓取招聘网站职位"),
    "open_workspace_tool": ("打开操作界面", "先看页面填表", "查看预览界面"),
    "draft_application": ("定制简历和招呼语", "帮我准备申请材料"),
    "start_mock_interview": ("现在开始技术面试", "来一轮模拟面试"),
    "build_worksheet": ("生成一份练习题单", "列出面试问题"),
    "collect_note": ("收藏面经笔记", "保存一篇面试经验"),
    "ask": ("先问我一个问题", "等我回复", "需要我补充什么"),
}


def _bigrams(text):
    text = re.sub(r"\s+", "", text.casefold())
    for source, target in (("职位", "岗位"), ("履历", "简历"), ("找找", "搜索"), ("匹配", "推荐"),
                           ("模拟一轮", "模拟面试"), ("笔试面试经验", "面经")):
        text = text.replace(source, target)
    return {text[i:i + 2] for i in range(len(text) - 1)}


_PROTOTYPES = {key: [_bigrams(text) for text in group] for key, group in _EXAMPLES.items()}


def shadow_candidate(context):
    grams = _bigrams(context.instruction[:512])
    if not grams:
        return None
    ranked = []
    for action, examples in _PROTOTYPES.items():
        score = max(len(grams & sample) / (len(grams) * len(sample)) ** .5 for sample in examples)
        ranked.append((score, action))
    ranked.sort(reverse=True)
    if ranked[0][0] < .16 or ranked[0][0] - ranked[1][0] < .04:
        return None
    action = ranked[0][1]
    if action == "draft_application" and not (context.job_id and context.material_id):
        return "ask"
    return action


def observe_shadow(result, run_id, layer, action):
    """Log the independent prediction once both outcomes are available."""
    if result.cancelled() or result.exception() is not None:
        logger.warning("run=%s layer=%s selected=%s shadow=unavailable", run_id, layer, action)
        return
    candidate = result.result()
    logger.info("run=%s layer=%s selected=%s shadow=%s", run_id, layer, action, candidate or "abstain")
