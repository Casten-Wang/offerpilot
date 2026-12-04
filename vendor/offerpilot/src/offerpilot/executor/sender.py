"""Sender module - Auto-send greetings with throttle control."""

import random
import re
import time
from offerpilot.employment import internship_rejection
from contextlib import nullcontext
import json
from threading import Event
from urllib.parse import urljoin, urlsplit
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn

from offerpilot.browser import (
    check_chrome_connection,
    new_tab,
    close_tab,
    evaluate,
    click_at,
    get_page_targets,
    navigate,
    press_key,
    type_text,
    wait_for_load,
)
from offerpilot.db import (
    get_db, get_jobs_ready_to_send, update_job_status, update_job_last_error,
    add_history, add_risk_event, set_platform_safety_lock,
)
from offerpilot.collection.capabilities import platform_supports
from offerpilot.collection.platforms.boss import JS_DETECT_COLLECTION_RISK
from offerpilot.throttle import RequestThrottle, ProgressiveBackoff, should_take_day_off
from offerpilot.platform_safety import PlatformAccessGuard, PlatformSafetyStop

console = Console()

CHAT_BUTTON_SELECTOR = (
    'a[redirect-url*="/web/geek/chat"], '
    'a[data-url*="/friend/add"], '
    'a[href*="/web/geek/chat"], '
    'a.btn-startchat, '
    'a[class*="startchat"], '
    'button[class*="startchat"], '
    '[ka="job_detail_chat"], '
    '[ka^="go_chat"], '
    '[ka*="gochat"], '
    '.op-btn-chat, '
    '.btn-startchat-wrap'
)

# 命中任一即视为岗位已关闭/下架/停止招聘/招满。用于岗位详情页失败时推断真实业务状态。
JOB_CLOSED_MARKERS = (
    "访问的页面不存在", "您访问的页面不存在", "Oops!",
    "职位已关闭", "职位已经关闭", "该职位已关闭", "此职位已关闭", "岗位已关闭",
    "该职位已下线", "该职位已下架", "职位已下线", "职位已下架",
    "该职位已暂停招聘", "职位已暂停招聘", "职位暂停招聘", "停止招聘", "已停止招聘",
    "暂停招聘", "招聘已暂停", "该职位已招满", "职位已招满", "已招满",
    "该职位暂不招人", "暂不招人",
)

CHAT_BUTTON_SCRIPT_FOR_TESTS = """
(() => {
    const expected = __EXPECTED_BOSS_JOB__;
    const diagBase = () => ({
        host: String(location.hostname || '').slice(0, 60),
        pathname: String(location.pathname || '').slice(0, 120),
        readyState: String(document.readyState || ''),
        title: String(document.title || '').slice(0, 60),
        viewport: [Number(innerWidth || 0), Number(innerHeight || 0)],
    });
    if (
        String(document.documentURI || '').startsWith('chrome-error:') ||
        document.querySelector('#main-frame-error')
    ) {
        return JSON.stringify({success: false, error: 'job_page_network_error', diag: diagBase()});
    }
    if (!document.body || document.readyState === 'loading' || location.href === 'about:blank') {
        return JSON.stringify({success: false, error: 'job_page_loading', diag: diagBase()});
    }
    const risk = JSON.parse(__BOSS_RISK_CHECK__).risk;
    if (risk) return JSON.stringify({success: false, error: risk, diag: diagBase()});
    const text = document.body.innerText || '';
    const title = document.title || '';
    const closedMarkers = __CLOSED_MARKERS__;
    if (closedMarkers.some(marker => text.includes(marker) || title.includes(marker))) {
        return JSON.stringify({success: false, error: 'job_page_unavailable', diag: diagBase()});
    }
    if (location.hostname.replace(/^www[.]/, '') !== expected.host ||
        location.pathname.replace(/[/]$/, '') !== expected.path) {
        return JSON.stringify({success: false, error: 'job_page_wrong_target', diag: diagBase()});
    }
    const selectors = [
        'a[redirect-url*="/web/geek/chat"]',
        'a[data-url*="/friend/add"]',
        'a[href*="/web/geek/chat"]',
        'a.btn-startchat',
        'a[class*="startchat"]',
        'button[class*="startchat"]',
        '[ka="job_detail_chat"]',
        '[ka^="go_chat"]',
        '[ka*="gochat"]',
        '.op-btn-chat',
        '.btn-startchat-wrap'
    ];
    const seenEls = new Set();
    const candidates = [];
    selectors.forEach((selector, priority) => {
        Array.from(document.querySelectorAll(selector)).forEach((el) => {
            if (seenEls.has(el)) return;
            seenEls.add(el);
            candidates.push({el, selector, priority});
        });
    });
    const describeElement = (el) => {
        if (!el) return null;
        return {
            tagName: String(el.tagName || ''),
            id: String(el.id || '').slice(0, 40),
            className: String(el.className || '').slice(0, 80),
            text: String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
        };
    };
    const isTightWrapper = (top, el) => {
        if (!top || !top.contains(el)) return false;
        if (top.classList && top.classList.contains('btn-startchat-wrap')) return true;
        const tr = top.getBoundingClientRect();
        const er = el.getBoundingClientRect();
        return Math.abs(tr.width - er.width) <= 24 && Math.abs(tr.height - er.height) <= 24;
    };
    const elementState = (el) => {
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        const visible = !!(
            rect.width && rect.height &&
            style.display !== 'none' &&
            style.visibility !== 'hidden' &&
            style.pointerEvents !== 'none'
        );
        const inViewport = visible && rect.bottom > 0 && rect.right > 0 &&
            rect.top < innerHeight && rect.left < innerWidth;
        const x = Math.min(Math.max(rect.x + rect.width / 2, 0), Math.max(innerWidth - 1, 0));
        const y = Math.min(Math.max(rect.y + rect.height / 2, 0), Math.max(innerHeight - 1, 0));
        const top = inViewport ? document.elementFromPoint(x, y) : null;
        const topmost = !!(top && (top === el || el.contains(top) || isTightWrapper(top, el)));
        return {rect, visible, inViewport, top, topmost};
    };
    const isVisible = (el) => elementState(el).visible;
    const score = (item) => {
        const el = item.el;
        const btnText = (el.innerText || el.textContent || '').trim();
        const ka = el.getAttribute('ka') || '';
        const redirectUrl = el.getAttribute('redirect-url') || '';
        const dataUrl = el.getAttribute('data-url') || '';
        const href = el.getAttribute('href') || '';
        const tagName = String(el.tagName || '').toLowerCase();
        let value = 0;
        const state = elementState(el);
        if (state.visible) value += 1000;
        if (state.inViewport) value += 500;
        if (state.topmost) value += 300;
        if (tagName === 'a' || tagName === 'button') value += 200;
        if (redirectUrl.includes('/web/geek/chat') || href.includes('/web/geek/chat')) value += 300;
        if (dataUrl.includes('/friend/add')) value += 250;
        if (el.classList && el.classList.contains('btn-startchat')) value += 120;
        if (btnText.includes('沟通') || btnText.includes('立即聊') || btnText.includes('继续聊')) value += 80;
        if (ka === 'job_detail_chat' || ka.includes('go_chat') || ka.includes('gochat')) value += 60;
        if (el.classList && el.classList.contains('btn-startchat-wrap')) value -= 100;
        return value - item.priority;
    };
    const matches = candidates
        .filter((item) => {
            const el = item.el;
            if (!isVisible(el) || el.matches(':disabled') || el.closest('[inert], [aria-disabled="true"]')) {
                return false;
            }
            const btnText = (el.innerText || el.textContent || '').trim();
            const ka = el.getAttribute('ka') || '';
            const redirectUrl = el.getAttribute('redirect-url') || '';
            const dataUrl = el.getAttribute('data-url') || '';
            const href = el.getAttribute('href') || '';
            return (
                btnText.includes('沟通') ||
                btnText.includes('立即聊') ||
                btnText.includes('继续聊') ||
                redirectUrl.includes('/web/geek/chat') ||
                href.includes('/web/geek/chat') ||
                dataUrl.includes('/friend/add') ||
                ka === 'job_detail_chat' ||
                ka.includes('go_chat') ||
                ka.includes('gochat')
            );
        })
        .sort((a, b) => score(b) - score(a));
    const btn = matches[0] && matches[0].el;
    if (!btn) return JSON.stringify({
        success: false,
        error: candidates.length ? 'chat_button_unavailable' : 'no_chat_button',
        diag: {
            ...diagBase(),
            candidateCount: candidates.length,
            reason: candidates.length ? 'no_visible_matching_candidate' : 'no_candidate_selector_matched',
        },
        candidates: candidates.slice(0, 8).map((item) => {
            const el = item.el;
            const btnText = (el.innerText || el.textContent || '').trim();
            return {
                text: btnText.slice(0, 30),
                ka: el.getAttribute('ka'),
                className: String(el.className || '').slice(0, 80),
                tagName: el.tagName,
                redirectUrl: el.getAttribute('redirect-url') || el.getAttribute('href'),
                dataUrl: el.getAttribute('data-url'),
                visible: isVisible(el)
            };
        })
    });
    const tryClearNonRiskBlocker = (topEl) => {
        if (!topEl) return false;
        const overlay = topEl.closest(
            '.dialog-wrap, .boss-popup__wrapper, .popup-wrap, .modal-wrap, [role="dialog"], [class*="popup"], [class*="banner"]'
        );
        if (!overlay) return false;
        const overlayText = String(overlay.innerText || overlay.textContent || '');
        if (/登录|扫码|安全验证|滑块|验证码|访问异常|频率|受限/.test(overlayText)) return false;
        const closeBtn = overlay.querySelector(
            '.icon-close, .boss-popup__close, .dialog-close, .close-btn, .close, [ka*="close"], [aria-label*="关闭"]'
        );
        if (!closeBtn) return false;
        closeBtn.click();
        return true;
    };
    const isStickyHeader = (topEl) => {
        let cur = topEl;
        for (let depth = 0; depth < 6 && cur && cur !== document.body; depth += 1) {
            const st = getComputedStyle(cur);
            if (st.position === 'fixed' || st.position === 'sticky') {
                const r = cur.getBoundingClientRect();
                if (r.top <= 40 && r.bottom <= Math.max(innerHeight * 0.45, 220)) {
                    return true;
                }
            }
            cur = cur.parentElement;
        }
        return false;
    };
    const hasBlockingModal = () => {
        const modals = Array.from(document.querySelectorAll(
            '.dialog-wrap, .boss-popup__wrapper, .login-dialog, [role="dialog"]'
        ));
        return modals.some((node) => {
            const r = node.getBoundingClientRect();
            const st = getComputedStyle(node);
            return !!(r.width > 80 && r.height > 80 && st.display !== 'none' && st.visibility !== 'hidden');
        });
    };
    btn.scrollIntoView({block: 'center', inline: 'center'});
    let state = elementState(btn);
    let mitigation = '';
    if (!state.topmost && state.top) {
        if (isStickyHeader(state.top)) {
            window.scrollBy(0, -140);
            state = elementState(btn);
            mitigation = 'scroll_offset';
        }
        if (!state.topmost && state.top && tryClearNonRiskBlocker(state.top)) {
            state = elementState(btn);
            mitigation = mitigation ? mitigation + '+dismiss_overlay' : 'dismiss_overlay';
        }
    }
    const backgroundHitEmpty = (
        !state.topmost &&
        state.visible &&
        state.inViewport &&
        (!state.top || state.top === document.documentElement || state.top === document.body) &&
        !hasBlockingModal()
    );
    if (!state.topmost && !backgroundHitEmpty) {
        return JSON.stringify({
            success: false,
            error: 'chat_button_unavailable',
            diag: {
                ...diagBase(),
                candidateCount: candidates.length,
                reason: state.inViewport ? 'button_obstructed' : 'button_outside_viewport',
                mitigation,
                blocker: describeElement(state.top),
            },
        });
    }
    btn.click();
    const rect = state.rect;
    const redirectAttr = btn.getAttribute('redirect-url') || '';
    const hrefAttr = btn.getAttribute('href') || '';
    const redirectUrl = redirectAttr.startsWith('/web/geek/chat')
        ? redirectAttr
        : (hrefAttr.startsWith('/web/geek/chat') ? hrefAttr : redirectAttr);
    return JSON.stringify({
        success: true,
        interaction: backgroundHitEmpty ? 'dom_click_bg_bypass' : 'dom_click',
        mitigation,
        x: rect.x + rect.width / 2,
        y: rect.y + rect.height / 2,
        button_text: (btn.innerText || btn.textContent || '').trim(),
        ka: btn.getAttribute('ka'),
        className: String(btn.className || ''),
        tagName: btn.tagName,
        redirectUrl: redirectUrl || null,
        dataUrl: btn.getAttribute('data-url'),
        visible: isVisible(btn)
    });
})()
""".replace("__BOSS_RISK_CHECK__", JS_DETECT_COLLECTION_RISK).replace(
    "__CLOSED_MARKERS__", json.dumps(JOB_CLOSED_MARKERS, ensure_ascii=False)
)

BOSS_CONTACT_TERMINAL_ERRORS = frozenset({
    "job_page_unavailable", "job_page_wrong_target", "captcha", "rate_limit", "blocked", "login_required",
})
BOSS_CONTACT_FAILURE_MESSAGES = {
    "browser_disconnected": "浏览器未连接或调试端口已断开，无法打开岗位页",
    "job_page_network_error": "BOSS 岗位页网络加载失败，未点击沟通",
    "job_page_loading": "BOSS 岗位页未加载完成，未点击沟通",
    "job_page_wrong_target": "BOSS 打开的页面与已复核的岗位不一致，未点击沟通",
    "job_page_unavailable": "BOSS 岗位已关闭或下架",
    "no_chat_button": "BOSS 岗位页未找到沟通按钮，未发送",
    "chat_button_unavailable": "BOSS 沟通按钮不可用，未发送",
    "boss_page_read_failed": "BOSS 岗位页读取失败，未确认页面状态",
    "login_required": "BOSS 需要登录，已停止本轮发送",
    "captcha": "BOSS 要求安全验证，已停止发送",
    "rate_limit": "BOSS 提示访问频繁，已停止发送",
    "blocked": "BOSS 提示访问受限，已停止发送",
}

# 后台页面卡在加载中/无按钮/网络异常时，允许在轮询中自动刷新恢复一次。
_RELOADABLE_CONTACT_ERRORS = frozenset({
    "job_page_loading", "no_chat_button", "no_response", "job_page_network_error",
})


def _format_contact_diagnostic(result: dict) -> str:
    """将 JS 返回的非敏感诊断字段压缩为可读排查摘要，便于日志、历史记录与前端定位。"""
    diag = result.get("diag") if isinstance(result, dict) else None
    if not isinstance(diag, dict):
        return ""
    parts: list[str] = []
    reason = str(diag.get("reason") or "").strip()
    if reason == "redirected_to_listing_or_home":
        parts.append("岗位链接被平台重定向到首页/列表页，可能已下架或过期")
    elif reason:
        parts.append(f"原因={reason}")
    ready_state = str(diag.get("readyState") or "").strip()
    if ready_state and ready_state != "complete":
        parts.append(f"readyState={ready_state}")
    candidate_count = diag.get("candidateCount")
    if isinstance(candidate_count, int):
        parts.append(f"候选按钮={candidate_count}")
    blocker = diag.get("blocker")
    if isinstance(blocker, dict):
        tag = str(blocker.get("tagName") or "").lower()
        cls = str(blocker.get("className") or "").strip().split(" ")[0]
        btext = str(blocker.get("text") or "").strip()[:20]
        label = f"{tag}.{cls}" if cls else tag
        if btext:
            label = f"{label}({btext})" if label else btext
        if label:
            parts.append(f"遮挡={label}")
    host = str(diag.get("host") or "").strip()
    pathname = str(diag.get("pathname") or "").strip()
    title = str(diag.get("title") or "").strip()
    if result.get("error") == "job_page_wrong_target":
        actual = f"{host}{pathname}" if host and host != "www.zhipin.com" else (pathname or host)
        if actual:
            parts.append(f"实际页面={actual[:80]}")
        if title:
            parts.append(f"标题={title[:36]}")
    elif pathname and result.get("error") == "no_chat_button":
        parts.append(f"路径={pathname[:60]}")
    return "；".join(parts)


def _parse_js_result(result) -> dict:
    if not result:
        return {"success": False, "error": "no_response"}
    if isinstance(result, dict):
        return result
    try:
        return json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return {"success": False, "error": "parse_error"}


def _stop_requested(stop_event) -> bool:
    return bool(stop_event and stop_event.is_set())


def _sleep_or_stop(seconds: float, stop_event) -> bool:
    if stop_event:
        return bool(stop_event.wait(seconds))
    time.sleep(seconds)
    return False


def _detect_greet_popup(target_id: str) -> dict:
    detect_popup_js = """
    (() => {
        const visible = (element) => element && !!(
            element.offsetWidth || element.offsetHeight || element.getClientRects().length
        );
        const explicitPreset = Array.from(document.querySelectorAll('.greet-boss-pop, .greet-pop'))
            .find((element) => visible(element));
        if (explicitPreset) {
            return JSON.stringify({success: true, popup: true, kind: 'preset_greeting'});
        }

        const startChat = Array.from(document.querySelectorAll('.dialog-wrap.startchat-dialog'))
            .find((element) => visible(element) && element.querySelector('textarea.input-area'));
        if (startChat) {
            return JSON.stringify({success: true, popup: true, kind: 'startchat_dialog'});
        }

        const preset = Array.from(document.querySelectorAll('.dialog-wrap'))
            .find((element) => {
                if (!visible(element)) return false;
                const text = (element.innerText || element.textContent || '').trim();
                const hasEditableGreeting = !!element.querySelector('textarea.input-area');
                return !hasEditableGreeting && /预设招呼语|默认招呼语|自动招呼语|打招呼语/.test(text);
            });
        if (preset) {
            return JSON.stringify({success: true, popup: true, kind: 'preset_greeting'});
        }
        return JSON.stringify({success: true, popup: false, kind: null});
    })()
    """
    return _parse_js_result(evaluate(target_id, detect_popup_js))


def _is_preset_greeting_popup(state: dict) -> bool:
    if state.get("action") == "no_popup":
        return False
    if not state.get("popup"):
        return False
    return state.get("kind") in {None, "preset_greeting"}


def _confirm_preset_greeting(target_id: str) -> dict:
    result = _parse_js_result(evaluate(target_id, """
    (() => {
        const visible = (element) => {
            if (!element) return false;
            const rect = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return !!(rect.width && rect.height && style.display !== 'none'
                && style.visibility !== 'hidden' && style.pointerEvents !== 'none');
        };
        const dialogs = Array.from(document.querySelectorAll('.greet-boss-pop, .greet-pop, .dialog-wrap'))
            .filter(visible);
        const popup = dialogs.find((element) =>
            element.matches('.greet-boss-pop, .greet-pop')
            || /预设招呼语|默认招呼语|自动招呼语|打招呼语/.test(
                (element.innerText || element.textContent || '').trim()
            )
        );
        if (!popup) return JSON.stringify({success: false, error: 'preset_popup_missing'});
        const buttons = Array.from(popup.querySelectorAll(
            '[ka="dialog_confirm"], .btn-sure, button, [role="button"]'
        )).filter((element) => {
            if (!visible(element) || element.disabled || element.classList.contains('disabled')) return false;
            const text = (element.innerText || element.textContent || '').trim();
            return element.matches('[ka="dialog_confirm"], .btn-sure')
                || /确定|确认|继续|开始沟通|立即沟通/.test(text);
        });
        const button = buttons[0];
        if (!button) return JSON.stringify({success: false, error: 'preset_confirm_missing'});
        button.scrollIntoView({block: 'center', inline: 'center'});
        button.click();
        return JSON.stringify({success: true, action: 'preset_confirmed'});
    })()
    """))
    if not result.get("success"):
        return {
            **result,
            "history_detail": "检测到平台招呼语，但无法确认招呼语弹窗",
            "skip_backoff": True,
        }
    return {"success": True, "action": "preset_confirmed"}


def _submit_startchat_greeting(target_id: str, greeting: str) -> dict:
    greeting_escaped = json.dumps(greeting, ensure_ascii=False)
    input_state = _parse_js_result(evaluate(target_id, """
    (() => {
        const visible = (element) => {
            if (!element) return false;
            const rect = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return !!(rect.width && rect.height && style.display !== 'none'
                && style.visibility !== 'hidden' && style.pointerEvents !== 'none');
        };
        const dialog = Array.from(document.querySelectorAll('.dialog-wrap.startchat-dialog'))
            .find(visible);
        const input = dialog && Array.from(dialog.querySelectorAll('textarea.input-area, textarea'))
            .find(visible);
        if (!input) return JSON.stringify({success: false, error: 'startchat_input_missing'});
        input.scrollIntoView({block: 'center', inline: 'center'});
        const rect = input.getBoundingClientRect();
        return JSON.stringify({
            success: true,
            x: rect.x + rect.width / 2,
            y: rect.y + rect.height / 2
        });
    })()
    """))
    if not input_state.get("success"):
        return {
            **input_state,
            "history_detail": "首次沟通弹窗中未找到招呼语输入框",
            "skip_backoff": True,
        }
    if not click_at(target_id, f"{input_state['x']},{input_state['y']}"):
        return {"success": False, "error": "startchat_input_focus_failed", "skip_backoff": True}
    if not press_key(target_id, "SelectAll") or not press_key(target_id, "Backspace"):
        return {"success": False, "error": "startchat_input_clear_failed", "skip_backoff": True}
    if not type_text(target_id, greeting, human=True):
        return {"success": False, "error": "startchat_trusted_input_failed", "skip_backoff": True}

    submit_state = _parse_js_result(evaluate(target_id, f"""
    (() => {{
        const normalize = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
        const visible = (element) => {{
            if (!element) return false;
            const rect = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            return !!(rect.width && rect.height && style.display !== 'none'
                && style.visibility !== 'hidden' && style.pointerEvents !== 'none');
        }};
        const dialog = Array.from(document.querySelectorAll('.dialog-wrap.startchat-dialog'))
            .find(visible);
        const input = dialog && Array.from(dialog.querySelectorAll('textarea.input-area, textarea'))
            .find(visible);
        if (!input || normalize(input.value) !== normalize({greeting_escaped})) {{
            return JSON.stringify({{success: false, error: 'startchat_input_not_filled'}});
        }}
        const buttons = Array.from(dialog.querySelectorAll(
            '.send-message, [ka="dialog_confirm"], .btn-sure, .btn-send, '
            + '.send-btn, button, [role="button"]'
        )).filter((element) => {{
            if (!visible(element) || element.disabled || element.classList.contains('disabled')) return false;
            const text = (element.innerText || element.textContent || '').trim();
            return element.matches(
                '.send-message, [ka="dialog_confirm"], .btn-sure, .btn-send, .send-btn'
            ) || /发送|确定|开始沟通|立即沟通/.test(text);
        }});
        const button = buttons[0];
        if (!button) return JSON.stringify({{success: false, error: 'startchat_submit_missing'}});
        button.scrollIntoView({{block: 'center', inline: 'center'}});
        const rect = button.getBoundingClientRect();
        return JSON.stringify({{
            success: true,
            x: rect.x + rect.width / 2,
            y: rect.y + rect.height / 2
        }});
    }})()
    """))
    if not submit_state.get("success"):
        return {
            **submit_state,
            "history_detail": "首次沟通招呼语未被 BOSS 输入组件接受",
            "skip_backoff": True,
        }
    if not click_at(target_id, f"{submit_state['x']},{submit_state['y']}"):
        return {
            "success": False,
            "error": "startchat_submit_click_failed",
            "history_detail": "首次沟通招呼语已填写，但真实提交点击失败",
            "skip_backoff": True,
        }
    return {"success": True, "action": "first_contact_submitted"}


def _navigate_to_chat_redirect(target_id: str, click_result: dict) -> bool:
    """Reuse BOSS's own chat destination without foregrounding the job tab."""
    redirect_url = str(click_result.get("redirectUrl") or "").strip()
    if not redirect_url.startswith("/web/geek/chat"):
        return False
    return navigate(target_id, urljoin("https://www.zhipin.com", redirect_url))


def _handle_greet_popup(
    target_id: str, greeting: str, click_result: dict | None = None,
) -> dict:
    state = _detect_greet_popup(target_id)
    if not state.get("success"):
        return {
            "success": False,
            "error": state.get("error", "popup_detection_failed"),
            "history_detail": "无法识别首次沟通页面状态",
            "skip_backoff": True,
        }
    if _is_preset_greeting_popup(state):
        return _confirm_preset_greeting(target_id)
    if state.get("kind") == "startchat_dialog":
        if click_result and _navigate_to_chat_redirect(target_id, click_result):
            return {"success": True, "action": "startchat_redirected"}
        # 若按钮没有直跳聊天页地址，则在后台首次沟通弹窗内安全输入并提交招呼语。
        return _submit_startchat_greeting(target_id, greeting)
    return {"success": True, "action": "no_popup"}


def _extract_boss_job_tokens(job: dict) -> list[str]:
    """提取可用于识别目标会话的岗位 ID 与链接加密 token。"""
    tokens: list[str] = []
    for raw in (job.get("id"), job.get("source_job_id")):
        text = str(raw or "").strip()
        if text and text not in tokens:
            tokens.append(text)
    url = str(job.get("url") or "").strip()
    if url:
        match = re.search(r"/job_detail/([^/?#.]+)", url)
        if match:
            token = match.group(1).strip()
            if token and token not in tokens:
                tokens.append(token)
    return tokens


def _chat_target_matches_job(target_id: str, job: dict) -> bool:
    tokens_json = json.dumps(_extract_boss_job_tokens(job), ensure_ascii=False)
    company = json.dumps(str(job.get("company") or ""), ensure_ascii=False)
    title = json.dumps(str(job.get("title") or ""), ensure_ascii=False)
    result = _parse_js_result(evaluate(target_id, f"""
    (() => {{
        const normalize = (value) => String(value || '').replace(/\\s+/g, '').toLowerCase();
        const stripPunct = (value) => normalize(value).replace(/[\\p{{P}}\\p{{S}}]/gu, '');
        const normalizeCompany = (value) => stripPunct(value)
            .replace(/(网络科技有限公司|信息技术有限公司|信息科技有限公司|科技有限公司|股份有限公司|有限责任公司|有限公司|集团|科技|网络)$/g, '');
        const expectedTokens = ({tokens_json}).map((t) => normalize(t)).filter(Boolean);
        const expectedCompany = normalize({company});
        const expectedCompanyCore = normalizeCompany({company});
        const expectedTitle = normalize({title});
        const expectedTitleClean = stripPunct({title});
        const activeRoots = Array.from(new Set([
            document.querySelector('.chat-conversation'),
            document.querySelector('.friend-content.selected'),
            document.querySelector('.position-content'),
            document.querySelector('.chat-position-content')
        ].filter(Boolean)));
        const activeText = normalize(
            activeRoots.map((element) => element.innerText || element.textContent || '').join(' ')
        );
        const activeClean = stripPunct(activeText);
        const activeHtml = normalize(activeRoots.map((element) => element.outerHTML || '').join(' '));
        const hrefNorm = normalize(location.href);
        const idMatch = expectedTokens.some((token) =>
            token.length >= 6 && (hrefNorm.includes(token) || activeHtml.includes(token))
        );
        const companyNodes = Array.from(document.querySelectorAll(
            '.friend-content.selected .name-box span, .chat-conversation .base-info span, .chat-conversation .company-name'
        )).map((el) => normalizeCompany(el.innerText || el.textContent || '')).filter((s) => s.length >= 2);
        const companyMatch = !!expectedCompany && (
            activeText.includes(expectedCompany)
            || (expectedCompanyCore.length >= 2 && (
                activeClean.includes(expectedCompanyCore)
                || companyNodes.some((actualCore) =>
                    actualCore === expectedCompanyCore
                    || actualCore.includes(expectedCompanyCore)
                    || expectedCompanyCore.includes(actualCore)
                )
            ))
        );
        const titlePrefix = expectedTitleClean.slice(0, 6);
        const titleMatch = !expectedTitle
            || activeText.includes(expectedTitle)
            || (expectedTitleClean.length >= 4 && activeClean.includes(expectedTitleClean))
            || (titlePrefix.length >= 6 && activeClean.includes(titlePrefix));
        const identityMatch = companyMatch && titleMatch;
        return JSON.stringify({{success: true, matches: idMatch || identityMatch}});
    }})()
    """))
    return bool(result.get("success") and result.get("matches"))


def _wait_for_chat_page(
    target_id: str,
    stop_event,
    attempts: int = 20,
    job: dict | None = None,
    excluded_target_ids: set[str] | None = None,
) -> dict:
    excluded = set(excluded_target_ids or ())
    for _ in range(attempts):
        if _sleep_or_stop(0.5, stop_event):
            close_tab(target_id)
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}
        url_now = evaluate(target_id, "location.pathname")
        if url_now and "/web/geek/chat" in url_now:
            if job is None or _chat_target_matches_job(target_id, job):
                return {"success": True, "target_id": target_id}
        if job is not None:
            targets = get_page_targets()
            # 优先检查本次点击后新打开的聊天标签页，避免旧聊天标签页干扰。
            chat_candidates = [
                candidate for candidate in targets
                if str(candidate.get("targetId") or "")
                and str(candidate.get("targetId") or "") != target_id
                and "/web/geek/chat" in str(candidate.get("url") or "")
            ]
            chat_candidates.sort(
                key=lambda item: 0 if str(item.get("targetId") or "") not in excluded else 1
            )
            for candidate in chat_candidates:
                candidate_id = str(candidate.get("targetId") or "")
                if _chat_target_matches_job(candidate_id, job):
                    return {"success": True, "target_id": candidate_id, "opened_new_tab": True}
    return {"success": False, "error": "chat_navigation_timeout"}


def _click_chat_button(
    target_id: str, stop_event, attempts: int = 30, *, job_url: str,
) -> dict:
    target = urlsplit(job_url)
    expected = {"host": (target.hostname or "").removeprefix("www."), "path": target.path.rstrip("/")}
    click_chat_js = CHAT_BUTTON_SCRIPT_FOR_TESTS.replace("__EXPECTED_BOSS_JOB__", json.dumps(expected))

    last_result: dict = {"success": False, "error": "no_chat_button"}
    reloaded = False
    reloadable_streak = 0
    reload_threshold = max(8, attempts // 3) if attempts >= 8 else attempts + 1

    for attempt in range(max(1, attempts)):
        if _stop_requested(stop_event):
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}
        last_result = _parse_js_result(evaluate(target_id, click_chat_js))
        if last_result.get("success") or last_result.get("error") in BOSS_CONTACT_TERMINAL_ERRORS:
            return last_result

        error_code = str(last_result.get("error") or "")
        if error_code in _RELOADABLE_CONTACT_ERRORS:
            reloadable_streak += 1
        else:
            reloadable_streak = 0

        # 后台页长时间停留在骨架/加载/网络异常时，静默刷新一次避免死等。
        if not reloaded and reloadable_streak >= reload_threshold and attempt < attempts - 2:
            reloaded = True
            reloadable_streak = 0
            console.print(f"[yellow]    ! 后台岗位页状态异常 ({error_code})，尝试静默刷新一次[/yellow]")
            navigate(target_id, job_url)
            if _sleep_or_stop(2, stop_event):
                return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}
            continue

        if attempt < attempts - 1 and _sleep_or_stop(1, stop_event):
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}

    return last_result


def _adopt_chat_target(current_target_id: str, chat_ready: dict) -> str:
    """Switch to a matching chat tab and close the superseded job tab."""
    next_target_id = str(chat_ready.get("target_id") or current_target_id)
    if next_target_id != current_target_id:
        close_tab(current_target_id)
    return next_target_id


def _message_delivery_state(target_id: str, greeting: str) -> str:
    greeting_escaped = json.dumps(greeting, ensure_ascii=False)
    result = _parse_js_result(evaluate(target_id, f"""
    (() => {{
        const normalize = (value) => String(value || '')
            .replace(/[\\u200b-\\u200f\\ufeff]/g, '')
            .replace(/\\s+/g, ' ')
            .trim();
        const removeDeliveryLabels = (value) => normalize(value)
            .replace(/(发送中|已读|未读|送达|发送成功|重试|重新发送)$/g, '')
            .trim();
        const textMatchesExpected = (value, expectedText) => {{
            const text = removeDeliveryLabels(value);
            return text === expectedText || text.includes(expectedText);
        }};
        const messageText = (node) => {{
            const contentNode = node.querySelector(
                '.message-content, .text, .content, .message-text, '
                + '[class*="message-content"], [class*="msg-content"], [class*="text"]'
            );
            return normalize(contentNode ? contentNode.innerText || contentNode.textContent : node.innerText || node.textContent);
        }};
        const expected = normalize({greeting_escaped});
        const ownMessages = Array.from(document.querySelectorAll(
            '.chat-record .message-item.item-myself, .chat-record .item-myself, '
            + '.chat-record .message-item.item-self, .chat-record [class*="item-my"]'
        ));
        const matching = ownMessages.filter((node) => textMatchesExpected(messageText(node), expected));
        const messageList = document.querySelector('.chat-record');
        const vue = messageList && messageList.__vue__;
        const records = vue && Array.isArray(vue.list$) ? vue.list$ : [];
        const matchingRecords = records.filter((message) => {{
            if (!message || !message.isSelf) return false;
            const text = message.text || message.lastText || message.content || message.message || message.body || '';
            return textMatchesExpected(text, expected);
        }});
        if (!matching.length && !matchingRecords.length) {{
            return JSON.stringify({{success: true, state: 'missing'}});
        }}
        const domStates = matching.map((node) => {{
            const statusNode = node.querySelector('.message-status');
            const statusClass = statusNode ? String(statusNode.className || '') : '';
            if (statusClass.includes('status-error')) return 'failed';
            if (statusClass.includes('status-loading')) return 'pending';
            return 'delivered';
        }});
        const recordStates = matchingRecords.map((record) => {{
            const status = Number(record.status);
            if (status === 4) return 'failed';
            if (status === 0) return 'pending';
            return 'delivered';
        }});
        const states = [...domStates, ...recordStates];
        const state = states.includes('delivered') ? 'delivered'
            : states.includes('pending') ? 'pending' : 'failed';
        return JSON.stringify({{success: true, state}});
    }})()
    """))
    if not result.get("success"):
        return "missing"
    return str(result.get("state") or "missing")


def _verify_greeting_in_chat_list(
    job: dict,
    greeting: str,
    stop_event,
    attempts: int = 6,
) -> bool:
    """Confirm an ambiguous send from the matching BOSS chat-list row.

    A cleared input only proves that the page handled the submit action. Require
    the target company and complete greeting (or unambiguous ellipsis-truncated
    prefix of the greeting) in the same row before recording a success, so this
    fallback cannot cause an automatic duplicate or false sent state.
    """
    company = " ".join(str(job.get("company") or "").split())
    expected = " ".join(str(greeting or "").split())
    if not company or not expected:
        return False

    target_id = new_tab("https://www.zhipin.com/web/geek/chat", background=True)
    if not target_id:
        return False

    try:
        wait_for_load(target_id, timeout=10)
        company_json = json.dumps(company, ensure_ascii=False)
        expected_json = json.dumps(expected, ensure_ascii=False)
        expression = f"""
        (() => {{
            const normalize = (value) => String(value || '')
                .replace(/[\\u200b-\\u200f\\ufeff]/g, '')
                .replace(/\\s+/g, ' ')
                .trim();
            const stripPunct = (value) => normalize(value).toLowerCase().replace(/[\\p{{P}}\\p{{S}}\\s]/gu, '');
            const normalizeCompany = (value) => stripPunct(value)
                .replace(/(网络科技有限公司|信息技术有限公司|信息科技有限公司|科技有限公司|股份有限公司|有限责任公司|有限公司|集团|科技|网络)$/g, '');
            const expectedCompany = normalize({company_json});
            const expectedCompanyCore = normalizeCompany({company_json});
            const expectedGreeting = normalize({expected_json});
            const expectedGreetingCompact = expectedGreeting.replace(/\\s+/g, '');
            const messageMatches = (rawMsg) => {{
                const actualMessage = normalize(rawMsg);
                if (!actualMessage) return false;
                if (actualMessage.includes(expectedGreeting)) return true;
                const cleaned = actualMessage
                    .replace(/^(\\[(?:已读|未读|送达|草稿)\\]|(?:已读|未读|送达|我[:：]))\\s*/g, '')
                    .trim();
                const truncated = /(?:\\.{{2,}}|…)$/.test(cleaned);
                const previewCore = cleaned.replace(/(?:\\.{{2,}}|…)+$/g, '').trim();
                const previewCompact = previewCore.replace(/\\s+/g, '');
                if (!previewCompact) return false;
                if (expectedGreetingCompact === previewCompact) return true;
                const minPrefix = truncated ? 8 : 12;
                return previewCompact.length >= minPrefix && expectedGreetingCompact.startsWith(previewCompact);
            }};
            const rows = Array.from(document.querySelectorAll('li[role=listitem]'));
            const matched = rows.some((row) => {{
                const nameBox = row.querySelector('.name-box');
                const spans = nameBox ? Array.from(nameBox.querySelectorAll('span')) : [];
                const actualCompany = normalize(spans.length >= 2 ? spans[1].textContent : '');
                const actualCompanyCore = normalizeCompany(actualCompany);
                const lastMessage = row.querySelector('.last-msg-text, .last-msg, .message-text');
                const actualMessage = lastMessage ? lastMessage.textContent : row.innerText;
                const companyMatches = Boolean(actualCompany) && (
                    actualCompany === expectedCompany
                    || actualCompany.includes(expectedCompany)
                    || expectedCompany.includes(actualCompany)
                    || (
                        expectedCompanyCore.length >= 2
                        && actualCompanyCore.length >= 2
                        && (
                            actualCompanyCore === expectedCompanyCore
                            || actualCompanyCore.includes(expectedCompanyCore)
                            || expectedCompanyCore.includes(actualCompanyCore)
                        )
                    )
                );
                return companyMatches && messageMatches(actualMessage);
            }});
            return JSON.stringify({{success: true, matched}});
        }})()
        """
        for attempt in range(max(1, attempts)):
            if _stop_requested(stop_event):
                return False
            result = _parse_js_result(evaluate(target_id, expression, timeout=5))
            if result.get("success") and result.get("matched"):
                return True
            if attempt + 1 < attempts and _sleep_or_stop(1, stop_event):
                return False
        return False
    finally:
        close_tab(target_id)


def _submit_chat_message_background(target_id: str, greeting: str) -> dict:
    """Use OfferPilot's Vue submit path with a standard DOM fallback without foregrounding Chrome."""
    greeting_escaped = json.dumps(greeting, ensure_ascii=False)
    result = _parse_js_result(evaluate(target_id, f"""
    (() => {{
        const input = document.querySelector('#chat-input');
        if (!input) return JSON.stringify({{success: false, error: 'no_chat_input'}});

        let vue = null;
        let element = input;
        for (let index = 0; index < 15 && element; index += 1) {{
            if (element.__vue__) {{
                vue = element.__vue__;
                break;
            }}
            element = element.parentElement;
        }}
        if (vue && typeof vue.handleSubmit === 'function') {{
            input.innerText = {greeting_escaped};
            input.dispatchEvent(new InputEvent('input', {{
                bubbles: true,
                inputType: 'insertText',
                data: {greeting_escaped}
            }}));
            if (vue._data) vue._data.enableSubmit = true;
            vue.handleSubmit();
            return JSON.stringify({{success: true, action: 'chat_submitted_background'}});
        }}

        // 兜底：不依赖 Vue 2 私有钩子，直接派发标准输入事件并点击已启用的发送按钮。
        input.focus();
        input.innerText = {greeting_escaped};
        input.dispatchEvent(new InputEvent('beforeinput', {{
            bubbles: true,
            cancelable: true,
            inputType: 'insertText',
            data: {greeting_escaped}
        }}));
        input.dispatchEvent(new InputEvent('input', {{
            bubbles: true,
            inputType: 'insertText',
            data: {greeting_escaped}
        }}));
        input.dispatchEvent(new Event('change', {{bubbles: true}}));
        const sendBtn = document.querySelector('.btn-send');
        const enabled = !!(sendBtn && !sendBtn.disabled && !sendBtn.classList.contains('disabled'));
        if (enabled) {{
            sendBtn.click();
            return JSON.stringify({{success: true, action: 'chat_submitted_dom'}});
        }}
        return JSON.stringify({{success: false, error: 'legacy_submit_unavailable'}});
    }})()
    """))
    if result.get("success"):
        return {"success": True, "action": str(result.get("action") or "chat_submitted_background")}
    return result


def _fill_chat_input(target_id: str, greeting: str) -> dict:
    greeting_escaped = json.dumps(greeting, ensure_ascii=False)
    input_state = _parse_js_result(evaluate(target_id, """
    (() => {
        const input = document.querySelector('#chat-input');
        if (!input) return JSON.stringify({success: false, error: 'no_chat_input'});
        input.scrollIntoView({block: 'center', inline: 'center'});
        input.focus();
        return JSON.stringify({success: true});
    })()
    """))
    if not input_state.get("success"):
        return input_state
    if not click_at(target_id, "#chat-input"):
        return {"success": False, "error": "chat_input_focus_failed"}
    if not press_key(target_id, "SelectAll") or not press_key(target_id, "Backspace"):
        return {"success": False, "error": "chat_input_clear_failed"}
    if not type_text(target_id, greeting, human=True):
        return {"success": False, "error": "trusted_input_failed"}

    result = _parse_js_result(evaluate(target_id, f"""
    (() => {{
        const normalize = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
        const input = document.querySelector('#chat-input');
        if (!input) return JSON.stringify({{success: false, error: 'no_chat_input'}});
        const sendButton = document.querySelector('.btn-send');
        const disabled = !sendButton || sendButton.disabled || sendButton.classList.contains('disabled');
        const matches = normalize(input.innerText || input.textContent) === normalize({greeting_escaped});
        return JSON.stringify({{
            success: matches,
            error: matches ? null : 'input_not_filled',
            send_button: !!sendButton,
            disabled
        }});
    }})()
    """))
    if result.get("success") and result.get("disabled"):
        if type_text(target_id, " ") and press_key(target_id, "Backspace"):
            result = _parse_js_result(evaluate(target_id, f"""
            (() => {{
                const normalize = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                const input = document.querySelector('#chat-input');
                const sendButton = document.querySelector('.btn-send');
                const disabled = !sendButton || sendButton.disabled || sendButton.classList.contains('disabled');
                const matches = !!input && normalize(input.innerText || input.textContent) === normalize({greeting_escaped});
                return JSON.stringify({{success: matches, error: matches ? null : 'input_not_filled', disabled}});
            }})()
            """))
    return result


# JS: 在岗位详情页点击"立即沟通"并发送招呼语
JS_SEND_GREETING = """
(async (greeting) => {
    // 找到"立即沟通"按钮
    const btn = document.querySelector('.btn-startchat, .op-btn-chat, [ka="job_detail_chat"]');
    if (!btn) return JSON.stringify({success: false, error: 'no_chat_button'});

    btn.click();
    await new Promise(r => setTimeout(r, 2000));

    // 等待聊天输入框出现
    const input = document.querySelector('.chat-input textarea, .chat-input [contenteditable], .input-area textarea');
    if (!input) return JSON.stringify({success: false, error: 'no_input_box'});

    // 输入招呼语
    if (input.tagName === 'TEXTAREA') {
        input.value = greeting;
        input.dispatchEvent(new Event('input', {bubbles: true}));
    } else {
        input.innerHTML = greeting;
        input.dispatchEvent(new Event('input', {bubbles: true}));
    }

    await new Promise(r => setTimeout(r, 500));

    // 点击发送
    const sendBtn = document.querySelector('.btn-send, .send-btn, [class*="send"]');
    if (sendBtn) {
        sendBtn.click();
        await new Promise(r => setTimeout(r, 1000));
        return JSON.stringify({success: true});
    }

    return JSON.stringify({success: false, error: 'no_send_button'});
})(arguments[0])
"""


def _open_job_tab_with_retry(
    url: str, stop_event, *, retries: int = 2,
) -> tuple[str | None, str | None]:
    """在后台打开岗位详情页；首次失败时做短退避重试并区分浏览器断连。"""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        if _stop_requested(stop_event):
            return None, "stopped"
        target_id = new_tab(url, background=True)
        if target_id:
            return target_id, None
        if attempt < attempts - 1:
            if _sleep_or_stop(1.5, stop_event):
                return None, "stopped"
    health = check_chrome_connection()
    if not isinstance(health, dict) or not health.get("connected"):
        return None, "browser_disconnected"
    return None, "open_page_failed"


_JOB_PAGE_PRECHECK_SCRIPT = """
(() => {
    const expected = __EXPECTED_BOSS_JOB__;
    const diagBase = () => ({
        host: String(location.hostname || '').slice(0, 60),
        pathname: String(location.pathname || '').slice(0, 120),
        readyState: String(document.readyState || ''),
        title: String(document.title || '').slice(0, 60),
    });
    if (
        String(document.documentURI || '').startsWith('chrome-error:') ||
        document.querySelector('#main-frame-error')
    ) {
        return JSON.stringify({ready: false, error: 'job_page_network_error', diag: diagBase()});
    }
    if (!document.body || document.readyState === 'loading' || location.href === 'about:blank') {
        return JSON.stringify({ready: false, error: 'job_page_loading', diag: diagBase()});
    }
    const risk = JSON.parse(__BOSS_RISK_CHECK__).risk;
    if (risk) return JSON.stringify({ready: false, error: risk, diag: diagBase()});
    const text = document.body.innerText || '';
    const title = document.title || '';
    const closedMarkers = __CLOSED_MARKERS__;
    if (closedMarkers.some(marker => text.includes(marker) || title.includes(marker))) {
        return JSON.stringify({ready: false, error: 'job_page_unavailable', diag: diagBase()});
    }
    const actualHost = location.hostname.replace(/^www[.]/, '');
    const actualPath = location.pathname.replace(/[/]$/, '');
    if (actualHost !== expected.host || actualPath !== expected.path) {
        const diag = diagBase();
        if (
            actualHost === expected.host && (
                actualPath === '' ||
                actualPath === '/' ||
                actualPath.startsWith('/web/geek/job') ||
                actualPath.startsWith('/web/geek/recommend') ||
                actualPath.includes('404') ||
                actualPath.includes('error')
            )
        ) {
            diag.reason = 'redirected_to_listing_or_home';
        }
        return JSON.stringify({ready: false, error: 'job_page_wrong_target', diag});
    }
    if (!text.trim()) {
        return JSON.stringify({ready: false, error: 'job_page_loading', diag: diagBase()});
    }
    return JSON.stringify({ready: true, diag: diagBase()});
})()
""".replace("__BOSS_RISK_CHECK__", JS_DETECT_COLLECTION_RISK).replace(
    "__CLOSED_MARKERS__", json.dumps(JOB_CLOSED_MARKERS, ensure_ascii=False)
)


def _wait_for_job_page_ready(
    target_id: str, stop_event, *, job_url: str, max_attempts: int = 10,
) -> dict:
    """在拟人浏览停顿前先确认页面已正常渲染，遇到风控/下架/登录失效立即提前返回。

    对 ``job_page_wrong_target`` 连续确认 3 次（约 2–3 秒），防止 BOSS 瞬时中间跳转页误杀，
    同时保留实际落地的路径与标题诊断信息。
    """
    target = urlsplit(job_url)
    expected = {"host": (target.hostname or "").removeprefix("www."), "path": target.path.rstrip("/")}
    script = _JOB_PAGE_PRECHECK_SCRIPT.replace("__EXPECTED_BOSS_JOB__", json.dumps(expected))
    started = time.monotonic()
    reloaded = False
    wrong_target_streak = 0
    last_state: dict = {}
    for attempt in range(max(1, max_attempts)):
        if _stop_requested(stop_event):
            return {"ready": False, "error": "stopped", "elapsed": time.monotonic() - started}
        state = _parse_js_result(evaluate(target_id, script, timeout=8))
        last_state = state
        if state.get("ready"):
            return {"ready": True, "elapsed": time.monotonic() - started, "diag": state.get("diag")}
        error = str(state.get("error") or "")
        if error == "job_page_wrong_target":
            wrong_target_streak += 1
            if wrong_target_streak >= 3 or attempt >= max_attempts - 1:
                return {
                    "ready": False,
                    "error": error,
                    "diag": state.get("diag"),
                    "elapsed": time.monotonic() - started,
                }
        else:
            wrong_target_streak = 0
            if error in BOSS_CONTACT_TERMINAL_ERRORS:
                return {
                    "ready": False,
                    "error": error,
                    "diag": state.get("diag"),
                    "elapsed": time.monotonic() - started,
                }
        if not reloaded and error != "job_page_wrong_target" and (error == "job_page_network_error" or attempt >= 5):
            reloaded = True
            console.print(f"[yellow]    ! 岗位详情页加载缓慢 ({error or 'loading'})，后台静默刷新一次[/yellow]")
            navigate(target_id, job_url)
        if attempt < max_attempts - 1 and _sleep_or_stop(1, stop_event):
            return {"ready": False, "error": "stopped", "elapsed": time.monotonic() - started}
    return {"ready": True, "elapsed": time.monotonic() - started, "diag": last_state.get("diag")}


def _send_greeting_once(job: dict, greeting: str, throttle_config: dict) -> tuple[dict, str | None]:
    if str(job.get("source_platform") or "boss") == "zhilian":
        # 智联没有「先沟通」流程：立即投递即把简历与平台预置招呼语一起发出。
        from offerpilot.executor.sender_zhilian import send_zhilian_application

        return send_zhilian_application(
            job, throttle_config,
            stop_requested=_stop_requested, sleep_or_stop=_sleep_or_stop,
        )
    if str(job.get("source_platform") or "boss") == "liepin":
        # 猎聘：在搜索页分栏里点「聊一聊」，平台立刻发出预置招呼语。
        from offerpilot.executor.sender_liepin import send_liepin_application

        return send_liepin_application(
            job, throttle_config,
            stop_requested=_stop_requested, sleep_or_stop=_sleep_or_stop,
        )
    stop_event = throttle_config.get("_workbench_stop_event")
    existing_target_ids = {
        str(target.get("targetId") or "")
        for target in get_page_targets()
        if target.get("targetId")
    }
    access_guard = throttle_config.get("_platform_access_guard")
    if isinstance(access_guard, PlatformAccessGuard):
        try:
            access_guard.reserve("job_page")
        except PlatformSafetyStop as exc:
            return {
                "success": False,
                "error": exc.reason,
                "history_detail": "为了账户安全，已达到平台页面访问上限或仍处于风险冷却",
            }, None
    open_retries = int(throttle_config.get("_open_page_retries", 2))
    target_id, open_error = _open_job_tab_with_retry(job["url"], stop_event, retries=open_retries)
    if not target_id:
        if open_error == "stopped":
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
        if open_error == "browser_disconnected":
            return {
                "success": False,
                "error": "browser_disconnected",
                "history_detail": BOSS_CONTACT_FAILURE_MESSAGES["browser_disconnected"],
                "skip_backoff": True,
            }, None
        return {"success": False, "error": "open_page_failed", "history_detail": "无法打开页面", "skip_backoff": True}, None

    if _stop_requested(stop_event):
        close_tab(target_id)
        return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    browse_min = throttle_config.get("browse_duration_min", 15)
    browse_max = throttle_config.get("browse_duration_max", 30)
    if throttle_config.get("browse_before_greet", True):
        # 先确认页面是否正常就绪，遇到登录失效/风控/下架提前中止，再补足拟人浏览时长。
        precheck = _wait_for_job_page_ready(target_id, stop_event, job_url=job["url"])
        precheck_error = str(precheck.get("error") or "")
        if precheck_error == "stopped":
            close_tab(target_id)
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
        if precheck_error in BOSS_CONTACT_TERMINAL_ERRORS:
            close_tab(target_id)
            diag_hint = _format_contact_diagnostic(precheck)
            if diag_hint:
                console.print(f"[yellow]    ! 岗位页预检诊断 ({precheck_error}): {diag_hint}[/yellow]")
            detail = BOSS_CONTACT_FAILURE_MESSAGES[precheck_error]
            if diag_hint:
                detail = f"{detail}（{diag_hint}）"
            return {
                "success": False,
                "error": precheck_error,
                "history_detail": detail,
                "skip_backoff": precheck_error not in {"captcha", "rate_limit", "blocked"},
            }, None
        browse_time = random.uniform(browse_min, browse_max)
        remaining_browse = max(3.0, browse_time - float(precheck.get("elapsed") or 0.0))
        if _sleep_or_stop(remaining_browse, stop_event):
            close_tab(target_id)
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    chat_button_attempts = int(throttle_config.get("_chat_button_attempts", 30))
    result1a = _click_chat_button(target_id, stop_event, chat_button_attempts, job_url=job["url"])
    if not result1a.get("success"):
        close_tab(target_id)
        error = result1a.get("error")
        if error == "stopped":
            return result1a, None
        if error not in BOSS_CONTACT_FAILURE_MESSAGES:
            error = "boss_page_read_failed"
        diag_hint = _format_contact_diagnostic(result1a)
        if diag_hint:
            console.print(f"[yellow]    ! 沟通按钮定位诊断 ({error}): {diag_hint}[/yellow]")
        detail = BOSS_CONTACT_FAILURE_MESSAGES[error]
        if diag_hint:
            detail = f"{detail}（{diag_hint}）"
        return {
            "success": False,
            "error": error,
            "history_detail": detail,
            "skip_backoff": error not in {"captcha", "rate_limit", "blocked"},
        }, None

    if _sleep_or_stop(4, stop_event):
        close_tab(target_id)
        return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    popup_result = _handle_greet_popup(target_id, greeting, result1a)
    if not popup_result.get("success"):
        return popup_result, target_id
    contact_action = str(popup_result.get("action") or "no_popup")

    navigation_attempts = int(throttle_config.get("_chat_navigation_attempts", 20))
    chat_ready = _wait_for_chat_page(
        target_id,
        stop_event,
        navigation_attempts,
        job,
        excluded_target_ids=existing_target_ids,
    )
    if chat_ready.get("success"):
        target_id = _adopt_chat_target(target_id, chat_ready)
    if chat_ready.get("error") == "stopped":
        return chat_ready, None

    # 若按钮带有合法的聊天页 redirect-url 但点击未自动跳转，直接在后台导航进入该会话页。
    if (
        not chat_ready.get("success")
        and contact_action not in {"first_contact_submitted", "startchat_redirected"}
        and _navigate_to_chat_redirect(target_id, result1a)
    ):
        console.print("[yellow]    ! 沟通按钮未自动跳转，改用按钮内置聊天地址在后台直跳[/yellow]")
        chat_ready = _wait_for_chat_page(
            target_id,
            stop_event,
            navigation_attempts,
            job,
            excluded_target_ids=existing_target_ids,
        )
        if chat_ready.get("success"):
            target_id = _adopt_chat_target(target_id, chat_ready)
        if chat_ready.get("error") == "stopped":
            return chat_ready, None

    if not chat_ready.get("success") and contact_action not in {
        "first_contact_submitted",
        "startchat_redirected",
    }:
        console.print("[yellow]    ! 沟通按钮未跳转聊天页，尝试真实点击兜底[/yellow]")
        click_target = CHAT_BUTTON_SELECTOR
        bx, by = result1a.get("x"), result1a.get("y")
        if isinstance(bx, (int, float)) and isinstance(by, (int, float)) and bx > 0 and by > 0:
            click_target = f"{bx:.1f},{by:.1f}"
        if click_at(target_id, click_target):
            if _sleep_or_stop(1.5, stop_event):
                close_tab(target_id)
                return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
            popup_result = _handle_greet_popup(target_id, greeting, result1a)
            if not popup_result.get("success"):
                return popup_result, target_id
            contact_action = str(popup_result.get("action") or "no_popup")
            chat_ready = _wait_for_chat_page(
                target_id,
                stop_event,
                navigation_attempts,
                job,
                excluded_target_ids=existing_target_ids,
            )
            if chat_ready.get("success"):
                target_id = _adopt_chat_target(target_id, chat_ready)
            if chat_ready.get("error") == "stopped":
                return chat_ready, None

    if not chat_ready.get("success"):
        if contact_action == "first_contact_submitted":
            if _verify_greeting_in_chat_list(job, greeting, stop_event):
                close_tab(target_id)
                return {
                    "success": True,
                    "verified": True,
                    "first_contact": True,
                    "verified_from_chat_list": True,
                }, None
            return {
                "success": False,
                "error": "first_contact_navigation_unverified",
                "history_detail": "首次招呼语已经提交，但未能进入对应会话验证结果；为避免重复发送，请人工检查",
                "skip_backoff": True,
            }, target_id
        return {
            "success": False,
            "error": "no_chat_input",
            "history_detail": "发送失败: 未进入具体聊天会话，可能是BOSS继续沟通跳转失败",
            "skip_backoff": True,
        }, target_id

    verification_attempts = int(throttle_config.get("_send_verification_attempts", 20))
    if contact_action == "first_contact_submitted":
        for _ in range(max(1, verification_attempts)):
            if _sleep_or_stop(0.5, stop_event):
                close_tab(target_id)
                return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
            delivery_state = _message_delivery_state(target_id, greeting)
            if delivery_state == "failed":
                return {
                    "success": False,
                    "error": "first_contact_send_rejected",
                    "history_detail": "首次沟通招呼语被标记为发送失败",
                    "skip_backoff": True,
                }, target_id
            if delivery_state == "delivered":
                if _sleep_or_stop(2, stop_event):
                    close_tab(target_id)
                    return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
                if _message_delivery_state(target_id, greeting) == "delivered":
                    close_tab(target_id)
                    return {
                        "success": True,
                        "verified": True,
                        "first_contact": True,
                    }, None
                if _verify_greeting_in_chat_list(job, greeting, stop_event):
                    close_tab(target_id)
                    return {
                        "success": True,
                        "verified": True,
                        "first_contact": True,
                        "verified_from_chat_list": True,
                    }, None
                return {
                    "success": False,
                    "error": "first_contact_send_not_stable",
                    "history_detail": "首次招呼语曾出现但未稳定保留在会话中",
                    "skip_backoff": True,
                }, target_id
        if _verify_greeting_in_chat_list(job, greeting, stop_event):
            close_tab(target_id)
            return {
                "success": True,
                "verified": True,
                "first_contact": True,
                "verified_from_chat_list": True,
            }, None
        return {
            "success": False,
            "error": "first_contact_delivery_unverified",
            "history_detail": "首次招呼语已提交，但会话中未确认对应消息；为避免重复发送，请人工检查",
            "skip_backoff": True,
        }, target_id

    existing_state = _message_delivery_state(target_id, greeting)
    if existing_state == "delivered":
        close_tab(target_id)
        return {"success": True, "already_present": True, "verified": True}, None
    if existing_state in {"pending", "failed"}:
        return {
            "success": False,
            "error": f"existing_message_{existing_state}",
            "history_detail": f"会话中已有状态为 {existing_state} 的相同消息，请人工检查",
            "skip_backoff": True,
        }, target_id

    submit_result = _submit_chat_message_background(target_id, greeting)
    if not submit_result.get("success"):
        # 回退到真实输入前再检查一次会话状态，防止上一策略已发出而造成重复发送。
        if _message_delivery_state(target_id, greeting) == "delivered":
            close_tab(target_id)
            return {"success": True, "verified": True}, None
        input_result = _fill_chat_input(target_id, greeting)
        if not input_result.get("success"):
            return input_result, target_id
        if input_result.get("disabled"):
            return {
                "success": False,
                "error": "send_button_unavailable",
                "history_detail": "招呼语已填入，但发送按钮不可用，未标记成功",
                "skip_backoff": True,
            }, target_id
        if not click_at(target_id, ".btn-send:not(.disabled)"):
            dom_clicked = _parse_js_result(evaluate(target_id, """
            (() => {
                const btn = document.querySelector('.btn-send:not(.disabled)');
                if (!btn || btn.disabled) return JSON.stringify({success: false});
                btn.click();
                return JSON.stringify({success: true});
            })()
            """))
            if not dom_clicked.get("success"):
                return {
                    "success": False,
                    "error": "send_button_click_failed",
                    "history_detail": "招呼语已填入，但发送按钮点击失败，未标记成功",
                    "skip_backoff": True,
                }, target_id

    for _ in range(max(1, verification_attempts)):
        if _sleep_or_stop(0.5, stop_event):
            close_tab(target_id)
            return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
        delivery_state = _message_delivery_state(target_id, greeting)
        if delivery_state == "failed":
            return {
                "success": False,
                "error": "send_rejected_after_click",
                "history_detail": "BOSS 将消息标记为发送失败，未记录为已发送",
                "skip_backoff": True,
            }, target_id
        if delivery_state == "delivered":
            if _sleep_or_stop(2, stop_event):
                close_tab(target_id)
                return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None
            if _message_delivery_state(target_id, greeting) == "delivered":
                close_tab(target_id)
                return {"success": True, "verified": True}, None
            if _verify_greeting_in_chat_list(job, greeting, stop_event):
                close_tab(target_id)
                return {
                    "success": True,
                    "verified": True,
                    "verified_from_chat_list": True,
                }, None
            return {
                "success": False,
                "error": "send_not_stable",
                "history_detail": "消息曾出现但未稳定保留在会话中，未记录为已发送",
                "skip_backoff": True,
            }, target_id

    if _verify_greeting_in_chat_list(job, greeting, stop_event):
        close_tab(target_id)
        return {
            "success": True,
            "verified": True,
            "verified_from_chat_list": True,
        }, None

    return {
        "success": False,
        "error": "send_not_confirmed",
        "history_detail": "已点击发送，但会话中未确认对应招呼语，未记录为已发送",
        "skip_backoff": True,
    }, target_id


def send_greetings(config: dict, force: bool = False, db_path=None) -> int:
    """Send generated greetings. Returns count of successfully sent.

    ``db_path`` lets web callers pin the runtime database; without it the
    module-level default (CWD-relative) is used for CLI compatibility.
    """
    throttle_config = dict(config.get("throttle", {}))
    db = get_db(db_path)
    stop_event = config.get("_workbench_stop_event")
    workbench_job_ids = {str(job_id) for job_id in config.get("_workbench_job_ids", [])}
    send_report = {
        "requested_count": len(workbench_job_ids),
        "eligible_count": 0,
        "scheduled_count": 0,
        "attempted_count": 0,
        "sent_count": 0,
        "failed_count": 0,
        "deferred_count": len(workbench_job_ids),
        "quota_deferred_count": 0,
        "already_sent": 0,
        "daily_limit": 0,
        "remaining_quota": 0,
        "stop_reason": None,
    }
    # Keep the integer return value for CLI/backward compatibility while giving
    # the web workflow enough detail to distinguish failures from quota deferrals.
    config["_workbench_send_report"] = send_report
    if isinstance(stop_event, Event):
        throttle_config["_workbench_stop_event"] = stop_event
    access_guard = PlatformAccessGuard(db, config, "send")
    throttle_config["_platform_access_guard"] = access_guard
    try:
        access_guard.ensure_unlocked()
    except PlatformSafetyStop as exc:
        send_report["stop_reason"] = exc.reason
        console.print("[yellow]为了账户安全，平台风险冷却尚未结束，已停止投递[/yellow]")
        db.close()
        return 0

    # Anti-ban: random day off (可通过 --force 跳过)
    day_off_prob = throttle_config.get("day_off_probability", 0.05)
    if not force and should_take_day_off(day_off_prob):
        console.print("[yellow]🎲 今日随机休息（防检测），跳过发送[/yellow]")
        add_risk_event(db, "day_off", "随机休息日")
        send_report["stop_reason"] = "day_off"
        db.close()
        return 0

    jobs = get_jobs_ready_to_send(db)
    type_blocked = [job for job in jobs if internship_rejection(job, config)]
    send_report["employment_blocked_ids"] = [str(job["id"]) for job in type_blocked]
    for job in type_blocked:
        console.print(f"[yellow]跳过岗位：{job.get('title', '')}（{internship_rejection(job, config)}）[/yellow]")
    jobs = [job for job in jobs if not internship_rejection(job, config)]
    # Review choices made during generation require a separate send confirmation.
    pending_review_ids = config.get("_workbench_pending_review_ids", set())
    jobs = [job for job in jobs if str(job["id"]) not in pending_review_ids]
    if workbench_job_ids:
        jobs = [job for job in jobs if str(job["id"]) in workbench_job_ids]
    unsupported_jobs = [
        job for job in jobs
        if not platform_supports(str(job.get("source_platform") or "boss"), "deliver")
    ]
    if unsupported_jobs:
        send_report["unsupported_platform_ids"] = [str(job["id"]) for job in unsupported_jobs]
        for job in unsupported_jobs:
            console.print(f"[yellow]跳过岗位：{job.get('company', '')}｜{job.get('title', '')}（来源平台未提供发送适配器）[/yellow]")
        jobs = [job for job in jobs if job not in unsupported_jobs]
    send_report["eligible_count"] = len(jobs)
    send_report["deferred_count"] = len(workbench_job_ids) if workbench_job_ids else len(jobs)

    if not jobs:
        console.print("[yellow]没有已生成招呼语的待发送岗位，请先运行 offerpilot greet[/yellow]")
        send_report["stop_reason"] = "no_ready_jobs"
        db.close()
        return 0

    # Check daily limit
    daily_limit = throttle_config.get("daily_limit", 30)
    interval_min = throttle_config.get("interval_min", 60)
    interval_max = throttle_config.get("interval_max", 180)

    # Count today's sent in local time; ``created_at`` is stored in UTC, so a
    # plain date comparison would reset the quota at 08:00 local time.
    today_sent = db.execute(
        "SELECT COUNT(*) as cnt FROM history WHERE action='sent'"
        " AND datetime(created_at,'localtime') >= datetime('now','localtime','start of day')"
    ).fetchone()
    already_sent = today_sent["cnt"] if today_sent else 0

    remaining_quota = daily_limit - already_sent
    send_report["already_sent"] = already_sent
    send_report["daily_limit"] = daily_limit
    send_report["remaining_quota"] = max(remaining_quota, 0)
    if remaining_quota <= 0:
        console.print(f"[yellow]今日已达发送上限 ({daily_limit})[/yellow]")
        send_report["quota_deferred_count"] = len(jobs)
        send_report["stop_reason"] = "daily_limit"
        db.close()
        return 0

    jobs_to_send = jobs[:remaining_quota]
    send_report["scheduled_count"] = len(jobs_to_send)
    send_report["quota_deferred_count"] = max(len(jobs) - len(jobs_to_send), 0)
    if send_report["quota_deferred_count"]:
        send_report["stop_reason"] = "daily_limit"
    throttle = RequestThrottle(delay_min=interval_min, delay_max=interval_max)
    backoff = ProgressiveBackoff()
    sent_count = 0
    workbench_log = config.get("_workbench_log")

    console.print(f"[bold]准备发送 {len(jobs_to_send)} 条招呼语[/bold] (今日已发 {already_sent}/{daily_limit})")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        console=console
    ) as progress:
        task = progress.add_task("发送中", total=len(jobs_to_send))

        for index, job in enumerate(jobs_to_send):
            if _stop_requested(stop_event):
                console.print("[yellow]已请求停止，结束发送[/yellow]")
                send_report["stop_reason"] = "stopped"
                break

            current_job = f"{job.get('company') or '公司未知'}｜{job.get('title') or '职位未知'}"
            next_job = jobs_to_send[index + 1] if index + 1 < len(jobs_to_send) else None
            next_label = (
                f"下一条：{next_job.get('company') or '公司未知'}｜{next_job.get('title') or '职位未知'}"
                if next_job else "下一条：无"
            )

            # Wait between sends (except first)
            if sent_count > 0:
                if callable(workbench_log):
                    workbench_log(
                        f"招呼语进度 {index + 1}/{len(jobs_to_send)}\n等待发送：{current_job}\n{next_label}"
                    )
                progress.update(task, description="等待间隔...")
                if throttle.wait(stop_event):
                    console.print("[yellow]已请求停止，结束发送[/yellow]")
                    send_report["stop_reason"] = "stopped"
                    break

            activity_guard = config.get("_workbench_greeting_activity")
            with activity_guard(job["id"], "sending") if callable(activity_guard) else nullcontext(True) as acquired:
                if not acquired:
                    progress.update(task, advance=1)
                    continue
                if callable(activity_guard):
                    row = db.execute("SELECT * FROM jobs WHERE id = ? AND deleted_at IS NULL", (job["id"],)).fetchone()
                    if row is None or row["status"] not in {"ready", "approved"} or row["greeting_selection"] == "pending":
                        progress.update(task, advance=1)
                        continue
                    job = dict(row)
                greeting = job.get("greeting", "")
                if not greeting:
                    update_job_status(db, job["id"], "error")
                    update_job_last_error(db, job["id"], "该岗位没有已生成的招呼语，无法发送", "no_greeting")
                    send_report["attempted_count"] += 1
                    send_report["failed_count"] += 1
                    progress.update(task, advance=1)
                    continue

                if callable(workbench_log):
                    workbench_log(
                        f"招呼语进度 {index + 1}/{len(jobs_to_send)}\n正在发送：{current_job}\n{next_label}"
                    )
                progress.update(task, description=f"发送: {job['company'][:10]} - {job['title'][:15]}")

                result_data, failed_target_id = _send_greeting_once(job, greeting, throttle_config)
                if result_data.get("error") == "stopped":
                    send_report["stop_reason"] = "stopped"
                    break
                if result_data.get("error") == "no_chat_input" and failed_target_id:
                    console.print("[yellow]    ! 未进入具体聊天会话，重新打开岗位页再试一次[/yellow]")
                    close_tab(failed_target_id)
                    result_data, failed_target_id = _send_greeting_once(job, greeting, throttle_config)
                    if result_data.get("error") == "stopped":
                        send_report["stop_reason"] = "stopped"
                        break

                send_report["attempted_count"] += 1

                if not result_data.get("success"):
                    console.print(f"[yellow]    ! 发送失败，已记录并关闭任务页面: {result_data.get('error', 'unknown')}[/yellow]")
                    if failed_target_id:
                        close_tab(failed_target_id)
                        failed_target_id = None

                if result_data.get("success"):
                    throttle.mark()
                    update_job_status(db, job["id"], "sent")
                    update_job_last_error(db, job["id"], "")
                    # 智联发出的是平台预置招呼语，历史里记平台实际发送的文字。
                    add_history(db, job["id"], "sent", str(result_data.get("sent_text") or greeting)[:50])
                    sent_count += 1
                    send_report["sent_count"] = sent_count
                    backoff.record_success()
                else:
                    error = result_data.get("error", "unknown")
                    if error in {"daily_platform_page_limit", "persistent_risk_lock"}:
                        send_report["stop_reason"] = error
                        console.print("[yellow]为了账户安全，已达到平台页面访问上限或仍处于风险冷却，停止投递[/yellow]")
                        break
                    send_report["failed_count"] += 1
                    history_detail = result_data.get("history_detail", f"发送失败: {error}")
                    update_job_status(db, job["id"], "error")
                    update_job_last_error(db, job["id"], history_detail, error)
                    add_history(db, job["id"], "error", history_detail)
                    if error in {"login_required", "browser_disconnected"}:
                        send_report["stop_reason"] = error
                        break
                    if result_data.get("skip_backoff"):
                        progress.update(task, advance=1)
                        continue

                    throttle.mark()

                    # Progressive backoff on errors
                    pause_duration = backoff.record_error()
                    add_risk_event(db, "send_error", f"{error} (连续{backoff._consecutive_errors}次)")

                    # If we encounter rate limiting, stop immediately
                    if error in ["captcha", "rate_limit", "blocked"]:
                        console.print(f"\n[red]⚠ 检测到风控信号: {error}，安全暂停[/red]")
                        add_risk_event(db, error, f"触发风控: {error}")
                        lock_minutes = config.get("safety", {}).get("risk_lock_minutes", 10)
                        try:
                            lock_minutes = max(int(lock_minutes), 1)
                        except (TypeError, ValueError):
                            lock_minutes = 10
                        set_platform_safety_lock(db, error, minutes=lock_minutes)
                        send_report["stop_reason"] = error
                        break

                    # If too many consecutive errors, pause
                    if backoff.should_pause_long:
                        console.print(f"\n[red]⚠ 连续错误过多，暂停 {int(pause_duration/60)} 分钟[/red]")
                        add_risk_event(db, "backoff_pause", f"暂停{int(pause_duration)}秒")
                        lock_minutes = config.get("safety", {}).get("risk_lock_minutes", 10)
                        try:
                            lock_minutes = max(int(lock_minutes), 1)
                        except (TypeError, ValueError):
                            lock_minutes = 10
                        set_platform_safety_lock(db, "consecutive_errors", minutes=lock_minutes)
                        send_report["stop_reason"] = "consecutive_errors"
                        break
                    elif pause_duration > 0:
                        console.print(f"\n[yellow]  错误退避: 额外等待 {int(pause_duration)}秒[/yellow]")
                        if _sleep_or_stop(pause_duration, stop_event):
                            send_report["stop_reason"] = "stopped"
                            break

                progress.update(task, advance=1)

    console.print(f"\n[green]✓ 成功发送 {sent_count} 条[/green]")
    report_total = len(workbench_job_ids) if workbench_job_ids else len(jobs)
    send_report["sent_count"] = sent_count
    send_report["deferred_count"] = max(
        report_total - sent_count - send_report["failed_count"],
        0,
    )
    db.close()
    return sent_count
