"""Exercise the asynchronous SDK over real loopback HTTP connections."""

import atexit
import base64
from datetime import datetime, timezone
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from queue import Queue
from threading import Thread
import unittest
from unittest import mock

from rudderstack.analytics import APIError, RetryAbortedError, RetryConfig, request
from rudderstack.analytics.client import Client
from rudderstack.analytics.consumer import Consumer


WRITE_KEY = 'loopback-write-key'


class BatchHandler(BaseHTTPRequestHandler):
    timeout = 2

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.received.put((self.path, self.headers, body))
        status = next(self.server.statuses, 200)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        if status == 429 and self.server.retry_after is not None:
            self.send_header('Retry-After', self.server.retry_after)
        self.end_headers()
        if status != 200:
            self.wfile.write(b'{"code":"rejected","message":"batch failed"}')

    def log_message(self, *args):
        pass


class TestHttpIntegration(unittest.TestCase):
    def make_client(self, *statuses, upload_size=1, retry_after=None):
        server = HTTPServer(('127.0.0.1', 0), BatchHandler)
        self.addCleanup(server.server_close)
        self.received = server.received = Queue()
        server.statuses = iter(statuses)
        server.retry_after = retry_after
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(server.shutdown)

        # Ignore proxy settings inherited from the machine running the tests.
        self.enterContext(mock.patch.object(request._session, 'trust_env', False))
        self.on_error = mock.Mock()
        client = Client(
            WRITE_KEY, host='http://127.0.0.1:{}'.format(server.server_port),
            upload_size=upload_size, upload_interval=1,
            retry_config=RetryConfig(max_retries=2, base_delay=0.01,
                                     jitter_ratio=0, rate_limit_fallback_delay=0.1),
            timeout=2, on_error=self.on_error)
        self.addCleanup(atexit.unregister, client.join)
        self.addCleanup(self.join_client, client)
        return client

    def run_bounded(self, operation):
        # Fail fast if an operation waits for the full 45-second retry cycle.
        errors = Queue()

        def run():
            try:
                operation()
            except Exception as error:
                errors.put(error)

        worker = Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), operation.__name__ + ' timed out')
        if not errors.empty():
            raise errors.get_nowait()

    def flush_client(self, client):
        self.run_bounded(client.flush)
        self.assertEqual(client.queue.unfinished_tasks, 0)

    def join_client(self, client):
        self.run_bounded(client.join)
        for consumer in client.consumers:
            self.assertFalse(consumer.is_alive())

    def shutdown_client(self, client):
        self.run_bounded(client.shutdown)
        self.assertEqual(client.queue.unfinished_tasks, 0)
        for consumer in client.consumers:
            self.assertFalse(consumer.is_alive())

    def read_batch(self, attempt=None, reason=None):
        path, headers, body = self.received.get(timeout=2)
        self.assertEqual(path, '/v1/batch')
        auth = base64.b64encode((WRITE_KEY + ':').encode()).decode('ascii')
        self.assertEqual(headers['Authorization'], 'Basic ' + auth)
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        self.assertEqual(headers.get('Rsa-Retry-Attempt'), attempt)
        self.assertEqual(headers.get('Rsa-Retry-Reason'), reason)
        payload = json.loads(gzip.decompress(body))
        sent_at = datetime.fromisoformat(payload['sentAt'])
        self.assertEqual(sent_at.tzinfo, timezone.utc)
        return payload['batch']

    def test_sends_mixed_events_in_one_batch(self):
        # Queue all five events before the consumer starts its interval.
        with mock.patch.object(Consumer, 'start'):
            client = self.make_client(upload_size=5)
        client.track('user', 'Purchased', {'total': 42})
        client.identify('user', {'name': 'Ada'})
        client.page('user', 'Shop', 'Checkout')
        client.group('user', 'team', {'plan': 'pro'})
        client.alias('guest', 'user')
        client.consumers[0].start()
        self.flush_client(client)

        self.on_error.assert_not_called()
        batch = self.read_batch()
        self.assertTrue(self.received.empty())
        self.assertEqual([event['type'] for event in batch],
                         ['track', 'identify', 'page', 'group', 'alias'])
        for event in batch:
            self.assertEqual(event['userId'], 'user')
            self.assertEqual(event['channel'], 'server')
        track, identify, page, group, alias = batch
        self.assertEqual(track['event'], 'Purchased')
        self.assertEqual(track['properties'], {'total': 42})
        self.assertEqual(identify['context']['traits'], {'name': 'Ada'})
        self.assertEqual(page['category'], 'Shop')
        self.assertEqual(page['name'], 'Checkout')
        self.assertEqual(group['groupId'], 'team')
        self.assertEqual(group['traits'], {'plan': 'pro'})
        self.assertEqual(alias['previousId'], 'guest')

    def test_retries_same_batch_after_server_error_and_rate_limit(self):
        client = self.make_client(503, 429, 200)
        _, message = client.track('user', 'Purchased')
        self.flush_client(client)

        self.on_error.assert_not_called()
        self.assertEqual(self.read_batch(), [message])
        self.assertEqual(self.read_batch('1', 'server-503'), [message])
        self.assertEqual(self.read_batch('2', 'server-429'), [message])
        self.assertTrue(self.received.empty())

    def test_bad_request_reports_failed_batch_without_retry(self):
        client = self.make_client(400)
        _, message = client.track('user', 'Purchased')
        self.flush_client(client)

        self.assertEqual(self.read_batch(), [message])
        self.assertTrue(self.received.empty())
        self.on_error.assert_called_once()
        error, batch = self.on_error.call_args.args
        self.assertIsInstance(error, APIError)
        self.assertEqual(error.status, 400)
        self.assertEqual(error.status_text, 'Bad Request')
        self.assertEqual(error.code, 'rejected')
        self.assertEqual(error.message, 'batch failed')
        self.assertEqual(error.reason, 'bad-request')
        self.assertEqual(error.attempts, 1)
        self.assertEqual(error.outcome, 'terminal')
        self.assertTrue(error.final)
        self.assertEqual(batch, [message])

    def test_shutdown_flushes_pending_event_and_stops_consumers(self):
        client = self.make_client(503, 200)
        _, message = client.track('user', 'Completed')
        self.shutdown_client(client)

        self.on_error.assert_not_called()
        self.assertEqual(self.read_batch(), [message])
        self.assertEqual(self.read_batch('1', 'server-503'), [message])
        self.assertTrue(self.received.empty())

    def test_flush_defers_long_retry_and_shutdown_reports_aborted_batch(self):
        # The server delay exceeds one flush cycle but fits the queued retry budget.
        client = self.make_client(429, retry_after='120')
        _, message = client.track('user', 'Deferred')
        self.run_bounded(client.flush)

        self.assertEqual(client.queue.unfinished_tasks, 1)
        self.on_error.assert_called_once()
        retrying, batch = self.on_error.call_args.args
        self.assertFalse(retrying.final)
        self.assertEqual(retrying.outcome, 'retrying')
        self.assertEqual(retrying.retry_after, 120)
        self.assertEqual(batch, [message])

        self.shutdown_client(client)
        self.assertEqual(self.on_error.call_count, 2)
        aborted, batch = self.on_error.call_args.args
        self.assertIsInstance(aborted, RetryAbortedError)
        self.assertTrue(aborted.final)
        self.assertEqual(aborted.outcome, 'aborted')
        self.assertEqual(aborted.status, 429)
        self.assertEqual(aborted.reason, 'server-429')
        self.assertEqual(aborted.attempts, 1)
        self.assertEqual(batch, [message])
        self.assertEqual(self.read_batch(), [message])
        self.assertTrue(self.received.empty())
