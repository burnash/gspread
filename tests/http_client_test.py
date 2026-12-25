import datetime
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout, ReadTimeout

from gspread.exceptions import APIError
from gspread.http_client import BackOffHTTPClient, HTTPClient
from gspread.worksheet import Worksheet


class HTTPClientSerializerTest(TestCase):
    def _make_client(self):
        session = Mock()
        session.request.return_value.ok = True  # so request() returns, doesn't raise
        return HTTPClient(auth=None, session=session), session

    def test_default_uses_json_kwarg(self):
        """Without default_serializer, the body goes out via json= (unchanged behavior)."""
        client, session = self._make_client()
        body = {"values": [[1, 2, 3]]}

        client.request("post", "http://example.com", json=body)

        _, kwargs = session.request.call_args
        self.assertEqual(kwargs["json"], body)
        self.assertIsNone(kwargs["data"])

    def test_default_serializer_uses_data_and_header(self):
        """With default_serializer, the body is encoded into data= with a JSON header."""
        client, session = self._make_client()
        body = {"values": [[1, 2, 3]]}

        client.request("post", "http://example.com", json=body, default_serializer=str)

        _, kwargs = session.request.call_args
        self.assertIsNone(kwargs["json"])
        self.assertEqual(kwargs["data"], json.dumps(body, default=str))
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")

    def test_default_serializer_handles_non_native_types(self):
        """The actual use case from the issue: encode a date the stdlib can't."""
        client, session = self._make_client()
        body = {"values": [[datetime.date(2026, 6, 19)]]}

        client.request(
            "post",
            "http://example.com",
            json=body,
            default_serializer=lambda o: o.isoformat(),
        )

        _, kwargs = session.request.call_args
        self.assertIn("2026-06-19", kwargs["data"])


class WorksheetForwardsSerializerTest(TestCase):
    """default_serializer must reach the client from each write method."""

    MARKER = staticmethod(lambda o: str(o))

    def _make_worksheet(self):
        client = HTTPClient(auth=None, session=Mock())
        client.values_update = Mock()
        client.values_append = Mock()
        client.values_batch_update = Mock()
        properties = {
            "title": "Sheet1",
            "gridProperties": {"rowCount": 5, "columnCount": 5},
        }
        worksheet = Worksheet(
            spreadsheet=None,
            properties=properties,
            spreadsheet_id="abc123",
            client=client,
        )
        return worksheet, client

    def test_update_forwards_serializer(self):
        worksheet, client = self._make_worksheet()
        worksheet.update([[1, 2, 3]], "A1", default_serializer=self.MARKER)
        self.assertIs(
            client.values_update.call_args.kwargs["default_serializer"], self.MARKER
        )

    def test_batch_update_forwards_serializer(self):
        worksheet, client = self._make_worksheet()
        worksheet.batch_update(
            [{"range": "A1", "values": [[1]]}], default_serializer=self.MARKER
        )
        self.assertIs(
            client.values_batch_update.call_args.kwargs["default_serializer"],
            self.MARKER,
        )

    def test_append_rows_forwards_serializer(self):
        worksheet, client = self._make_worksheet()
        worksheet.append_rows([[1, 2, 3]], default_serializer=self.MARKER)
        # values_append receives default_serializer as the last positional arg
        self.assertIs(client.values_append.call_args.args[4], self.MARKER)

    def test_append_row_forwards_serializer(self):
        worksheet, client = self._make_worksheet()
        worksheet.append_row([1, 2, 3], default_serializer=self.MARKER)
        self.assertIs(client.values_append.call_args.args[4], self.MARKER)


class BackOffHTTPClientTest(TestCase):
    @staticmethod
    def _error_response(code, domain="global"):
        response = Mock()
        response.ok = False
        response.text = "request failed"
        response.json.return_value = {
            "error": {
                "code": code,
                "message": "request failed",
                "errors": [{"domain": domain}],
            }
        }
        return response

    def test_terminal_error_does_not_increase_next_retry_delay(self):
        session = Mock()
        success = Mock(ok=True)
        session.request.side_effect = [
            self._error_response(403),
            self._error_response(500),
            success,
        ]
        client = BackOffHTTPClient(auth=None, session=session)

        with self.assertRaises(APIError):
            client.request("get", "http://example.com/forbidden")

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(
                client.request("get", "http://example.com/retryable"), success
            )

        sleep.assert_called_once_with(2)

    def test_gives_up_after_max_backoff(self):
        # A permanently failing retryable request must stop once the backoff
        # reaches the maximum, instead of retrying without bound.
        session = Mock()
        session.request.return_value = self._error_response(429)
        client = BackOffHTTPClient(auth=None, session=session)

        with patch("gspread.http_client.time.sleep"):
            with self.assertRaises(APIError):
                client.request("get", "http://example.com/rate-limited")

        # 2 ** n stops being <= _MAX_BACKOFF (128) once n reaches 8, i.e. after
        # the initial call plus 7 retries.
        self.assertEqual(session.request.call_count, 8)

    def test_gives_up_after_max_backoff_on_usage_limits(self):
        # A 403 usageLimits error is retryable too, so it must also stop once
        # the backoff reaches the maximum rather than retrying without bound.
        session = Mock()
        session.request.return_value = self._error_response(403, domain="usageLimits")
        client = BackOffHTTPClient(auth=None, session=session)

        with patch("gspread.http_client.time.sleep"):
            with self.assertRaises(APIError):
                client.request("get", "http://example.com/usage-limits")

        # Same bound as the other retryable errors: initial call plus 7 retries.
        self.assertEqual(session.request.call_count, 8)

    @staticmethod
    def _backoff_client(side_effect):
        session = Mock()
        session.request.side_effect = side_effect
        return BackOffHTTPClient(auth=None, session=session), session

    def test_retries_read_timeout_on_idempotent_method(self):
        success = Mock(ok=True)
        client, session = self._backoff_client([ReadTimeout(), success])

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("get", "http://example.com"), success)

        sleep.assert_called_once_with(2)
        self.assertEqual(session.request.call_count, 2)

    def test_retries_read_timeout_on_put(self):
        # values_update uses PUT, which replaces a fixed range, so replaying
        # it after a read timeout cannot duplicate data.
        success = Mock(ok=True)
        client, session = self._backoff_client([ReadTimeout(), success])

        with patch("gspread.http_client.time.sleep"):
            self.assertIs(client.request("put", "http://example.com"), success)

        self.assertEqual(session.request.call_count, 2)

    def test_retries_connection_error_on_get(self):
        # Connection errors (reset, DNS, refused) happen even when the user
        # never configured a timeout, unlike ReadTimeout.
        success = Mock(ok=True)
        client, session = self._backoff_client([RequestsConnectionError(), success])

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("get", "http://example.com"), success)

        sleep.assert_called_once_with(2)
        self.assertEqual(session.request.call_count, 2)

    def test_does_not_retry_read_timeout_on_post(self):
        # A read timeout on POST may mean the server already processed the
        # request (e.g. values:append); replaying it could duplicate data.
        client, session = self._backoff_client(ReadTimeout())

        with patch("gspread.http_client.time.sleep") as sleep:
            with self.assertRaises(ReadTimeout):
                client.request("post", "http://example.com")

        sleep.assert_not_called()
        self.assertEqual(session.request.call_count, 1)

    def test_does_not_retry_connection_error_on_post(self):
        # A generic ConnectionError does not prove the request was never
        # sent (unlike ConnectTimeout), so POST stays fail-fast.
        client, session = self._backoff_client(RequestsConnectionError())

        with patch("gspread.http_client.time.sleep") as sleep:
            with self.assertRaises(RequestsConnectionError):
                client.request("post", "http://example.com")

        sleep.assert_not_called()
        self.assertEqual(session.request.call_count, 1)

    def test_does_not_retry_read_timeout_on_patch(self):
        # PATCH is not guaranteed idempotent (ownership transfer uses it),
        # so it gets the same fail-fast treatment as POST.
        client, session = self._backoff_client(ReadTimeout())

        with patch("gspread.http_client.time.sleep") as sleep:
            with self.assertRaises(ReadTimeout):
                client.request("patch", "http://example.com")

        sleep.assert_not_called()
        self.assertEqual(session.request.call_count, 1)

    def test_retries_connect_timeout_on_post(self):
        # A connect timeout means the request was never sent, so replaying
        # even a POST cannot duplicate server-side effects.
        success = Mock(ok=True)
        client, session = self._backoff_client([ConnectTimeout(), success])

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("post", "http://example.com"), success)

        sleep.assert_called_once_with(2)
        self.assertEqual(session.request.call_count, 2)

    def test_does_not_replay_streamed_file_body(self):
        # A file-like body may already be partly consumed by the failed
        # attempt; replaying it could upload truncated data.
        client, session = self._backoff_client(ReadTimeout())

        with patch("gspread.http_client.time.sleep") as sleep:
            with self.assertRaises(ReadTimeout):
                client.request("put", "http://example.com", files={"file": Mock()})

        sleep.assert_not_called()
        self.assertEqual(session.request.call_count, 1)

    def test_method_passed_as_keyword_is_retried(self):
        success = Mock(ok=True)
        client, session = self._backoff_client([ReadTimeout(), success])

        with patch("gspread.http_client.time.sleep"):
            response = client.request(method="get", endpoint="http://example.com")

        self.assertIs(response, success)
        self.assertEqual(session.request.call_count, 2)

    def test_transport_backoff_waits_grow_exponentially(self):
        success = Mock(ok=True)
        client, session = self._backoff_client(
            [ReadTimeout(), ReadTimeout(), ReadTimeout(), success]
        )

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("get", "http://example.com"), success)

        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(waits, [2, 4, 8])
        self.assertEqual(session.request.call_count, 4)

    def test_mixed_api_and_transport_failures_share_backoff(self):
        # A flaky request that alternates between a 500 response and a
        # timeout must keep one growing backoff, not restart at 2 seconds
        # for each failure type.
        success = Mock(ok=True)
        client, session = self._backoff_client(
            [self._error_response(500), ReadTimeout(), success]
        )

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("get", "http://example.com"), success)

        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(waits, [2, 4])
        self.assertEqual(session.request.call_count, 3)

    def test_gives_up_after_max_backoff_on_timeout(self):
        client, session = self._backoff_client(ReadTimeout())

        with patch("gspread.http_client.time.sleep") as sleep:
            with self.assertRaises(ReadTimeout):
                client.request("get", "http://example.com")

        # Same bound as the other retryable errors: initial call plus 7
        # retries, waiting 2, 4, ..., 128 seconds between them.
        self.assertEqual(session.request.call_count, 8)
        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(waits, [2, 4, 8, 16, 32, 64, 128])

    def test_counter_resets_after_transport_exhaustion(self):
        # After giving up, the next unrelated request must start from the
        # shortest wait again, not inherit an exhausted backoff budget.
        success = Mock(ok=True)
        client, session = self._backoff_client(
            [ReadTimeout()] * 8 + [ReadTimeout(), success]
        )

        with patch("gspread.http_client.time.sleep"):
            with self.assertRaises(ReadTimeout):
                client.request("get", "http://example.com/first")

        with patch("gspread.http_client.time.sleep") as sleep:
            self.assertIs(client.request("get", "http://example.com/second"), success)

        sleep.assert_called_once_with(2)
        self.assertEqual(session.request.call_count, 10)
