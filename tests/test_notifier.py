import datetime
import pathlib
import tempfile
import types
import unittest
from unittest import mock

import notifier


class _FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise notifier.requests.exceptions.HTTPError(f"status={self.status_code}")


class NotifierWebhookTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

        self.webhook_file = pathlib.Path(self.tempdir.name) / "webhook_config.txt"
        self.webhook_file.write_text("https://example.com/webhook", encoding="utf-8")

        self.original_webhook_file = notifier.WEBHOOK_CONFIG_FILE
        notifier.WEBHOOK_CONFIG_FILE = str(self.webhook_file)
        self.addCleanup(self._restore_webhook_file)

        self.comments = [{
            "rpid": "123",
            "user": "tester",
            "message": "hello",
            "time": datetime.datetime(2026, 4, 15, 10, 0, 0),
            "type": "主评论",
        }]

    def _restore_webhook_file(self):
        notifier.WEBHOOK_CONFIG_FILE = self.original_webhook_file

    def test_do_send_webhook_posts_twice_before_recording_push(self):
        fake_db = types.SimpleNamespace(add_pushed_comments_batch=mock.Mock())

        with mock.patch.dict("sys.modules", {"database": fake_db}):
            with mock.patch("notifier.requests.post", side_effect=[_FakeResponse(), _FakeResponse()]) as post_mock:
                result = notifier._do_send_webhook("video", self.comments, oid="oid-1")

        self.assertEqual(result, ["123"])
        self.assertEqual(post_mock.call_count, 2)
        fake_db.add_pushed_comments_batch.assert_called_once_with(["123"], "oid-1")

    def test_do_send_webhook_does_not_record_if_second_post_fails(self):
        fake_db = types.SimpleNamespace(add_pushed_comments_batch=mock.Mock())

        with mock.patch.dict("sys.modules", {"database": fake_db}):
            with mock.patch(
                "notifier.requests.post",
                side_effect=[_FakeResponse(), notifier.requests.exceptions.Timeout("boom")],
            ) as post_mock:
                result = notifier._do_send_webhook("video", self.comments, oid="oid-1")

        self.assertEqual(result, [])
        self.assertEqual(post_mock.call_count, 2)
        fake_db.add_pushed_comments_batch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
