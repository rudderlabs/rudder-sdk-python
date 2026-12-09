from datetime import date, datetime
import unittest
import requests
from unittest import mock
from rudderstack.analytics.test.test_constants import TEST_PROXY

from rudderstack.analytics.version import VERSION
from rudderstack.analytics.client import Client
from rudderstack.analytics.request import APIError


TEST_WRITE_KEY = 'test-write-key'
TEST_DATA_PLANE_URL = 'https://example.test'


class TestClient(unittest.TestCase):

    def fail(self, e, batch):
        """Mark the failure handler"""
        self.failed = True

    def setUp(self):
        self.failed = False
        post_patcher = mock.patch('rudderstack.analytics.consumer.post')
        self.consumer_post = post_patcher.start()
        self.addCleanup(post_patcher.stop)
        self.client = self.make_client(on_error=self.fail)

    def make_client(self, write_key=TEST_WRITE_KEY, host=TEST_DATA_PLANE_URL, **kwargs):
        client = Client(write_key, host=host, **kwargs)
        if client.consumers is not None:
            self.addCleanup(client.shutdown)
        return client

    def test_requires_write_key(self):
        pattern = r'^write_key must be a non-empty string$'
        for bad_key in (None, '', '   ', 123):
            with self.subTest(write_key=bad_key):
                with self.assertRaisesRegex(AssertionError, pattern):
                    Client(bad_key, host=TEST_DATA_PLANE_URL)
                with self.assertRaisesRegex(AssertionError, pattern):
                    Client(bad_key, host=TEST_DATA_PLANE_URL, send=False)
        with self.assertRaisesRegex(AssertionError, pattern):
            Client()

    def test_requires_host(self):
        pattern = r'^host \(data plane URL\) must be a non-empty string$'
        for bad_host in (None, '', '   ', 123):
            with self.subTest(host=bad_host):
                with self.assertRaisesRegex(AssertionError, pattern):
                    Client(TEST_WRITE_KEY, host=bad_host)
                with self.assertRaisesRegex(AssertionError, pattern):
                    Client(TEST_WRITE_KEY, host=bad_host, send=False)
        with self.assertRaisesRegex(AssertionError, pattern):
            Client(TEST_WRITE_KEY)

    def test_empty_flush(self):
        self.client.flush()

    def test_basic_track(self):
        client = self.client
        success, msg = client.track('userId', 'python test event')
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['event'], 'python test event')
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertTrue(isinstance(msg['messageId'], str))
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['properties'], {})
        self.assertEqual(msg['type'], 'track')

    def test_stringifies_user_id(self):
        # A large number that loses precision in node:
        # node -e "console.log(157963456373623802 + 1)" > 157963456373623800
        client = self.client
        success, msg = client.track(
            user_id=157963456373623802, event='python test event')
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['userId'], '157963456373623802')
        self.assertEqual(msg['anonymousId'], None)

    def test_stringifies_anonymous_id(self):
        # A large number that loses precision in node:
        # node -e "console.log(157963456373623803 + 1)" > 157963456373623800
        client = self.client
        success, msg = client.track(
            anonymous_id=157963456373623803, event='python test event')
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['userId'], None)
        self.assertEqual(msg['anonymousId'], '157963456373623803')

    def test_advanced_track(self):
        client = self.client
        success, msg = client.track(
            'userId', 'python test event', {'property': 'value'},
            {'ip': '192.168.0.1'}, datetime(2014, 9, 3), 'anonymousId',
            {'Amplitude': True}, 'messageId')

        self.assertTrue(success)

        self.assertEqual(msg['timestamp'], '2014-09-03T00:00:00+00:00')
        self.assertEqual(msg['properties'], {'property': 'value'})
        self.assertEqual(msg['integrations'], {'Amplitude': True})
        self.assertEqual(msg['context']['ip'], '192.168.0.1')
        self.assertEqual(msg['event'], 'python test event')
        self.assertEqual(msg['anonymousId'], 'anonymousId')
        self.assertEqual(msg['context']['library'], {
            'name': 'analytics-python',
            'version': VERSION
        })
        self.assertEqual(msg['messageId'], 'messageId')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'track')

    def test_basic_identify(self):
        client = self.client
        success, msg = client.identify('userId', {'trait': 'value'})
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['context']['traits'], {'trait': 'value'})
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertTrue(isinstance(msg['messageId'], str))
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'identify')

    def test_advanced_identify(self):
        client = self.client
        success, msg = client.identify(
            'userId', {'trait': 'value'}, {'ip': '192.168.0.1'},
            datetime(2014, 9, 3), 'anonymousId', {'Amplitude': True},
            'messageId')

        self.assertTrue(success)

        self.assertEqual(msg['timestamp'], '2014-09-03T00:00:00+00:00')
        self.assertEqual(msg['integrations'], {'Amplitude': True})
        self.assertEqual(msg['context']['ip'], '192.168.0.1')
        self.assertEqual(msg['context']['traits'], {'trait': 'value'})
        self.assertEqual(msg['anonymousId'], 'anonymousId')
        self.assertEqual(msg['context']['library'], {
            'name': 'analytics-python',
            'version': VERSION
        })
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertEqual(msg['messageId'], 'messageId')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'identify')

    def test_basic_group(self):
        client = self.client
        success, msg = client.group('userId', 'groupId')
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['groupId'], 'groupId')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'group')

    def test_advanced_group(self):
        client = self.client
        success, msg = client.group(
            'userId', 'groupId', {'trait': 'value'}, {'ip': '192.168.0.1'},
            datetime(2014, 9, 3), 'anonymousId', {'Amplitude': True},
            'messageId')

        self.assertTrue(success)

        self.assertEqual(msg['timestamp'], '2014-09-03T00:00:00+00:00')
        self.assertEqual(msg['integrations'], {'Amplitude': True})
        self.assertEqual(msg['context']['ip'], '192.168.0.1')
        self.assertEqual(msg['traits'], {'trait': 'value'})
        self.assertEqual(msg['anonymousId'], 'anonymousId')
        self.assertEqual(msg['context']['library'], {
            'name': 'analytics-python',
            'version': VERSION
        })
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertEqual(msg['messageId'], 'messageId')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'group')

    def test_basic_alias(self):
        client = self.client
        success, msg = client.alias('previousId', 'userId')
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)
        self.assertEqual(msg['previousId'], 'previousId')
        self.assertEqual(msg['userId'], 'userId')

    def test_basic_page(self):
        client = self.client
        success, msg = client.page('userId', name='name')
        self.assertFalse(self.failed)
        client.flush()
        self.assertTrue(success)
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'page')
        self.assertEqual(msg['name'], 'name')

    def test_advanced_page(self):
        client = self.client
        success, msg = client.page(
            'userId', 'category', 'name', {'property': 'value'},
            {'ip': '192.168.0.1'}, datetime(2014, 9, 3), 'anonymousId',
            {'Amplitude': True}, 'messageId')

        self.assertTrue(success)

        self.assertEqual(msg['timestamp'], '2014-09-03T00:00:00+00:00')
        self.assertEqual(msg['integrations'], {'Amplitude': True})
        self.assertEqual(msg['context']['ip'], '192.168.0.1')
        self.assertEqual(msg['properties'], {'property': 'value'})
        self.assertEqual(msg['anonymousId'], 'anonymousId')
        self.assertEqual(msg['context']['library'], {
            'name': 'analytics-python',
            'version': VERSION
        })
        self.assertEqual(msg['category'], 'category')
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertEqual(msg['messageId'], 'messageId')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'page')
        self.assertEqual(msg['name'], 'name')

    def test_basic_screen(self):
        client = self.client
        success, msg = client.screen('userId', name='name')
        client.flush()
        self.assertTrue(success)
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'screen')
        self.assertEqual(msg['name'], 'name')

    def test_advanced_screen(self):
        client = self.client
        success, msg = client.screen(
            'userId', 'category', 'name', {'property': 'value'},
            {'ip': '192.168.0.1'}, datetime(2014, 9, 3), 'anonymousId',
            {'Amplitude': True}, 'messageId')

        self.assertTrue(success)

        self.assertEqual(msg['timestamp'], '2014-09-03T00:00:00+00:00')
        self.assertEqual(msg['integrations'], {'Amplitude': True})
        self.assertEqual(msg['context']['ip'], '192.168.0.1')
        self.assertEqual(msg['properties'], {'property': 'value'})
        self.assertEqual(msg['anonymousId'], 'anonymousId')
        self.assertEqual(msg['context']['library'], {
            'name': 'analytics-python',
            'version': VERSION
        })
        self.assertTrue(isinstance(msg['timestamp'], str))
        self.assertEqual(msg['messageId'], 'messageId')
        self.assertEqual(msg['category'], 'category')
        self.assertEqual(msg['userId'], 'userId')
        self.assertEqual(msg['type'], 'screen')
        self.assertEqual(msg['name'], 'name')

    def test_flush(self):
        client = self.client
        # set up the consumer with more requests than a single batch will allow
        for _ in range(1000):
            _, _ = client.identify('userId', {'trait': 'value'})
        # We can't reliably assert that the queue is non-empty here; that's
        # a race condition. We do our best to load it up though.
        client.flush()
        # Make sure that the client queue is empty after flushing
        self.assertTrue(client.queue.empty())

    def test_shutdown(self):
        client = self.client
        # set up the consumer with more requests than a single batch will allow
        for _ in range(1000):
            _, _ = client.identify('userId', {'trait': 'value'})
        client.shutdown()
        # we expect two things after shutdown:
        # 1. client queue is empty
        # 2. consumer thread has stopped
        self.assertTrue(client.queue.empty())
        for consumer in client.consumers:
            self.assertFalse(consumer.is_alive())

    def test_synchronous(self):
        client = Client(TEST_WRITE_KEY, host=TEST_DATA_PLANE_URL, sync_mode=True)

        with mock.patch('rudderstack.analytics.client.post') as post:
            success, _ = client.identify('userId')
        post.assert_called_once()
        self.assertFalse(client.consumers)
        self.assertTrue(client.queue.empty())
        self.assertTrue(success)

    def test_sync_connection_failure_keeps_error_type(self):
        client = Client('SECRET_WRITE_KEY_5579', host='http://127.0.0.1:1',
                        sync_mode=True, timeout=2)

        with self.assertRaises(requests.ConnectionError) as raised:
            client.track('userId', 'python event')

        self.assertNotIn('SECRET_WRITE_KEY_5579', repr(raised.exception))
        self.assertIsNone(raised.exception.request)

    def test_sync_shutdown(self):
        client = Client(TEST_WRITE_KEY, host=TEST_DATA_PLANE_URL, sync_mode=True)
        self.assertIsNone(client.shutdown())

    def test_overflow(self):
        client = Client(TEST_WRITE_KEY, host=TEST_DATA_PLANE_URL, max_queue_size=1)
        # Ensure consumer thread is no longer uploading
        client.join()

        try:
            for _ in range(10):
                client.identify('userId')

            success, _ = client.identify('userId')
            # Make sure we are informed that the queue is at capacity
            self.assertFalse(success)
        finally:
            while not client.queue.empty():
                client.queue.get_nowait()
                client.queue.task_done()

    def test_failure_on_invalid_write_key(self):
        self.consumer_post.side_effect = APIError(
            401, 'invalid_write_key', 'Invalid write key')
        client = self.make_client('bad_key', on_error=self.fail)
        client.track('userId', 'event')
        client.flush()
        self.assertTrue(self.failed)

    def test_unicode(self):
        self.make_client('unicode_key', send=False)

    def test_numeric_user_id(self):
        self.client.track(1234, 'python event')
        self.client.flush()
        self.assertFalse(self.failed)

    def test_debug(self):
        self.make_client('bad_key', debug=True, send=False)

    def test_identify_with_date_object(self):
        client = self.client
        success, msg = client.identify(
            'userId',
            {
                'birthdate': date(1981, 2, 2),
            },
        )
        client.flush()
        self.assertTrue(success)
        self.assertFalse(self.failed)

        self.assertEqual(msg['context']['traits'], {'birthdate': date(1981, 2, 2)})

    def assert_gzip_enabled_by_default(self):
        client = self.make_client(on_error=self.fail, send=False)
        self.assertTrue(client.gzip)

    def test_gzip(self):
        client = self.make_client(on_error=self.fail, gzip=True)
        for _ in range(10):
            client.identify('userId', {'trait': 'value'})
        client.flush()
        self.assertFalse(self.failed)

    def test_user_defined_upload_size(self):
        # Drive uploads explicitly without starting or stopping a worker.
        with mock.patch('rudderstack.analytics.consumer.Consumer.start'):
            client = self.make_client(
                on_error=self.fail, upload_size=10, upload_interval=0.01)
        consumer = client.consumers[0]

        batch_sizes = []

        def mock_post_fn(*args, **kwargs):
            batch_sizes.append(len(kwargs['batch']))

        # the post function should be called 2 times, with a batch size of 10
        # each time.
        with mock.patch('rudderstack.analytics.consumer.post', side_effect=mock_post_fn) \
                as mock_post:
            for _ in range(20):
                client.identify('userId', {'trait': 'value'})
            consumer.upload()
            consumer.upload()
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual(batch_sizes, [10, 10])

    def test_user_defined_timeout(self):
        client = self.make_client(timeout=10, send=False)
        for consumer in client.consumers:
            self.assertEqual(consumer.timeout, 10)

    def test_default_timeout_15(self):
        client = self.make_client(send=False)
        for consumer in client.consumers:
            self.assertEqual(consumer.timeout, 15)

    def test_proxies(self):
        client = self.make_client(proxies=TEST_PROXY, send=False)

        self.assertEqual(client.consumers[0].proxies, TEST_PROXY)
