import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import rudderstack.analytics as analytics


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
TEST_WRITE_KEY = 'test-write-key'
TEST_DATA_PLANE_URL = 'https://example.test'


class TestModule(unittest.TestCase):

    def failed(self):
        self.failed = True

    def setUp(self):
        self.failed = False
        self.client = mock.Mock()
        client_patcher = mock.patch.object(
            analytics, 'default_client', self.client)
        client_patcher.start()
        self.addCleanup(client_patcher.stop)

    def test_no_write_key(self):
        for bad_write_key in (None, '', '   '):
            with self.subTest(write_key=bad_write_key), \
                    mock.patch.object(analytics, 'default_client', None), \
                    mock.patch.object(analytics, 'write_key', bad_write_key), \
                    mock.patch.object(analytics, 'dataPlaneUrl', TEST_DATA_PLANE_URL):
                with self.assertRaisesRegex(
                        AssertionError,
                        r'^write_key must be a non-empty string$'):
                    analytics.track('userId', 'python module event')

    def test_requires_data_plane_url(self):
        for bad_url in (None, '', '   '):
            with self.subTest(dataPlaneUrl=bad_url), \
                    mock.patch.object(analytics, 'default_client', None), \
                    mock.patch.object(analytics, 'write_key', TEST_WRITE_KEY), \
                    mock.patch.object(analytics, 'dataPlaneUrl', bad_url):
                with self.assertRaisesRegex(
                        AssertionError,
                        r'^host \(data plane URL\) must be a non-empty string$'):
                    analytics.track('userId', 'python module event')

    def test_custom_data_plane_url_is_forwarded_to_client(self):
        created_client = mock.Mock()
        with mock.patch.object(analytics, 'default_client', None), \
                mock.patch.object(analytics, 'write_key', TEST_WRITE_KEY), \
                mock.patch.object(analytics, 'dataPlaneUrl',
                                  'https://custom.dataplane.example'), \
                mock.patch.object(analytics, 'Client',
                                  return_value=created_client) as client_class:
            analytics.track('userId', 'python module event')

        self.assertEqual(
            client_class.call_args.kwargs['host'],
            'https://custom.dataplane.example',
        )

    def test_removed_host_setting_raises_attribute_error(self):
        self.assertFalse(hasattr(analytics, 'host'))
        with self.assertRaisesRegex(AttributeError, 'dataPlaneUrl'):
            _ = analytics.host
        with self.assertRaisesRegex(AttributeError, 'dataPlaneUrl'):
            analytics.host = 'https://legacy.dataplane.example'

    def test_import_does_not_load_dotenv_or_read_test_env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dotenv_path = Path(tmpdir) / '.env'
            dotenv_path.write_text(
                'RUDDER_DOTENV_SENTINEL=loaded\n'
                'TEST_DATA_PLANE_URL=https://dotenv.example\n',
                encoding='utf-8',
            )
            env = dict(os.environ)
            env.pop('RUDDER_DOTENV_SENTINEL', None)
            env['TEST_DATA_PLANE_URL'] = 'https://env-override.example'
            env['PYTHONPATH'] = str(REPOSITORY_ROOT)
            script = (
                'import json, os\n'
                'import rudderstack.analytics as analytics\n'
                'from rudderstack.analytics.client import Client\n'
                'client = Client("test-key", host="https://example.test", send=False)\n'
                'print(json.dumps({\n'
                '    "sentinel": os.environ.get("RUDDER_DOTENV_SENTINEL"),\n'
                '    "module_url": analytics.dataPlaneUrl,\n'
                '    "default_host": Client.DefaultConfig.host,\n'
                '    "client_host": client.host,\n'
                '}))\n'
            )
            result = subprocess.run(
                [sys.executable, '-c', script],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            import json
            payload = json.loads(result.stdout)
            self.assertIsNone(payload['sentinel'])
            self.assertIsNone(payload['module_url'])
            self.assertIsNone(payload['default_host'])
            self.assertEqual(payload['client_host'], 'https://example.test')

    def test_module_applies_consumer_settings(self):
        proxies = {'https': 'http://proxy.example:8080'}
        with mock.patch.multiple(
            analytics,
            default_client=None,
            write_key=TEST_WRITE_KEY,
            dataPlaneUrl=TEST_DATA_PLANE_URL,
            send=False,
            upload_size=8,
            upload_interval=0.1,
            proxies=proxies,
            thread=2,
        ):
            analytics.track('userId', 'python module event')
            consumers = analytics.default_client.consumers

        self.assertEqual(len(consumers), 2)
        for consumer in consumers:
            self.assertEqual(consumer.upload_size, 8)
            self.assertEqual(consumer.upload_interval, 0.1)
            self.assertEqual(consumer.proxies, proxies)

    def test_track(self):
        self.client.track.return_value = (True, {'type': 'track'})
        result = analytics.track('userId', 'python module event')
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'track'}))
        self.client.track.assert_called_once_with(
            'userId', 'python module event')
        self.client.flush.assert_called_once_with()

    def test_identify(self):
        self.client.identify.return_value = (True, {'type': 'identify'})
        result = analytics.identify('userId', {'email': 'user@email.com'})
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'identify'}))
        self.client.identify.assert_called_once_with(
            'userId', {'email': 'user@email.com'})
        self.client.flush.assert_called_once_with()

    def test_group(self):
        self.client.group.return_value = (True, {'type': 'group'})
        result = analytics.group('userId', 'groupId')
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'group'}))
        self.client.group.assert_called_once_with('userId', 'groupId')
        self.client.flush.assert_called_once_with()

    def test_alias(self):
        self.client.alias.return_value = (True, {'type': 'alias'})
        result = analytics.alias('previousId', 'userId')
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'alias'}))
        self.client.alias.assert_called_once_with('previousId', 'userId')
        self.client.flush.assert_called_once_with()

    def test_page(self):
        self.client.page.return_value = (True, {'type': 'page'})
        result = analytics.page('userId')
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'page'}))
        self.client.page.assert_called_once_with('userId')
        self.client.flush.assert_called_once_with()

    def test_screen(self):
        self.client.screen.return_value = (True, {'type': 'screen'})
        result = analytics.screen('userId')
        analytics.flush()
        self.assertEqual(result, (True, {'type': 'screen'}))
        self.client.screen.assert_called_once_with('userId')
        self.client.flush.assert_called_once_with()

    def test_flush(self):
        analytics.flush()
        self.client.flush.assert_called_once_with()
