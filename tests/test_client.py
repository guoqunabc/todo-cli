"""HTTP 读写重试策略与写入载荷测试。"""

from __future__ import annotations

import json
import unittest
from http.client import IncompleteRead
from unittest import mock
from urllib.error import HTTPError, URLError

from todo_cli.client import AmbiguousWriteError, ProtocolError, TodoClient
from todo_cli.credentials import Credentials
from todo_cli.domain import TodoService


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class TodoClientTest(unittest.TestCase):
    def setUp(self):
        self.sleeper = mock.Mock()
        self.notifier = mock.Mock()
        self.client = TodoClient(
            Credentials("token", 7, source="test"),
            api_base="https://example.test",
            sleeper=self.sleeper,
            retry_notifier=self.notifier,
        )

    def test_read_request_retries_network_error(self):
        response = FakeResponse({"ret": True, "data": {"maxVersion": 9}})
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen",
            side_effect=[URLError("down"), response],
        ) as urlopen:
            version = self.client.get_current_version()

        self.assertEqual(version, 9)
        self.assertEqual(urlopen.call_count, 2)
        self.sleeper.assert_called_once_with(0.5)

    def test_read_request_retries_5xx(self):
        error = HTTPError("https://example.test", 503, "busy", None, None)
        response = FakeResponse({"ret": True, "data": {"maxVersion": 10}})
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen",
            side_effect=[error, response],
        ) as urlopen:
            version = self.client.get_current_version()

        self.assertTrue(error.closed)
        self.assertEqual(version, 10)
        self.assertEqual(urlopen.call_count, 2)

    def test_read_request_retries_incomplete_body(self):
        truncated = FakeResponse(None)
        truncated.read = mock.Mock(side_effect=IncompleteRead(b"partial", 10))
        valid = FakeResponse({"ret": True, "data": {"maxVersion": 11}})
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen", side_effect=[truncated, valid],
        ) as urlopen:
            self.assertEqual(self.client.get_current_version(), 11)

        self.assertEqual(urlopen.call_count, 2)
        self.sleeper.assert_called_once_with(0.5)

    def test_read_request_rejects_invalid_utf8(self):
        response = FakeResponse(None)
        response.payload = b"\xff"
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen", return_value=response,
        ) as urlopen:
            with self.assertRaises(ProtocolError):
                self.client.get_current_version()

        urlopen.assert_called_once()
        self.sleeper.assert_not_called()

    def test_write_request_is_not_automatically_replayed(self):
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen",
            side_effect=URLError("response lost"),
        ) as urlopen:
            with self.assertRaises(AmbiguousWriteError):
                self.client.push_tasks([{"taskId": "t1"}])

        urlopen.assert_called_once()
        self.sleeper.assert_not_called()

    def test_malformed_write_response_is_treated_as_ambiguous(self):
        response = FakeResponse({"ret": True, "data": {"unexpected": []}})
        with mock.patch(
            "todo_cli.client.urllib.request.urlopen",
            return_value=response,
        ) as urlopen:
            with self.assertRaises(AmbiguousWriteError):
                self.client.push_tasks([{"taskId": "t1"}])

        urlopen.assert_called_once()

    def test_unreadable_write_response_is_ambiguous_without_replay(self):
        truncated = FakeResponse(None)
        truncated.read = mock.Mock(side_effect=IncompleteRead(b"partial", 10))
        invalid_encoding = FakeResponse(None)
        invalid_encoding.payload = b"\xff"
        for response in (truncated, invalid_encoding):
            with (
                self.subTest(response=response),
                mock.patch(
                    "todo_cli.client.urllib.request.urlopen", return_value=response,
                ) as urlopen,
            ):
                with self.assertRaises(AmbiguousWriteError):
                    self.client.push_tasks([{"taskId": "t1"}])
                urlopen.assert_called_once()

        self.sleeper.assert_not_called()

    def test_unreadable_write_response_can_be_reconciled_by_service(self):
        unreadable = FakeResponse(None)
        unreadable.payload = b"\xff"
        version = FakeResponse({"ret": True, "data": {"maxVersion": 11}})
        task = {"taskId": "t1"}
        tasks = FakeResponse({"ret": True, "data": {"list": [task]}})
        service = TodoService(self.client.credentials, client=self.client, cache=mock.Mock())

        with mock.patch(
            "todo_cli.client.urllib.request.urlopen",
            side_effect=[unreadable, version, tasks, version],
        ) as urlopen:
            outcome = service.mutate(task, lambda remote: task in remote)

        paths = [call.args[0].selector.partition("?")[0] for call in urlopen.call_args_list]
        self.assertEqual(paths, [
            "/todoList/syncPushData",
            "/todoList/getCurrentVersion",
            "/todoList/syncGetData",
            "/todoList/getCurrentVersion",
        ])
        self.assertTrue(outcome.verified)
        self.assertTrue(outcome.recovered_from_ambiguous)

    def test_task_list_rejects_non_object_elements(self):
        with mock.patch.object(
            self.client,
            "request",
            return_value={"list": [{"taskId": "t1"}, "broken"]},
        ):
            with self.assertRaises(ProtocolError):
                self.client.get_tasks()

    def test_delete_payload_keeps_required_boolean_fields(self):
        task = {
            "taskId": "t1",
            "status": "delete",
            "delete": True,
            "deleting": True,
            "syncTime": 123,
        }
        with mock.patch.object(
            self.client,
            "request",
            return_value={"list": [{"taskId": "t1", "version": 4, "succeed": True}]},
        ) as request:
            self.client.push_tasks([task])

        body = request.call_args.kwargs["body"]
        pushed = json.loads(body["tasksJson"])[0]
        self.assertEqual(pushed["status"], "delete")
        self.assertIs(pushed["delete"], True)
        self.assertIs(pushed["deleting"], True)
        self.assertNotIn("syncTime", pushed)
        self.assertIs(request.call_args.kwargs["retryable"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
