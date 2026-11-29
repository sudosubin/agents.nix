import collections.abc
import dataclasses
import logging
import random
import re
import subprocess
import time

log = logging.getLogger(__name__)
ATTEMPTS = 3
TEMPORARY = {408, 429, 500, 502, 503, 504}


class RemoteError(OSError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        delay: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.delay = delay


def remote_error(
    detail: str, status: int | None = None, delay: float | None = None
) -> RemoteError:
    if status is None and (
        found := re.search(r"\b(?:HTTP |returned error: )(\d{3})\b", detail)
    ):
        status = int(found[1])
    text = detail.lower()
    limited = status == 429 or (
        status in {None, 200, 403}
        and (
            delay is not None
            or any(token in text for token in (
                "rate limit", "rate_limit", "abuse detection",
            ))
        )
    )  # fmt: skip
    rules_timeout = status in {None, 200, 403, 409} and (
        "the rule did not run because of a timeout" in text
        or "timed out validating the rule" in text
    )
    transport = status in {None, 200} and any(token in text for token in (
        "something went wrong while executing your query",
        "something went wrong while executing your mutation",
        "remote end hung up unexpectedly",
        "connection reset by peer",
        "connection timed out",
        "tls handshake timeout",
        "context deadline exceeded",
        "temporary failure in name resolution",
        "unexpected eof",
    ))  # fmt: skip
    return RemoteError(
        " ".join(detail.split())[:500],
        retryable=(
            status in TEMPORARY or limited or rules_timeout or transport
        ),
        delay=delay if delay is not None else 60.0 if limited else None,
    )


def run(*args: str) -> str:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=45, check=False
        )
    except subprocess.TimeoutExpired as error:
        raise RemoteError(
            f"{args[0]} {args[1]} timed out", retryable=True
        ) from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise remote_error(
            detail or f"{args[0]} exited with {result.returncode}"
        )
    return result.stdout


@dataclasses.dataclass(slots=True)
class Retries:
    # The workflow step has 45 minutes; leave time to report unfinished items.
    deadline: float = dataclasses.field(
        default_factory=lambda: time.monotonic() + 42 * 60
    )
    not_before: float = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if max(now, self.not_before) >= self.deadline:
            raise OSError(
                "publication time budget exhausted or API cooldown too long"
            )
        if self.not_before > now:
            time.sleep(self.not_before - now)

    def backoff(self, error: RemoteError, attempt: int) -> None:
        delay = error.delay if error.delay is not None else 2 ** (attempt + 1)
        delay += random.random()
        self.not_before = max(self.not_before, time.monotonic() + delay)
        log.warning("temporary GitHub error; waiting %.1fs: %s", delay, error)

    def read[T](self, call: collections.abc.Callable[[], T]) -> T:
        for attempt in range(ATTEMPTS):
            self.wait()
            try:
                return call()
            except RemoteError as error:
                if not error.retryable:
                    raise
                self.backoff(error, attempt)
                if attempt == ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")

    def write(
        self,
        call: collections.abc.Callable[[], None],
        confirmed: collections.abc.Callable[[], bool],
    ) -> None:
        for attempt in range(ATTEMPTS):
            self.wait()
            try:
                call()
            except RemoteError as error:
                if not error.retryable:
                    raise
                self.backoff(error, attempt)
                # Only an authoritative read may unlock another write. A
                # failed read is not proof that the first write failed.
                if self.read(confirmed):
                    return
                if attempt == ATTEMPTS - 1:
                    raise
            else:
                return
