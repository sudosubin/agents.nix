import unittest
from unittest.mock import Mock, call

import urllib3
from agents.nix import is_gone, is_repository_gone

REPO = "owner/repo"
WEB = f"https://github.com/{REPO}"
ARCHIVE = f"{WEB}/archive/refs/tags/v1.tar.gz"
API = f"https://api.github.com/repos/{REPO}"
TOS = b'{"block": {"reason": "tos"}}'


class IsGoneTest(unittest.TestCase):
    def test_archive_head_statuses_do_not_use_rest(self) -> None:
        cases = [
            (403, {}, True),
            (404, {}, True),
            (410, {}, True),
            (451, {}, True),
            (403, {"Retry-After": "60"}, False),
            (429, {}, False),
            (302, {"Content-Type": "text/html"}, False),
            (200, {"Content-Type": "application/gzip"}, False),
            (200, {"Content-Type": "text/html; charset=utf-8"}, False),
            (200, {}, False),
        ]
        for status, headers, expected in cases:
            with self.subTest(status=status, headers=headers):
                http = Mock(spec=urllib3.PoolManager)
                http.request.return_value = urllib3.HTTPResponse(
                    status=status, headers=headers
                )
                self.assertEqual(is_gone(http, ARCHIVE), expected)
                http.request.assert_called_once_with(
                    "HEAD", ARCHIVE, redirect=False
                )

    def test_conclusive_repository_head_does_not_use_rest(self) -> None:
        for status, expected in [(404, True), (301, False), (429, False)]:
            with self.subTest(status=status):
                http = Mock(spec=urllib3.PoolManager)
                http.request.return_value = urllib3.HTTPResponse(
                    status=status, headers={"Content-Type": "text/html"}
                )
                self.assertEqual(is_repository_gone(http, REPO), expected)
                http.request.assert_called_once_with(
                    "HEAD", WEB, redirect=False
                )

    def test_only_explicit_rest_tos_block_confirms_html(self) -> None:
        cases = [
            (403, {}, TOS, True),
            (403, {"Retry-After": "60"}, TOS, False),
            (403, {}, b'{"message": "Forbidden"}', False),
            (403, {}, b'{"block": {"reason": "other"}}', False),
            (403, {}, b'{"block": null}', False),
            (403, {}, b"<html>", False),
            (403, {}, b"\xff", False),
            (200, {}, TOS, False),
            (404, {}, b"{}", False),
            (429, {}, b"{}", False),
            (500, {}, b"{}", False),
        ]
        for status, headers, body, expected in cases:
            with self.subTest(status=status, headers=headers, body=body):
                http = Mock(spec=urllib3.PoolManager)
                http.request.side_effect = [
                    urllib3.HTTPResponse(
                        status=200,
                        headers={"Content-Type": "text/html; charset=utf-8"},
                    ),
                    urllib3.HTTPResponse(
                        status=status, headers=headers, body=body
                    ),
                ]
                self.assertEqual(is_repository_gone(http, REPO), expected)
                self.assertEqual(
                    http.request.call_args_list,
                    [
                        call("HEAD", WEB, redirect=False),
                        call(
                            "GET",
                            API,
                            redirect=False,
                            retries=False,
                            timeout=10.0,
                        ),
                    ],
                )

    def test_rest_network_error_does_not_confirm_gone(self) -> None:
        http = Mock(spec=urllib3.PoolManager)
        http.request.side_effect = [
            urllib3.HTTPResponse(
                status=200, headers={"Content-Type": "text/html"}
            ),
            urllib3.exceptions.ReadTimeoutError(
                urllib3.HTTPSConnectionPool("api.github.com"), API, "timed out"
            ),
        ]
        with self.assertLogs("agents.nix.github", level="WARNING"):
            self.assertFalse(is_repository_gone(http, REPO))
