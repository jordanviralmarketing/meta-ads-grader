import os
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("META_APP_SECRET", "unit-test-secret")
os.environ.setdefault("FLASK_SECRET_KEY", "unit-test-flask-key")

import app as grader  # noqa: E402
import ghl  # noqa: E402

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

        with mock.patch.object(ghl.requests, "post", side_effect=explode):
            with self.assertLogs("ghl", level="WARNING") as logs:
                ghl._post(WEBHOOK, ghl.grade_payload(EMAIL, 70, "Creative Volume & Variety"))
        text = "\n".join(logs.output)
        self.assertIn("error=Timeout", text)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn(WEBHOOK, text)
        self.assertNotIn("hooks.example", text)

        failed = _json({"error": EMAIL, "url": WEBHOOK}, status_code=502)
        with mock.patch.object(ghl.requests, "post", return_value=failed):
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


if __name__ == "__main__":
    unittest.main()
