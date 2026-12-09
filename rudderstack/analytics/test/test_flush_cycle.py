"""Tests for the bounded flush() retry cycle, shutdown reporting, and status_text."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Event, Lock, Thread
import time

import pytest
import requests

import rudderstack.analytics.client as client_module
from rudderstack.analytics.client import Client
from rudderstack.analytics.request import APIError, post
from rudderstack.analytics.retry import (
    HEADER_RETRY_ATTEMPT,
    CooldownRegistry,
    HTTPRetryAbortedError,
    RetryAbortedError,
    RetryConfig,
    RetryExhaustedError,
    RetryProgress,
    execute_with_retry,
    make_retry_exhausted_error,
    make_retryable_later_error,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)

    def __call__(self):
        return self.now


class Recorder:
    """Records sends and cycle ends on one timeline."""

    def __init__(self, clock):
        self.clock = clock
        self.events = []
        self.sends = []

    def progress(self):
        return RetryProgress(
            on_cycle_end=lambda: self.events.append(('cycle_end', self.clock.now))
        )


def _api_error(status, message='busy', retry_after=None):
    return APIError(status, 'code', message, retry_after=retry_after)


def _scripted_send(recorder, outcomes, durations=None):
    """Return a send_fn that raises or returns each scripted outcome in order."""
    durations = list(durations or [])

    def send(timeout, headers, deadline=None):
        index = len(recorder.sends)
        recorder.sends.append(
            {'at': recorder.clock.now, 'timeout': timeout, 'deadline': deadline}
        )
        recorder.events.append(('send', recorder.clock.now))
        if index < len(durations):
            recorder.clock.now += durations[index]
        outcome = outcomes[index]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return send


def _sleep_advancing(clock, oversleep=0.0):
    def sleep(delay):
        clock.now += delay + oversleep

    return sleep


def _abort_sleep(_delay):
    raise RetryAbortedError('consumer stopped')


@contextmanager
def threaded_dataplane(respond):
    """Fake data plane that serves each request on its own thread.

    `respond(index, body, handler)` writes the response for request `index`.
    """
    recorded = []
    lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length)
            import gzip as _gzip
            if self.headers.get('Content-Encoding') == 'gzip':
                raw = _gzip.decompress(raw)
            body = json.loads(raw.decode('utf-8'))
            with lock:
                index = len(recorded)
                recorded.append(
                    {
                        'time': time.monotonic(),
                        'headers': dict(self.headers.items()),
                        'body': body,
                    }
                )
            try:
                respond(index, body, self)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = Thread(
        target=server.serve_forever, kwargs={'poll_interval': 0.005}, daemon=True
    )
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', recorded
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def _reply(handler, status, body=None, headers=None, phrase=None):
    payload = json.dumps(body if body is not None else {}).encode('utf-8')
    if phrase is None:
        handler.send_response(status)
    else:
        handler.send_response(status, phrase)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(payload)))
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(payload)


@contextmanager
def stalled_body_server(status_line):
    """Send the status line, headers, and part of the body, then stall."""
    connections = []
    stop = Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', 0))
    sock.listen(8)
    sock.settimeout(0.05)
    port = sock.getsockname()[1]
    open_conns = []

    def serve():
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(1.0)
            try:
                connections.append(conn.recv(65536))
                conn.sendall(
                    status_line
                    + b'\r\nContent-Type: application/json\r\n'
                    + b'Content-Length: 64\r\n\r\n{"message": "par'
                )
            except OSError:
                pass
            open_conns.append(conn)

    worker = Thread(target=serve, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{port}', connections
    finally:
        stop.set()
        sock.close()
        worker.join(timeout=2)
        for conn in open_conns:
            conn.close()


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _split_reports(errors):
    """Return (non-final, final) on_error reports as (error, message ids)."""
    non_final, final = [], []
    for err, batch in errors:
        ids = [m['messageId'] for m in batch]
        (final if getattr(err, 'final', True) else non_final).append((err, ids))
    return non_final, final


@pytest.fixture
def short_cycle(monkeypatch):
    """Use a short retry cycle and join margin for new Client instances."""

    def apply(cycle, join_timeout=1.0):
        # raising=False keeps the fail-before evidence behavioral on old code.
        monkeypatch.setattr(
            client_module, 'DEFAULT_RETRY_CYCLE_TIME', cycle, raising=False
        )
        monkeypatch.setattr(
            client_module, 'DEFAULT_JOIN_TIMEOUT', join_timeout, raising=False
        )

    return apply


# ---------------------------------------------------------------------------
# Retry cycle in execute_with_retry (fake clock, deterministic)
# ---------------------------------------------------------------------------

BACKOFF_10_20_30 = RetryConfig(
    max_retries=10,
    max_elapsed_retry_time=300.0,
    base_delay=10.0,
    max_backoff_delay=30.0,
    jitter_ratio=0.0,
)


def test_cycle_ends_before_a_wait_past_the_cycle_and_retries_continue():
    clock = FakeClock()
    recorder = Recorder(clock)
    send = _scripted_send(
        recorder,
        [_api_error(503), _api_error(503), _api_error(503), 'delivered'],
    )

    result = execute_with_retry(
        send,
        BACKOFF_10_20_30,
        configured_timeout=100,
        clock_fn=clock,
        sleep_fn=_sleep_advancing(clock),
        jitter_fn=lambda: 0.0,
        cycle_time=45.0,
        progress=recorder.progress(),
    )

    assert result == 'delivered'
    # Waits are 10s, 20s, then 30s. The 30s wait ends past t=45, so the cycle
    # ends at t=30 and the fourth attempt runs in the background.
    assert recorder.events == [
        ('send', 0.0),
        ('send', 10.0),
        ('send', 30.0),
        ('cycle_end', 30.0),
        ('send', 60.0),
    ]
    # Attempts in the cycle end at the cycle deadline; later ones use the budget.
    assert [s['deadline'] for s in recorder.sends] == [45.0, 45.0, 45.0, 300.0]
    assert [s['timeout'] for s in recorder.sends] == [45.0, 35.0, 15.0, 100]


def test_late_wakeup_never_starts_an_attempt_after_the_cycle_deadline():
    clock = FakeClock()
    recorder = Recorder(clock)
    send = _scripted_send(
        recorder,
        [_api_error(503), 'delivered'],
        durations=[40.0],
    )
    config = RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=300.0,
        base_delay=1.0,
        jitter_ratio=0.0,
    )

    execute_with_retry(
        send,
        config,
        clock_fn=clock,
        # The 1s wait was due at t=41 but the thread wakes up at t=51.
        sleep_fn=_sleep_advancing(clock, oversleep=10.0),
        jitter_fn=lambda: 0.0,
        cycle_time=45.0,
        progress=recorder.progress(),
    )

    assert recorder.events == [
        ('send', 0.0),
        ('cycle_end', 51.0),
        ('send', 51.0),
    ]
    assert recorder.sends[1]['deadline'] == 300.0


def test_cooldown_wait_past_the_cycle_ends_it_before_any_attempt():
    clock = FakeClock()
    recorder = Recorder(clock)
    registry = CooldownRegistry()
    registry.pause('scope', 100.0)
    send = _scripted_send(recorder, ['delivered'])

    execute_with_retry(
        send,
        BACKOFF_10_20_30,
        clock_fn=clock,
        sleep_fn=_sleep_advancing(clock),
        cooldown_registry=registry,
        scope_key='scope',
        cycle_time=45.0,
        progress=recorder.progress(),
    )

    assert recorder.events == [('cycle_end', 0.0), ('send', 100.0)]


def test_cycle_does_not_apply_when_the_budget_is_shorter():
    clock = FakeClock()
    recorder = Recorder(clock)
    send = _scripted_send(recorder, [_api_error(503)] * 20)
    config = RetryConfig(
        max_retries=10,
        max_elapsed_retry_time=10.0,
        base_delay=1.0,
        jitter_ratio=0.0,
    )

    with pytest.raises(RetryExhaustedError):
        execute_with_retry(
            send,
            config,
            clock_fn=clock,
            sleep_fn=_sleep_advancing(clock),
            jitter_fn=lambda: 0.0,
            cycle_time=45.0,
            progress=recorder.progress(),
        )

    assert ('cycle_end', 0.0) not in recorder.events
    assert not any(event == 'cycle_end' for event, _ in recorder.events)


def test_abort_reports_the_last_http_failure_with_status_text():
    clock = FakeClock()
    recorder = Recorder(clock)
    last = _api_error(503, message='upstream busy')
    send = _scripted_send(recorder, [last])
    progress = recorder.progress()

    with pytest.raises(RetryAbortedError) as raised:
        execute_with_retry(
            send,
            BACKOFF_10_20_30,
            clock_fn=clock,
            sleep_fn=_abort_sleep,
            jitter_fn=lambda: 0.0,
            cycle_time=45.0,
            progress=progress,
        )

    err = raised.value
    assert isinstance(err, HTTPRetryAbortedError)
    assert isinstance(err, APIError)
    assert err.status == 503
    assert err.status_text == 'Service Unavailable'
    assert err.message == 'upstream busy'
    assert err.reason == 'server-503'
    assert err.outcome == 'aborted'
    assert err.attempts == 1
    assert err.last_error is last
    assert err.__cause__ is None


def test_later_failure_never_reports_an_older_status():
    clock = FakeClock()
    recorder = Recorder(clock)
    timeout = requests.ReadTimeout('read timed out')
    send = _scripted_send(recorder, [_api_error(503), timeout])
    progress = recorder.progress()
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise RetryAbortedError('consumer stopped')
        clock.now += delay

    with pytest.raises(RetryAbortedError) as raised:
        execute_with_retry(
            send,
            BACKOFF_10_20_30,
            clock_fn=clock,
            sleep_fn=sleep,
            jitter_fn=lambda: 0.0,
            cycle_time=45.0,
            progress=progress,
        )

    err = raised.value
    assert not isinstance(err, APIError)
    assert getattr(err, 'status', None) is None
    assert err.last_error is timeout
    assert err.reason == 'client-timeout'
    assert err.attempts == 2
    assert progress.last_error is timeout


# ---------------------------------------------------------------------------
# status_text
# ---------------------------------------------------------------------------


def test_api_error_status_text_defaults_and_string_form():
    err = APIError(503, 'unavailable', 'try later')
    assert err.status_text == 'Service Unavailable'
    assert err.message == 'try later'
    assert str(err) == '[rudderstack] unavailable: try later (503 Service Unavailable)'
    assert APIError(599, 'c', 'm').status_text == ''
    assert APIError(503, 'c', 'm', status_text='Busy').status_text == 'Busy'


def test_retry_result_errors_keep_status_text():
    base = APIError(429, 'rate', 'slow down', status_text='Slow Down Please')
    exhausted = make_retry_exhausted_error(base, 'server-429', 3, 1.0)
    later = make_retryable_later_error(base, 'server-429', 1, 30.0, 30.0)
    assert exhausted.status_text == 'Slow Down Please'
    assert later.status_text == 'Slow Down Please'


def test_post_reports_server_status_text_separately_from_message():
    def respond(_index, _body, handler):
        _reply(
            handler,
            503,
            {'code': 'unavailable', 'message': 'ingestion paused'},
            phrase='Ingestion Paused',
        )

    with threaded_dataplane(respond) as (url, _):
        with pytest.raises(APIError) as raised:
            post('wk-status-text', url, batch=[{'type': 'track'}])

    err = raised.value
    assert err.status == 503
    assert err.status_text == 'Ingestion Paused'
    assert err.message == 'ingestion paused'
    assert err.code == 'unavailable'


# ---------------------------------------------------------------------------
# Client flush() and shutdown()
# ---------------------------------------------------------------------------

FAST_RETRIES = RetryConfig(
    max_retries=10,
    max_elapsed_retry_time=30.0,
    base_delay=0.3,
    max_backoff_delay=0.3,
    jitter_ratio=0.0,
)


def test_flush_returns_after_one_cycle_and_background_retry_delivers(short_cycle):
    short_cycle(0.5)

    def respond(index, _body, handler):
        if index < 3:
            _reply(handler, 503, {'message': 'busy'})
        else:
            _reply(handler, 200, {})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-flush-cycle',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=FAST_RETRIES,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            client.track('user-1', 'Retried Event', message_id='msg-retried')
            start = time.monotonic()
            client.flush()
            elapsed = time.monotonic() - start
            sent_at_return = len(recorded)
            reports_at_return = list(errors)

            assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        finally:
            client.shutdown()

    # Attempts run at about 0s, 0.3s, 0.6s and 0.9s. The 0.3s wait after the
    # second attempt passes the 0.5s cycle, so flush() returns at about 0.3s.
    assert elapsed < 0.6
    assert sent_at_return < 4
    assert len(recorded) == 4
    assert {r['body']['batch'][0]['messageId'] for r in recorded} == {'msg-retried'}
    # flush() returned after on_error got the latest failure as non-final.
    assert len(reports_at_return) == 1
    err, batch = reports_at_return[0]
    assert err.final is False
    assert err.outcome == 'retrying'
    assert isinstance(err, APIError)
    assert err.status == 503
    assert err.status_text == 'Service Unavailable'
    assert err.reason == 'server-503'
    assert err.attempts == sent_at_return
    assert [m['messageId'] for m in batch] == ['msg-retried']
    # The batch was kept and delivered in the background: no final report.
    assert errors == reports_at_return


def test_shutdown_reports_background_retry_and_unsent_batches_once(short_cycle):
    short_cycle(0.5)

    def respond(_index, _body, handler):
        _reply(handler, 503, {'code': 'unavailable', 'message': 'upstream busy'})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-shutdown-drop',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=FAST_RETRIES,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        for name in ('e1', 'e2', 'e3'):
            client.track('user-1', name, message_id=name)
        client.flush()
        start = time.monotonic()
        client.shutdown()
        shutdown_elapsed = time.monotonic() - start
        sent = len(recorded)

    # shutdown() waits at most one cycle (0.5s) plus the join margin.
    assert shutdown_elapsed < 1.5
    assert {r['body']['batch'][0]['messageId'] for r in recorded} == {'e1'}
    assert sent >= 2
    non_final, final = _split_reports(errors)
    # e1 failed in its cycle: one non-final report, then one final report.
    assert non_final and all(ids == ['e1'] for _, ids in non_final)
    attempts = [e.attempts for e, _ in non_final]
    assert attempts == sorted(set(attempts))
    assert non_final[0][0].outcome == 'retrying'
    by_id = {ids[0]: err for err, ids in final}
    assert len(final) == 3
    assert set(by_id) == {'e1', 'e2', 'e3'}
    assert all(err.final is True for err in by_id.values())

    first = by_id['e1']
    assert isinstance(first, HTTPRetryAbortedError)
    assert first.status == 503
    assert first.status_text == 'Service Unavailable'
    assert first.message == 'upstream busy'
    assert first.reason == 'server-503'
    assert first.outcome == 'aborted'
    assert first.attempts == sent

    for name in ('e2', 'e3'):
        unsent = by_id[name]
        assert type(unsent) is RetryAbortedError
        assert unsent.last_error is None
        assert unsent.attempts == 0
    assert client.queue.unfinished_tasks == 0


def test_shutdown_reports_a_stuck_request_once_and_never_again(short_cycle):
    short_cycle(0.4, join_timeout=0.3)
    release = Event()

    def respond(index, _body, handler):
        if index == 0:
            # Outlive the 0.4s cycle, so the client times the attempt out.
            release.wait(1.0)
            return
        release.wait(5.0)
        _reply(handler, 503, {'message': 'late'})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-stuck-request',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            timeout=30,
            retry_config=RetryConfig(
                max_retries=5,
                max_elapsed_retry_time=60.0,
                base_delay=0.05,
                jitter_ratio=0.0,
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        client.track('user-1', 'Stuck Event', message_id='msg-stuck')
        assert _wait_until(lambda: len(recorded) == 2)

        start = time.monotonic()
        client.shutdown()
        shutdown_elapsed = time.monotonic() - start

        assert _wait_until(lambda: len(errors) == 2)
        release.set()
        consumer = client.consumers[0]
        consumer.join(5.0)
        assert not consumer.is_alive()

    assert shutdown_elapsed < 0.4 + 0.3 + 0.5
    non_final, final = _split_reports(errors)
    # The first attempt timed out at the cycle deadline: one non-final report.
    assert len(non_final) == 1
    assert isinstance(non_final[0][0], requests.Timeout)
    assert non_final[0][0].outcome == 'retrying'
    # Shutdown reported the stuck request once; its late 503 is not reported.
    assert len(final) == 1
    err, ids = final[0]
    assert err.final is True
    assert isinstance(err, RetryAbortedError)
    assert not isinstance(err, APIError)
    assert isinstance(err.last_error, requests.Timeout)
    assert err.reason == 'client-timeout'
    assert ids == ['msg-stuck']


def test_throwing_on_error_is_called_once_per_batch_and_never_escapes(short_cycle):
    short_cycle(0.5)

    def respond(_index, _body, handler):
        _reply(handler, 503, {'message': 'busy'})

    calls = []

    def on_error(err, batch):
        calls.append((err.final, [m['messageId'] for m in batch]))
        raise RuntimeError('callback failed')

    with threaded_dataplane(respond) as (url, _recorded):
        client = Client(
            'wk-throwing-callback',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=FAST_RETRIES,
            on_error=on_error,
        )
        client.track('user-1', 'First', message_id='m1')
        client.track('user-1', 'Second', message_id='m2')
        client.flush()
        # The cycle end reported m1 as non-final; the raise changed nothing.
        assert _wait_until(lambda: bool(calls))
        assert all(not final and ids == ['m1'] for final, ids in calls)
        client.shutdown()
        client.join()

    # One final report per batch, even though every callback raised.
    assert sorted(ids for final, ids in calls if final) == [['m1'], ['m2']]
    assert all(ids == ['m1'] for final, ids in calls if not final)
    assert all(not c.is_alive() for c in client.consumers)
    assert client.queue.unfinished_tasks == 0


def test_flush_returns_at_once_when_no_consumer_is_running():
    with threaded_dataplane(lambda i, b, h: _reply(h, 200, {})) as (url, _):
        client = Client('wk-stopped', host=url, upload_interval=0.01)
        client.shutdown()
        client.track('user-1', 'After Shutdown')
        start = time.monotonic()
        client.flush()
        elapsed = time.monotonic() - start
    assert elapsed < 0.5


@pytest.mark.parametrize('status_line', [b'HTTP/1.1 200 OK'])
def test_2xx_with_stalled_body_is_success_and_not_resent(short_cycle, status_line):
    short_cycle(0.4)
    errors = []
    with stalled_body_server(status_line) as (url, connections):
        client = Client(
            'wk-stalled-2xx',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            timeout=30,
            retry_config=FAST_RETRIES,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            client.track('user-1', 'Stalled Success')
            start = time.monotonic()
            client.flush()
            elapsed = time.monotonic() - start
            time.sleep(0.4)
        finally:
            client.shutdown()

    # The body read ends at the cycle deadline, not at the 30s request timeout.
    assert elapsed < 1.0
    assert len(connections) == 1
    assert errors == []


def test_terminal_status_with_stalled_error_body_ends_in_the_cycle(short_cycle):
    short_cycle(0.4)
    errors = []
    with stalled_body_server(b'HTTP/1.1 401 Unauthorized') as (url, connections):
        client = Client(
            'wk-stalled-401',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            timeout=30,
            retry_config=FAST_RETRIES,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            client.track('user-1', 'Rejected')
            start = time.monotonic()
            client.flush()
            elapsed = time.monotonic() - start
        finally:
            client.shutdown()

    assert elapsed < 1.0
    assert len(connections) == 1
    assert len(errors) == 1
    err = errors[0][0]
    assert isinstance(err, APIError)
    assert err.status == 401
    assert err.status_text == 'Unauthorized'
    assert err.outcome == 'terminal'
    assert err.attempts == 1


def test_concurrent_workers_keep_their_own_cycle_deadline(short_cycle):
    short_cycle(0.6)

    def respond(_index, body, handler):
        message_id = body['batch'][0]['messageId']
        if message_id == 'slow-ok':
            # Ends after the other worker's cycle deadline, inside its own.
            time.sleep(0.35)
            _reply(handler, 200, {})
        else:
            _reply(handler, 503, {'message': 'busy'})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-two-workers',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            thread=2,
            timeout=30,
            retry_config=RetryConfig(
                max_retries=10,
                max_elapsed_retry_time=30.0,
                base_delay=0.2,
                max_backoff_delay=0.2,
                jitter_ratio=0.0,
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        client.track('user-1', 'Failing', message_id='failing')
        time.sleep(0.45)
        client.track('user-1', 'Slow But Fine', message_id='slow-ok')
        assert _wait_until(
            lambda: any(
                r['body']['batch'][0]['messageId'] == 'slow-ok' for r in recorded
            )
        )
        time.sleep(0.6)
        client.shutdown()

    slow = [r for r in recorded if r['body']['batch'][0]['messageId'] == 'slow-ok']
    failing = [r for r in recorded if r['body']['batch'][0]['messageId'] == 'failing']
    assert len(slow) == 1
    assert HEADER_RETRY_ATTEMPT not in slow[0]['headers']
    # The failing worker numbers its own attempts.
    attempts = [r['headers'].get(HEADER_RETRY_ATTEMPT) for r in failing]
    assert attempts == [None] + [str(n) for n in range(1, len(failing))]
    non_final, final = _split_reports(errors)
    assert non_final and all(ids == ['failing'] for _, ids in non_final)
    attempts = [e.attempts for e, _ in non_final]
    assert attempts == sorted(set(attempts))
    assert len(final) == 1
    assert isinstance(final[0][0], HTTPRetryAbortedError)
    assert final[0][1] == ['failing']


# ---------------------------------------------------------------------------
# Non-final and final on_error reports
# ---------------------------------------------------------------------------


def test_non_final_report_then_exactly_one_final_when_the_budget_ends(short_cycle):
    short_cycle(0.5)

    def respond(_index, _body, handler):
        _reply(handler, 503, {'message': 'still down'})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-budget-ends',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=RetryConfig(
                max_retries=10,
                max_elapsed_retry_time=1.5,
                base_delay=0.3,
                max_backoff_delay=0.3,
                jitter_ratio=0.0,
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            client.track('user-1', 'Never Delivered', message_id='msg-lost')
            client.flush()
            at_flush_return = _split_reports(errors)
            # Kept for background retry: still unfinished, still being sent.
            assert client.queue.unfinished_tasks == 1
            sent_at_return = len(recorded)
            assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        finally:
            client.shutdown()

    assert len(at_flush_return[0]) == 1 and at_flush_return[1] == []
    assert len(recorded) > sent_at_return
    non_final, final = _split_reports(errors)
    assert len(non_final) == 1
    assert len(final) == 1
    err, ids = final[0]
    assert ids == ['msg-lost']
    assert isinstance(err, RetryExhaustedError)
    assert isinstance(err, APIError)
    assert err.final is True
    assert err.outcome == 'retry_exhausted'
    assert err.status == 503
    assert err.status_text == 'Service Unavailable'
    assert err.message == 'still down'
    assert err.attempts == len(recorded)
    # The final report came after the non-final one.
    assert [err.final for err, _ in errors] == [False, True]


def test_flush_return_reports_nothing_for_a_batch_without_a_failed_attempt(
        short_cycle):
    short_cycle(3)
    entered, release = Event(), Event()

    def respond(_index, body, handler):
        if body['batch'][0]['messageId'] == 'slow':
            entered.set()
            assert release.wait(5)
        _reply(handler, 200, {})

    errors = []
    with threaded_dataplane(respond) as (url, recorded):
        client = Client(
            'wk-no-failure',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            timeout=30,
            retry_config=FAST_RETRIES,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            client.track('user-1', 'Fast', message_id='fast')
            client.track('user-1', 'Slow', message_id='slow')
            assert entered.wait(2)
            # The worker has three seconds for its request. Bound this caller's
            # wait independently and release the response only after it returns.
            client._retry_cycle_time = 0.05
            start = time.monotonic()
            client.flush()
            elapsed = time.monotonic() - start
            pending_at_return = client.queue.unfinished_tasks
            release.set()
            assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        finally:
            release.set()
            client.shutdown()

    assert elapsed < 1
    assert pending_at_return == 1
    assert errors == []
    assert len(recorded) == 2


def test_flush_return_reports_a_mid_cycle_failure_once(short_cycle):
    short_cycle(0.6)

    def respond(_index, body, handler):
        if body['batch'][0]['messageId'] == 'first':
            time.sleep(0.3)
            _reply(handler, 200, {})
        else:
            _reply(handler, 503, {'message': 'busy'})

    errors = []
    with threaded_dataplane(respond) as (url, _recorded):
        client = Client(
            'wk-mid-cycle',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=RetryConfig(
                max_retries=10,
                max_elapsed_retry_time=30.0,
                base_delay=0.2,
                max_backoff_delay=0.2,
                jitter_ratio=0.0,
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        client.track('user-1', 'First', message_id='first')
        client.track('user-1', 'Second', message_id='second')
        client.flush()
        # 'second' started at about 0.3s, so its cycle runs to about 0.9s.
        # flush() returned at 0.6s and reported its failure as non-final.
        assert _wait_until(lambda: bool(errors))
        reports_at_return = _split_reports(errors)
        time.sleep(0.6)  # past the cycle end of 'second'
        client.shutdown()

    assert [ids for _, ids in reports_at_return[0]] == [['second']]
    non_final, final = _split_reports(errors)
    assert all(ids == ['second'] for _, ids in non_final)
    attempts = [e.attempts for e, _ in non_final]
    assert attempts == sorted(set(attempts))
    assert [ids for _, ids in final] == [['second']]
    assert final[0][0].outcome == 'aborted'


def test_join_claims_collected_and_split_events(monkeypatch, short_cycle):
    short_cycle(1, join_timeout=0.05)
    entered, release = Event(), Event()
    calls, final = [], []

    def upload(*args, batch, **kwargs):
        calls.append([event['messageId'] for event in batch])
        if len(batch) > 1:
            raise _api_error(413)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr('rudderstack.analytics.consumer.post', upload)
    client = Client('wk', host='http://localhost', upload_size=2, upload_interval=10,
                    on_error=lambda err, batch: final.extend(e['messageId'] for e in batch))
    try:
        for mid in ['left', 'right']:
            client.track('u', 'split', message_id=mid)
        assert entered.wait(2)
        client.join()
        assert client.queue.unfinished_tasks == 0
        assert _wait_until(lambda: final == ['left', 'right'])
    finally:
        release.set()
        client.consumers[0].join(2)
    assert calls == [['left', 'right'], ['left']]
    assert final == ['left', 'right']

    client = Client('wk', host='http://localhost', upload_size=2, upload_interval=30,
                    on_error=lambda err, batch: final.extend(e['messageId'] for e in batch))
    client.track('u', 'collect', message_id='collected')
    assert _wait_until(client.queue.empty)
    client.join()
    assert final[-1] == 'collected'
    assert client.queue.unfinished_tasks == 0
    assert len(calls) == 2


def test_join_during_successful_response_body_read(monkeypatch, short_cycle):
    entered, release = Event(), Event()
    errors = []

    def hold_body(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr('rudderstack.analytics.request._drain_response_body', hold_body)
    short_cycle(1, join_timeout=0.05)
    with stalled_body_server(b'HTTP/1.1 200 OK') as (url, connections):
        client = Client('wk', host=url, upload_size=1, on_error=lambda e, b: errors.append(e))
        try:
            client.track('u', 'accepted')
            assert entered.wait(2)
            client.join()
            assert client.queue.unfinished_tasks == 0
        finally:
            release.set()
            client.consumers[0].join(2)
        assert len(connections) == 1
        assert errors == []


def test_blocked_callback_preserves_order_and_retry_payload(monkeypatch, short_cycle):
    entered, release = Event(), Event()
    calls, reports = [], []

    def callback(err, batch):
        reports.append((err.final, batch[0]['messageId']))
        batch[0]['messageId'] = 'edited'
        batch.clear()
        if not err.final:
            entered.set()
            assert release.wait(5)

    def send(*args, batch, **kwargs):
        calls.append(batch[0]['messageId'])
        raise _api_error(503 if len(calls) == 1 else 401)

    monkeypatch.setattr('rudderstack.analytics.consumer.post', send)
    short_cycle(0.1, join_timeout=0.1)
    client = Client('wk', host='http://localhost', upload_size=1, on_error=callback,
                    retry_config=RetryConfig(base_delay=0.3, jitter_ratio=0))
    try:
        client.track('u', 'retry', message_id='stable')
        caller = Thread(target=client.flush)
        caller.start()
        assert entered.wait(2)
        caller.join(1)
        assert not caller.is_alive()
        assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        client.join()
        assert reports == [(False, 'stable')]
        assert calls == ['stable', 'stable']
    finally:
        release.set()
    assert _wait_until(lambda: reports == [(False, 'stable'), (True, 'stable')])


def test_reports_new_attempts_once_with_elapsed_seconds():
    from queue import Queue
    from rudderstack.analytics.consumer import Consumer

    clock = FakeClock(12)
    reports = []
    consumer = Consumer(Queue(), 'wk', host='http://localhost', clock_fn=clock,
                        on_error=lambda error, batch: reports.append(error))
    progress = consumer._inflight = RetryProgress(batch=[{'messageId': 'm1'}])
    progress.first_attempt_at = 10
    progress.record_failure(_api_error(503), 'server-503', None, 1)
    consumer.report_retrying()
    consumer.report_retrying()
    clock.now += 3
    progress.record_failure(requests.Timeout(), 'client-timeout', None, 2)
    consumer.report_retrying()
    assert [(e.reason, e.attempts, e.elapsed) for e in reports] == [
        ('server-503', 1, 2), ('client-timeout', 2, 5)]


def test_error_closing_an_accepted_response_never_resends(monkeypatch):
    sends = []
    errors = []

    def send(*args, _on_status, **kwargs):
        sends.append(kwargs['batch'][0]['messageId'])
        _on_status(200)
        raise requests.ConnectionError('failed closing response')

    monkeypatch.setattr('rudderstack.analytics.consumer.post', send)
    client = Client('wk', host='http://localhost', upload_size=1,
                    on_error=lambda e, b: errors.append(e))
    client.track('u', 'accepted', message_id='accepted')
    client.shutdown()
    assert sends == ['accepted']
    assert errors == []
    assert client.queue.unfinished_tasks == 0


@pytest.mark.parametrize('status,phrase,expected_outcome', [
    (401, 'Key disabled', 'terminal'), (429, 'Slow down', 'aborted'),
])
def test_join_preserves_rejection_headers_while_body_is_pending(
        monkeypatch, short_cycle, status, phrase, expected_outcome):
    body_entered, release = Event(), Event()
    reports = []

    def hold_body(*args, **kwargs):
        body_entered.set()
        assert release.wait(5)
        return True

    def respond(_index, _body, handler):
        _reply(handler, status, phrase=phrase, headers={'Retry-After': '8'})

    monkeypatch.setattr('rudderstack.analytics.request._drain_response_body', hold_body)
    short_cycle(1.0, join_timeout=0.05)
    with threaded_dataplane(respond) as (url, requests_seen):
        client = Client('wk', host=url, upload_size=1, on_error=lambda err, _: reports.append(err))
        try:
            client.track('user', 'rejected')
            assert body_entered.wait(2)
            client.join()
            assert _wait_until(lambda: len(reports) == 1)
            err = reports[0]
            assert err.final and err.outcome == expected_outcome
            assert (err.status, err.status_text, err.attempts, err.retry_after) == (status, phrase, 1, 8)
        finally:
            release.set()
            client.consumers[0].join(2)
        assert len(requests_seen) == len(reports) == 1


def test_pending_error_callbacks_bound_event_admission(monkeypatch, short_cycle):
    entered, release = Event(), Event()
    reports = []

    def reject(*args, **kwargs):
        raise _api_error(401)

    def callback(err, batch):
        reports.append(batch[0]['messageId'])
        batch.clear()
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr('rudderstack.analytics.consumer.post', reject)
    short_cycle(0.1, join_timeout=0.1)
    client = Client('wk', host='http://localhost', max_queue_size=2, upload_size=1, on_error=callback)
    try:
        assert client.track('u', 'first', message_id='first')[0]
        assert entered.wait(1)
        assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        assert client.track('u', 'second', message_id='second')[0]
        assert _wait_until(lambda: client.queue.unfinished_tasks == 0)
        assert all(not client.track('u', 'full')[0] for _ in range(50))
        release.set()
        client.flush()
        assert reports == ['first', 'second']
        assert client.track('u', 'after', message_id='after')[0]
    finally:
        release.set()
        client.shutdown()
    assert reports == ['first', 'second', 'after']


def test_shutdown_with_zero_workers_reports_unsent_events_once():
    reports = []
    client = Client('wk', host='http://localhost', thread=0,
                    on_error=lambda err, batch: reports.append((err, batch)))
    assert client.track('u', 'unsent', message_id='unsent')[0]
    client.shutdown()
    client.join()
    assert not client.track('u', 'stopped')[0]
    assert client.queue.unfinished_tasks == 0
    assert len(reports) == 1
    error, batch = reports[0]
    assert error.final and error.attempts == 0
    assert [event['messageId'] for event in batch] == ['unsent']


def test_flush_hands_off_retained_failure_before_return_with_an_earlier_blocked_hook(monkeypatch, short_cycle):
    entered, release = Event(), Event()
    handed_off = []
    received = []
    submit = client_module._ErrorNotifier.submit

    def record_submission(notifier, error, batch):
        submit(notifier, error, batch)
        handed_off.append((batch[0]['messageId'], error.final))

    def callback(error, batch):
        msg_id = batch[0]['messageId']
        received.append((msg_id, error.final))
        if msg_id == 'first':
            entered.set()
            assert release.wait(5)

    def reject(*args, batch, **kwargs):
        raise _api_error(401 if batch[0]['messageId'] == 'first' else 503)

    monkeypatch.setattr(client_module._ErrorNotifier, 'submit', record_submission)
    monkeypatch.setattr('rudderstack.analytics.consumer.post', reject)
    short_cycle(0.1, join_timeout=0.1)
    client = Client('wk', host='http://localhost', upload_size=1, on_error=callback,
                    retry_config=RetryConfig(base_delay=2, jitter_ratio=0))
    try:
        client.track('u', 'terminal', message_id='first')
        assert entered.wait(1)
        client.track('u', 'retained', message_id='second')
        client.flush()
        assert handed_off == [('first', True), ('second', False)]
        assert received == [('first', True)]
    finally:
        release.set()
        client.join()
    assert _wait_until(lambda: received == [('first', True), ('second', False), ('second', True)])
