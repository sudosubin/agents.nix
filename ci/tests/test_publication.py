import unittest
from unittest.mock import Mock, patch

from agents.nix import publication


class ErrorTests(unittest.TestCase):
    def test_only_known_permission_responses_are_retried(self) -> None:
        for message in (
            "HTTP 403: Resource not accessible by integration",
            "HTTP 409: branch out of date",
            "HTTP 422: invalid reference",
        ):
            with self.subTest(message=message):
                self.assertFalse(publication.remote_error(message).retryable)
        for message in (
            "gh: The rule did not run because of a timeout. (HTTP 403)",
            "Timed out validating the rule. (HTTP 409)",
            "HTTP 504: Gateway Timeout",
            "fatal: The requested URL returned error: 503",
            "GraphQL: Something went wrong while executing your query",
        ):
            with self.subTest(message=message):
                self.assertTrue(publication.remote_error(message).retryable)


class RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.retries = publication.Retries()
        self.backoff = self.enterContext(
            patch.object(publication.Retries, "backoff")
        )
        self.timeout = publication.remote_error("HTTP 504")

    def test_retries_a_write_only_when_confirmed_missing(self) -> None:
        steps = Mock()
        steps.write.side_effect = [self.timeout, None]
        steps.read.return_value = False
        self.retries.write(steps.write, steps.read)
        self.assertEqual(
            [call[0] for call in steps.mock_calls], ["write", "read", "write"]
        )

    def test_does_not_repeat_write_with_unavailable_readback(self) -> None:
        write = Mock(side_effect=self.timeout)
        read = Mock(side_effect=self.timeout)
        with self.assertRaises(publication.RemoteError):
            self.retries.write(write, read)
        write.assert_called_once()
        self.assertEqual(read.call_count, publication.ATTEMPTS)

    def test_does_not_retry_permanent_error(self) -> None:
        write = Mock(
            side_effect=publication.remote_error("HTTP 403: permission denied")
        )
        read = Mock()
        with self.assertRaises(publication.RemoteError):
            self.retries.write(write, read)
        write.assert_called_once()
        read.assert_not_called()
        self.backoff.assert_not_called()

    def test_final_timed_out_write_can_still_be_confirmed(self) -> None:
        write = Mock(side_effect=self.timeout)
        read = Mock(side_effect=[False, False, True])
        self.retries.write(write, read)
        self.assertEqual(write.call_count, publication.ATTEMPTS)
        self.assertEqual(read.call_count, publication.ATTEMPTS)

    def test_global_cooldown_does_not_send_requests_past_shard_budget(
        self,
    ) -> None:
        with patch.object(publication.time, "monotonic", return_value=10):
            retries = publication.Retries(deadline=100, not_before=110)
            read = Mock()
            with self.assertRaisesRegex(OSError, "budget"):
                retries.read(read)
        read.assert_not_called()
