import unittest
from unittest import mock
import time
import json
import logging
import requests

from rudderstack.analytics.test.test_constants import TEST_PROXY

from queue import Queue

from rudderstack.analytics.consumer import Consumer, MAX_MSG_SIZE
from rudderstack.analytics.request import APIError
from rudderstack.analytics.retry import RetryAbortedError, RetryConfig, RetryExhaustedError


TEST_WRITE_KEY = 'test-write-key'
TEST_DATA_PLANE_URL = 'https://example.test'


class TestConsumer(unittest.TestCase):

    def test_cooldown_scope_ignores_scheme_and_hostname_case(self):
        def scope(host, write_key=TEST_WRITE_KEY):
            return Consumer(Queue(), write_key, host=host)._scope_key

        base = scope('https://dp.example.test/Data-Plane')
        self.assertEqual(base, scope('HTTPS://DP.Example.TEST/Data-Plane/'))
        self.assertNotEqual(base, scope('https://dp.example.test/data-plane'))
        self.assertNotEqual(base, scope('https://dp.example.test:8443/Data-Plane'))
        self.assertNotEqual(base, scope('https://dp.example.test/Data-Plane', 'other-key'))
        self.assertEqual(scope(None)[0], '')
        self.assertEqual(scope('HTTPS://DP.Example.TEST/'), scope('https://dp.example.test'))

    def test_next(self):
        q = Queue()
        consumer = Consumer(q, '')
        q.put(1)
        next = consumer.next()
        self.assertEqual(next, [1])

    def test_next_limit(self):
        q = Queue()
        upload_size = 50
        consumer = Consumer(q, '', upload_size)
        for i in range(10000):
            q.put(i)
        next = consumer.next()
        self.assertEqual(next, list(range(upload_size)))

    def test_dropping_oversize_msg(self):
        q = Queue()
        consumer = Consumer(q, '')
        oversize_msg = {'m': 'x' * MAX_MSG_SIZE}
        q.put(oversize_msg)
        next = consumer.next()
        self.assertEqual(next, [])
        self.assertTrue(q.empty())

    @mock.patch('rudderstack.analytics.consumer.post')
    def test_upload(self, post):
        q = Queue()
        consumer = Consumer(q, host=TEST_DATA_PLANE_URL,
                            write_key=TEST_WRITE_KEY)
        track = {
            'type': 'track',
            'event': 'python event',
            'userId': 'userId'
        }
        q.put(track)
        success = consumer.upload()
        self.assertTrue(success)
        post.assert_called_once()

    def test_on_error_gets_redacted_connection_error(self):
        write_key = 'SECRET_WRITE_KEY_5579'
        errors = []
        q = Queue()
        q.put({'type': 'track', 'event': 'python event', 'userId': 'userId'})
        consumer = Consumer(q, write_key, host='http://127.0.0.1:1',
                            retries=0, timeout=2,
                            on_error=lambda e, batch: errors.append(e))

        self.assertFalse(consumer.upload())

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], requests.ConnectionError)
        self.assertIn('refused', str(errors[0]).lower())
        self.assertIsNone(errors[0].request)

    @mock.patch('rudderstack.analytics.consumer.post')
    def test_raising_on_error_does_not_escape(self, post):
        write_key = 'SECRET_WRITE_KEY_5579'
        post.side_effect = requests.ConnectionError('refused')
        q = Queue()
        q.put({'type': 'track', 'event': 'python event', 'userId': 'userId'})
        consumer = Consumer(q, write_key, retries=0, on_error=mock.Mock(
            side_effect=ValueError('callback saw {0}'.format(write_key))))

        with self.assertLogs('rudderstack', logging.ERROR) as logs:
            self.assertFalse(consumer.upload())

        self.assertEqual(q.unfinished_tasks, 0)
        self.assertNotIn(write_key, ' '.join(logs.output))

    def test_upload_interval(self):
        # Put _n_ items in the queue, pausing a little bit more than
        # _upload_interval_ after each one.
        # The consumer should upload _n_ times.
        q = Queue()

        upload_interval = 0.3
        consumer = Consumer(q, host=TEST_DATA_PLANE_URL, 
        write_key=TEST_WRITE_KEY, upload_size=10,
                            upload_interval=upload_interval)
        with mock.patch('rudderstack.analytics.consumer.post') as mock_post:
            consumer.start()
            for i in range(0, 3):
                track = {
                    'type': 'track',
                    'event': 'python event %d' % i,
                    'userId': 'userId'
                }
                q.put(track)
                time.sleep(upload_interval * 1.1)
            self.assertEqual(mock_post.call_count, 3)

    def test_multiple_uploads_per_interval(self):
        # Put _upload_size*2_ items in the queue at once, then pause for
        # _upload_interval_. The consumer should upload 2 times.
        q = Queue()
        upload_interval = 0.5
        upload_size = 10
        consumer = Consumer(q,host=TEST_DATA_PLANE_URL, 
        write_key=TEST_WRITE_KEY, upload_size=upload_size,
                            upload_interval=upload_interval)
        with mock.patch('rudderstack.analytics.consumer.post') as mock_post:
            consumer.start()
            for i in range(0, upload_size * 2):
                track = {
                    'type': 'track',
                    'event': 'python event %d' % i,
                    'userId': 'userId'
                }
                q.put(track)
            time.sleep(upload_interval * 1.1)
            self.assertEqual(mock_post.call_count, 2)

    @mock.patch('rudderstack.analytics.consumer.post')
    def test_request(self, post):
        consumer = Consumer(None, host=TEST_DATA_PLANE_URL,
                            write_key=TEST_WRITE_KEY)
        track = {
            'type': 'track',
            'event': 'python event',
            'userId': 'userId'
        }
        consumer.request([track])
        post.assert_called_once()

    def _test_request_retry(self, consumer,
                            expected_exception, exception_count):

        def mock_post(*args, **kwargs):
            mock_post.call_count += 1
            if mock_post.call_count <= exception_count:
                raise expected_exception
        mock_post.call_count = 0

        with mock.patch('rudderstack.analytics.consumer.post',
                        mock.Mock(side_effect=mock_post)):
            track = {
                'type': 'track',
                'event': 'python event',
                'userId': 'userId'
            }
            # request() should succeed if the number of exceptions raised is
            # less than or equal to the retries parameter.
            if exception_count <= consumer.retries:
                consumer.request([track])
            else:
                # if exceptions are raised more times than the retries
                # parameter, we expect RetryExhaustedError (preserving the
                # underlying exception family such as APIError).
                try:
                    consumer.request([track])
                except RetryExhaustedError as exc:
                    if isinstance(expected_exception, APIError):
                        self.assertIsInstance(exc, APIError)
                        self.assertEqual(exc.status, expected_exception.status)
                else:
                    self.fail(
                        "request() should raise an exception if still failing "
                        "after %d retries" % consumer.retries)

    def test_request_retry(self):
        fast_retry = RetryConfig(
            max_retries=3,
            base_delay=0.01,
            jitter_ratio=0.0,
            rate_limit_fallback_delay=0.1,
        )
        # we should retry on general errors
        consumer = Consumer(
            None,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            retry_config=fast_retry,
        )
        self._test_request_retry(consumer, Exception('generic exception'), 2)

        # we should retry on server errors
        consumer = Consumer(
            None,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            retry_config=fast_retry,
        )
        self._test_request_retry(
            consumer, APIError(500, 'code', 'Internal Server Error'), 2
        )

        # we should retry on HTTP 429 errors
        consumer = Consumer(
            None,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            retry_config=fast_retry,
        )
        self._test_request_retry(
            consumer, APIError(429, 'code', 'Too Many Requests'), 2
        )

        # we should NOT retry on terminal 4xx client errors
        consumer = Consumer(
            None,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            retry_config=fast_retry,
        )
        api_error = APIError(400, 'code', 'Client Errors')
        try:
            self._test_request_retry(consumer, api_error, 1)
        except APIError as exc:
            self.assertNotIsInstance(exc, RetryExhaustedError)
            self.assertEqual(exc.attempts, 1)
        else:
            self.fail('request() should not retry on client errors')

        # test for number of exceptions raised > retries value
        consumer = Consumer(
            None,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            retry_config=fast_retry,
        )
        self._test_request_retry(
            consumer, APIError(500, 'code', 'Internal Server Error'), 4
        )

    def test_pause(self):
        consumer = Consumer(None, host=TEST_DATA_PLANE_URL, 
        write_key=TEST_WRITE_KEY,)
        consumer.pause()
        self.assertFalse(consumer.running)

    def test_max_batch_size(self):
        q = Queue()
        consumer = Consumer(
            q,host=TEST_DATA_PLANE_URL, 
        write_key=TEST_WRITE_KEY, upload_size=100000, upload_interval=3)
        track = {
            'type': 'track',
            'event': 'python event',
            'userId': 'userId'
        }
        msg_size = len(json.dumps(track).encode())
        # number of messages in a maximum-size batch
        n_msgs = int((4 << 10 << 10) / msg_size)

        def mock_post_fn(_, data, **kwargs):
            res = mock.Mock()
            res.status_code = 200
            self.assertTrue(len(data) < 500000,
                            'batch size (%d) exceeds 500KB limit'
                            % len(data))
            return res

        with mock.patch('rudderstack.analytics.request._session.post',
                        side_effect=mock_post_fn) as mock_post:
            for _ in range(0, n_msgs + 2):
                q.put(track)
            consumer.start()
            q.join()
            consumer.pause()
            consumer.join()
            self.assertEqual(mock_post.call_count, 2)

    @mock.patch('rudderstack.analytics.request._session.post')
    def test_proxies(self, session_post):
        session_post.return_value = mock.Mock(status_code=200)
        consumer = Consumer(None, host=TEST_DATA_PLANE_URL, 
        write_key=TEST_WRITE_KEY, proxies=TEST_PROXY)
        track = {
            'type': 'track',
            'event': 'python event',
            'userId': 'userId'
        }
        consumer.request([track])

        _, kwargs = session_post.call_args
        self.assertEqual(kwargs['proxies'], TEST_PROXY)

    def test_split_on_413_aborts_right_half_when_paused(self):
        q = Queue()
        m1 = {'type': 'track', 'event': 'e1', 'userId': 'u1', 'messageId': 'm1'}
        m2 = {'type': 'track', 'event': 'e2', 'userId': 'u1', 'messageId': 'm2'}
        q.put(m1)
        q.put(m2)
        errors = []
        consumer = Consumer(
            q,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            upload_size=2,
            upload_interval=0.1,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        calls = []

        def fake_request(batch):
            calls.append([m['messageId'] for m in batch])
            if len(batch) == 2:
                raise APIError(413, 'payload_too_large', 'Payload Too Large')
            consumer.pause()
            raise RetryAbortedError('consumer stopped')

        with mock.patch.object(consumer, 'request', side_effect=fake_request):
            self.assertFalse(consumer.upload())

        self.assertEqual(calls, [['m1', 'm2'], ['m1']])
        self.assertEqual(q.unfinished_tasks, 0)
        self.assertEqual(len(errors), 2)
        self.assertIsInstance(errors[0][0], RetryAbortedError)
        self.assertEqual([m['messageId'] for m in errors[0][1]], ['m1'])
        self.assertIsInstance(errors[1][0], RetryAbortedError)
        self.assertEqual([m['messageId'] for m in errors[1][1]], ['m2'])

    def test_split_on_413_skips_all_children_when_paused_during_parent(self):
        q = Queue()
        m1 = {'type': 'track', 'event': 'e1', 'userId': 'u1', 'messageId': 'm1'}
        m2 = {'type': 'track', 'event': 'e2', 'userId': 'u1', 'messageId': 'm2'}
        q.put(m1)
        q.put(m2)
        errors = []
        consumer = Consumer(
            q,
            host=TEST_DATA_PLANE_URL,
            write_key=TEST_WRITE_KEY,
            upload_size=2,
            upload_interval=0.1,
            on_error=lambda err, batch: errors.append((err, batch)),
        )
        calls = []

        def fake_request(batch):
            calls.append([m['messageId'] for m in batch])
            consumer.pause()
            raise APIError(413, 'payload_too_large', 'Payload Too Large')

        with mock.patch.object(consumer, 'request', side_effect=fake_request):
            self.assertFalse(consumer.upload())

        self.assertEqual(calls, [['m1', 'm2']])
        self.assertEqual(q.unfinished_tasks, 0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0][0], RetryAbortedError)
        self.assertEqual([m['messageId'] for m in errors[0][1]], ['m1', 'm2'])
