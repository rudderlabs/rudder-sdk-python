from datetime import date, datetime, timezone
from io import BytesIO
from gzip import GzipFile
import logging
import json
import base64
import re
from requests.auth import HTTPBasicAuth
from requests import RequestException, sessions

from rudderstack.analytics.retry import (
    APIError,
    RetryExhaustedError,
    RetryableLaterError,
    parse_retry_after_header,
)
from rudderstack.analytics.version import VERSION
from rudderstack.analytics.utils import remove_trailing_slash

_session = sessions.Session()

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
    **kwargs,
):
    """Post `kwargs` to the RudderStack batch API."""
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
        res = _session.post(url, **request_kwargs)
    except RequestException as error:
        safe_error = _redact_request_exception(error, write_key)
    # Raised outside the handler so the original error, whose request holds
    # the Authorization header, is not kept as __context__.
    if safe_error is not None:
        raise safe_error

    return _handle_response(res, write_key, log)


def _normalize_proxies(proxies):
    if not proxies:
        return None
    if isinstance(proxies, str):
        proxy_url = proxies if '://' in proxies else 'http://' + proxies
        return {'http': proxy_url, 'https': proxy_url}
    return proxies


def _handle_response(res, write_key, log):
    try:
        status_code = res.status_code
        res_headers = getattr(res, 'headers', None) or {}
        retry_after = parse_retry_after_header(res_headers)
        body_read_failed = _drain_response_body(res, status_code, write_key, log)
        if 200 <= status_code < 300:
            log.debug('data uploaded successfully')
            return res
        code, message = _extract_error_payload(res, write_key, body_read_failed, log)
    finally:
        close = getattr(res, 'close', None)
        if callable(close):
            close()

    raise APIError(status_code, code, message, retry_after=retry_after)


def _drain_response_body(res, status_code, write_key, log):
    try:
        _ = res.content
        return False
    except RequestException as error:
        log.debug(
            'response body read failed after status %s: %s',
            status_code,
            _sanitize_text(str(error), write_key),
        )
        return True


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
