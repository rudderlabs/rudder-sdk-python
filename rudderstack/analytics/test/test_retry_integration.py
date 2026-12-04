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
    RetryAbortedError,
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
    assert recorded[1]['body']['batch'] == recorded[0]['body']['batch']


def test_large_error_body_uses_only_the_first_64_kib_for_diagnostics():
    from rudderstack.analytics.request import post

    prefix = b'x' * 65536
    with fake_dataplane([(429, {'Retry-After': '8'}, prefix + b'private-tail')]) as (url, _):
        with pytest.raises(APIError) as raised:
            post('test-key', host=url, batch=[])

    assert raised.value.status == 429
    assert raised.value.retry_after == 8
    assert raised.value.message == prefix.decode()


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
    assert analytics.RetryAbortedError is RetryAbortedError
    assert analytics.RetryConfig is RetryConfig
    assert analytics.RetryExhaustedError is RetryExhaustedError
    assert analytics.RetryableLaterError is RetryableLaterError
    assert analytics.APIError is APIError


def _parse_content_length(header_block):
    for line in header_block.split(b'\r\n')[1:]:
        if line.lower().startswith(b'content-length:'):
            return int(line.split(b':', 1)[1].strip())
    return 0


def _read_http_request(conn):
    buf = b''
    while b'\r\n\r\n' not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            return buf
        buf += chunk
    head, body = buf.split(b'\r\n\r\n', 1)
    content_len = _parse_content_length(head)
    while len(body) < content_len:
        chunk = conn.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b'\r\n\r\n' + body


def _serve_trickle_step(conn, step):
    if callable(step):
        step(conn)
        return
    head_bytes, body_bytes, byte_delay = step
    conn.sendall(head_bytes)
    for idx in range(len(body_bytes)):
        time.sleep(byte_delay)
        try:
            conn.sendall(body_bytes[idx:idx + 1])
        except OSError:
            break


@contextmanager
def trickle_tcp_server(steps):
    """Serve scripted raw or byte-trickled HTTP responses over loopback TCP."""
    accepted = []
    ready = Event()
    stop = Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', 0))
    sock.listen(8)
    sock.settimeout(0.05)
    port = sock.getsockname()[1]
    remaining_steps = list(steps)

    def serve():
        ready.set()
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            accepted.append(True)
            with conn:
                conn.settimeout(1.0)
                try:
                    _read_http_request(conn)
                except OSError:
                    pass
                step = (
                    remaining_steps.pop(0)
                    if remaining_steps
                    else (b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}', b'', 0.0)
                )
                _serve_trickle_step(conn, step)

    worker = Thread(target=serve, daemon=True)
    worker.start()
    ready.wait(timeout=1)
    try:
        yield f'http://127.0.0.1:{port}', accepted
    finally:
        stop.set()
        sock.close()
        worker.join(timeout=2)


def test_trickled_body_is_bounded_by_budget_and_discards_half_read_socket():
    trickle_200 = (
        b'HTTP/1.1 200 OK\r\nContent-Length: 12\r\nConnection: keep-alive\r\n\r\n',
        b'{"ok": true}',
        0.04,
    )
    fast_200 = (
        b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n{}',
        b'',
        0.0,
    )
    with trickle_tcp_server([trickle_200, fast_200]) as (url, accepted):
        client = Client(
            'wk-trickle',
            host=url,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=0.1,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        ok, _ = client.track('user-1', 'Trickled 200')
        elapsed = time.monotonic() - start
        assert ok is True
        assert elapsed < 0.22

        ok2, _ = client.track('user-1', 'Follow-up Fast 200')
        assert ok2 is True

    assert len(accepted) == 2


def test_trickled_error_bodies_preserve_status_and_retry_after_within_budget():
    trickle_401 = (
        b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 12\r\n\r\n',
        b'{"code":"x"}',
        0.04,
    )
    trickle_429 = (
        b'HTTP/1.1 429 Too Many Requests\r\nRetry-After: 8\r\nContent-Length: 12\r\n\r\n',
        b'{"code":"r"}',
        0.04,
    )

    with trickle_tcp_server([trickle_401]) as (url_401, accepted_401):
        client_401 = Client(
            'wk-trickle',
            host=url_401,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=0.1,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        with pytest.raises(APIError) as exc_401:
            client_401.track('user-1', 'Trickled 401')
        elapsed_401 = time.monotonic() - start

    assert exc_401.value.status == 401
    assert exc_401.value.outcome == 'terminal'
    assert exc_401.value.attempts == 1
    assert len(accepted_401) == 1
    assert elapsed_401 < 0.22

    with trickle_tcp_server([trickle_429]) as (url_429, accepted_429):
        client_429_budget = Client(
            'wk-trickle',
            host=url_429,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=0.1,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        with pytest.raises(RetryExhaustedError) as exc_429_budget:
            client_429_budget.track('user-1', 'Trickled 429 Budget')
        elapsed_429 = time.monotonic() - start

    assert isinstance(exc_429_budget.value, APIError)
    assert exc_429_budget.value.status == 429
    assert exc_429_budget.value.reason == 'server-429'
    assert exc_429_budget.value.retry_after == 8.0
    assert exc_429_budget.value.attempts == 1
    assert len(accepted_429) == 1
    assert elapsed_429 < 0.22

    with trickle_tcp_server([trickle_429]) as (url_429_cap, accepted_429_cap):
        client_429_cap = Client(
            'wk-trickle',
            host=url_429_cap,
            sync_mode=True,
            gzip=False,
            timeout=0.1,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=30.0,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        with pytest.raises(RetryableLaterError) as exc_429_cap:
            client_429_cap.track('user-1', 'Trickled 429 Timeout')
        elapsed_429_cap = time.monotonic() - start

    assert exc_429_cap.value.status == 429
    assert exc_429_cap.value.retry_after == 8.0
    assert exc_429_cap.value.attempts == 1
    assert len(accepted_429_cap) == 1
    assert elapsed_429_cap < 0.22


def test_zero_length_and_gzip_error_responses_preserve_keepalive_pool():
    gz_error = gzip.compress(b'{"code":"invalid_write_key","message":"Denied"}')

    def serve_keepalive_pair(conn):
        conn.sendall(
            b'HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n'
        )
        _read_http_request(conn)
        head = (
            b'HTTP/1.1 401 Unauthorized\r\n'
            b'Content-Type: application/json\r\n'
            b'Content-Encoding: gzip\r\n'
            + f'Content-Length: {len(gz_error)}\r\n'.encode('ascii')
            + b'Connection: close\r\n\r\n'
        )
        conn.sendall(head + gz_error)

    with trickle_tcp_server([serve_keepalive_pair]) as (url, accepted):
        client = Client('wk-pool', host=url, sync_mode=True, gzip=False)
        ok, _ = client.track('user-1', 'Empty 204')
        assert ok is True

        with pytest.raises(APIError) as exc_info:
            client.track('user-1', 'Gzipped 401')
        assert exc_info.value.status == 401
        assert exc_info.value.code == 'invalid_write_key'
        assert exc_info.value.message == 'Denied'

    assert len(accepted) == 1


def test_slow_response_headers_exceeding_budget_fail_with_client_timeout():
    def slow_header_lines(conn):
        conn.sendall(b'HTTP/1.1 200 OK\r\n')
        for idx in range(11):
            time.sleep(0.04)
            try:
                conn.sendall(f'X-Slow-{idx}: 1\r\n'.encode('ascii'))
            except OSError:
                return
        try:
            conn.sendall(b'Content-Length: 2\r\n\r\n{}')
        except OSError:
            return

    fast_200 = (
        b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}',
        b'',
        0.0,
    )
    with trickle_tcp_server([slow_header_lines, fast_200]) as (url, accepted):
        tight_client = Client(
            'wk-slow-hdr',
            host=url,
            sync_mode=True,
            gzip=False,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=0.1,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
        )
        start = time.monotonic()
        with pytest.raises(RetryExhaustedError) as exc_info:
            tight_client.track('user-1', 'Slow Headers')
        elapsed = time.monotonic() - start

        assert isinstance(exc_info.value, requests.Timeout)
        assert exc_info.value.reason == 'client-timeout'
        assert exc_info.value.attempts == 1
        assert elapsed < 0.22

        healthy_client = Client('wk-slow-hdr', host=url, sync_mode=True, gzip=False)
        ok, _ = healthy_client.track('user-1', 'Follow-up Fast 200')
        assert ok is True

    assert len(accepted) == 2


def test_queued_429_cooldown_is_shared_across_clients_and_isolated_by_key():
    first_429_sent = Event()

    def send_429_and_signal(handler):
        payload = json.dumps(
            {'code': 'rate_limited', 'message': 'Too Many Requests'}
        ).encode('utf-8')
        handler.send_response(429)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Retry-After', '2')
        handler.end_headers()
        handler.wfile.write(payload)
        first_429_sent.set()

    steps = [
        send_429_and_signal,
        (200, {}, {'ok': True}),
        (200, {}, {'ok': True}),
        (200, {}, {'ok': True}),
    ]
    retry_cfg = RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0)
    with fake_dataplane(steps) as (url, recorded):
        # Hostnames are case-insensitive, so both clients share one scope.
        client_a = Client(
            'wk-shared-proc',
            host=url.replace('127.0.0.1', 'localhost'),
            upload_size=1,
            upload_interval=0.01,
            retry_config=retry_cfg,
        )
        client_b = Client(
            'wk-shared-proc',
            host=url.replace('127.0.0.1', 'LOCALHOST') + '/',
            upload_size=1,
            upload_interval=0.01,
            retry_config=retry_cfg,
        )
        client_other = Client(
            'wk-other-proc',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=retry_cfg,
        )
        try:
            client_a.track('user-1', 'From Client A', message_id='msg-a')
            assert first_429_sent.wait(timeout=2.0)
            time.sleep(0.02)

            client_b.track('user-1', 'From Client B', message_id='msg-b')
            client_other.track('user-1', 'From Other Key', message_id='msg-other')

            client_other.flush()
            client_a.flush()
            client_b.flush()
        finally:
            client_other.shutdown()
            client_a.shutdown()
            client_b.shutdown()

    first_429_time = recorded[0]['time']
    by_msg_id = {}
    for entry in recorded:
        msg_id = entry['body']['batch'][0]['messageId']
        by_msg_id.setdefault(msg_id, []).append(entry)

    assert len(by_msg_id['msg-other']) == 1
    assert (by_msg_id['msg-other'][0]['time'] - first_429_time) < 0.5

    assert len(by_msg_id['msg-b']) == 1
    assert HEADER_RETRY_ATTEMPT not in by_msg_id['msg-b'][0]['headers']
    assert (by_msg_id['msg-b'][0]['time'] - first_429_time) >= 1.9

    assert len(by_msg_id['msg-a']) == 2
    assert by_msg_id['msg-a'][1]['headers'][HEADER_RETRY_ATTEMPT] == '1'


def test_queued_429_retry_after_past_budget_keeps_cooldown_without_blocking_flush():
    steps = [
        (
            429,
            {'Retry-After': '3600'},
            {'code': 'rate_limited', 'message': 'Retry in 1 hour'},
        ),
        (200, {}, {'ok': True}),
    ]
    errors = []
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-huge-ra',
            host=url,
            upload_size=1,
            upload_interval=0.01,
            retry_config=RetryConfig(
                max_retries=3,
                max_elapsed_retry_time=5.0,
                base_delay=0.01,
                jitter_ratio=0.0,
            ),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        start = time.monotonic()
        try:
            client.track('user-1', 'Dropped Batch', message_id='msg-drop')
            client.track('user-1', 'Blocked By Cooldown', message_id='msg-next')
            client.flush()
        finally:
            client.shutdown()
        elapsed = time.monotonic() - start

    assert elapsed < 1.0
    # Second batch must NOT send during the server-requested 3600s cooldown.
    assert len(recorded) == 1
    assert len(errors) == 2
    assert isinstance(errors[0][0], RetryExhaustedError)
    assert errors[0][0].attempts == 1
    assert errors[0][0].retry_after == 3600.0
    assert [m['messageId'] for m in errors[0][1]] == ['msg-drop']
    assert isinstance(errors[1][0], RetryExhaustedError)
    assert errors[1][0].reason == 'server-429'
    assert errors[1][0].attempts == 0
    assert errors[1][0].retry_after >= 3590.0
    assert [m['messageId'] for m in errors[1][1]] == ['msg-next']


def test_2xx_with_oversized_retry_after_header_succeeds_without_retry():
    huge_retry_after = '9' * 5000
    steps = [(200, {'Retry-After': huge_retry_after}, {'ok': True})]
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-200-huge-ra',
            host=url,
            sync_mode=True,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0),
        )
        ok, _ = client.track('user-1', 'Accepted With Huge Retry-After')
        assert ok is True

    assert len(recorded) == 1


def test_join_interrupting_retry_wait_reports_last_failure_to_on_error(caplog):
    first_429_sent = Event()

    def send_429(handler):
        payload = json.dumps(
            {'code': 'rate_limited', 'message': 'Too Many Requests'}
        ).encode('utf-8')
        handler.send_response(429)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Retry-After', '10')
        handler.end_headers()
        handler.wfile.write(payload)
        first_429_sent.set()

    errors = []
    with caplog.at_level('ERROR', logger='rudderstack'):
        with fake_dataplane([send_429]) as (url, recorded):
            client = Client(
                'wk-abort-wait',
                host=url,
                upload_size=1,
                upload_interval=0.01,
                retry_config=RetryConfig(
                    max_retries=3,
                    max_elapsed_retry_time=30.0,
                    base_delay=0.01,
                    jitter_ratio=0.0,
                ),
                on_error=lambda err, batch: errors.append((err, batch)),
            )
            client.track('user-1', 'Interrupted Event', message_id='msg-abort')
            assert first_429_sent.wait(timeout=2.0)
            time.sleep(0.05)

            start = time.monotonic()
            client.join()
            elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert len(recorded) == 1
    assert client.queue.unfinished_tasks == 0
    assert len(errors) == 1
    err = errors[0][0]
    assert isinstance(err, RetryAbortedError)
    # The dropped batch carries its last failure, not only "consumer stopped".
    assert isinstance(err, APIError)
    assert err.status == 429
    assert err.status_text == 'Too Many Requests'
    assert err.message == 'Too Many Requests'
    assert err.reason == 'server-429'
    assert err.outcome == 'aborted'
    assert err.attempts == 1
    assert err.retry_after == 10.0
    assert [m['messageId'] for m in errors[0][1]] == ['msg-abort']
    assert any(
        '429 Too Many Requests' in rec.getMessage() for rec in caplog.records
    )


def test_queued_413_splits_batch_and_drops_only_oversized_event():
    delivered_ids = []
    lock = Lock()

    def reject_if_contains_big(handler):
        with lock:
            batch = recorded[-1]['body']['batch']
        ids = [m['messageId'] for m in batch]
        if 'msg-big' in ids:
            payload = json.dumps(
                {'code': 'payload_too_large', 'message': 'Payload Too Large'}
            ).encode('utf-8')
            handler.send_response(413)
            handler.send_header('Content-Type', 'application/json')
            handler.end_headers()
            handler.wfile.write(payload)
            return
        with lock:
            delivered_ids.extend(ids)
        payload = json.dumps({'ok': True}).encode('utf-8')
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.end_headers()
        handler.wfile.write(payload)

    errors = []
    steps = [reject_if_contains_big] * 10
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-split-413',
            host=url,
            upload_size=4,
            upload_interval=0.05,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            for mid in ('msg-1', 'msg-2', 'msg-big', 'msg-4'):
                client.track('user-1', 'Batch Event', message_id=mid)
            client.flush()
        finally:
            client.shutdown()

    assert delivered_ids == ['msg-1', 'msg-2', 'msg-4']
    assert len(errors) == 1
    assert isinstance(errors[0][0], APIError)
    assert errors[0][0].status == 413
    assert [m['messageId'] for m in errors[0][1]] == ['msg-big']


def test_queued_413_splits_combined_oversized_batch_and_delivers_all_events():
    delivered_ids = []
    lock = Lock()

    def reject_if_more_than_two(handler):
        with lock:
            batch = recorded[-1]['body']['batch']
        if len(batch) > 2:
            payload = json.dumps(
                {'code': 'payload_too_large', 'message': 'Batch Too Large'}
            ).encode('utf-8')
            handler.send_response(413)
            handler.send_header('Content-Type', 'application/json')
            handler.end_headers()
            handler.wfile.write(payload)
            return
        with lock:
            delivered_ids.extend(m['messageId'] for m in batch)
        payload = json.dumps({'ok': True}).encode('utf-8')
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/json')
        handler.end_headers()
        handler.wfile.write(payload)

    errors = []
    steps = [reject_if_more_than_two] * 10
    with fake_dataplane(steps) as (url, recorded):
        client = Client(
            'wk-split-all-ok',
            host=url,
            upload_size=4,
            upload_interval=0.05,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01, jitter_ratio=0.0),
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        try:
            for mid in ('m-1', 'm-2', 'm-3', 'm-4'):
                client.track('user-1', 'Batch Event', message_id=mid)
            client.flush()
        finally:
            client.shutdown()

    assert delivered_ids == ['m-1', 'm-2', 'm-3', 'm-4']
    assert errors == []
