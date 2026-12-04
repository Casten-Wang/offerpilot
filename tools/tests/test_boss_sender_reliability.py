#!/usr/bin/env python3
"""招呼语发送链路可靠性加固测试（P0 + P1）。

覆盖本次修复的关键故障场景：
1. 建页瞬时失败短重试与 Chrome 断连精确识别（browser_disconnected）；
2. 后台页卡在骨架/加载态自动静默刷新一次；
3. 沟通按钮遮挡避让（吸顶条/非风控浮层/后台未合成帧）与风控弹窗禁关保护；
4. 结构化诊断信息保留（遮挡元素/候选数量不再丢弃）；
5. 聊天页公司简称/长职位截断/URL Token 匹配与新标签页优先；
6. 按钮带 redirectUrl 时主动后台直跳与首次沟通弹窗回退提交；
7. 聊天列表长文本省略号截断核验，杜绝真发成功却误报失败；
8. 无 Vue 2 私有钩子时的标准 DOM 兜底提交与防重复发送二次校验；
9. 工作台允许发送前失败的 error 岗位直接重发，但拦截 unverified/已下架岗位；
10. 智联后台页延迟渲染轮询。

全部使用虚构数据和本地沙箱，不联网、不操作真实浏览器、不触碰 web/data。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
for _path in (str(ROOT / "web"), str(ROOT / "tools"), str(ROOT / "vendor" / "offerpilot" / "src")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
sys.dont_write_bytecode = True

import offerpilot_runtime as runtime  # noqa: E402
from offerpilot.executor import sender, sender_zhilian as zl  # noqa: E402


def _run_node(js_code: str) -> dict:
    if shutil.which("node") is None:
        raise unittest.SkipTest("node is not installed")
    proc = subprocess.run(
        ["node", "-e", js_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    return json.loads(proc.stdout.strip())


class OpenTabAndReloadTests(unittest.TestCase):
    def test_open_job_tab_retries_transient_failure_and_succeeds(self):
        tabs = iter([None, "tab-recovered"])
        with patch.object(sender, "new_tab", side_effect=lambda *a, **k: next(tabs)) as new_tab, patch.object(
            sender, "_sleep_or_stop", return_value=False
        ) as sleep_mock, patch.object(sender, "check_chrome_connection") as health:
            target_id, err = sender._open_job_tab_with_retry("https://www.zhipin.com/job_detail/abc.html", None)
        self.assertEqual(target_id, "tab-recovered")
        self.assertIsNone(err)
        self.assertEqual(new_tab.call_count, 2)
        sleep_mock.assert_called_once()
        health.assert_not_called()

    def test_open_job_tab_distinguishes_browser_disconnected(self):
        with patch.object(sender, "new_tab", return_value=None) as new_tab, patch.object(
            sender, "_sleep_or_stop", return_value=False
        ), patch.object(sender, "check_chrome_connection", return_value={"connected": False}):
            target_id, err = sender._open_job_tab_with_retry("https://www.zhipin.com/job_detail/abc.html", None, retries=1)
        self.assertIsNone(target_id)
        self.assertEqual(err, "browser_disconnected")
        self.assertEqual(new_tab.call_count, 2)

    def test_click_chat_button_reloads_once_when_stuck_loading(self):
        url = "https://www.zhipin.com/job_detail/stuck123.html"
        responses = [{"success": False, "error": "job_page_loading"}] * 8 + [
            {"success": True, "interaction": "dom_click", "x": 100, "y": 200}
        ]
        it = iter(responses)
        with patch.object(sender, "evaluate", side_effect=lambda *a, **k: next(it)), patch.object(
            sender, "navigate", return_value=True
        ) as nav, patch.object(sender, "_sleep_or_stop", return_value=False):
            result = sender._click_chat_button("tab-1", None, attempts=12, job_url=url)
        self.assertTrue(result["success"])
        nav.assert_called_once_with("tab-1", url)

    def test_diagnostic_summary_is_preserved_in_history_detail(self):
        job = {"source_platform": "boss", "url": "https://www.zhipin.com/job_detail/diag1.html"}
        fail_res = {
            "success": False,
            "error": "chat_button_unavailable",
            "diag": {
                "reason": "button_obstructed",
                "candidateCount": 1,
                "blocker": {"tagName": "DIV", "className": "promo-mask", "text": "下载App"},
            },
        }
        with patch.object(sender, "get_page_targets", return_value=[]), patch.object(
            sender, "new_tab", return_value="tab-1"
        ), patch.object(sender, "close_tab"), patch.object(
            sender, "_click_chat_button", return_value=fail_res
        ):
            result, failed_tab = sender._send_greeting_once(job, "虚构招呼语", {"browse_before_greet": False})
        self.assertFalse(result["success"])
        self.assertIsNone(failed_tab)
        self.assertEqual(result["error"], "chat_button_unavailable")
        self.assertIn("button_obstructed", result["history_detail"])
        self.assertIn("div.promo-mask", result["history_detail"])


class BossNavigationAndSubmitFlowTests(unittest.TestCase):
    def test_precheck_aborts_closed_job_before_long_browse_sleep(self):
        job = {"source_platform": "boss", "url": "https://www.zhipin.com/job_detail/closed99.html"}
        with patch.object(sender, "get_page_targets", return_value=[]), patch.object(
            sender, "new_tab", return_value="tab-1"
        ), patch.object(sender, "close_tab") as close_tab, patch.object(
            sender, "_wait_for_job_page_ready", return_value={"ready": False, "error": "job_page_unavailable", "elapsed": 0.5}
        ), patch.object(sender, "_sleep_or_stop") as sleep_mock:
            result, _ = sender._send_greeting_once(job, "虚构招呼语", {"browse_before_greet": True})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "job_page_unavailable")
        sleep_mock.assert_not_called()
        close_tab.assert_called_once_with("tab-1")

    def test_precheck_wrong_target_waits_for_transient_redirect_and_recovers(self):
        url = "https://www.zhipin.com/job_detail/transient123.html"
        states = iter([
            {"ready": False, "error": "job_page_wrong_target", "diag": {"pathname": "/redirecting"}},
            {"ready": False, "error": "job_page_wrong_target", "diag": {"pathname": "/redirecting"}},
            {"ready": True, "diag": {"pathname": "/job_detail/transient123.html"}},
        ])
        with patch.object(sender, "evaluate", side_effect=lambda *a, **k: next(states)), patch.object(
            sender, "_sleep_or_stop", return_value=False
        ) as wait_mock:
            res = sender._wait_for_job_page_ready("tab-1", None, job_url=url, max_attempts=6)
        self.assertTrue(res["ready"])
        self.assertEqual(wait_mock.call_count, 2)

    def test_precheck_confirmed_redirect_exposes_actual_page_diagnostic(self):
        job = {"source_platform": "boss", "url": "https://www.zhipin.com/job_detail/expired123.html"}
        redirect_diag = {
            "host": "www.zhipin.com",
            "pathname": "/web/geek/jobs",
            "title": "BOSS直聘-推荐职位",
            "reason": "redirected_to_listing_or_home",
        }
        with patch.object(sender, "get_page_targets", return_value=[]), patch.object(
            sender, "new_tab", return_value="tab-1"
        ), patch.object(sender, "close_tab"), patch.object(
            sender, "evaluate", return_value={"ready": False, "error": "job_page_wrong_target", "diag": redirect_diag}
        ), patch.object(sender, "_sleep_or_stop", return_value=False):
            result, _ = sender._send_greeting_once(job, "虚构招呼语", {"browse_before_greet": True})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "job_page_wrong_target")
        self.assertIn("重定向到首页/列表页", result["history_detail"])
        self.assertIn("/web/geek/jobs", result["history_detail"])
        self.assertIn("BOSS直聘-推荐职位", result["history_detail"])

    def test_redirect_url_fallback_navigates_in_background_when_click_does_not_jump(self):
        job = {
            "id": "job-1",
            "source_platform": "boss",
            "company": "虚构云图科技有限公司",
            "title": "AI 开发实习生",
            "url": "https://www.zhipin.com/job_detail/redir123.html",
        }
        wait_results = iter([
            {"success": False, "error": "chat_navigation_timeout"},
            {"success": True, "target_id": "tab-1"},
        ])
        with patch.object(sender, "get_page_targets", return_value=[]), patch.object(
            sender, "new_tab", return_value="tab-1"
        ), patch.object(sender, "close_tab") as close_tab, patch.object(
            sender, "_sleep_or_stop", return_value=False
        ), patch.object(
            sender, "_click_chat_button", return_value={
                "success": True,
                "redirectUrl": "/web/geek/chat?id=abc",
                "x": 120,
                "y": 240,
            }
        ), patch.object(
            sender, "_handle_greet_popup", return_value={"success": True, "action": "no_popup"}
        ), patch.object(
            sender, "_wait_for_chat_page", side_effect=lambda *a, **k: next(wait_results)
        ), patch.object(
            sender, "navigate", return_value=True
        ) as nav, patch.object(
            sender, "_message_delivery_state", side_effect=["missing", "delivered", "delivered"]
        ), patch.object(
            sender, "_submit_chat_message_background", return_value={"success": True}
        ), patch.object(sender, "click_at") as click_at:
            result, failed = sender._send_greeting_once(job, "虚构招呼语内容", {"browse_before_greet": False})
        self.assertTrue(result["success"])
        self.assertIsNone(failed)
        nav.assert_called_once_with("tab-1", "https://www.zhipin.com/web/geek/chat?id=abc")
        click_at.assert_not_called()
        close_tab.assert_called_once_with("tab-1")

    def test_startchat_dialog_falls_back_to_direct_submit_when_redirect_missing(self):
        with patch.object(
            sender, "_detect_greet_popup", return_value={"success": True, "popup": True, "kind": "startchat_dialog"}
        ), patch.object(
            sender, "_submit_startchat_greeting", return_value={"success": True, "action": "first_contact_submitted"}
        ) as submit_dialog:
            result = sender._handle_greet_popup("tab-1", "虚构招呼语", {"redirectUrl": ""})
        self.assertTrue(result["success"])
        self.assertEqual(result["action"], "first_contact_submitted")
        submit_dialog.assert_called_once_with("tab-1", "虚构招呼语")

    def test_duplicate_guard_skips_fill_when_message_already_delivered(self):
        job = {
            "id": "job-2",
            "source_platform": "boss",
            "company": "虚构星河科技",
            "title": "后端开发",
            "url": "https://www.zhipin.com/job_detail/dup123.html",
        }
        with patch.object(sender, "get_page_targets", return_value=[]), patch.object(
            sender, "new_tab", return_value="tab-1"
        ), patch.object(sender, "close_tab") as close_tab, patch.object(
            sender, "_sleep_or_stop", return_value=False
        ), patch.object(
            sender, "_click_chat_button", return_value={"success": True}
        ), patch.object(
            sender, "_handle_greet_popup", return_value={"success": True, "action": "no_popup"}
        ), patch.object(
            sender, "_wait_for_chat_page", return_value={"success": True, "target_id": "tab-1"}
        ), patch.object(
            sender, "_message_delivery_state", side_effect=["missing", "delivered"]
        ), patch.object(
            sender, "_submit_chat_message_background", return_value={"success": False, "error": "legacy_submit_unavailable"}
        ), patch.object(sender, "_fill_chat_input") as fill_input:
            result, failed = sender._send_greeting_once(job, "虚构招呼语", {"browse_before_greet": False})
        self.assertTrue(result["success"])
        self.assertIsNone(failed)
        fill_input.assert_not_called()
        close_tab.assert_called_once_with("tab-1")

    def test_wait_for_chat_page_prefers_newly_opened_tab(self):
        checked: list[str] = []
        targets = [
            {"targetId": "old-chat", "url": "https://www.zhipin.com/web/geek/chat?old=1"},
            {"targetId": "new-chat", "url": "https://www.zhipin.com/web/geek/chat?new=1"},
        ]

        def fake_match(tid, _job):
            checked.append(tid)
            return tid == "new-chat"

        with patch.object(sender, "_sleep_or_stop", return_value=False), patch.object(
            sender, "evaluate", return_value="/job_detail/abc.html"
        ), patch.object(sender, "get_page_targets", return_value=targets), patch.object(
            sender, "_chat_target_matches_job", side_effect=fake_match
        ):
            res = sender._wait_for_chat_page(
                "job-tab", None, attempts=1, job={"id": "j1"}, excluded_target_ids={"old-chat"}
            )
        self.assertTrue(res["success"])
        self.assertEqual(res["target_id"], "new-chat")
        self.assertEqual(checked, ["new-chat"])


class EmbeddedJavaScriptSandboxTests(unittest.TestCase):
    def _eval_chat_button_script(self, scenario: str) -> dict:
        expected = json.dumps({"host": "zhipin.com", "path": "/job_detail/sample123.html"})
        script = sender.CHAT_BUTTON_SCRIPT_FOR_TESTS.replace("__EXPECTED_BOSS_JOB__", expected)
        harness = f"""
const scenario = {json.dumps(scenario)};
globalThis.innerWidth = 1280;
globalThis.innerHeight = 800;
let scrolledY = 0;
let clickedBtn = false;
let closedOverlay = false;

const makeEl = (spec) => {{
  const attrs = spec.attrs || {{}};
  const classes = new Set((spec.className || '').split(/\\s+/).filter(Boolean));
  const el = {{
    tagName: spec.tagName || 'DIV',
    id: spec.id || '',
    className: spec.className || '',
    innerText: spec.text || '',
    textContent: spec.text || '',
    disabled: !!spec.disabled,
    parentElement: null,
    children: [],
    classList: {{ contains: (c) => classes.has(c) }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => spec.rect ? spec.rect() : {{ x: 200, y: 300, width: 140, height: 42, top: 300, left: 200, right: 340, bottom: 342 }},
    scrollIntoView: () => {{}},
    matches: (sel) => sel === ':disabled' ? !!spec.disabled : false,
    closest: (sel) => {{
      let cur = el;
      while (cur) {{
        if (cur._closestMatch && sel.split(',').some(s => cur._closestMatch.includes(s.trim()))) return cur;
        cur = cur.parentElement;
      }}
      return null;
    }},
    contains: (other) => {{
      let cur = other;
      while (cur) {{
        if (cur === el) return true;
        cur = cur.parentElement;
      }}
      return false;
    }},
    querySelector: (sel) => (spec.querySelector ? spec.querySelector(sel) : null),
    click: () => {{ if (spec.onClick) spec.onClick(); }},
    _style: spec.style || {{ display: 'block', visibility: 'visible', pointerEvents: 'auto', position: 'static' }},
    _closestMatch: spec.closestMatch || [],
  }};
  return el;
}};

const btn = makeEl({{
  tagName: 'A',
  className: 'btn-startchat',
  text: '立即沟通',
  attrs: {{ 'redirect-url': '/web/geek/chat?id=xyz', 'ka': 'job_detail_chat' }},
  onClick: () => {{ clickedBtn = true; }},
}});

const stickyHeader = makeEl({{
  tagName: 'DIV',
  className: 'header-sticky',
  text: '导航栏',
  style: {{ display: 'block', visibility: 'visible', pointerEvents: 'auto', position: 'fixed' }},
  rect: () => ({{ x: 0, y: 0, width: 1280, height: 80, top: 0, left: 0, right: 1280, bottom: 80 }}),
}});

const closeIcon = makeEl({{
  tagName: 'SPAN',
  className: 'icon-close',
  onClick: () => {{ closedOverlay = true; }},
}});

const promoOverlay = makeEl({{
  tagName: 'DIV',
  className: 'boss-popup__wrapper',
  text: '下载客户端体验更好',
  closestMatch: ['.boss-popup__wrapper'],
  querySelector: () => closeIcon,
}});

const riskOverlay = makeEl({{
  tagName: 'DIV',
  className: 'dialog-wrap',
  text: '请扫码登录继续操作',
  closestMatch: ['.dialog-wrap'],
  querySelector: () => closeIcon,
}});

const tightWrap = makeEl({{
  tagName: 'DIV',
  className: 'btn-startchat-wrap',
  rect: () => ({{ x: 196, y: 296, width: 148, height: 50, top: 296, left: 196, right: 344, bottom: 346 }}),
}});
if (scenario === 'tight_wrap') {{
  btn.parentElement = tightWrap;
}}

globalThis.getComputedStyle = (el) => el._style;
globalThis.window = {{ scrollBy: (_x, y) => {{ scrolledY += y; }} }};
globalThis.location = {{
  href: 'https://www.zhipin.com/job_detail/sample123.html',
  hostname: 'www.zhipin.com',
  pathname: '/job_detail/sample123.html',
}};
globalThis.document = {{
  documentURI: 'https://www.zhipin.com/job_detail/sample123.html',
  readyState: 'complete',
  title: 'AI开发岗位-虚构科技',
  documentElement: {{ tagName: 'HTML' }},
  body: {{ innerText: '岗位职责与任职要求', tagName: 'BODY' }},
  querySelector: (sel) => null,
  querySelectorAll: (sel) => {{
    if (sel.includes('.dialog-wrap') && scenario === 'risk_overlay') return [riskOverlay];
    if (sel.includes('btn-startchat') || sel.includes('redirect-url')) return [btn];
    return [];
  }},
  elementFromPoint: (_x, _y) => {{
    if (scenario === 'sticky_header') return scrolledY < 0 ? btn : stickyHeader;
    if (scenario === 'promo_overlay') return closedOverlay ? btn : promoOverlay;
    if (scenario === 'risk_overlay') return riskOverlay;
    if (scenario === 'bg_null_hit') return null;
    if (scenario === 'tight_wrap') return tightWrap;
    return btn;
  }},
}};

const out = JSON.parse({script});
console.log(JSON.stringify({{ out, clickedBtn, closedOverlay, scrolledY }}));
"""
        return _run_node(harness)

    def test_sticky_header_scroll_offset_mitigation(self):
        res = self._eval_chat_button_script("sticky_header")
        self.assertTrue(res["out"]["success"])
        self.assertTrue(res["clickedBtn"])
        self.assertEqual(res["out"]["mitigation"], "scroll_offset")
        self.assertLess(res["scrolledY"], 0)

    def test_non_risk_promo_overlay_is_dismissed_safely(self):
        res = self._eval_chat_button_script("promo_overlay")
        self.assertTrue(res["out"]["success"])
        self.assertTrue(res["closedOverlay"])
        self.assertTrue(res["clickedBtn"])
        self.assertEqual(res["out"]["mitigation"], "dismiss_overlay")

    def test_risk_or_login_overlay_is_never_dismissed(self):
        res = self._eval_chat_button_script("risk_overlay")
        self.assertFalse(res["out"]["success"])
        self.assertFalse(res["closedOverlay"])
        self.assertFalse(res["clickedBtn"])
        self.assertEqual(res["out"]["error"], "chat_button_unavailable")
        self.assertEqual(res["out"]["diag"]["blocker"]["className"], "dialog-wrap")

    def test_background_unpainted_null_hit_allows_click_when_no_modal(self):
        res = self._eval_chat_button_script("bg_null_hit")
        self.assertTrue(res["out"]["success"])
        self.assertTrue(res["clickedBtn"])
        self.assertEqual(res["out"]["interaction"], "dom_click_bg_bypass")

    def test_tight_wrapper_counts_as_topmost(self):
        res = self._eval_chat_button_script("tight_wrap")
        self.assertTrue(res["out"]["success"])
        self.assertTrue(res["clickedBtn"])

    def test_chat_list_verification_accepts_ellipsis_truncated_greeting_and_rejects_short_noise(self):
        captured: list[str] = []

        def fake_eval(_tid, expr, timeout=5):
            captured.append(expr)
            return json.dumps({"success": True, "matched": True})

        long_greeting = "您好，我具备扎实的全栈与Agent开发经验，熟悉Python和LangGraph工作流编排，非常期待沟通。"
        with patch.object(sender, "new_tab", return_value="tab-chat"), patch.object(
            sender, "wait_for_load", return_value=True
        ), patch.object(sender, "evaluate", side_effect=fake_eval), patch.object(sender, "close_tab"):
            sender._verify_greeting_in_chat_list({"company": "虚构云图科技有限公司"}, long_greeting, None, attempts=1)

        expr = captured[0]

        def run_list_check(actual_company: str, actual_msg: str) -> bool:
            harness = f"""
const row = {{
  innerText: {json.dumps(actual_company + ' ' + actual_msg)},
  querySelector: (sel) => {{
    if (sel === '.name-box') {{
      return {{ querySelectorAll: () => [{{ textContent: '示例HR' }}, {{ textContent: {json.dumps(actual_company)} }}] }};
    }}
    return {{ textContent: {json.dumps(actual_msg)} }};
  }},
}};
globalThis.document = {{ querySelectorAll: () => [row] }};
console.log({expr});
"""
            return bool(_run_node(harness)["matched"])

        # 左侧列表把长招呼语截断带省略号，且公司展示简称 -> 应判定命中
        self.assertTrue(run_list_check("虚构云图", "[未读] 您好，我具备扎实的全栈与Agent开发..."))
        # 无关短消息“你好” -> 绝不能误判命中
        self.assertFalse(run_list_check("虚构云图", "你好"))
        # 其他公司的截断前缀 -> 绝不能误判命中
        self.assertFalse(run_list_check("完全无关公司", "您好，我具备扎实的全栈与Agent开发..."))

    def test_chat_target_matches_company_short_name_and_truncated_title(self):
        captured: list[str] = []

        def fake_eval(_tid, expr):
            captured.append(expr)
            return json.dumps({"success": True, "matches": True})

        job = {
            "id": "j-short",
            "company": "虚构云图网络科技有限公司",
            "title": "28届-Agent开发实习生-上海",
            "url": "https://www.zhipin.com/job_detail/tok987654321.html",
        }
        with patch.object(sender, "evaluate", side_effect=fake_eval):
            sender._chat_target_matches_job("tab-chat", job)

        expr = captured[0]

        def run_match(href: str, root_text: str, root_html: str = "") -> bool:
            harness = f"""
globalThis.location = {{ href: {json.dumps(href)} }};
const conv = {{ innerText: {json.dumps(root_text)}, textContent: {json.dumps(root_text)}, outerHTML: {json.dumps(root_html)} }};
globalThis.document = {{
  querySelector: (sel) => sel === '.chat-conversation' ? conv : null,
  querySelectorAll: () => [{{ innerText: {json.dumps(root_text)}, textContent: {json.dumps(root_text)} }}],
}};
console.log({expr});
"""
            return bool(_run_node(harness)["matches"])

        # 公司简称 + 截断职位名 -> 命中
        self.assertTrue(run_match("https://www.zhipin.com/web/geek/chat", "虚构云图 28届-Agent开发实..."))
        # 仅凭 URL 里的加密 token -> 命中
        self.assertTrue(run_match("https://www.zhipin.com/web/geek/chat?jid=tok987654321", "其他文本"))
        # 完全无关的会话 -> 不命中
        self.assertFalse(run_match("https://www.zhipin.com/web/geek/chat", "另外一家企业 前端开发"))

    def test_submit_chat_message_background_falls_back_to_dom_when_vue_absent(self):
        captured: list[str] = []

        def fake_eval(_tid, expr):
            captured.append(expr)
            return json.dumps({"success": True, "action": "chat_submitted_dom"})

        with patch.object(sender, "evaluate", side_effect=fake_eval):
            sender._submit_chat_message_background("tab-chat", "测试发送")

        expr = captured[0]
        harness = f"""
let clickedSend = false;
const input = {{
  innerText: '',
  parentElement: null,
  focus: () => {{}},
  dispatchEvent: () => {{}},
}};
const sendBtn = {{
  disabled: false,
  classList: {{ contains: () => false }},
  click: () => {{ clickedSend = true; }},
}};
globalThis.InputEvent = class {{ constructor(t, o) {{ this.type = t; this.o = o; }} }};
globalThis.Event = class {{ constructor(t, o) {{ this.type = t; this.o = o; }} }};
globalThis.document = {{
  querySelector: (sel) => sel === '#chat-input' ? input : (sel === '.btn-send' ? sendBtn : null),
}};
const parsed = JSON.parse({expr});
console.log(JSON.stringify({{ parsed, clickedSend, text: input.innerText }}));
"""
        res = _run_node(harness)
        self.assertTrue(res["parsed"]["success"])
        self.assertEqual(res["parsed"]["action"], "chat_submitted_dom")
        self.assertTrue(res["clickedSend"])
        self.assertEqual(res["text"], "测试发送")


class RuntimeRetryGateAndZhilianPollingTests(unittest.TestCase):
    def _mock_runtime(self, job: dict):
        server = MagicMock()
        server.load_config.return_value = {}
        server.job_mutation_lock = nullcontext()
        server.task_runner.start.return_value = {"id": "task-retry", "mode": "deliver", "status": "running"}
        return server

    def test_start_deliver_allows_precontact_error_retry_and_blocks_unverified_error(self):
        retryable_job = {
            "id": "job-retry",
            "source_platform": "boss",
            "status": "error",
            "last_error_code": "chat_button_unavailable",
            "greeting": "虚构招呼语",
            "greeting_selection": "edited",
        }
        server = self._mock_runtime(retryable_job)
        with patch.object(runtime, "load_backend", return_value=server), patch(
            "offerpilot.db.get_active_platform_safety_lock", return_value=None
        ), patch("offerpilot.db.query_jobs", return_value=([retryable_job], 1)):
            result = runtime.start_deliver_task(["job-retry"])
        self.assertEqual(result["requested"], 1)
        server.task_runner.start.assert_called_once()

        for blocked_code in ("send_not_confirmed", "first_contact_delivery_unverified", "job_page_unavailable", ""):
            with self.subTest(error_code=blocked_code):
                blocked_job = {**retryable_job, "id": "job-blocked", "last_error_code": blocked_code}
                server2 = self._mock_runtime(blocked_job)
                with patch.object(runtime, "load_backend", return_value=server2), patch(
                    "offerpilot.db.get_active_platform_safety_lock", return_value=None
                ), patch("offerpilot.db.query_jobs", return_value=([blocked_job], 1)):
                    with self.assertRaisesRegex(ValueError, "核实"):
                        runtime.start_deliver_task(["job-blocked"])
                server2.task_runner.start.assert_not_called()

    def test_get_job_error_details_reads_sanitized_last_error(self):
        server = MagicMock()
        rows = [{"id": "j1", "last_error": "BOSS 打开的页面不一致（实际页面=/web/geek/jobs）\n"}]
        with patch.object(runtime, "load_backend", return_value=server), patch(
            "offerpilot.db.query_jobs", return_value=(rows, 1)
        ):
            details = runtime.get_job_error_details(["j1"])
        self.assertEqual(details, {"j1": "BOSS 打开的页面不一致（实际页面=/web/geek/jobs）"})

    def test_zhilian_sender_polls_until_apply_button_renders(self):
        job = {"id": "zhilian:J9", "source_platform": "zhilian", "url": "https://www.zhaopin.com/jobdetail/J9.htm"}
        calls = {"state": 0}
        modal = "已向对方发送简历和打招呼语\n您好，期待沟通。\n留在此页"

        def fake_eval(_tid, script):
            if script == zl._CLICK_APPLY_JS:
                return json.dumps({"clicked": True})
            if script == zl._CLOSE_MODAL_JS:
                return json.dumps({"closed": True})
            calls["state"] += 1
            if calls["state"] <= 2:
                return json.dumps({"title": "", "text": "", "has_apply": False, "has_continue": False, "modal_text": ""})
            if calls["state"] == 3:
                return json.dumps({"title": "岗位", "text": "详情", "has_apply": True, "has_continue": False, "modal_text": ""})
            return json.dumps({"title": "岗位", "text": "详情", "has_apply": False, "has_continue": True, "modal_text": modal})

        with patch.object(zl, "new_tab", side_effect=[None, "tab-zl"]), patch.object(
            zl, "evaluate", side_effect=fake_eval
        ), patch.object(zl, "close_tab"), patch.object(zl.random, "uniform", return_value=0):
            res, failed = zl.send_zhilian_application(
                job, {}, stop_requested=lambda _: False, sleep_or_stop=lambda _s, _e: False
            )
        self.assertTrue(res["success"])
        self.assertIsNone(failed)
        self.assertGreaterEqual(calls["state"], 4)


if __name__ == "__main__":
    unittest.main()
