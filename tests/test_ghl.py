import os
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("META_APP_SECRET", "unit-test-secret")
os.environ.setdefault("FLASK_SECRET_KEY", "unit-test-flask-key")

import app as grader  # noqa: E402
import ghl  # noqa: E402
import storage  # noqa: E402
from flask import session  # noqa: E402

EMAIL = "grade-lead@example.com"
WEBHOOK = "https://hooks.example.test/inbound-do-not-log"
ACCOUNT_ID = "act_55443322"
ACCESS_TOKEN = "user-access-token-not-for-logs"


def _json(payload, status_code=200):
    response = mock.Mock(status_code=status_code)
    response.json.return_value = payload
    response.text = "response-body-do-not-log"
    return response


class GradeWebhookTests(unittest.TestCase):
    def setUp(self):
        self._url = os.environ.get("GHL_GRADE_WEBHOOK_URL")
        self._code = os.environ.get("META_CAPI_TEST_EVENT_CODE")
        os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)
        os.environ.pop("META_CAPI_TEST_EVENT_CODE", None)
        self.client = grader.app.test_client()

    def tearDown(self):
        if self._url is None:
            os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)
        else:
            os.environ["GHL_GRADE_WEBHOOK_URL"] = self._url
        if self._code is None:
            os.environ.pop("META_CAPI_TEST_EVENT_CODE", None)
        else:
            os.environ["META_CAPI_TEST_EVENT_CODE"] = self._code

    def test_payload_shape(self):
        categories = [
            {"name": "Budget Capacity & Structure", "score": 45},
            {"name": "Creative Volume & Variety", "score": 80},
            {"name": "Overall System Alignment", "score": 40},
        ]
        payload = ghl.grade_payload(EMAIL, 62, ghl.top_issue(categories))
        self.assertEqual(
            payload,
            {
                "email": EMAIL,
                "score": 62,
                "top_issue": "Budget Capacity & Structure",
                "tags": ["grader completed"],
            },
        )
        self.assertNotIn("report", payload)
        self.assertNotIn("url", payload)
        healthy = [
            {"name": "Budget Capacity & Structure", "score": 85},
            {"name": "Creative Volume & Variety", "score": 80},
            {"name": "Overall System Alignment", "score": 50},
        ]
        self.assertEqual(ghl.top_issue(healthy), "")

    def test_no_data_grade_is_skipped(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        with mock.patch.object(ghl.requests, "post") as post:
            with self.assertLogs("ghl", level="INFO") as logs:
                self.assertFalse(ghl.schedule_grade(EMAIL, 40, "", has_data=False))
        post.assert_not_called()
        self.assertIn("skipped: no data", "\n".join(logs.output))
        self.assertNotIn(EMAIL, "\n".join(logs.output))
        self.assertNotIn(WEBHOOK, "\n".join(logs.output))

    def test_unset_url_makes_no_call_and_logs_no_url(self):
        with mock.patch.object(ghl.requests, "post") as post:
            with self.assertLogs("ghl", level="INFO") as logs:
                self.assertFalse(ghl.schedule_grade(EMAIL, 70, "Creative Fatigue & Stability"))
        post.assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("GHL grade webhook disabled", text)
        self.assertNotIn("http", text)
        self.assertNotIn(EMAIL, text)

    def test_test_grade_and_missing_email_are_skipped(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        with mock.patch.object(ghl.requests, "post") as post:
            with self.assertLogs("ghl", level="INFO") as logs:
                self.assertFalse(ghl.schedule_grade("", 70, "Signal Quality"))
                self.assertFalse(ghl.schedule_grade("Jordan+Test@example.com", 70, "Signal Quality"))
            os.environ["META_CAPI_TEST_EVENT_CODE"] = "TEST123"
            with self.assertLogs("ghl", level="INFO") as test_logs:
                self.assertFalse(ghl.schedule_grade(EMAIL, 70, "Signal Quality"))
        post.assert_not_called()
        self.assertIn("skipped: no email", "\n".join(logs.output))
        self.assertIn("skipped: test grade", "\n".join(logs.output))
        self.assertIn("skipped: test grade", "\n".join(test_logs.output))
        self.assertNotIn(WEBHOOK, "\n".join(logs.output + test_logs.output))
        self.assertNotIn("Jordan+Test@example.com", "\n".join(logs.output))
        self.assertNotIn(EMAIL, "\n".join(test_logs.output))

    def test_failure_logs_type_or_status_and_hides_the_body(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK

        def explode(url, json=None, timeout=None):
            raise ghl.requests.Timeout("timed out " + WEBHOOK + " " + EMAIL)

        with mock.patch.object(ghl.time, "sleep") as sleep, \
                mock.patch.object(ghl.requests, "post", side_effect=explode):
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Creative Volume & Variety"))
        sleep.assert_called_once_with(2)
        text = "\n".join(logs.output)
        self.assertIn("error=Timeout", text)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)
        self.assertNotIn("hooks.example", text)

        failed = _json({"error": EMAIL, "url": WEBHOOK}, status_code=502)
        with mock.patch.object(ghl.time, "sleep"), \
                mock.patch.object(ghl.requests, "post", return_value=failed):
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Creative Volume & Variety"))
        text = "\n".join(logs.output)
        self.assertIn("status=502", text)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)
        self.assertNotIn("response-body-do-not-log", text)

    def _finish_grade(self, email):
        self.client.get("/start?email=" + email)
        self.client.get("/connect")
        with self.client.session_transaction() as sess:
            state = sess["oauth_state"]
        token = _json({"access_token": ACCESS_TOKEN})
        accounts = _json({"data": [{"id": ACCOUNT_ID, "name": "A", "account_status": 1}]})
        with mock.patch.object(grader.requests, "get", side_effect=[token, accounts]):
            self.client.get("/auth/meta/callback?code=abc&state=%s" % state)
        insights = _json({"data": [{"spend": "100", "clicks": "1", "ctr": "0.4", "frequency": "1"}]})
        ads = _json({"data": []})
        with mock.patch.object(grader.requests, "get", side_effect=[insights, ads]):
            created = self.client.post("/audit", data={"account_id": ACCOUNT_ID})
        self.assertEqual(created.status_code, 303, created.get_data(as_text=True))
        return created.headers["Location"].rsplit("/", 1)[1]

    def test_finished_grade_posts_once_and_not_for_a_shared_view(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        report_id = self._finish_grade(EMAIL)
        calls = []
        done = threading.Event()

        def capture(url, json=None, timeout=None):
            calls.append({"url": url, "json": json, "timeout": timeout})
            done.set()
            return _json({"ok": True})

        try:
            with mock.patch.object(ghl.requests, "post", capture):
                viewed = self.client.get("/report/" + report_id)
                self.assertTrue(done.wait(2))
                again = self.client.get("/report/" + report_id)
                stranger = grader.app.test_client()
                shared = stranger.get("/report/" + report_id)
                time.sleep(0.05)
        finally:
            os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)

        self.assertEqual(viewed.status_code, 200)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(shared.status_code, 200)
        self.assertNotIn("GraderGradeView", shared.get_data(as_text=True))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], WEBHOOK)
        self.assertEqual(calls[0]["timeout"], 5)
        body = calls[0]["json"]
        self.assertEqual(set(body), {"email", "score", "top_issue", "tags"})
        self.assertEqual(body["email"], EMAIL)
        self.assertEqual(body["tags"], ["grader completed"])
        self.assertIsInstance(body["score"], int)
        self.assertEqual(body["top_issue"], "Creative Volume & Variety")
        self.assertNotIn(report_id, str(body))

    def test_webhook_error_does_not_break_the_report(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        report_id = self._finish_grade(EMAIL)

        def explode(url, json=None, timeout=None):
            raise RuntimeError(WEBHOOK + " " + EMAIL)

        try:
            with mock.patch.object(ghl.requests, "post", side_effect=explode):
                viewed = self.client.get("/report/" + report_id)
        finally:
            os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)
        self.assertEqual(viewed.status_code, 200)
        self.assertIn("Your Meta Ads Grade", viewed.get_data(as_text=True))

    def test_retries_5xx_once_then_succeeds(self):
        responses = [
            _json({"error": EMAIL}, status_code=503),
            _json({"ok": True}, status_code=200),
        ]
        with mock.patch.object(ghl.time, "sleep") as sleep, \
                mock.patch.object(ghl.requests, "post", side_effect=responses) as post:
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Signal Quality"))
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(2)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("status=503"), 1)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)

    def test_retries_timeout_once_then_succeeds(self):
        responses = [
            ghl.requests.Timeout("timed out " + WEBHOOK + " " + EMAIL),
            _json({"ok": True}, status_code=200),
        ]
        with mock.patch.object(ghl.time, "sleep") as sleep, \
                mock.patch.object(ghl.requests, "post", side_effect=responses) as post:
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Signal Quality"))
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(2)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("error=Timeout"), 1)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)

    def test_4xx_is_not_retried(self):
        failed = _json({"error": EMAIL}, status_code=422)
        with mock.patch.object(ghl.time, "sleep") as sleep, \
                mock.patch.object(ghl.requests, "post", return_value=failed) as post:
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Signal Quality"))
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("status=422", text)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)
        self.assertNotIn("response-body-do-not-log", text)

    def test_two_failures_do_not_break_the_report(self):
        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        report_id = self._finish_grade(EMAIL)
        calls = []
        sleeps = []
        entered_sleep = threading.Event()
        release = threading.Event()

        def fail(url, json=None, timeout=None):
            calls.append(url)
            raise ghl.requests.ConnectionError("refused " + WEBHOOK + " " + EMAIL)

        def hold_sleep(seconds):
            sleeps.append(seconds)
            entered_sleep.set()
            release.wait(2)

        try:
            with mock.patch.object(ghl.time, "sleep", hold_sleep), \
                    mock.patch.object(ghl.requests, "post", side_effect=fail):
                with self.assertLogs("ghl", level="WARNING") as logs:
                    viewed = self.client.get("/report/" + report_id)
                    self.assertEqual(viewed.status_code, 200)
                    self.assertIn("Your Meta Ads Grade", viewed.get_data(as_text=True))
                    self.assertTrue(entered_sleep.wait(2))
                    self.assertEqual(len(calls), 1)
                    release.set()
                    deadline = time.time() + 2
                    while time.time() < deadline and sum(
                        "error=ConnectionError" in line for line in logs.output
                    ) < 2:
                        threading.Event().wait(0.01)
        finally:
            release.set()
            os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)

        self.assertEqual(sleeps, [2])
        self.assertEqual(calls, [WEBHOOK, WEBHOOK])
        text = "\n".join(logs.output)
        self.assertEqual(text.count("error=ConnectionError"), 2)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)

    def test_claim_first_view_is_once_and_rejects_bad_ids(self):
        path = os.path.join(tempfile.mkdtemp(), "reports.sqlite")
        store = storage.SqliteReportStore(path)
        other = storage.SqliteReportStore(path)
        report_id = storage.new_opaque_id(16)
        self.assertFalse(store.claim_first_view("short"))
        self.assertFalse(store.claim_first_view("../" + report_id))
        self.assertTrue(store.claim_first_view(report_id))
        self.assertFalse(store.claim_first_view(report_id))
        self.assertFalse(other.claim_first_view(report_id))

        memory = storage.ReportStore()
        self.assertTrue(memory.claim_first_view(report_id))
        self.assertFalse(memory.claim_first_view(report_id))

        raced = []
        barrier = threading.Barrier(2)
        second_id = storage.new_opaque_id(16)

        def claim(store):
            barrier.wait(timeout=2)
            raced.append(store.claim_first_view(second_id))

        threads = [
            threading.Thread(target=claim, args=(store,)),
            threading.Thread(target=claim, args=(other,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sorted(raced), [False, True])

    def test_concurrent_first_views_schedule_once(self):
        path = os.path.join(tempfile.mkdtemp(), "reports.sqlite")
        grader.app.report_store = storage.SqliteReportStore(path)
        report = {
            "grade": "D",
            "score": 55,
            "insights": [{"spend": "10"}],
            "categories": [
                {"name": "Creative Volume & Variety", "score": 40, "notes": []},
                {"name": "Overall System Alignment", "score": 50, "notes": []},
            ],
            "summary": "x",
            "total_spend": 10,
            "account_key": "a" * 64,
        }
        report_id = grader.app.report_store.save(report)
        loaded = grader.app.report_store.get(report_id)
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []

        def first_view():
            try:
                with grader.app.test_request_context("/report/" + report_id):
                    session["owned_report_ids"] = [report_id]
                    session["email"] = EMAIL
                    session["grade_view_ids"] = {}
                    barrier.wait(timeout=2)
                    outcomes.append(grader._claim_grade_view(loaded, report_id))
            except Exception as exc:
                errors.append(exc)

        os.environ["GHL_GRADE_WEBHOOK_URL"] = WEBHOOK
        try:
            with mock.patch.object(grader.ghl, "schedule_grade", return_value=True) as ghl_send, \
                    mock.patch.object(grader.capi, "schedule_grade_view_event", return_value=True) as capi_send:
                threads = [threading.Thread(target=first_view) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)
                self.assertEqual(errors, [])
                self.assertEqual(ghl_send.call_count, 1)
                self.assertEqual(capi_send.call_count, 1)
        finally:
            os.environ.pop("GHL_GRADE_WEBHOOK_URL", None)
            grader.app.report_store = storage.open_report_store()

        claimed = [item for item in outcomes if item]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(len(outcomes), 2)


if __name__ == "__main__":
    unittest.main()
