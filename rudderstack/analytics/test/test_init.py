import logging
import unittest
import rudderstack.analytics as analytics

from rudderstack.analytics.client import Client


_MODULE_ATTRS = (
    'write_key',
    'dataPlaneUrl',
    'debug',
    'gzip',
    'max_queue_size',
    'sync_mode',
    'timeout',
    'send',
    'default_client',
)


class TestInit(unittest.TestCase):
    def setUp(self):
        self._saved_attrs = {
            attr: getattr(analytics, attr) for attr in _MODULE_ATTRS
        }
        self._saved_log_level = logging.getLogger('rudderstack').level
        self.addCleanup(self._restore_module_state)
        analytics.write_key = 'test-init'
        analytics.dataPlaneUrl = 'https://example.test'
        analytics.default_client = None

    def _shutdown_default_client(self):
        if analytics.default_client is not None:
            analytics.default_client.shutdown()
            analytics.default_client = None

    def _restore_module_state(self):
        self._shutdown_default_client()
        for attr, value in self._saved_attrs.items():
            setattr(analytics, attr, value)
        logging.getLogger('rudderstack').setLevel(self._saved_log_level)

    def test_writeKey(self):
        self.assertIsNone(analytics.default_client)
        analytics.flush()
        self.assertEqual(analytics.default_client.write_key, 'test-init')

    def test_debug(self):
        self.assertIsNone(analytics.default_client)
        analytics.debug = True
        analytics.flush()
        self.assertTrue(analytics.default_client.debug)
        self._shutdown_default_client()
        analytics.debug = False
        analytics.flush()
        self.assertFalse(analytics.default_client.debug)

    def test_gzip(self):
        self.assertIsNone(analytics.default_client)
        analytics.gzip = True
        analytics.flush()
        self.assertTrue(analytics.default_client.gzip)
        self._shutdown_default_client()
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
        for configured, expected in ((5, 5), (42, 10), (0, 0), (-1, 0)):
            with self.subTest(max_retries=configured):
                client = Client(
                    'testsecret',
                    host='https://example.test',
                    max_retries=configured,
                    send=False,
                )
                self.addCleanup(client.shutdown)
                for consumer in client.consumers:
                    self.assertEqual(consumer.retries, expected)

    def test_sync_mode(self):
        self.assertIsNone(analytics.default_client)
        analytics.sync_mode = True
        analytics.flush()
        self.assertTrue(analytics.default_client.sync_mode)
        self._shutdown_default_client()
        analytics.sync_mode = False
        analytics.flush()
        self.assertFalse(analytics.default_client.sync_mode)

    def test_timeout(self):
        self.assertIsNone(analytics.default_client)
        analytics.timeout = 1.234
        analytics.flush()
        self.assertEqual(analytics.default_client.timeout, 1.234)
