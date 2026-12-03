"""Request option tests without credentials or external network access."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import gzip
import importlib.util
import json
import socket
import struct
from threading import Thread
import unittest
from unittest import mock

import requests

from rudderstack.analytics.client import Client
from rudderstack.analytics.consumer import Consumer
from rudderstack.analytics import request as request_module
from rudderstack.analytics.request import post


class TestRequestOptions(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch('rudderstack.analytics.request._session.post')
        self.session_post = patcher.start()
        self.addCleanup(patcher.stop)
        self.session_post.return_value = mock.Mock(status_code=200)

    def test_legacy_proxy_strings(self):
        for value, expected in (
            ('proxy.example:8080', 'http://proxy.example:8080'),
            ('http://proxy.example:8080', 'http://proxy.example:8080'),
            ('https://proxy.example:8080', 'https://proxy.example:8080'),
            ('socks5://proxy.example:1080', 'socks5://proxy.example:1080'),
        ):
            with self.subTest(proxy=value):
                post('test-key', host='https://example.test', proxies=value, batch=[])
                self.assertEqual(self.session_post.call_args.kwargs['proxies'],
                                 {'http': expected, 'https': expected})

    def test_proxy_mapping_is_not_modified(self):
        proxies = {'http': 'http://proxy.example:8080',
                   'https': 'http://secure-proxy.example:8080'}
        original = proxies.copy()
        post('test-key', host='https://example.test', proxies=proxies, batch=[])
        self.assertIs(self.session_post.call_args.kwargs['proxies'], proxies)
        self.assertEqual(proxies, original)

    def test_empty_proxy_configuration_is_omitted(self):
        for proxies in (None, '', {}):
            with self.subTest(proxies=proxies):
                post('test-key', host='https://example.test', proxies=proxies, batch=[])
                self.assertNotIn('proxies', self.session_post.call_args.kwargs)

    def test_post_requires_non_empty_host(self):
        pattern = r'^host \(data plane URL\) must be a non-empty string$'
        for bad_host in (None, '', '   ', 123):
            with self.subTest(host=bad_host):
                with self.assertRaisesRegex(ValueError, pattern):
                    post('test-key', host=bad_host, batch=[])

    def test_default_and_custom_timeouts(self):
        post('test-key', host='https://example.test/', batch=[])
        self.assertEqual(self.session_post.call_args.args[0],
                         'https://example.test/v1/batch')
        self.assertEqual(self.session_post.call_args.kwargs['timeout'], 15)
        post('test-key', host='https://example.test', timeout=7.5, batch=[])
        self.assertEqual(self.session_post.call_args.kwargs['timeout'], 7.5)

    def test_sync_client_forwards_legacy_proxy_and_timeout(self):
        client = Client('test-key', host='https://example.test', sync_mode=True,
                        proxies='proxy.example:8080', timeout=7.5)
        success, message = client.track('user-id', 'test event')
        self.assertIs(success, True)
        self.assertEqual(message['type'], 'track')
        self.assertEqual(self.session_post.call_args.kwargs['proxies'],
                         {'http': 'http://proxy.example:8080',
                          'https': 'http://proxy.example:8080'})
        self.assertEqual(self.session_post.call_args.kwargs['timeout'], 7.5)

    def test_consumer_forwards_legacy_proxy_and_timeout(self):
        consumer = Consumer(None, 'test-key', host='https://example.test',
                            proxies='proxy.example:8080',
                            timeout=7.5, retries=0)
        consumer.request([{'type': 'track', 'event': 'test event'}])
        self.assertEqual(self.session_post.call_args.kwargs['proxies'],
                         {'http': 'http://proxy.example:8080',
                          'https': 'http://proxy.example:8080'})
        self.assertEqual(self.session_post.call_args.kwargs['timeout'], 7.5)


class TestProxyTransport(unittest.TestCase):
    def test_real_requests_routes_through_proxy(self):
        received = []
        getaddrinfo = socket.getaddrinfo

        def local_only(host, *args, **kwargs):
            self.assertEqual(host, '127.0.0.1',
                             'Unexpected external connection')
            return getaddrinfo(host, *args, **kwargs)

        patcher = mock.patch('socket.getaddrinfo', side_effect=local_only)
        patcher.start()
        self.addCleanup(patcher.stop)

        class ProxyHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                if self.headers.get('Content-Encoding') == 'gzip':
                    body = gzip.decompress(body)
                received.append((self.path, json.loads(body)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), ProxyHandler)
        thread = Thread(target=server.serve_forever,
                        kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            address = '127.0.0.1:{}'.format(server.server_port)
            with requests.Session() as session:
                session.trust_env = False
                with mock.patch('rudderstack.analytics.request._session',
                                session):
                    for proxies in (address, 'http://' + address,
                                    {'http': 'http://' + address}):
                        for compressed in (False, True):
                            with self.subTest(proxies=proxies,
                                              gzip=compressed):
                                response = post(
                                    'test-key', host='http://data.example',
                                    proxies=proxies, timeout=2,
                                    gzip=compressed, batch=[])
                                self.assertEqual(response.status_code, 200)
                                path, payload = received[-1]
                                self.assertEqual(
                                    path, 'http://data.example/v1/batch')
                                self.assertEqual(payload['batch'], [])
                                self.assertIn('sentAt', payload)
                                self.assertNotIn('proxies', payload)
                                self.assertNotIn('timeout', payload)
            self.assertEqual(len(received), 6)
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    @unittest.skipUnless(importlib.util.find_spec('socks'),
                         'PySocks is not installed')
    def test_real_requests_routes_through_socks5_proxy(self):
        received = []
        connect_targets = []

        class DataPlaneHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                if self.headers.get('Content-Encoding') == 'gzip':
                    body = gzip.decompress(body)
                received.append((self.path, json.loads(body)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        data_plane = HTTPServer(('127.0.0.1', 0), DataPlaneHandler)
        data_plane_thread = Thread(target=data_plane.serve_forever,
                                   kwargs={'poll_interval': 0.01},
                                   daemon=True)
        data_plane_thread.start()
        self.addCleanup(data_plane.server_close)
        self.addCleanup(data_plane_thread.join, 2)
        self.addCleanup(data_plane.shutdown)

        proxy = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(proxy.close)
        proxy_thread = Thread(target=_serve_socks5,
                              args=(proxy, connect_targets), daemon=True)
        proxy_thread.start()

        proxy_url = 'socks5://127.0.0.1:{}'.format(proxy.getsockname()[1])
        host = 'http://127.0.0.1:{}'.format(data_plane.server_port)
        response = post('test-key', host=host, proxies=proxy_url, timeout=2,
                        gzip=False, batch=[{'event': 'Through SOCKS'}])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(connect_targets,
                         [('127.0.0.1', data_plane.server_port)])
        self.assertEqual(len(received), 1)
        path, payload = received[0]
        self.assertEqual(path, '/v1/batch')
        self.assertEqual(payload['batch'], [{'event': 'Through SOCKS'}])

        from urllib3.contrib.socks import SOCKSConnection
        adapter = request_module._session.get_adapter(host)
        manager = adapter.proxy_manager[proxy_url]
        connection_cls = manager.pool_classes_by_scheme['http'].ConnectionCls
        self.assertTrue(issubclass(connection_cls, SOCKSConnection))
        self.assertTrue(issubclass(connection_cls,
                                   request_module._DeadlineConnectionMixin))


def _recv_exact(conn, size):
    data = b''
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError('SOCKS client closed the connection')
        data += chunk
    return data


def _relay(source, destination):
    try:
        while True:
            chunk = source.recv(65536)
            if not chunk:
                break
            destination.sendall(chunk)
    except OSError:
        pass
    finally:
        for sock in (source, destination):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _serve_socks5(server, connect_targets):
    """Accept one SOCKS5 CONNECT without authentication and relay it."""
    try:
        conn, _ = server.accept()
    except OSError:
        return
    with conn:
        version, method_count = _recv_exact(conn, 2)
        _recv_exact(conn, method_count)
        if version != 5:
            return
        conn.sendall(b'\x05\x00')
        _, command, _, address_type = _recv_exact(conn, 4)
        if address_type == 1:
            target_host = socket.inet_ntoa(_recv_exact(conn, 4))
        elif address_type == 3:
            length = _recv_exact(conn, 1)[0]
            target_host = _recv_exact(conn, length).decode('ascii')
        else:
            conn.sendall(b'\x05\x08\x00\x01' + bytes(6))
            return
        target_port = struct.unpack('!H', _recv_exact(conn, 2))[0]
        if command != 1:
            conn.sendall(b'\x05\x07\x00\x01' + bytes(6))
            return
        connect_targets.append((target_host, target_port))
        with socket.create_connection((target_host, target_port),
                                      timeout=2) as upstream:
            conn.sendall(b'\x05\x00\x00\x01' + bytes(6))
            upstream_to_client = Thread(target=_relay,
                                        args=(upstream, conn), daemon=True)
            upstream_to_client.start()
            _relay(conn, upstream)
            upstream_to_client.join(timeout=2)
