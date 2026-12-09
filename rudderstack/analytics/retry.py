from dataclasses import dataclass
from http import HTTPStatus
import inspect
import logging
import math
import random
from threading import Lock
import time

import requests


SYNC_MAX_BLOCKING_RETRY_DELAY = 5.0

MIN_MAX_RETRIES = 0
MAX_MAX_RETRIES = 10
DEFAULT_MAX_RETRIES = 3

MIN_MAX_ELAPSED_RETRY_TIME = 0.1
DEFAULT_SYNC_ELAPSED_RETRY_TIME = 30.0
MAX_SYNC_ELAPSED_RETRY_TIME = 300.0
DEFAULT_QUEUED_ELAPSED_RETRY_TIME = 300.0
MAX_QUEUED_ELAPSED_RETRY_TIME = 600.0

# One retry cycle on a queued batch. flush() returns after one cycle at most,
# so a failing batch never holds flush() for a minute or more. Retries that
# do not fit in the cycle continue in the background inside the queued
# elapsed budget. Go v5, Java v4 and .NET v3 use the same 45s cycle.
DEFAULT_RETRY_CYCLE_TIME = 45.0

MIN_BASE_DELAY = 0.01
MAX_BASE_DELAY = 30.0
DEFAULT_BASE_DELAY = 0.1

DEFAULT_MAX_BACKOFF_DELAY = 30.0
MAX_BACKOFF_DELAY_CAP = 300.0

MIN_JITTER_RATIO = 0.0
MAX_JITTER_RATIO = 1.0
DEFAULT_JITTER_RATIO = 0.2

MIN_RATE_LIMIT_FALLBACK_DELAY = 0.1
MAX_RATE_LIMIT_FALLBACK_DELAY = 300.0
DEFAULT_RATE_LIMIT_FALLBACK_DELAY = 30.0

HEADER_RETRY_ATTEMPT = 'Rsa-Retry-Attempt'
HEADER_SINCE_LAST_ATTEMPT = 'Rsa-Since-Last-Attempt'
HEADER_SINCE_FIRST_ATTEMPT = 'Rsa-Since-First-Attempt'
HEADER_RETRY_REASON = 'Rsa-Retry-Reason'

PROFILE_QUEUED = 'queued'
PROFILE_SYNC_NO_QUEUE = 'sync_no_queue'
PROFILE_ASYNC_NO_QUEUE = 'async_no_queue'

TERMINAL_STATUS_REASONS = {
    400: 'bad-request',
    401: 'invalid-write-key',
    403: 'forbidden',
    404: 'not-found',
    413: 'payload-too-large',
    415: 'unsupported-media-type',
    422: 'unprocessable-payload',
}

log = logging.getLogger('rudderstack')


def _clamp_int(value, minimum, maximum, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(value):
        return default
    as_int = int(value)
    return max(minimum, min(maximum, as_int))


def _clamp_float(value, minimum, maximum, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    as_float = float(value)
    if not math.isfinite(as_float):
        return default
    return max(minimum, min(maximum, as_float))


@dataclass(frozen=True)
class RetryConfig:
    """Bounded retry configuration shared across queued and synchronous sends."""

    max_retries: int = DEFAULT_MAX_RETRIES
    max_elapsed_retry_time: float | None = None
    base_delay: float = DEFAULT_BASE_DELAY
    max_backoff_delay: float = DEFAULT_MAX_BACKOFF_DELAY
    jitter_ratio: float = DEFAULT_JITTER_RATIO
    rate_limit_fallback_delay: float = DEFAULT_RATE_LIMIT_FALLBACK_DELAY

    def validated(self, profile=PROFILE_QUEUED):
        is_queued = profile == PROFILE_QUEUED
        default_elapsed = (
            DEFAULT_QUEUED_ELAPSED_RETRY_TIME
            if is_queued
            else DEFAULT_SYNC_ELAPSED_RETRY_TIME
        )
        max_elapsed_cap = (
            MAX_QUEUED_ELAPSED_RETRY_TIME
            if is_queued
            else MAX_SYNC_ELAPSED_RETRY_TIME
        )

        max_retries = _clamp_int(
            self.max_retries, MIN_MAX_RETRIES, MAX_MAX_RETRIES, DEFAULT_MAX_RETRIES
        )
        raw_elapsed = (
            default_elapsed
            if self.max_elapsed_retry_time is None
            else self.max_elapsed_retry_time
        )
        max_elapsed = _clamp_float(
            raw_elapsed,
            MIN_MAX_ELAPSED_RETRY_TIME,
            max_elapsed_cap,
            default_elapsed,
        )
        base_delay = _clamp_float(
            self.base_delay, MIN_BASE_DELAY, MAX_BASE_DELAY, DEFAULT_BASE_DELAY
        )
        max_backoff = _clamp_float(
            self.max_backoff_delay,
            base_delay,
            MAX_BACKOFF_DELAY_CAP,
            max(base_delay, DEFAULT_MAX_BACKOFF_DELAY),
        )
        if isinstance(self.jitter_ratio, bool) or not isinstance(
            self.jitter_ratio, (int, float)
        ):
            jitter_ratio = MIN_JITTER_RATIO
        elif not math.isfinite(float(self.jitter_ratio)):
            jitter_ratio = MIN_JITTER_RATIO
        else:
            jitter_ratio = max(
                MIN_JITTER_RATIO, min(MAX_JITTER_RATIO, float(self.jitter_ratio))
            )
        fallback_delay = _clamp_float(
            self.rate_limit_fallback_delay,
            MIN_RATE_LIMIT_FALLBACK_DELAY,
            MAX_RATE_LIMIT_FALLBACK_DELAY,
            DEFAULT_RATE_LIMIT_FALLBACK_DELAY,
        )

        return RetryConfig(
            max_retries=max_retries,
            max_elapsed_retry_time=max_elapsed,
            base_delay=base_delay,
            max_backoff_delay=max_backoff,
            jitter_ratio=jitter_ratio,
            rate_limit_fallback_delay=fallback_delay,
        )

    @property
    def max_total_attempts(self):
        return self.max_retries + 1


@dataclass(frozen=True)
class DeliveryDecision:
    classification: str
    reason: str | None = None
    status_code: int | None = None
    retry_after: float | None = None


def parse_retry_after_value(value):
    """Parse delay-seconds Retry-After values; reject HTTP-date and invalid strings."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or not trimmed.isascii() or not trimmed.isdigit():
        return None
    try:
        parsed = float(int(trimmed))
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def parse_retry_after_header(headers):
    if not headers:
        return None
    raw_value = None
    if hasattr(headers, 'get'):
        raw_value = headers.get('Retry-After')
        if raw_value is None:
            raw_value = headers.get('retry-after')
    if raw_value is None and hasattr(headers, 'items'):
        for key, candidate in headers.items():
            if isinstance(key, str) and key.lower() == 'retry-after':
                raw_value = candidate
                break
    if raw_value is None:
        return None
    parsed = parse_retry_after_value(raw_value)
    if parsed is None:
        log.debug('ignoring unsupported or invalid Retry-After header: %s', raw_value)
    return parsed


def classify_http_response(status_code, headers=None):
    """Classify an HTTP status code and headers into success, retryable, or terminal."""
    if 200 <= status_code < 300:
        return DeliveryDecision(classification='success', status_code=status_code)

    terminal_reason = TERMINAL_STATUS_REASONS.get(status_code)
    if terminal_reason is not None:
        return DeliveryDecision(
            classification='terminal',
            reason=terminal_reason,
            status_code=status_code,
        )

    if 400 <= status_code < 600:
        return DeliveryDecision(
            classification='retryable',
            reason=f'server-{status_code}',
            status_code=status_code,
            retry_after=parse_retry_after_header(headers),
        )

    return DeliveryDecision(
        classification='terminal',
        reason='protocol-incompatible',
        status_code=status_code,
    )


def classify_transport_exception(exc):
    """Classify a non-HTTP transport exception into a retryable decision."""
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        reason = 'client-timeout'
    elif isinstance(exc, requests.RequestException):
        reason = 'client-network'
    else:
        reason = 'client-unknown'
    return DeliveryDecision(classification='retryable', reason=reason)


def exponential_backoff(config, retry_attempt_index):
    if config.base_delay <= 0.0:
        return 0.0
    exponent = min(int(retry_attempt_index), 60)
    raw_delay = config.base_delay * (2 ** exponent)
    return min(config.max_backoff_delay, raw_delay)


def apply_positive_jitter(floor_delay, jitter_ratio, jitter_unit):
    if floor_delay <= 0.0 or jitter_ratio <= 0.0 or not math.isfinite(jitter_ratio):
        return floor_delay
    unit = 0.0
    if isinstance(jitter_unit, (int, float)) and math.isfinite(float(jitter_unit)):
        unit = max(0.0, min(1.0, float(jitter_unit)))
    clamped_ratio = max(0.0, min(1.0, float(jitter_ratio)))
    return floor_delay + (floor_delay * clamped_ratio * unit)


def compute_retry_delay(
    config,
    retry_attempt_index,
    status_code=None,
    retry_after=None,
    profile=PROFILE_QUEUED,
    jitter_unit=0.0,
):
    raw_backoff = exponential_backoff(config, retry_attempt_index)
    if retry_after is not None:
        floor_delay = max(raw_backoff, retry_after)
    elif status_code == 429 and profile == PROFILE_QUEUED:
        floor_delay = max(raw_backoff, config.rate_limit_fallback_delay)
    else:
        floor_delay = raw_backoff
    return apply_positive_jitter(floor_delay, config.jitter_ratio, jitter_unit)


def build_retry_headers(attempt, since_last_attempt_ms, since_first_attempt_ms, reason):
    if attempt <= 0:
        return {}
    return {
        HEADER_RETRY_ATTEMPT: str(int(attempt)),
        HEADER_SINCE_LAST_ATTEMPT: str(max(0, int(since_last_attempt_ms))),
        HEADER_SINCE_FIRST_ATTEMPT: str(max(0, int(since_first_attempt_ms))),
        HEADER_RETRY_REASON: str(reason),
    }


def clamp_request_timeout(configured_timeout, remaining_budget):
    """Bound a requests timeout scalar or (connect, read) tuple by remaining budget."""
    if configured_timeout is None:
        return remaining_budget
    if isinstance(configured_timeout, tuple) and len(configured_timeout) == 2:
        connect_t, read_t = configured_timeout
        bounded_connect = (
            remaining_budget
            if connect_t is None or connect_t > remaining_budget
            else connect_t
        )
        bounded_read = (
            remaining_budget
            if read_t is None or read_t > remaining_budget
            else read_t
        )
        return (bounded_connect, bounded_read)
    if isinstance(configured_timeout, (int, float)):
        return (
            configured_timeout
            if configured_timeout <= remaining_budget
            else remaining_budget
        )
    return remaining_budget


class CooldownRegistry:
    """In-memory rate-limit cooldown tracker scoped by (data_plane_url, write_key)."""

    def __init__(self):
        self._lock = Lock()
        self._until_by_scope = {}

    def pause(self, scope_key, until):
        if scope_key is None:
            return
        with self._lock:
            current = self._until_by_scope.get(scope_key, 0.0)
            if until > current:
                self._until_by_scope[scope_key] = until

    def remaining(self, scope_key, now):
        if scope_key is None:
            return 0.0
        with self._lock:
            until = self._until_by_scope.get(scope_key)
            if until is None:
                return 0.0
            if now >= until:
                del self._until_by_scope[scope_key]
                return 0.0
            return until - now

    def clear(self):
        with self._lock:
            self._until_by_scope.clear()


SHARED_COOLDOWN_REGISTRY = CooldownRegistry()


def http_status_text(status, reason_phrase=None):
    """Return the HTTP status text for `status`.

    The server's reason phrase wins when it is present. Otherwise the
    standard phrase for the status code is used, or '' for unknown codes.
    """
    if isinstance(reason_phrase, bytes):
        reason_phrase = reason_phrase.decode('iso-8859-1', errors='replace')
    if isinstance(reason_phrase, str) and reason_phrase.strip():
        return reason_phrase.strip()
    if isinstance(status, bool) or not isinstance(status, int):
        return ''
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return ''


class APIError(Exception):
    """HTTP error response returned by the RudderStack data plane.

    `status` is the HTTP status code and `status_text` its text (for example
    'Service Unavailable'). `code` and `message` come from the server's
    response body. `reason` is the SDK retry reason (for example
    'server-503'); it is separate from the server's `message`.

    `final` is False only when `on_error` receives the error while the batch
    is still retrying in the background (`outcome='retrying'`).
    """

    final = True

    def __init__(
        self,
        status,
        code,
        message,
        retry_after=None,
        reason=None,
        outcome=None,
        attempts=1,
        status_text=None,
    ):
        super().__init__(status, code, message)
        self.status = status
        self.status_text = (
            status_text if status_text is not None else http_status_text(status)
        )
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.reason = reason
        self.outcome = outcome
        self.attempts = attempts

    def __str__(self):
        status = '{0} {1}'.format(self.status, self.status_text).strip()
        return '[rudderstack] {0}: {1} ({2})'.format(
            self.code, self.message, status
        )


class RetryableLaterError(APIError):
    """Raised in sync_mode when the required retry wait exceeds the 5s blocking limit."""

    def __init__(
        self,
        status,
        code,
        message,
        reason,
        retry_after=None,
        retry_delay=0.0,
        attempts=1,
        status_text=None,
    ):
        super().__init__(
            status,
            code,
            message,
            retry_after=retry_after,
            reason=reason,
            outcome='retryable_later',
            attempts=attempts,
            status_text=status_text,
        )
        self.retry_delay = retry_delay


class RetryExhaustedError(Exception):
    """Raised when retry attempts or the elapsed retry time budget is exhausted."""

    final = True

    def __init__(
        self,
        message,
        reason,
        attempts,
        elapsed,
        retry_after=None,
    ):
        super().__init__(message)
        self.reason = reason
        self.attempts = attempts
        self.elapsed = elapsed
        self.retry_after = retry_after
        self.outcome = 'retry_exhausted'
        self.request = None
        self.response = None


class HTTPRetryExhaustedError(RetryExhaustedError, APIError):
    """Retry budget exhausted after retryable HTTP status responses."""

    def __init__(self, api_error, reason, attempts, elapsed, retry_after=None):
        APIError.__init__(
            self,
            api_error.status,
            api_error.code,
            api_error.message,
            retry_after=retry_after,
            reason=reason,
            outcome='retry_exhausted',
            attempts=attempts,
            status_text=api_error.status_text,
        )
        self.elapsed = elapsed
        self.request = None
        self.response = None


class TimeoutRetryExhaustedError(RetryExhaustedError, requests.Timeout):
    """Retry budget exhausted after request or deadline timeouts."""

    def __init__(self, message, reason, attempts, elapsed, retry_after=None):
        requests.Timeout.__init__(self, message)
        self.reason = reason
        self.attempts = attempts
        self.elapsed = elapsed
        self.retry_after = retry_after
        self.outcome = 'retry_exhausted'
        self.request = None
        self.response = None


class ConnectionRetryExhaustedError(RetryExhaustedError, requests.ConnectionError):
    """Retry budget exhausted after connection failures."""

    def __init__(self, message, reason, attempts, elapsed, retry_after=None):
        requests.ConnectionError.__init__(self, message)
        self.reason = reason
        self.attempts = attempts
        self.elapsed = elapsed
        self.retry_after = retry_after
        self.outcome = 'retry_exhausted'
        self.request = None
        self.response = None


class RequestRetryExhaustedError(RetryExhaustedError, requests.RequestException):
    """Retry budget exhausted after generic requests transport failures."""

    def __init__(self, message, reason, attempts, elapsed, retry_after=None):
        requests.RequestException.__init__(self, message)
        self.reason = reason
        self.attempts = attempts
        self.elapsed = elapsed
        self.retry_after = retry_after
        self.outcome = 'retry_exhausted'
        self.request = None
        self.response = None


class RetryAbortedError(Exception):
    """A queued batch was dropped because the client stopped (join or shutdown).

    `last_error` is the batch's last delivery failure, or None when the batch
    was never sent. `reason`, `attempts`, `elapsed` and `retry_after` describe
    that failure. HTTP failures use HTTPRetryAbortedError, which is also an
    APIError and carries `status`, `status_text`, `code` and `message`.
    """

    final = True

    def __init__(
        self,
        message='consumer stopped',
        last_error=None,
        reason=None,
        attempts=0,
        elapsed=0.0,
        retry_after=None,
    ):
        super().__init__(message)
        self.last_error = last_error
        self.reason = reason
        self.attempts = attempts
        self.elapsed = elapsed
        self.retry_after = retry_after
        self.outcome = 'aborted'


class HTTPRetryAbortedError(RetryAbortedError, APIError):
    """A queued batch was dropped by join or shutdown after an HTTP failure."""

    def __init__(self, api_error, reason, attempts, elapsed, retry_after=None):
        APIError.__init__(
            self,
            api_error.status,
            api_error.code,
            api_error.message,
            retry_after=retry_after,
            reason=reason,
            outcome='aborted',
            attempts=attempts,
            status_text=api_error.status_text,
        )
        self.last_error = api_error
        self.elapsed = elapsed


def make_retry_aborted_error(
    last_exc,
    reason,
    attempts,
    elapsed,
    retry_after=None,
):
    """Build the error that reports a batch dropped by join or shutdown."""
    elapsed = max(0.0, float(elapsed))
    if isinstance(last_exc, APIError):
        err = HTTPRetryAbortedError(
            last_exc, reason, attempts, elapsed, retry_after=retry_after
        )
    else:
        detail = (
            'consumer stopped; last failure: {0}'.format(last_exc)
            if last_exc is not None
            else 'consumer stopped'
        )
        err = RetryAbortedError(
            detail,
            last_error=last_exc,
            reason=reason,
            attempts=attempts,
            elapsed=elapsed,
            retry_after=retry_after,
        )
    err.__cause__ = None
    err.__context__ = None
    return err


class RetryProgress:
    """Retry state of one queued send, shared with its consumer.

    execute_with_retry updates it after each failed attempt and calls
    `on_cycle_end` once, when the first retry cycle ends before the send
    finishes. The consumer reads it from other threads to report the latest
    failure (flush() return, shutdown), so each failure is stored as one
    tuple that a reader always sees whole.
    """

    def __init__(self, batch=None, on_cycle_end=None):
        self.batch = batch
        self.started_at = None
        # Start of the first attempt; the non-final report's `elapsed` uses it.
        self.first_attempt_at = None
        self.started_attempts = 0
        self._latest = (None, None, None, 0)
        self.cycle_ended = False
        # Attempt number of the failure that on_error last got as non-final.
        self.reported_attempt = 0
        self._on_cycle_end = on_cycle_end

    @property
    def last_error(self):
        return self._latest[0]

    @property
    def reason(self):
        return self._latest[1]

    @property
    def retry_after(self):
        return self._latest[2]

    @property
    def attempts(self):
        return self._latest[3]

    def latest(self):
        """Return (last_error, reason, retry_after, attempts) of one failure."""
        return self._latest

    def record_failure(self, exc, reason, retry_after, attempts):
        # Replace every field at once, so a later failure never reports an
        # older status and a reader never mixes two failures.
        self._latest = (exc, reason, retry_after, attempts)

    def end_cycle(self):
        if self.cycle_ended:
            return
        self.cycle_ended = True
        if self._on_cycle_end is not None:
            self._on_cycle_end()

    def aborted_error(self, now):
        started_at = self.started_at if self.started_at is not None else now
        last_error, reason, retry_after, attempts = self._latest
        if getattr(last_error, 'outcome', None) == 'terminal':
            return last_error
        return make_retry_aborted_error(
            last_error,
            reason=reason,
            attempts=max(attempts, self.started_attempts),
            elapsed=now - started_at,
            retry_after=retry_after,
        )


def classify_exception(exc):
    if isinstance(exc, APIError):
        decision = classify_http_response(exc.status)
        if decision.classification == 'retryable':
            return DeliveryDecision(
                classification='retryable',
                reason=decision.reason,
                status_code=exc.status,
                retry_after=exc.retry_after,
            )
        return decision
    return classify_transport_exception(exc)


def make_retry_exhausted_error(
    last_exc,
    reason,
    attempts,
    elapsed,
    retry_after=None,
):
    elapsed = max(0.0, float(elapsed))
    if isinstance(last_exc, APIError):
        err = HTTPRetryExhaustedError(
            last_exc, reason, attempts, elapsed, retry_after=retry_after
        )
    elif isinstance(last_exc, requests.Timeout) or (
        last_exc is None and reason == 'client-timeout'
    ):
        msg = str(last_exc) if last_exc is not None else 'retry deadline exceeded'
        err = TimeoutRetryExhaustedError(
            msg, reason, attempts, elapsed, retry_after=retry_after
        )
    elif isinstance(last_exc, requests.ConnectionError):
        err = ConnectionRetryExhaustedError(
            str(last_exc), reason, attempts, elapsed, retry_after=retry_after
        )
    elif isinstance(last_exc, requests.RequestException):
        err = RequestRetryExhaustedError(
            str(last_exc), reason, attempts, elapsed, retry_after=retry_after
        )
    else:
        detail = str(last_exc) if last_exc is not None else 'retry budget exhausted'
        err = RetryExhaustedError(
            detail, reason, attempts, elapsed, retry_after=retry_after
        )
    err.__cause__ = None
    err.__context__ = None
    return err


def make_retryable_later_error(
    last_exc,
    reason,
    attempts,
    retry_after,
    retry_delay,
):
    if isinstance(last_exc, APIError):
        status = last_exc.status
        status_text = last_exc.status_text
        code = last_exc.code
        message = last_exc.message
    else:
        status = 0
        status_text = ''
        code = reason
        message = str(last_exc) if last_exc is not None else 'retry later'
    err = RetryableLaterError(
        status,
        code,
        message,
        reason=reason,
        retry_after=retry_after,
        retry_delay=retry_delay,
        attempts=attempts,
        status_text=status_text,
    )
    err.__cause__ = None
    err.__context__ = None
    return err


def _wait_for_scope_cooldown(
    cooldown_registry,
    scope_key,
    deadline,
    started_at,
    attempts,
    last_exc,
    last_reason,
    last_retry_after,
    clock_fn,
    sleep_fn,
    before_wait=None,
):
    while True:
        now = clock_fn()
        remaining_cooldown = cooldown_registry.remaining(scope_key, now)
        if remaining_cooldown <= 0.0:
            return
        if now + remaining_cooldown >= deadline:
            raise make_retry_exhausted_error(
                last_exc,
                reason=last_reason or 'server-429',
                attempts=attempts,
                elapsed=now - started_at,
                retry_after=(
                    last_retry_after
                    if last_retry_after is not None
                    else remaining_cooldown
                ),
            )
        if before_wait is not None:
            before_wait(now + remaining_cooldown)
        sleep_fn(remaining_cooldown)


def _next_retry_delay_or_raise(
    exc,
    decision,
    config,
    profile,
    attempts,
    after_call,
    started_at,
    deadline,
    cooldown_registry,
    scope_key,
    jitter_fn,
):
    delay = compute_retry_delay(
        config,
        retry_attempt_index=attempts - 1,
        status_code=decision.status_code,
        retry_after=decision.retry_after,
        profile=profile,
        jitter_unit=jitter_fn(),
    )

    if (
        profile == PROFILE_QUEUED
        and decision.status_code == 429
        and cooldown_registry is not None
    ):
        cooldown_registry.pause(scope_key, after_call + delay)

    if after_call >= deadline or attempts >= config.max_total_attempts:
        raise make_retry_exhausted_error(
            exc,
            reason=decision.reason,
            attempts=attempts,
            elapsed=after_call - started_at,
            retry_after=decision.retry_after,
        )

    if profile == PROFILE_SYNC_NO_QUEUE and delay > SYNC_MAX_BLOCKING_RETRY_DELAY:
        raise make_retryable_later_error(
            exc,
            reason=decision.reason,
            attempts=attempts,
            retry_after=decision.retry_after,
            retry_delay=delay,
        )

    if after_call + delay >= deadline:
        raise make_retry_exhausted_error(
            exc,
            reason=decision.reason,
            attempts=attempts,
            elapsed=after_call - started_at,
            retry_after=decision.retry_after,
        )

    return delay


def _build_deadline_sender(send_fn):
    try:
        params = inspect.signature(send_fn).parameters.values()
    except (TypeError, ValueError):
        return lambda timeout, headers, _deadline: send_fn(timeout, headers)
    accepts_deadline = any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == 'deadline'
        for p in params
    )
    if accepts_deadline:
        return lambda timeout, headers, deadline: send_fn(
            timeout, headers, deadline=deadline
        )
    return lambda timeout, headers, _deadline: send_fn(timeout, headers)


class _RetryCycle:
    """The first retry cycle of one send inside its elapsed budget."""

    def __init__(self, progress, started_at, cycle_time, deadline):
        self.progress = progress if progress is not None else RetryProgress()
        self.progress.started_at = started_at
        self.deadline = deadline
        self.cycle_deadline = None
        if cycle_time is not None and started_at + cycle_time < deadline:
            self.cycle_deadline = started_at + max(0.0, float(cycle_time))

    def active(self):
        return self.cycle_deadline is not None and not self.progress.cycle_ended

    def end_before(self, wake_at):
        # A wait that ends at or after the cycle deadline ends the cycle now,
        # so flush() does not wait for an attempt outside the cycle.
        if self.active() and wake_at >= self.cycle_deadline:
            self.progress.end_cycle()

    def attempt_deadline(self):
        # Attempts in the cycle, including error-body reads, end with it.
        return self.cycle_deadline if self.active() else self.deadline


def _sleep_or_abort(sleep_fn, delay, progress, clock_fn):
    aborted = False
    try:
        sleep_fn(delay)
    except RetryAbortedError:
        aborted = True
    # Raised outside the handler, so the abort is not chained to it.
    if aborted:
        raise progress.aborted_error(clock_fn())


def execute_with_retry(
    send_fn,
    config,
    configured_timeout=15,
    profile=PROFILE_QUEUED,
    cooldown_registry=None,
    scope_key=None,
    clock_fn=time.monotonic,
    sleep_fn=time.sleep,
    jitter_fn=random.random,
    cycle_time=None,
    progress=None,
    abort_check=None,
):
    """Run an HTTP batch send with shared classification, Retry-After, and budgets.

    With `cycle_time`, the first `cycle_time` seconds form one retry cycle.
    Attempts in the cycle end at the cycle deadline. When the next attempt
    cannot start before the cycle deadline, `progress.end_cycle()` runs once
    and the retries continue inside the elapsed budget. A RetryAbortedError
    from `sleep_fn` becomes a RetryAbortedError that carries the last failure.
    When `abort_check()` returns True before an attempt, that attempt does
    not start and the same RetryAbortedError is raised.
    """
    validated = config.validated(profile=profile)
    invoke_send = _build_deadline_sender(send_fn)
    started_at = clock_fn()
    deadline = started_at + validated.max_elapsed_retry_time
    cycle = _RetryCycle(progress, started_at, cycle_time, deadline)
    progress = cycle.progress
    attempts = 0
    first_attempt_at = None
    last_attempt_at = None
    last_reason = None
    last_retry_after = None
    last_exc = None

    def sleep_or_abort(delay):
        _sleep_or_abort(sleep_fn, delay, progress, clock_fn)

    while True:
        if profile == PROFILE_QUEUED and cooldown_registry is not None:
            _wait_for_scope_cooldown(
                cooldown_registry,
                scope_key,
                deadline,
                started_at,
                attempts,
                last_exc,
                last_reason,
                last_retry_after,
                clock_fn,
                sleep_or_abort,
                before_wait=cycle.end_before,
            )

        now = clock_fn()
        if now >= deadline:
            raise make_retry_exhausted_error(
                last_exc,
                reason=last_reason or 'client-timeout',
                attempts=attempts,
                elapsed=now - started_at,
                retry_after=last_retry_after,
            )
        # A stopped consumer never starts another attempt.
        if abort_check is not None and abort_check():
            raise progress.aborted_error(now)
        # A retry that wakes up late never starts an attempt inside the cycle.
        cycle.end_before(now)

        attempt_deadline = cycle.attempt_deadline()
        effective_timeout = clamp_request_timeout(
            configured_timeout, attempt_deadline - now
        )
        if attempts == 0:
            first_attempt_at = now
            progress.first_attempt_at = now
            retry_headers = None
        else:
            retry_headers = build_retry_headers(
                attempt=attempts,
                since_last_attempt_ms=round((now - last_attempt_at) * 1000.0),
                since_first_attempt_ms=round((now - first_attempt_at) * 1000.0),
                reason=last_reason or 'client-unknown',
            )
        last_attempt_at = now
        progress.started_attempts = attempts + 1

        try:
            return invoke_send(effective_timeout, retry_headers, attempt_deadline)
        except Exception as exc:
            attempts += 1
            after_call = clock_fn()
            decision = classify_exception(exc)
            if decision.classification == 'terminal':
                if isinstance(exc, APIError):
                    exc.reason = decision.reason
                    exc.outcome = 'terminal'
                    exc.attempts = attempts
                exc.__cause__ = None
                exc.__context__ = None
                raise exc

            last_exc = exc
            last_reason = decision.reason
            last_retry_after = decision.retry_after
            progress.record_failure(exc, last_reason, last_retry_after, attempts)
            delay = _next_retry_delay_or_raise(
                exc,
                decision,
                validated,
                profile,
                attempts,
                after_call,
                started_at,
                deadline,
                cooldown_registry,
                scope_key,
                jitter_fn,
            )
            cycle.end_before(after_call + delay)
            sleep_or_abort(delay)
