"""Account-level Doppler errors must abort a V1 bulk send instead of
retrying every recipient.

Production incident (BulkSend 1920): Doppler answered HTTP 400
"Account is closed" and the worker kept retrying 3 times per recipient
for the whole CSV. An account-level error cannot be fixed by retrying,
so the client must not retry it and the bulk loop must stop calling the
API for the remaining recipients.
"""

from __future__ import annotations

import json
from unittest import mock

import requests
from django.test import SimpleTestCase, override_settings

from relay.services.doppler_relay import (
    DopplerRelayClient,
    DopplerRelayError,
    is_account_unavailable_error,
)
from relay.views import process_bulk_template_send


def _response(status: int, body: dict | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body or {}).encode("utf-8")
    resp.headers["Content-Type"] = "application/json"
    resp.request = requests.Request(
        "POST", "https://api.dopplerrelay.com/accounts/1/templates/t/message", json={}
    ).prepare()
    return resp


ACCOUNT_CLOSED_BODY = {
    "title": "Account is closed",
    "detail": "Your account has been canceled or your trial has expired, see `endDate` field",
}


def _api_error(status: int, body: dict | None = None) -> DopplerRelayError:
    client = DopplerRelayClient()
    try:
        client._raise_for_api(_response(status, body))
    except DopplerRelayError as exc:
        return exc
    raise AssertionError("expected DopplerRelayError")


class AccountUnavailableClassificationTests(SimpleTestCase):
    def test_account_closed_is_account_unavailable(self):
        self.assertTrue(is_account_unavailable_error(_api_error(400, ACCOUNT_CLOSED_BODY)))

    def test_invalid_credentials_are_account_unavailable(self):
        self.assertTrue(is_account_unavailable_error(_api_error(401, {"title": "Unauthorized"})))
        self.assertTrue(is_account_unavailable_error(_api_error(403, {"title": "Forbidden"})))

    def test_sending_limit_reached_is_account_unavailable(self):
        body = {
            "errorCode": 1,
            "resetDate": "2027-01-01T00:00:00Z",
            "deliveriesCount": 100,
            "limit": 100,
            "period": "monthly",
        }
        self.assertTrue(is_account_unavailable_error(_api_error(402, body)))

    def test_other_errors_are_not_account_unavailable(self):
        self.assertFalse(is_account_unavailable_error(_api_error(400, {"title": "Invalid email"})))
        self.assertFalse(is_account_unavailable_error(_api_error(500, {"title": "Server error"})))
        self.assertFalse(is_account_unavailable_error(ValueError("boom")))


class AccountUnavailableRetryTests(SimpleTestCase):
    def test_account_closed_is_not_retried(self):
        client = DopplerRelayClient()
        with mock.patch("time.sleep"), mock.patch.object(
            client.session, "request", return_value=_response(400, ACCOUNT_CLOSED_BODY)
        ) as mocked:
            with self.assertRaises(DopplerRelayError) as ctx:
                client._request("POST", "/accounts/1/templates/t/message", json={})
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("Account is closed", str(ctx.exception))

    def test_server_error_is_still_retried_3_times(self):
        client = DopplerRelayClient()
        with mock.patch("time.sleep"), mock.patch.object(
            client.session, "request", return_value=_response(500, {"title": "Server error"})
        ) as mocked:
            with self.assertRaises(DopplerRelayError):
                client._request("POST", "/accounts/1/templates/t/message", json={})
        self.assertEqual(mocked.call_count, 3)


@override_settings(DOPPLER_RELAY={"ACCOUNT_ID": "1", "API_KEY": "k"})
class BulkSendAbortTests(SimpleTestCase):
    recipients = [
        {"email": "a@example.com", "variables": {"n": "1"}},
        {"email": "b@example.com", "variables": {"n": "2"}},
        {"email": "c@example.com", "variables": {"n": "3"}},
    ]

    def _send(self, side_effect):
        with mock.patch("relay.views.DopplerRelayClient") as client_cls:
            client_cls.return_value.send_template_message.side_effect = side_effect
            results = process_bulk_template_send(
                template_id="tpl",
                recipients=self.recipients,
                subject="Hola",
                from_email="sender@example.com",
                from_name="Sender",
            )
        return results, client_cls.return_value.send_template_message

    def test_account_closed_stops_calling_the_api(self):
        results, send = self._send(_api_error(400, ACCOUNT_CLOSED_BODY))

        self.assertEqual(send.call_count, 1)
        self.assertEqual([r["email"] for r in results], ["a@example.com", "b@example.com", "c@example.com"])
        self.assertTrue(all(r["status"] == "error" for r in results))
        self.assertIn("Account is closed", results[0]["error"])
        for skipped in results[1:]:
            self.assertTrue(skipped["skipped"])
            self.assertIn("No enviado", skipped["error"])
            self.assertIn("Account is closed", skipped["error"])
        self.assertEqual(results[2]["variables"], {"n": "3"})

    def test_recipient_level_error_keeps_sending_the_rest(self):
        results, send = self._send(_api_error(400, {"title": "Invalid email"}))

        self.assertEqual(send.call_count, 3)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["status"] == "error" for r in results))
        self.assertFalse(any(r.get("skipped") for r in results))
