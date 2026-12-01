"""Fake-dataplane integration tests for the v3 HTTP retry contract."""
from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket
from threading import Event, Lock, Thread
import time

import pytest
import requests

import rudderstack.analytics as analytics
from rudderstack.analytics.client import Client
from rudderstack.analytics.request import APIError
from rudderstack.analytics.retry import (
    HEADER_RETRY_ATTEMPT,
    HEADER_RETRY_REASON,
    HEADER_SINCE_FIRST_ATTEMPT,
    HEADER_SINCE_LAST_ATTEMPT,
    RetryConfig,
    RetryExhaustedError,
    RetryableLaterError,
)


class ThreadingHTTPServer(HTTPServer):
    allow_reuse_address = True


@contextmanager
def fake_dataplane(responses):
    """Run a local HTTP fake dataplane scripting (status, headers, body) tuples."""
    recorded = []
    lock = Lock()
    script = list(responses)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw_len = int(self.headers.get('Content-Length', '0'))
            body = self.rfile.read(raw_len)
            if self.headers.get('Content-Encoding') == 'gzip':
                body = gzip.decompress(body)
            parsed_body = json.loads(body.decode('utf-8'))
            captured_headers = {k: v for k, v in self.headers.items()}
            now = time.monotonic()
            with lock:
                recorded.append(
                    {
                        'time': now,
                        'path': self.path,
                        'headers': captured_headers,
                        'body': parsed_body,
                    }
                )
                step = script.pop(0) if script else (200, {}, {'ok': True})

            if callable(step):
                step(self)
                return

            status, resp_headers, resp_body = step
            payload = (
                json.dumps(resp_body).encode('utf-8')
                if isinstance(resp_body, dict)
                else resp_body
            )
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            for k, v in resp_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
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


@contextmanager
def raw_tcp_server(raw_http_responses):
    """Serve raw HTTP responses (including truncated bodies) over loopback TCP."""
    attempts = []
    ready = Event()
    stop = Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', 0))
    sock.listen(8)
    sock.settimeout(0.05)
    port = sock.getsockname()[1]
    queue_steps = list(raw_http_responses)

    def serve():
        ready.set()
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                try:
                    data = conn.recv(65536)
                except OSError:
                    data = b''
                attempts.append(data)
                response_bytes = (
                    queue_steps.pop(0)
                    if queue_steps
                    else b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'
                )
                conn.sendall(response_bytes)

    worker = Thread(target=serve, daemon=True)
    worker.start()
    ready.wait(timeout=1)
    try:
        yield f'http://127.0.0.1:{port}', attempts
    finally:
        stop.set()
        sock.close()
        worker.join(timeout=2)


def test_queued_429_retry_after_waits_sends_headers_and_preserves_message_id():
    steps = [
        (
            429,
            {'Retry-After': '1'},
            {'code': 'rate_limited', 'message': 'Too Many Requests'},
        ),
        (200, {}, {'ok': True}),
    ]
    errors = []
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-test',
            host=url,
            upload_interval=0.02,
            retry_config=RetryConfig(
                max_retries=3, base_delay=0.05, jitter_ratio=0.0
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            ok, msg = client.track('user-1', 'Checkout Started', message_id='msg-fixed-1')
            assert ok is True
            client.flush()
        finally:
            client.shutdown()

    assert errors == []
    assert len(recorded) == 2

    first, second = recorded
    assert HEADER_RETRY_ATTEMPT not in first['headers']
    assert HEADER_RETRY_REASON not in first['headers']

    assert second['headers'][HEADER_RETRY_ATTEMPT] == '1'
    assert second['headers'][HEADER_RETRY_REASON] == 'server-429'
    assert int(second['headers'][HEADER_SINCE_LAST_ATTEMPT]) >= 950
    assert int(second['headers'][HEADER_SINCE_FIRST_ATTEMPT]) >= 950
    assert (second['time'] - first['time']) >= 0.95
    assert first['body']['batch'][0]['messageId'] == 'msg-fixed-1'
    assert second['body']['batch'][0]['messageId'] == 'msg-fixed-1'


@pytest.mark.parametrize('status', [400, 401, 403, 404, 413, 415, 422])
def test_terminal_4xx_responses_never_retry(status):
    steps = [(status, {'Retry-After': '1'}, {'code': 'err', 'message': 'terminal'})]
    errors = []
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-test',
            host=url,
            upload_interval=0.02,
            retry_config=RetryConfig(max_retries=3, base_delay=0.01, jitter_ratio=0.0),
            on_error=lambda err, batch: errors.append(err),
        )
        try:
            client.track('user-1', 'Terminal Event')
            client.flush()
        finally:
            client.shutdown()

    assert len(recorded) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], APIError)
    assert not isinstance(errors[0], RetryExhaustedError)
    assert errors[0].status == status
    assert errors[0].outcome == 'terminal'


@pytest.mark.parametrize('status', [408, 418, 421, 425, 500, 501, 502, 503, 504])
def test_retryable_statuses_retry_with_exact_reason_and_succeed(status):
    steps = [
        (status, {}, {'code': 'transient', 'message': 'try again'}),
        (200, {}, {'ok': True}),
    ]
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-test',
            host=url,
            sync_mode=True,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0),
        )
        ok, msg = client.track('user-1', 'Transient Event')
        assert ok is True
        assert msg['type'] == 'track'

    assert len(recorded) == 2
    assert HEADER_RETRY_ATTEMPT not in recorded[0]['headers']
    assert recorded[1]['headers'][HEADER_RETRY_ATTEMPT] == '1'
    assert recorded[1]['headers'][HEADER_RETRY_REASON] == f'server-{status}'


def test_queued_429_pauses_write_key_scope_without_burning_other_batch_attempts():
    steps = [
        (
            429,
            {'Retry-After': '1'},
            {'code': 'rate_limited', 'message': 'slow down'},
        ),
        (200, {}, {'ok': True}),
        (200, {}, {'ok': True}),
    ]
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-shared',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0),
        )
        try:
            client.track('user-1', 'Event One', message_id='m-1')
            time.sleep(0.05)
            client.track('user-1', 'Event Two', message_id='m-2')
            client.flush()
        finally:
            client.shutdown()

    assert len(recorded) == 3
    m2_requests = [
        req for req in recorded if req['body']['batch'][0]['messageId'] == 'm-2'
    ]
    assert len(m2_requests) == 1
    assert HEADER_RETRY_ATTEMPT not in m2_requests[0]['headers']
    assert (m2_requests[0]['time'] - recorded[0]['time']) >= 0.95


def test_sync_mode_returns_retryable_later_above_blocking_cap_and_preserves_id_on_resend():
    steps = [
        (
            429,
            {'Retry-After': '10'},
            {'code': 'rate_limited', 'message': 'Wait 10s'},
        ),
        (200, {}, {'ok': True}),
    ]
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-sync',
            host=url,
            sync_mode=True,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=30.0,
                base_delay=0.05,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        with pytest.raises(RetryableLaterError) as exc_info:
            client.track('user-1', 'Sync Event', message_id='caller-msg-id')
        elapsed = time.monotonic() - start

        err = exc_info.value
        assert isinstance(err, APIError)
        assert not isinstance(err, RetryExhaustedError)
        assert err.outcome == 'retryable_later'
        assert err.reason == 'server-429'
        assert err.retry_after == 10.0
        assert elapsed < 1.0

        ok, msg = client.track('user-1', 'Sync Event', message_id='caller-msg-id')
        assert ok is True
        assert msg['messageId'] == 'caller-msg-id'

    assert len(recorded) == 2
    assert recorded[0]['body']['batch'][0]['messageId'] == 'caller-msg-id'
    assert recorded[1]['body']['batch'][0]['messageId'] == 'caller-msg-id'


def test_stalled_server_respects_max_elapsed_retry_time_deadline():
    release_handler = Event()

    def stall(handler):
        release_handler.wait(timeout=1.0)

    with fake_dataplane([stall]) as (url, recorded):
        client = Client(
            'wk-stall',
            host=url,
            sync_mode=True,
            timeout=15.0,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=0.2,
                base_delay=0.02,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        try:
            with pytest.raises(RetryExhaustedError) as exc_info:
                client.track('user-1', 'Stalled Event')
        finally:
            release_handler.set()
        elapsed = time.monotonic() - start

    assert isinstance(exc_info.value, requests.Timeout)
    assert exc_info.value.reason == 'client-timeout'
    assert exc_info.value.attempts == 1
    assert len(recorded) == 1
    assert elapsed < 1.0


def test_truncated_response_bodies_keep_status_and_header_classification():
    truncated_401 = (
        b'HTTP/1.1 401 Unauthorized\r\n'
        b'Content-Type: application/json\r\n'
        b'Content-Length: 100\r\n\r\n'
        b'{"code":'
    )
    truncated_200 = (
        b'HTTP/1.1 200 OK\r\n'
        b'Content-Type: application/json\r\n'
        b'Content-Length: 100\r\n\r\n'
        b'{'
    )
    truncated_429 = (
        b'HTTP/1.1 429 Too Many Requests\r\n'
        b'Retry-After: 8\r\n'
        b'Content-Length: 100\r\n\r\n'
        b'{'
    )

    with raw_tcp_server([truncated_401]) as (url, attempts_401):
        client = Client(
            'wk-trunc',
            host=url,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(max_retries=3, base_delay=0.01, jitter_ratio=0.0),
        )
        with pytest.raises(APIError) as exc_info:
            client.track('user-1', 'Truncated 401')
        assert exc_info.value.status == 401
        assert exc_info.value.outcome == 'terminal'
        assert len(attempts_401) == 1

    with raw_tcp_server([truncated_200]) as (url, attempts_200):
        client = Client(
            'wk-trunc',
            host=url,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(max_retries=3, base_delay=0.01, jitter_ratio=0.0),
        )
        ok, _ = client.track('user-1', 'Truncated 200')
        assert ok is True
        assert len(attempts_200) == 1

    with raw_tcp_server([truncated_429]) as (url, attempts_429):
        client = Client(
            'wk-trunc',
            host=url,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(max_retries=3, base_delay=0.01, jitter_ratio=0.0),
        )
        with pytest.raises(RetryableLaterError) as exc_info:
            client.track('user-1', 'Truncated 429')
        assert exc_info.value.status == 429
        assert exc_info.value.retry_after == 8.0
        assert len(attempts_429) == 1


def test_join_wakes_consumer_immediately_during_long_cooldown_sleep():
    client = Client('wk-join', host='http://127.0.0.1:9', thread=2)
    scope = client.consumers[0]._scope_key
    client._cooldown_registry.pause(scope, time.monotonic() + 30.0)
    time.sleep(0.05)

    start = time.monotonic()
    client.join()
    elapsed = time.monotonic() - start

    assert elapsed < 0.5
    for consumer in client.consumers:
        assert not consumer.is_alive()


def test_module_exports_retry_types_and_forwards_retry_config():
    assert analytics.RetryConfig is RetryConfig
    assert analytics.RetryExhaustedError is RetryExhaustedError
    assert analytics.RetryableLaterError is RetryableLaterError
    assert analytics.APIError is APIError
