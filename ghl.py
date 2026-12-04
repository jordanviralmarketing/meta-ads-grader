"""Notify GoHighLevel when a grade is finished.

The webhook URL is GHL_GRADE_WEBHOOK_URL. If it is unset, the call is skipped.
The URL is never logged. The lead email is sent to GHL so it can match the
contact, and it is never written to a log line.
"""

import logging
import os
import threading
import time

import requests

_log = logging.getLogger(__name__)
_RETRY_DELAY_SECONDS = 2


def webhook_url():
    value = os.environ.get("GHL_GRADE_WEBHOOK_URL")
    if value is None:
        return ""
    return value.strip()


def skip_reason(email, has_data=True):
    """Why this grade must not be sent, or '' when it should.

    A grade is a test when META_CAPI_TEST_EVENT_CODE is set, when the captured
    address contains jordan+test (the same skip the Conversions API uses), or
    when /start never stored an email. A grade with no campaign rows is no data.
    """
    if not has_data:
        return "no data"
    if not isinstance(email, str) or not email.strip():
        return "no email"
    if "jordan+test" in email.strip().lower():
        return "test grade"
    code = os.environ.get("META_CAPI_TEST_EVENT_CODE")
    if code is not None and code.strip():
        return "test grade"
    return ""


def top_issue(categories):
    """Short title of the weakest finding under 60. Alignment is not a finding.

    When every check is 60 or above there is no issue to name, so this is empty.
    """
    findings = [
        category
        for category in categories or []
        if isinstance(category, dict) and category.get("name") != "Overall System Alignment"
    ]
    weak = [category for category in findings if category.get("score", 101) < 60]
    if not weak:
        return ""
    weakest = min(weak, key=lambda category: category.get("score", 101))
    name = weakest.get("name")
    return name if isinstance(name, str) else ""


def grade_payload(email, score, issue):
    return {
        "email": email.strip().lower(),
        "score": score,
        "top_issue": issue,
        "tags": ["grader completed"],
    }


def _attempt(url, payload):
    """One POST. Returns (succeeded, retry). Retry is for timeout, connection error, or 5xx."""
    try:
        response = requests.post(url, json=payload, timeout=5)
    except Exception as exc:
        _log.warning("GHL grade webhook failed error=%s", type(exc).__name__)
        return False, isinstance(exc, (requests.Timeout, requests.ConnectionError))
    if 200 <= response.status_code < 300:
        return True, False
    _log.warning("GHL grade webhook failed status=%s", response.status_code)
    return False, 500 <= response.status_code < 600


def _post(url, payload):
    """POST on the background thread. One retry after 2 seconds. A 4xx is final."""
    succeeded, retry = _attempt(url, payload)
    if succeeded or not retry:
        return
    time.sleep(_RETRY_DELAY_SECONDS)
    _attempt(url, payload)


def schedule_grade(email, score, issue, has_data=True):
    """POST the grade without delaying the report. False when nothing is sent."""
    if not webhook_url():
        _log.info("GHL grade webhook disabled")
        return False
    reason = skip_reason(email, has_data=has_data)
    if reason:
        _log.info("GHL grade webhook skipped: %s", reason)
        return False
    payload = grade_payload(email, score, issue)
    threading.Thread(
        target=_post,
        args=(webhook_url(), payload),
        daemon=True,
    ).start()
    return True
