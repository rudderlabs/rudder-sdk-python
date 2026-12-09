from contextlib import contextmanager
from datetime import date, datetime, timezone
from io import BytesIO
from gzip import GzipFile
import logging
import json
import base64
import http.client
import re
import socket
import threading
import time
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth
from requests import ReadTimeout, RequestException, Response, sessions

from rudderstack.analytics.retry import (
    APIError,
    RetryExhaustedError,
    RetryableLaterError,
    clamp_request_timeout,
    http_status_text,
    parse_retry_after_header,
)
from rudderstack.analytics.version import VERSION
from rudderstack.analytics.utils import remove_trailing_slash

_deadline_local = threading.local()
_MAX_DIAGNOSTIC_BYTES = 64 * 1024


def _compute_active_step_timeout():
    state = getattr(_deadline_local, 'current', None)
    if state is None:
        return None
    deadline, per_read_timeout, clock_fn = state
    if deadline is None:
        return per_read_timeout
    remaining = deadline - clock_fn()
    if remaining <= 0:
        raise socket.timeout('timed out')
    if per_read_timeout is None:
        return remaining
    return min(per_read_timeout, remaining)


@contextmanager
def _deadline_scope(deadline, per_read_timeout, clock_fn):
    previous = getattr(_deadline_local, 'current', None)
    _deadline_local.current = (deadline, per_read_timeout, clock_fn)
    try:
        yield
    finally:
        _deadline_local.current = previous


class _DeadlineSocketIO(socket.SocketIO):
    def readinto(self, b):
        step_timeout = _compute_active_step_timeout()
        if step_timeout is not None and self._sock is not None:
            self._sock.settimeout(step_timeout)
        return super().readinto(b)


class _DeadlineHTTPResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        raw = getattr(self.fp, 'raw', None)
        if type(raw) is socket.SocketIO:
            raw.__class__ = _DeadlineSocketIO


class _DeadlineConnectionMixin:
    response_class = _DeadlineHTTPResponse

    def send(self, data):
        step_timeout = _compute_active_step_timeout()
        if step_timeout is not None and self.sock is not None:
            self.sock.settimeout(step_timeout)
        return super().send(data)


_deadline_pool_classes = {}
_deadline_pool_classes_lock = threading.Lock()


def _deadline_pool_class(pool_cls):
    """Return a subclass of `pool_cls` whose connections apply the deadline.

    The subclass keeps the connection class of `pool_cls`, so a proxy
    manager keeps its own transport, for example a SOCKS connection.
    """
    if getattr(pool_cls, '_rudder_deadline_pool', False):
        return pool_cls
    with _deadline_pool_classes_lock:
        deadline_pool_cls = _deadline_pool_classes.get(pool_cls)
        if deadline_pool_cls is None:
            conn_cls = pool_cls.ConnectionCls
            deadline_conn_cls = type(
                '_Deadline' + conn_cls.__name__,
                (_DeadlineConnectionMixin, conn_cls),
                {},
            )
            deadline_pool_cls = type(
                '_Deadline' + pool_cls.__name__,
                (pool_cls,),
                {
                    'ConnectionCls': deadline_conn_cls,
                    '_rudder_deadline_pool': True,
                },
            )
            _deadline_pool_classes[pool_cls] = deadline_pool_cls
    return deadline_pool_cls


def _apply_deadline_pool_classes(manager):
    manager.pool_classes_by_scheme = {
        scheme: _deadline_pool_class(pool_cls)
        for scheme, pool_cls in manager.pool_classes_by_scheme.items()
    }


class _DeadlineHTTPAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(
            connections, maxsize, block=block, **pool_kwargs
        )
        _apply_deadline_pool_classes(self.poolmanager)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        _apply_deadline_pool_classes(manager)
        return manager


def _ensure_deadline_adapters(session):
    if not isinstance(session, sessions.Session):
        return
    for prefix in ('http://', 'https://'):
        if type(session.adapters.get(prefix)) is HTTPAdapter:
            session.mount(prefix, _DeadlineHTTPAdapter())


def _create_session():
    session = sessions.Session()
    _ensure_deadline_adapters(session)
    return session


_session = _create_session()


__all__ = [
    'APIError',
    'DatetimeSerializer',
    'RetryExhaustedError',
    'RetryableLaterError',
    'post',
]


def post(
    write_key,
    host=None,
    gzip=True,
    timeout=15,
    proxies=None,
    retry_headers=None,
    deadline=None,
    clock_fn=time.monotonic,
    _on_status=None,
    **kwargs,
):
    """Post `kwargs` to the RudderStack batch API.

    `_on_status` publishes the status and any HTTP error before the body is read.
    """
    if not isinstance(host, str) or not host.strip():
        raise ValueError('host (data plane URL) must be a non-empty string')
    log = logging.getLogger('rudderstack')
    body = dict(kwargs)
    body['sentAt'] = datetime.now(timezone.utc).isoformat()
    url = remove_trailing_slash(host.strip()) + '/v1/batch'
    auth = HTTPBasicAuth(write_key, '')
    data = json.dumps(body, cls=DatetimeSerializer)
    log.debug('making request: %s', data)
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': 'analytics-python/' + VERSION,
    }
    if gzip:
        headers['Content-Encoding'] = 'gzip'
        data = _gzip_json(data)
    if retry_headers:
        headers.update(retry_headers)

    request_kwargs = {
        'data': data,
        'auth': auth,
        'headers': headers,
        'timeout': timeout,
        'stream': True,
    }

    normalized_proxies = _normalize_proxies(proxies)
    if normalized_proxies is not None:
        request_kwargs['proxies'] = normalized_proxies

    safe_error = None
    try:
        res, read_timeout = _post_with_deadline(
            url, request_kwargs, timeout, deadline, clock_fn
        )
    except RequestException as error:
        safe_error = _redact_request_exception(error, write_key)
    # Raised outside the handler so the original error, whose request holds
    # the Authorization header, is not kept as __context__.
    if safe_error is not None:
        raise safe_error

    body_deadline = _compute_body_deadline(deadline, read_timeout, clock_fn)
    return _handle_response(
        res,
        write_key,
        log,
        body_deadline=body_deadline,
        per_read_timeout=read_timeout,
        clock_fn=clock_fn,
        on_status=_on_status,
    )


def _post_with_deadline(url, request_kwargs, timeout, deadline, clock_fn):
    read_timeout = _extract_read_timeout(timeout)
    if deadline is not None:
        remaining = deadline - clock_fn()
        if remaining <= 0:
            raise ReadTimeout('request exceeded retry deadline')
        request_kwargs['timeout'] = clamp_request_timeout(timeout, remaining)
    _ensure_deadline_adapters(_session)
    with _deadline_scope(deadline, read_timeout, clock_fn):
        res = _session.post(url, **request_kwargs)
    return res, read_timeout


def _extract_read_timeout(timeout):
    if isinstance(timeout, tuple) and len(timeout) == 2:
        _, read_t = timeout
        if isinstance(read_t, (int, float)) and not isinstance(read_t, bool):
            return float(read_t)
        return None
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        return float(timeout)
    return None


def _compute_body_deadline(deadline, read_timeout, clock_fn):
    read_deadline = (
        None if read_timeout is None else clock_fn() + max(0.0, read_timeout)
    )
    if deadline is not None and read_deadline is not None:
        return min(deadline, read_deadline)
    return deadline if deadline is not None else read_deadline


def _normalize_proxies(proxies):
    if not proxies:
        return None
    if isinstance(proxies, str):
        proxy_url = proxies if '://' in proxies else 'http://' + proxies
        return {'http': proxy_url, 'https': proxy_url}
    return proxies


def _handle_response(
    res,
    write_key,
    log,
    body_deadline=None,
    per_read_timeout=None,
    clock_fn=time.monotonic,
    on_status=None,
):
    try:
        status_code = res.status_code
        accepted = 200 <= status_code < 300
        if not accepted:
            res_headers = getattr(res, 'headers', None) or {}
            retry_after = parse_retry_after_header(res_headers)
            status_text = _sanitize_text(
                http_status_text(status_code, getattr(res, 'reason', None)), write_key
            )
        if on_status is not None:
            error = None if accepted else APIError(
                status_code, 'unknown', '', retry_after=retry_after, status_text=status_text)
            on_status(status_code, error)
        body_read_failed = _drain_response_body(
            res,
            status_code,
            write_key,
            log,
            body_deadline=body_deadline,
            per_read_timeout=per_read_timeout,
            clock_fn=clock_fn,
        )
        if accepted:
            log.debug('data uploaded successfully')
            return res
        code, message = _extract_error_payload(res, write_key, body_read_failed, log)
    finally:
        close = getattr(res, 'close', None)
        if callable(close):
            try:
                close()
            except Exception as error:
                log.debug('response close failed after status %s: %s',
                          status_code, _sanitize_text(str(error), write_key))

    raise APIError(
        status_code,
        code,
        message,
        retry_after=retry_after,
        status_text=status_text,
    )


def _drain_response_body(
    res,
    status_code,
    write_key,
    log,
    body_deadline=None,
    per_read_timeout=None,
    clock_fn=time.monotonic,
):
    if not isinstance(res, Response) or res._content is not False:
        return _drain_eager_body(res, status_code, write_key, log)

    raw = res.raw
    if raw is None or res.status_code == 0:
        res._content = b''
        res._content_consumed = True
        return False

    fp_raw = _attach_deadline_socket_io(raw)
    try:
        _check_unbuffered_deadline(raw, fp_raw, body_deadline, clock_fn)
        with _deadline_scope(body_deadline, per_read_timeout, clock_fn):
            if 200 <= status_code < 300:
                _ = res.content
            else:
                prefix = bytearray()
                for chunk in res.iter_content(chunk_size=8192):
                    prefix.extend(chunk[:_MAX_DIAGNOSTIC_BYTES - len(prefix)])
                    if len(prefix) == _MAX_DIAGNOSTIC_BYTES:
                        break
                # Leave an unread stream unconsumed so Response.close closes it.
                res._content = bytes(prefix)
        return False
    except Exception as error:
        _discard_unread_stream(res, raw)
        log.debug(
            'response body read failed after status %s: %s',
            status_code,
            _sanitize_text(str(error), write_key),
        )
        return True


def _drain_eager_body(res, status_code, write_key, log):
    try:
        content = res.content
        if isinstance(res, Response) and not 200 <= status_code < 300:
            res._content = content[:_MAX_DIAGNOSTIC_BYTES]
        return False
    except Exception as error:
        log.debug(
            'response body read failed after status %s: %s',
            status_code,
            _sanitize_text(str(error), write_key),
        )
        return True


def _attach_deadline_socket_io(raw):
    fp = getattr(raw, '_fp', None)
    buf = getattr(fp, 'fp', None)
    fp_raw = getattr(buf, 'raw', None)
    if type(fp_raw) is socket.SocketIO:
        fp_raw.__class__ = _DeadlineSocketIO
    return fp_raw


def _check_unbuffered_deadline(raw, fp_raw, body_deadline, clock_fn):
    if fp_raw is not None or body_deadline is None:
        return
    if (
        clock_fn() >= body_deadline
        and getattr(raw, 'length_remaining', None) != 0
    ):
        raise ReadTimeout('response body read exceeded deadline')


def _discard_unread_stream(res, raw):
    for target in (raw, getattr(raw, '_connection', None)):
        close_fn = getattr(target, 'close', None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
    res._content = b''
    res._content_consumed = True


def _extract_error_payload(res, write_key, body_read_failed, log):
    if body_read_failed:
        return 'unknown', ''
    try:
        payload = res.json()
    except ValueError:
        code, message = 'unknown', getattr(res, 'text', '')
    else:
        log.debug('received response: %s', _sanitize_text(str(payload), write_key))
        if isinstance(payload, dict):
            code = payload.get('code', 'unknown')
            message = payload.get('message', '')
        else:
            code, message = 'unknown', str(payload)

    if isinstance(code, (str, list, dict)):
        code = _sanitize_text(str(code), write_key)
    return code, _sanitize_text(str(message), write_key)


def _gzip_json(data):
    buf = BytesIO()
    with GzipFile(fileobj=buf, mode='w') as gz:
        gz.write(data.encode('utf-8'))
    return buf.getvalue()


def _sanitize_text(text, write_key):
    """Redact the write key, its Basic auth form and Authorization values."""
    if not isinstance(text, str):
        return text
    if write_key:
        encoded_key = base64.b64encode(
            '{0}:'.format(write_key).encode('utf-8')
        ).decode('ascii')
        text = text.replace(encoded_key, '[REDACTED]')
        text = text.replace(write_key, '[REDACTED]')
    return re.sub(
        r'''(?ix)(
            ["']?authorization["']?\s*[:=]\s*
            ["']?
            (?:(?:basic|bearer)\s+)?
        )[^"',}\]\s;]+''',
        r'\1[REDACTED]',
        text,
    )


def _redact_request_exception(error, write_key):
    """Return the same requests exception type without request/response."""
    message = _sanitize_text(str(error), write_key)
    try:
        redacted = type(error)(message)
    except Exception:
        redacted = RequestException(message)
    redacted.request = None
    redacted.response = None
    return redacted


class DatetimeSerializer(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()

        return json.JSONEncoder.default(self, obj)
