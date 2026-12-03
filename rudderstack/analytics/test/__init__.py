import unittest
import pkgutil
import logging
import sys
import rudderstack.analytics as analytics

from rudderstack.analytics.client import Client


def all_names():
    for _, modname, _ in pkgutil.iter_modules(__path__):
        yield 'rudderstack.analytics.test.test_' + modname


def all():
    logging.basicConfig(stream=sys.stderr)
    return unittest.defaultTestLoader.loadTestsFromNames(all_names())


class TestInit(unittest.TestCase):
    def test_writeKey(self):
        self.assertIsNone(analytics.default_client)
        analytics.flush()
        self.assertEqual(analytics.default_client.write_key, 'test-init')

    def test_debug(self):
        self.assertIsNone(analytics.default_client)
        analytics.debug = True
        analytics.flush()
        self.assertTrue(analytics.default_client.debug)
        analytics.default_client = None
        analytics.debug = False
        analytics.flush()
        self.assertFalse(analytics.default_client.debug)

    def test_gzip(self):
        self.assertIsNone(analytics.default_client)
        analytics.gzip = True
        analytics.flush()
        self.assertTrue(analytics.default_client.gzip)
        analytics.default_client = None
        analytics.gzip = False
        analytics.flush()
        self.assertFalse(analytics.default_client.gzip)

    def test_dataPlaneUrl(self):
        self.assertIsNone(analytics.default_client)
        analytics.dataPlaneUrl = 'https://test-host'
        analytics.flush()
        self.assertEqual(analytics.default_client.host, 'https://test-host')

    def test_max_queue_size(self):
        self.assertIsNone(analytics.default_client)
        analytics.max_queue_size = 1337
        analytics.flush()
        self.assertEqual(analytics.default_client.queue.maxsize, 1337)

    def test_max_retries(self):
        self.assertIsNone(analytics.default_client)
        client = Client('testsecret', host='https://example.test', max_retries=5, send=False)
        for consumer in client.consumers:
            self.assertEqual(consumer.retries, 5)
        clamped_high = Client('testsecret', host='https://example.test', max_retries=42, send=False)
        for consumer in clamped_high.consumers:
            self.assertEqual(consumer.retries, 10)
        zero_retries = Client('testsecret', host='https://example.test', max_retries=0, send=False)
        for consumer in zero_retries.consumers:
            self.assertEqual(consumer.retries, 0)
        clamped_low = Client('testsecret', host='https://example.test', max_retries=-1, send=False)
        for consumer in clamped_low.consumers:
            self.assertEqual(consumer.retries, 0)

    def test_sync_mode(self):
        self.assertIsNone(analytics.default_client)
        analytics.sync_mode = True
        analytics.flush()
        self.assertTrue(analytics.default_client.sync_mode)
        analytics.default_client = None
        analytics.sync_mode = False
        analytics.flush()
        self.assertFalse(analytics.default_client.sync_mode)

    def test_timeout(self):
        self.assertIsNone(analytics.default_client)
        analytics.timeout = 1.234
        analytics.flush()
        self.assertEqual(analytics.default_client.timeout, 1.234)

    def setUp(self):
        analytics.write_key = 'test-init'
        analytics.dataPlaneUrl = 'https://example.test'
        analytics.default_client = None
