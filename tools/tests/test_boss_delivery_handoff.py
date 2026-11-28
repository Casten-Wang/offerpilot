"""Post-send navigation is separate from submitting a delivery."""

from contextlib import nullcontext
from pathlib import Path
import sys
from threading import Event, get_ident
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "web"), str(ROOT / "tools"), str(ROOT / "vendor/offerpilot/src")]

import offerpilot_runtime as runtime
from offerpilot.executor import monitor, sender
from offerpilot.web import server as vendor
from offerpilot.web.tasks import WorkbenchTask


class BossDeliveryHandoffTests(unittest.TestCase):
    def test_sender_waits_for_the_job_page_and_stops_at_a_platform_challenge(self):
        url = "https://www.zhipin.com/job_detail/confirmed.html"
        checks = iter((None, {"success": False, "error": "job_page_loading"},
                       {"success": False, "error": "captcha"}))
        with patch.object(sender, "evaluate", side_effect=lambda *_: next(checks)) as evaluate, patch.object(
            sender, "_sleep_or_stop", return_value=False,
        ) as wait:
            result = sender._click_chat_button("tab", None, attempts=5, job_url=url)
        self.assertEqual(result["error"], "captcha")
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual(wait.call_count, 2)

    def test_precontact_failure_preserves_stop_and_detailed_errors(self):
        job = {"source_platform": "boss", "url": "https://www.zhipin.com/job_detail/confirmed.html"}
        cases = {"no_response": "boss_page_read_failed", "job_page_loading": "job_page_loading", "stopped": "stopped",
                 "job_page_wrong_target": "job_page_wrong_target", "login_required": "login_required", "captcha": "captcha"}
        for source, expected in cases.items():
            with self.subTest(error=source), patch.object(sender, "get_page_targets", return_value=[]), patch.object(
                sender, "new_tab", return_value="tab",
            ), patch.object(sender, "close_tab") as close, patch.object(
                sender, "_click_chat_button", return_value={"success": False, "error": source, "skip_backoff": True},
            ), patch.object(sender, "_handle_greet_popup") as submit:
                result, tab = sender._send_greeting_once(job, "虚构招呼语", {"browse_before_greet": False})
                self.assertIsNone(tab)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"], expected)
                self.assertEqual(result["skip_backoff"], source != "captcha")
                close.assert_called_once_with("tab")
                submit.assert_not_called()

    def test_sent_chat_load_check_stays_on_the_browser_worker(self):
        owner_thread = get_ident()

        def wait_for_tab(tab, *, timeout):
            self.assertEqual(get_ident(), owner_thread)
            self.assertEqual((tab, timeout), ("tab", 10))
            return True

        with patch.object(monitor, "_open_monitor_tab", return_value="tab"), patch.object(
            monitor, "_wait_or_stop", return_value=False,
        ), patch.object(monitor, "wait_for_load", side_effect=wait_for_tab) as wait, patch.object(
            monitor, "_wait_for_page_or_stop", side_effect=AssertionError("handoff must keep browser ownership"),
        ), patch.object(monitor, "_inspect_monitor_page"), patch.object(
            monitor, "evaluate", return_value={"success": True},
        ):
            tab = monitor._open_conversation_from_chat_list(
                {"company": "虚构公司"}, {}, allow_company_only=False, expected_greeting="虚构招呼语",
            )
        wait.assert_called_once()
        self.assertEqual(tab, "tab")

    def test_only_single_workbench_boss_batch_gets_the_handoff(self):
        for platforms in (("boss",), ("zhilian",), ("boss", "boss")):
            with self.subTest(platforms=platforms):
                jobs = [
                    {"id": str(index), "source_platform": platform, "status": "ready",
                     "greeting": "虚构招呼语", "greeting_selection": "reviewed"}
                    for index, platform in enumerate(platforms)
                ]
                server = MagicMock()
                server.load_config.return_value = {}
                server.task_runner.start.return_value = {"id": "task"}
                with patch.object(runtime, "load_backend", return_value=server), patch(
                    "offerpilot.db.get_active_platform_safety_lock", return_value=None,
                ), patch("offerpilot.db.query_jobs", return_value=(jobs, len(jobs))):
                    runtime.start_deliver_task([job["id"] for job in jobs])
                config = server.task_runner.start.call_args.args[1]
                if platforms == ("boss",):
                    self.assertIs(config["_workbench_open_sent_conversation"], runtime.open_sent_boss_conversation)
                else:
                    self.assertNotIn("_workbench_open_sent_conversation", config)

    def test_worker_hands_off_only_after_a_successful_send(self):
        for sent_count, cancelled in ((0, False), (1, False), (1, True)):
            with self.subTest(sent_count=sent_count, cancelled=cancelled):
                task = WorkbenchTask(id="send", mode="deliver", label="虚构申请")
                open_chat = MagicMock(return_value=True)
                config = {"_workbench_job_ids": ["job"], "_workbench_skip_greeting": True,
                          "_workbench_open_sent_conversation": open_chat}

                def send(_config, **kwargs):
                    open_chat.assert_not_called()
                    if cancelled:
                        task.stop_requested.set()
                    return sent_count

                with patch("offerpilot.executor.sender.send_greetings", side_effect=send):
                    vendor._execute_deliver_batch(task, config)

                self.assertEqual(task.metrics["send_success"], sent_count)
                if sent_count and not cancelled:
                    open_chat.assert_called_once_with("job", task.stop_requested)
                    self.assertEqual(task.progress["boss_conversation"], "opened")
                else:
                    open_chat.assert_not_called()

    def test_failed_handoff_preserves_the_successful_send(self):
        task = WorkbenchTask(id="send", mode="deliver", label="虚构申请")
        with patch("offerpilot.executor.sender.send_greetings", return_value=1):
            vendor._execute_deliver_batch(task, {
                "_workbench_job_ids": ["job"], "_workbench_skip_greeting": True,
                "_workbench_open_sent_conversation": MagicMock(side_effect=RuntimeError("browser disconnected")),
            })
        self.assertEqual(task.metrics["send_success"], 1)
        self.assertEqual(task.progress["boss_conversation"], "unavailable")

    def test_existing_sent_conversation_is_verified_before_activation(self):
        job = {"id": "job", "company": "虚构公司", "source_platform": "boss",
               "status": "sent", "greeting": "这是已发送的虚构消息"}
        server = MagicMock()
        server.DATA_DIR = Path("fictional")
        server.get_db.return_value.execute.return_value.fetchone.return_value = job
        for message_state in ("delivered", "failed"):
            with self.subTest(message_state=message_state):
                monitor = MagicMock()
                monitor._open_conversation_from_chat_list.return_value = "tab"
                stop = Event()
                with patch.object(runtime, "load_backend", return_value=server), patch.object(
                    runtime, "_runtime_config", return_value={},
                ), patch.object(runtime, "_monitor", return_value=monitor), patch(
                    "offerpilot.browser.ownership.browser_execution", return_value=nullcontext(),
                ), patch("offerpilot.executor.sender._message_delivery_state", return_value=message_state) as verify, patch(
                    "offerpilot.browser.client.RuntimeClient",
                ) as browser, patch.object(stop, "wait", return_value=False):
                    browser.return_value.activate_tab.return_value = True
                    opened = runtime.open_sent_boss_conversation("job", stop)

                self.assertEqual(opened, message_state == "delivered")
                self.assertEqual(monitor._open_conversation_from_chat_list.call_args.kwargs,
                                 {"allow_company_only": False, "expected_greeting": job["greeting"]})
                verify.assert_called_with("tab", job["greeting"])
                if opened:
                    browser.return_value.activate_tab.assert_called_once_with("tab")
                    monitor.close_tab.assert_not_called()
                else:
                    browser.return_value.activate_tab.assert_not_called()
                    monitor.close_tab.assert_called_once_with("tab")
