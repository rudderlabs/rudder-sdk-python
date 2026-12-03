"""Conformance runner for all shared http-error-retry fixture IDs."""
import json
from pathlib import Path
from queue import Queue
from unittest import mock

import pytest
import requests

from rudderstack.analytics.client import Client
from rudderstack.analytics.consumer import Consumer
from rudderstack.analytics.request import APIError
from rudderstack.analytics.retry import (
    CooldownRegistry,
    HEADER_RETRY_ATTEMPT,
    HEADER_RETRY_REASON,
    HEADER_SINCE_FIRST_ATTEMPT,
    MAX_BACKOFF_DELAY_CAP,
    MAX_BASE_DELAY,
    MAX_JITTER_RATIO,
    MAX_MAX_RETRIES,
    MAX_SYNC_ELAPSED_RETRY_TIME,
    MIN_BASE_DELAY,
    MIN_JITTER_RATIO,
    MIN_MAX_ELAPSED_RETRY_TIME,
    MIN_MAX_RETRIES,
    PROFILE_ASYNC_NO_QUEUE,
    PROFILE_QUEUED,
    PROFILE_SYNC_NO_QUEUE,
    RetryConfig,
    RetryExhaustedError,
    RetryableLaterError,
    build_retry_headers,
    classify_http_response,
    classify_transport_exception,
    compute_retry_delay,
    execute_with_retry,
    parse_retry_after_value,
)


FIXTURE_DATA = json.loads(
    (Path(__file__).parent / 'fixtures' / 'http_error_retry.json').read_text(
        encoding='utf-8'
    )
)
FIXTURES = FIXTURE_DATA['fixtures']


class FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


def _config_from_profile(profile_dict):
    base_ms = profile_dict.get(
        'baseDelayMs', profile_dict.get('clientBackoffMs', 1000)
    )
    max_backoff_ms = profile_dict.get('maxBackoffMs', 30000)
    fallback_ms = profile_dict.get('rateLimitFallbackMs', 30000)
    max_elapsed_ms = profile_dict.get('maxElapsedRetryTimeMs', 30000)
    jitter_ms = profile_dict.get('jitterMs', 0)
    return RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=max_elapsed_ms / 1000.0,
        base_delay=base_ms / 1000.0,
        max_backoff_delay=max(base_ms, max_backoff_ms) / 1000.0,
        jitter_ratio=0.0 if jitter_ms == 0 else 0.2,
        rate_limit_fallback_delay=fallback_ms / 1000.0,
    )


def _assert_response_classification_fixture(fixture):
    delivery = fixture['input']['delivery']
    profile_input = fixture['input'].get('profile', {})
    expected = fixture['expected']
    applicability = fixture.get('applicability', [])

    decision = classify_http_response(
        delivery['status'], delivery.get('headers', {})
    )
    assert decision.classification == expected['classification']
    if 'reason' in expected:
        assert decision.reason == expected['reason']
    if 'retryAfterMs' in expected:
        expected_ra = expected['retryAfterMs']
        actual_ra = (
            None
            if decision.retry_after is None
            else round(decision.retry_after * 1000)
        )
        assert actual_ra == expected_ra

    if decision.classification == 'retryable' and 'delayFloorMs' in expected:
        profile = (
            PROFILE_QUEUED
            if 'queued-http-delivery-sdks' in applicability
            else PROFILE_SYNC_NO_QUEUE
        )
        cfg = _config_from_profile(profile_input)
        delay_s = compute_retry_delay(
            cfg,
            retry_attempt_index=0,
            status_code=decision.status_code,
            retry_after=decision.retry_after,
            profile=profile,
            jitter_unit=0.0,
        )
        assert round(delay_s * 1000) == expected['delayFloorMs']


def _case_stalled_request(fixture):
    inp, expected = fixture['input'], fixture['expected']
    clock = FakeClock(0.0)
    observed = []

    def stalled_send(timeout, retry_headers):
        observed.append((timeout, retry_headers))
        clock.now = inp['context']['advanceClockToMs'] / 1000.0
        raise requests.ReadTimeout('request timed out at deadline')

    cfg = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=inp['profile']['maxElapsedRetryTimeMs'] / 1000.0,
    )
    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            stalled_send,
            cfg,
            configured_timeout=60.0,
            profile=PROFILE_SYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
    assert round(observed[0][0] * 1000) == expected['requestTimeoutMs']
    assert observed[0][1] is None
    assert len(observed) == expected['attempts']
    assert exc_info.value.reason == expected['reason']
    assert exc_info.value.attempts == expected['attempts']


def _case_late_wakeup(fixture):
    inp, expected = fixture['input'], fixture['expected']
    clock = FakeClock(0.0)
    calls = []

    def fail_once(timeout, retry_headers):
        calls.append(retry_headers)
        clock.now = inp['context']['elapsedBeforeWaitMs'] / 1000.0
        raise APIError(503, 'unavailable', 'Service Unavailable')

    def oversleep(_delay):
        clock.now = inp['context']['wakeupAtMs'] / 1000.0

    cfg = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=inp['profile']['maxElapsedRetryTimeMs'] / 1000.0,
        base_delay=inp['context']['scheduledDelayMs'] / 1000.0,
        jitter_ratio=0.0,
    )
    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            fail_once,
            cfg,
            profile=PROFILE_SYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=oversleep,
            jitter_fn=lambda: 0.0,
        )
    assert len(calls) == expected['attemptsAfterWakeup']
    assert exc_info.value.attempts == expected['attemptsAfterWakeup']
    assert exc_info.value.reason == expected['reason']


def _case_response_at_deadline(fixture):
    inp, expected = fixture['input'], fixture['expected']
    clock = FakeClock(0.0)
    calls = []

    def succeed_at_deadline(timeout, retry_headers):
        calls.append((timeout, retry_headers))
        clock.now = inp['context']['resultInspectedAtMs'] / 1000.0
        return {'status': 200}

    cfg = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=inp['profile']['maxElapsedRetryTimeMs'] / 1000.0,
    )
    result = execute_with_retry(
        succeed_at_deadline,
        cfg,
        profile=PROFILE_SYNC_NO_QUEUE,
        clock_fn=clock,
        sleep_fn=clock.sleep,
    )
    assert result == {'status': 200}
    assert len(calls) == expected['attempts']


def _case_truncated_body(fixture):
    expected = fixture['expected']
    clock = FakeClock(0.0)
    calls = []

    def truncated_401(timeout, retry_headers):
        calls.append(retry_headers)
        raise APIError(401, 'unknown', '')

    with pytest.raises(APIError) as exc_info:
        execute_with_retry(
            truncated_401,
            RetryConfig(max_retries=3),
            profile=PROFILE_SYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=clock.sleep,
        )
    assert len(calls) == expected['attempts']
    assert exc_info.value.reason == expected['reason']
    assert exc_info.value.outcome == 'terminal'


def _case_exponential_profile(fixture):
    inp, expected = fixture['input'], fixture['expected']
    prof = inp['profile']
    cfg = RetryConfig(
        base_delay=prof['baseDelayMs'] / 1000.0,
        max_backoff_delay=prof['maxBackoffMs'] / 1000.0,
        jitter_ratio=0.0,
    )
    delay = compute_retry_delay(
        cfg,
        retry_attempt_index=inp['state']['retryAttemptIndex'],
        profile=PROFILE_QUEUED,
        jitter_unit=0.0,
    )
    assert round(delay * 1000) == expected['delayFloorMs']


def _case_async_budget_exceeded(fixture):
    _assert_response_classification_fixture(fixture)
    inp, expected = fixture['input'], fixture['expected']
    clock = FakeClock(0.0)

    def rate_limited(timeout, retry_headers):
        clock.now = inp['context']['elapsedRetryTimeMs'] / 1000.0
        raise APIError(429, 'rate_limited', 'Too Many Requests', retry_after=10.0)

    cfg = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=inp['profile']['maxElapsedRetryTimeMs'] / 1000.0,
        base_delay=inp['profile']['clientBackoffMs'] / 1000.0,
        jitter_ratio=0.0,
    )
    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            rate_limited,
            cfg,
            profile=PROFILE_ASYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
    assert clock.sleeps == []
    assert exc_info.value.reason == expected['reason']
    assert round(exc_info.value.retry_after * 1000) == expected['retryAfterMs']


def _case_sync_blocking_cap(fixture):
    _assert_response_classification_fixture(fixture)
    inp, expected = fixture['input'], fixture['expected']
    clock = FakeClock(0.0)

    def rate_limited_120s(timeout, retry_headers):
        raise APIError(429, 'rate_limited', 'Too Many Requests', retry_after=120.0)

    cfg = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=inp['profile']['maxElapsedRetryTimeMs'] / 1000.0,
        base_delay=inp['profile']['clientBackoffMs'] / 1000.0,
        jitter_ratio=0.0,
    )
    with pytest.raises(RetryableLaterError) as exc_info:
        execute_with_retry(
            rate_limited_120s,
            cfg,
            profile=PROFILE_SYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
    assert clock.sleeps == []
    assert exc_info.value.reason == expected['reason']
    assert round(exc_info.value.retry_after * 1000) == expected['retryAfterMs']
    assert round(exc_info.value.retry_delay * 1000) == expected['delayFloorMs']


def _case_preserves_message_id(_fixture):
    seen_ids = []
    clock = FakeClock(0.0)
    client = Client('test-key', host='https://example.test', send=False)
    ok, msg = client.track('u1', 'Order Completed', message_id='msg-1')
    assert ok is True
    batch = [msg]

    def fail_then_ok(timeout, retry_headers):
        seen_ids.append(batch[0]['messageId'])
        if len(seen_ids) == 1:
            raise APIError(500, 'err', 'Server Error')
        return {'ok': True}

    execute_with_retry(
        fail_then_ok,
        RetryConfig(max_retries=3, jitter_ratio=0.0),
        profile=PROFILE_QUEUED,
        clock_fn=clock,
        sleep_fn=clock.sleep,
    )
    assert seen_ids == ['msg-1', 'msg-1']


def _case_metadata_independent(fixture):
    meta = fixture['input']['state']['retryMetadata']
    headers = build_retry_headers(
        attempt=meta['attempt'],
        since_last_attempt_ms=(
            meta['currentAttemptTimestampMs'] - meta['lastAttemptTimestampMs']
        ),
        since_first_attempt_ms=(
            meta['currentAttemptTimestampMs'] - meta['firstAttemptTimestampMs']
        ),
        reason=meta['reason'],
    )
    for key, value in fixture['expected']['retryHeaders'].items():
        assert headers[key] == value
    assert HEADER_SINCE_FIRST_ATTEMPT in headers


def _case_first_attempt_no_headers(_fixture):
    assert build_retry_headers(0, 0, 0, 'server-500') == {}


def _case_retry_headers(fixture):
    state = fixture['input']['state']
    headers = build_retry_headers(
        attempt=state['attempt'],
        since_last_attempt_ms=state['sinceLastAttemptMs'],
        since_first_attempt_ms=state['sinceFirstAttemptMs'],
        reason=state['reason'],
    )
    assert headers == fixture['expected']['retryHeaders']


def _case_cooldown_deferral(_fixture):
    clock = FakeClock(0.0)
    registry = CooldownRegistry()
    scope = ('https://example.dataplane', 'wk_123')
    registry.pause(scope, 120.0)
    observed_headers = []

    def send_after_cooldown(timeout, retry_headers):
        observed_headers.append(retry_headers)
        return {'ok': True}

    execute_with_retry(
        send_after_cooldown,
        RetryConfig(max_retries=3, max_elapsed_retry_time=300.0, jitter_ratio=0.0),
        profile=PROFILE_QUEUED,
        cooldown_registry=registry,
        scope_key=scope,
        clock_fn=clock,
        sleep_fn=clock.sleep,
    )
    assert clock.now == 120.0
    assert observed_headers == [None]


def _case_restart_resets_state(_fixture):
    c1 = Consumer(None, 'wk_123', host='https://example.dataplane')
    c1._cooldown_registry.pause(c1._scope_key, 999999.0)
    c2 = Consumer(None, 'wk_123', host='https://example.dataplane')
    assert c2._cooldown_registry.remaining(c2._scope_key, 0.0) == 0.0


def _case_bounded_config(fixture):
    user_cfg = fixture['input']['profile']['userRetryConfig']
    clamped_high = RetryConfig(
        max_retries=user_cfg['maxAttempts'],
        max_elapsed_retry_time=86400.0,
        base_delay=user_cfg['baseDelayMs'] / 1000.0,
        max_backoff_delay=0.0,
        jitter_ratio=user_cfg['jitterRatio'],
    ).validated(profile=PROFILE_SYNC_NO_QUEUE)
    assert clamped_high.max_retries == MAX_MAX_RETRIES
    assert clamped_high.max_elapsed_retry_time == MAX_SYNC_ELAPSED_RETRY_TIME
    assert clamped_high.base_delay == MIN_BASE_DELAY
    assert clamped_high.max_backoff_delay == MIN_BASE_DELAY
    assert clamped_high.jitter_ratio == MIN_JITTER_RATIO

    clamped_low = RetryConfig(
        max_retries=-1,
        max_elapsed_retry_time=0.0,
        base_delay=999.0,
        max_backoff_delay=999.0,
        jitter_ratio=float('nan'),
    ).validated(profile=PROFILE_SYNC_NO_QUEUE)
    assert clamped_low.max_retries == MIN_MAX_RETRIES == 0
    assert clamped_low.max_elapsed_retry_time == MIN_MAX_ELAPSED_RETRY_TIME
    assert clamped_low.base_delay == MAX_BASE_DELAY
    assert clamped_low.max_backoff_delay == MAX_BACKOFF_DELAY_CAP
    assert clamped_low.jitter_ratio == 0.0
    assert (
        RetryConfig(max_retries=0)
        .validated(profile=PROFILE_QUEUED)
        .max_retries
        == 0
    )
    assert (
        RetryConfig(jitter_ratio=5.0)
        .validated(profile=PROFILE_SYNC_NO_QUEUE)
        .jitter_ratio
        == MAX_JITTER_RATIO
    )


def _case_integration_429_then_200(fixture):
    clock = FakeClock(0.0)
    seen_headers = []

    def fake_dataplane(timeout, retry_headers):
        seen_headers.append(retry_headers)
        if len(seen_headers) == 1:
            raise APIError(429, 'rate_limited', 'Too Many Requests', retry_after=2.0)
        return {'status': 200}

    execute_with_retry(
        fake_dataplane,
        RetryConfig(max_retries=3, jitter_ratio=0.0),
        profile=PROFILE_QUEUED,
        clock_fn=clock,
        sleep_fn=clock.sleep,
        jitter_fn=lambda: 0.0,
    )
    assert seen_headers[0] is None
    assert seen_headers[1][HEADER_RETRY_ATTEMPT] == '1'
    assert seen_headers[1][HEADER_RETRY_REASON] == 'server-429'
    assert round(clock.now * 1000) >= fixture['expected']['delayFloorMs']


def _case_integration_terminal_4xx(fixture):
    clock = FakeClock(0.0)
    calls = 0

    def terminal_400(timeout, retry_headers):
        nonlocal calls
        calls += 1
        raise APIError(400, 'bad_request', 'Bad Request')

    with pytest.raises(APIError) as exc_info:
        execute_with_retry(
            terminal_400,
            RetryConfig(max_retries=3, jitter_ratio=0.0),
            profile=PROFILE_QUEUED,
            clock_fn=clock,
            sleep_fn=clock.sleep,
        )
    assert calls == 1
    assert exc_info.value.reason == fixture['expected']['reason']


def _case_optional_511_bounded_retry(fixture):
    """Server SDKs apply the all-5xx bounded retry policy to 511 (SDK-HTTP-RETRY-016)."""
    assert fixture['minimum'] is False
    decision = classify_http_response(511, {})
    assert decision.classification == 'retryable'
    assert decision.reason == 'server-511'

    clock = FakeClock(0.0)
    calls = []

    def always_511(_timeout, retry_headers):
        calls.append(retry_headers)
        raise APIError(511, 'net_auth', 'Network Authentication Required')

    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            always_511,
            RetryConfig(max_retries=2, base_delay=0.1, jitter_ratio=0.0),
            profile=PROFILE_SYNC_NO_QUEUE,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
    assert exc_info.value.attempts == 3
    assert exc_info.value.reason == 'server-511'
    assert len(calls) == 3


SPECIAL_FIXTURE_HANDLERS = {
    'no_queue_stalled_request_exhausts_elapsed_budget': _case_stalled_request,
    'no_queue_retry_wakeup_after_deadline': _case_late_wakeup,
    'no_queue_response_at_deadline_is_classified': _case_response_at_deadline,
    'no_queue_body_read_failure_keeps_status_classification': _case_truncated_body,
    'retry_delay_uses_bounded_exponential_profile': _case_exponential_profile,
    'async_retry_delay_exceeds_elapsed_budget': _case_async_budget_exceeded,
    'sync_retry_after_exceeds_blocking_cap': _case_sync_blocking_cap,
    'retry_preserves_message_id': _case_preserves_message_id,
    'retry_metadata_independent_from_payload_sent_at': _case_metadata_independent,
    'first_attempt_has_no_retry_headers': _case_first_attempt_no_headers,
    'retry_attempt_has_retry_headers': _case_retry_headers,
    'queued_cooldown_deferral_does_not_increment_attempt': _case_cooldown_deferral,
    'queued_cooldown_ttl_continues_event_age': _case_cooldown_deferral,
    'non_durable_restart_resets_retry_state': _case_restart_resets_state,
    'retry_configuration_values_are_bounded': _case_bounded_config,
    'integration_429_retry_after_then_200': _case_integration_429_then_200,
    'integration_terminal_4xx_no_retry': _case_integration_terminal_4xx,
    'optional_http_511_terminal_network_auth': _case_optional_511_bounded_retry,
}


def _run_kind_fixture(delivery_kind, fixture):
    expected = fixture['expected']
    if delivery_kind == 'response':
        _assert_response_classification_fixture(fixture)
        return
    if delivery_kind == 'transport_error':
        decision = classify_transport_exception(requests.ConnectionError('no response'))
        assert decision.classification == expected['classification']
        assert decision.reason == expected['reason']
        return
    if delivery_kind == 'timeout':
        decision = classify_transport_exception(requests.ReadTimeout('request timeout'))
        assert decision.classification == expected['classification']
        assert decision.reason == expected['reason']
        return
    if delivery_kind == 'cancellation':
        with pytest.raises(KeyboardInterrupt):
            execute_with_retry(
                lambda _t, _h: (_ for _ in ()).throw(KeyboardInterrupt()),
                RetryConfig(max_retries=3),
            )
        return
    raise AssertionError(f'Unknown fixture delivery kind: {delivery_kind}')


@pytest.mark.parametrize('fixture', FIXTURES, ids=lambda item: item['id'])
def test_shared_http_error_retry_conformance(fixture):
    fixture_id = fixture['id']
    applicability = set(fixture.get('applicability', []))
    if applicability and applicability <= {'mobile-durable-queue', 'native-durable-queue'}:
        pytest.skip(f'{fixture_id} applies only to mobile/native durable queues')

    handler = SPECIAL_FIXTURE_HANDLERS.get(fixture_id)
    if handler is not None:
        handler(fixture)
        return

    _run_kind_fixture(fixture['input']['delivery']['kind'], fixture)


def test_extended_scope_cooldown_is_rechecked_before_sending():
    clock = FakeClock(0.0)
    registry = CooldownRegistry()
    scope = ('https://example.dataplane', 'wk_123')
    registry.pause(scope, 10.0)
    observed = []

    def sleep_with_concurrent_extension(duration):
        clock.sleep(duration)
        if len(clock.sleeps) == 1:
            registry.pause(scope, 30.0)

    def send_once(_timeout, retry_headers):
        observed.append((clock.now, retry_headers))
        return {'ok': True}

    execute_with_retry(
        send_once,
        RetryConfig(max_retries=3, max_elapsed_retry_time=300.0, jitter_ratio=0.0),
        profile=PROFILE_QUEUED,
        cooldown_registry=registry,
        scope_key=scope,
        clock_fn=clock,
        sleep_fn=sleep_with_concurrent_extension,
    )

    assert clock.sleeps == [10.0, 20.0]
    assert observed == [(30.0, None)]


def test_extended_scope_cooldown_exceeding_deadline_raises_without_sending():
    clock = FakeClock(0.0)
    registry = CooldownRegistry()
    scope = ('https://example.dataplane', 'wk_123')
    registry.pause(scope, 10.0)
    calls = []

    def sleep_with_concurrent_extension(duration):
        clock.sleep(duration)
        if len(clock.sleeps) == 1:
            registry.pause(scope, 30.0)

    def never_called(_timeout, retry_headers):
        calls.append(retry_headers)
        return {'ok': True}

    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            never_called,
            RetryConfig(
                max_retries=3, max_elapsed_retry_time=25.0, jitter_ratio=0.0
            ),
            profile=PROFILE_QUEUED,
            cooldown_registry=registry,
            scope_key=scope,
            clock_fn=clock,
            sleep_fn=sleep_with_concurrent_extension,
        )

    assert calls == []
    assert clock.sleeps == [10.0]
    assert clock.now == 10.0
    assert exc_info.value.reason == 'server-429'
    assert exc_info.value.attempts == 0
    assert exc_info.value.elapsed == 10.0


def test_consumer_rechecks_extended_scope_cooldown_before_dequeue():
    clock = FakeClock(0.0)
    registry = CooldownRegistry()
    q = Queue()
    q.put({'type': 'track', 'event': 'Deferred Event', 'userId': 'u-1'})
    consumer = Consumer(
        q,
        'wk_123',
        host='https://example.dataplane',
        upload_size=1,
        upload_interval=1.0,
        cooldown_registry=registry,
        clock_fn=clock,
    )
    registry.pause(consumer._scope_key, 10.0)

    def sleep_with_extension(duration):
        clock.sleep(duration)
        if len(clock.sleeps) == 1:
            registry.pause(consumer._scope_key, 30.0)

    send_times = []
    with mock.patch.object(consumer, '_sleep', side_effect=sleep_with_extension), \
            mock.patch(
                'rudderstack.analytics.consumer.post',
                side_effect=lambda *_a, **_kw: send_times.append(clock.now),
            ):
        assert consumer.upload() is True

    assert clock.sleeps == [10.0, 20.0]
    assert send_times == [30.0]


def test_max_retries_zero_disables_retries_without_sleeping():
    clock = FakeClock(0.0)
    calls = []

    def fail_503(_timeout, retry_headers):
        calls.append(retry_headers)
        raise APIError(503, 'unavailable', 'Service Unavailable')

    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            fail_503,
            RetryConfig(max_retries=0, base_delay=0.1, jitter_ratio=0.0),
            profile=PROFILE_QUEUED,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )

    assert calls == [None]
    assert clock.sleeps == []
    assert exc_info.value.attempts == 1
    assert exc_info.value.reason == 'server-503'


def test_429_records_cooldown_even_when_batch_budget_is_exhausted():
    clock = FakeClock(0.0)
    registry = CooldownRegistry()
    scope = ('https://example.dataplane', 'wk_123')

    def rate_limited_3600(_timeout, _headers):
        raise APIError(429, 'rate_limited', 'Too Many Requests', retry_after=3600.0)

    with pytest.raises(RetryExhaustedError) as exc_info:
        execute_with_retry(
            rate_limited_3600,
            RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=300.0,
                jitter_ratio=0.0,
            ),
            profile=PROFILE_QUEUED,
            cooldown_registry=registry,
            scope_key=scope,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )

    assert exc_info.value.retry_after == 3600.0
    assert registry.remaining(scope, clock.now) == 3600.0
    assert clock.sleeps == []

    # Final attempt with max_retries=0 also records scope cooldown.
    registry.clear()

    def rate_limited_short(_timeout, _headers):
        raise APIError(429, 'rate_limited', 'Too Many Requests', retry_after=5.0)

    with pytest.raises(RetryExhaustedError):
        execute_with_retry(
            rate_limited_short,
            RetryConfig(
                max_retries=0,
                max_elapsed_retry_time=300.0,
                jitter_ratio=0.0,
            ),
            profile=PROFILE_QUEUED,
            cooldown_registry=registry,
            scope_key=scope,
            clock_fn=clock,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )

    assert registry.remaining(scope, clock.now) == 5.0


def test_parse_retry_after_ignores_overflow_and_huge_digit_strings():
    assert parse_retry_after_value('1' + '0' * 400) is None
    assert parse_retry_after_value('9' * 5000) is None
    decision = classify_http_response(429, {'Retry-After': '9' * 5000})
    assert decision.classification == 'retryable'
    assert decision.reason == 'server-429'
    assert decision.retry_after is None
