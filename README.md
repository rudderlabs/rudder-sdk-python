<p align="center">
  <a href="https://rudderstack.com/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://cdn.rudderlabs.com/brand/logo_watermark_dark.png">
      <img alt="RudderStack" width="512" src="https://cdn.rudderlabs.com/brand/logo_watermark_light.png">
    </picture>
  </a>
</p>

# RudderStack Python SDK

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/rudderlabs/rudder-sdk-python)

RudderStack’s Python SDK lets you track events from your Python application. Once enabled, the event requests hit the RudderStack servers. RudderStack then transforms and routes these events to your specified destination platforms.

More details on the Python SDK can be found in our [**documentation**](https://docs.rudderstack.com/stream-sources/rudderstack-sdk-integration-guides/rudderstack-python-sdk). Upgrading from 2.x? See [**Migrating from 2.x to 3.0**](#migrating-from-2x-to-30) and [**MIGRATION.md**](./MIGRATION.md).

## Requirements

- **Python**: `>= 3.11` (tested in CI on Python `3.11`, `3.12`, `3.13`, and `3.14`).
- **Runtime dependencies**: `requests` and `idna`.

## Getting Started with Python SDK

Install `rudder-sdk-python` using `pip`:

```bash
pip install rudder-sdk-python
```

## Initializing the RudderStack Client

Configure the module-level settings before making your first SDK call:

```python
import rudderstack.analytics as analytics

analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.dataPlaneUrl = 'https://YOUR_DATA_PLANE_URL'  # required
analytics.on_error = lambda error, batch: print('RudderStack error:', error)  # queued mode only
analytics.debug = False
analytics.gzip = True
```

Set `write_key`, `dataPlaneUrl`, and any optional module-level settings (`upload_size`, `upload_interval` in seconds, `max_queue_size`, `timeout`, `max_retries`, `retry_config`, `sync_mode`, `proxies`, `thread`, `before_enqueue`, and `before_enqueue_on_error`) before the first module call, when the default client is lazily created. Both `write_key` and `dataPlaneUrl` are required non-empty strings (there is no default data plane URL). Importing `rudderstack.analytics` does not read `.env` files; load environment variables in your application startup if needed.

For applications that send to multiple sources or manage client lifecycles explicitly, instantiate `Client` directly:

```python
from rudderstack.analytics import Client

client = Client(
    'YOUR_SOURCE_WRITE_KEY',
    host='https://YOUR_DATA_PLANE_URL',
    on_error=lambda error, batch: print('RudderStack error:', error),  # queued mode only
)
```

### Delivery Modes

`Client` (and the module-level `analytics` API) supports two delivery modes:

- **Queued background mode (`sync_mode=False`, default)**: Events are validated and placed on an in-memory queue (`max_queue_size=10000`) and uploaded in batches by background `Consumer` thread(s). Event calls return `(success, message)` as soon as enqueueing completes, and background delivery errors are reported to `on_error(error, batch)`. Call `flush()` to wait for queued events to drain, for at most one `45`s retry cycle, or `shutdown()` to flush and stop worker threads before process exit (see [Flush and shutdown](#flush-and-shutdown)).
- **Synchronous blocking mode (`sync_mode=True`)**: No background worker threads are started. Each event call sends a single-event batch on the calling thread under bounded synchronous retry rules (with a `5s` maximum single retry wait) and raises delivery errors (`APIError`, `RetryableLaterError`, or `RetryExhaustedError`) directly to the caller without calling `on_error`. Catch these exceptions at the call site; `on_error` applies only to queued delivery.

## Sending Events

Both module-level functions (`analytics.track`, `identify`, `group`, `alias`, `page`, `screen`) and `Client` methods return a `(success, message)` tuple:

- `(True, msg)` when the event is accepted into the queue, delivered in `sync_mode=True`, or validated with `send=False` (when `send=False`, the SDK leaves the queue empty and does not upload the event).
- `(False, msg)` when the internal queue is full (`max_queue_size`).
- `(True, None)` when the event is intentionally dropped by a `before_enqueue` hook.

Unpack `(success, msg)` to inspect whether the event was accepted and access its enriched payload (including `messageId`):

```python
success, msg = analytics.track(
    'developer_user_id',
    'Simple Track Event',
    properties={'key1': 'val1'},
)

success, msg = analytics.track(
    'user_id',
    'Simple Track Event',
    anonymous_id='anonymousId',
    properties={'key1': 'val1'},
    context={'key1': 'val1'},
)
```

> **Note:** Always unpack `success, msg = analytics.track(...)` when checking acceptance. Because `(False, msg)` is a non-empty 2-tuple, `bool(analytics.track(...))` is always `True`.

For more information on the supported calls, refer to the [**documentation**](https://docs.rudderstack.com/stream-sources/rudderstack-sdk-integration-guides/rudderstack-python-sdk#sending-events-from-rudderstack).

## Retry Behavior

Retries are enforced for transient delivery failures across both queued background workers and `sync_mode=True` sends:

- **Success (`2xx`)**: Delivery succeeds immediately.
- **Terminal errors (no retry)**: Known non-retryable client statuses (`400`, `401`, `403`, `404`, `413`, `415`, `422`) and non-`2xx`/`4xx`/`5xx` responses fail immediately as `APIError` without retrying the unchanged payload. In queued mode, HTTP `413` on a multi-event batch recursively splits the batch in half so only oversized individual events are dropped and passed to `on_error`.
- **Retryable errors**: `429`, `408`, `421`, `425`, unclassified `4xx`, all `5xx` responses, request timeouts, and network connection errors retry with bounded exponential backoff and positive jitter.
- **Status-first classification**: Once HTTP status and headers arrive, truncated response bodies do not turn a `2xx` or terminal `4xx` response into a transport retry or discard `Retry-After` on a `429`/`5xx` response.
- **`Retry-After` & `429` cooldown**: Non-negative integer delay-seconds `Retry-After` headers are honored as a delay floor on any retryable status (HTTP-date and invalid values fall back to backoff). In queued mode, `429` responses without a valid `Retry-After` use `rate_limit_fallback_delay` (`30s` default) and always record a `(host, write_key)` scope cooldown so queued batches wait without burning retry attempts or sending early; if an active cooldown exceeds `max_elapsed_retry_time`, pending batches fail to `on_error` as `RetryExhaustedError` immediately without sending or blocking `flush()`/`shutdown()`. If `join()` or `shutdown()` stops a batch that is still retrying, the batch is logged and reported to `on_error` as `RetryAbortedError` with its last failure.
- **Retry headers**: Retry attempts (`attempt >= 1`) include `Rsa-Retry-Attempt`, `Rsa-Since-Last-Attempt`, `Rsa-Since-First-Attempt`, and `Rsa-Retry-Reason`. Initial attempts omit these headers.

- **Failure details**: `APIError` carries `status` (for example `503`), `status_text` (for example `'Service Unavailable'`), and the server's `code` and `message` from the response body. `reason` is the SDK retry reason (for example `'server-503'`), separate from the server's `message`. Retry results also carry `outcome` and `attempts`.

For HTTP errors, the SDK uses at most the first 64 KiB of the response body for diagnostics. The status and retry headers still determine the outcome.

### Flush and shutdown

In queued mode, `flush()` waits up to 45 seconds. It can return earlier when every event has a result, or when all remaining batches are waiting for retries scheduled outside that deadline. The open client continues retrying within its original elapsed budget (`300` seconds by default).

When a retry cycle ends or `flush()` returns with a failed attempt pending, the SDK queues the latest failure with `final=False`, `outcome='retrying'`, the attempt count, and elapsed seconds since the first attempt. A later flush reports only a newer failure for that batch. A terminal failure, exhausted budget, or shutdown drop produces one final error. Treat a batch as lost only after its final report.

Queued clients invoke `on_error` in order on one SDK thread. Each report includes an independent copy of the events. A slow callback delays later reports. When `max_queue_size` is positive, queued delivery work and pending callbacks count toward admission. Event calls return `(False, message)` when the client is full. The foreground wait and shutdown limits still apply.

`shutdown()` calls `flush()` and then `join()`. `join()` stops the background retries and reports each undelivered batch to `on_error` once, as `RetryAbortedError`. The error has `last_error` (the last failure, or `None` for events that were never sent), `reason`, and `attempts`. After an HTTP failure the error is also an `APIError` with `status` and `status_text`. `shutdown()` takes at most one retry cycle plus a `5`s join margin. The SDK never exits the process or changes its exit code; use `on_error` to decide the exit code of your application.

```python
import sys

import rudderstack.analytics as analytics

failed = []
analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.dataPlaneUrl = 'https://YOUR_DATA_PLANE_URL'
analytics.on_error = lambda error, batch: error.final and failed.append((error, batch))

analytics.track('user-1', 'Order Completed')
analytics.shutdown()
sys.exit(1 if failed else 0)
```

### Configuring `RetryConfig`

Use `RetryConfig` to customize retry behavior within SDK-enforced safety bounds:

| Option | Default | Clamped Bounds | Description |
| :--- | :--- | :--- | :--- |
| `max_retries` | `3` | `0..10` | Maximum retry attempts after the initial attempt (`0` disables retries; up to `max_retries + 1` total attempts). |
| `max_elapsed_retry_time` | `300.0`s (queued) / `30.0`s (`sync_mode=True`) | `0.1..600.0`s (queued) / `0.1..300.0`s (`sync_mode=True`) | Total monotonic wall-clock budget across attempts, body reads, and retry sleeps. |
| `base_delay` | `0.1`s | `0.01..30.0`s | Initial exponential backoff delay (`base_delay * 2**attempt_index`). |
| `max_backoff_delay` | `30.0`s | `base_delay..300.0`s | Upper cap on computed exponential backoff before `Retry-After` floor and jitter. |
| `jitter_ratio` | `0.2` | `0.0..1.0` | Positive jitter fraction added above the delay floor (`delay + delay * jitter_ratio * random()`). |
| `rate_limit_fallback_delay` | `30.0`s | `0.1..300.0`s | Minimum delay floor for queued `429` responses when `Retry-After` is absent or invalid. |

```python
from rudderstack.analytics import (
    APIError,
    Client,
    RetryConfig,
    RetryExhaustedError,
    RetryableLaterError,
)

client = Client(
    'YOUR_SOURCE_WRITE_KEY',
    host='https://YOUR_DATA_PLANE_URL',
    sync_mode=True,
    retry_config=RetryConfig(
        max_retries=3,
        max_elapsed_retry_time=20.0,
        base_delay=0.1,
        max_backoff_delay=5.0,
    ),
)

event_id = 'order-1234-completed'
try:
    client.track('user-1', 'Order Completed', message_id=event_id)
except RetryableLaterError as err:
    # Raised in sync_mode=True when Retry-After / backoff exceeds the 5s blocking cap.
    # Schedule a delayed retry using err.retry_after / err.retry_delay and pass message_id=event_id
    # so the resend preserves deduplication identity.
    pass
except RetryExhaustedError as err:
    # Retry attempts or max_elapsed_retry_time budget exhausted.
    pass
except APIError as err:
    # Terminal non-retryable HTTP response (e.g. 400, 401, 413, 422).
    pass
```

## Editing or dropping events before enqueue

Set `before_enqueue` to edit or drop events before they leave your process. It
runs once per event, on the calling thread, after the SDK fills in `messageId`,
`timestamp`, `channel` and `context`. It receives its own copy of the event as a
dict. Return the (possibly edited) dict to send it, or `None` to drop it.

```python
import rudderstack.analytics as analytics


def before_enqueue(msg):
    # Drop: internal test traffic never leaves the process
    if (msg.get('userId') or '').startswith('test-'):
        return None
    # Edit: strip the email before it is transmitted
    for container in (msg, msg.get('context')):
        if isinstance(container, dict):
            traits = container.get('traits')
            if isinstance(traits, dict):
                traits.pop('email', None)
    # Must return the event: an implicit None drops it
    return msg


analytics.before_enqueue = before_enqueue
# This hook redacts PII, so never fall back to the unredacted original
analytics.before_enqueue_on_error = 'drop'
```

Set module-level `before_enqueue` and `before_enqueue_on_error` before the first module call,
when the default client is created. Later assignments do not reconfigure that client.
Creating an explicit `Client` is the safe option when module calls may already have occurred:

```python
from rudderstack.analytics import Client

client = Client(
    'YOUR_WRITE_KEY',
    host='https://YOUR_DATA_PLANE_URL',
    before_enqueue=before_enqueue,
    before_enqueue_on_error='drop',
)
client.identify('user-id', traits={'email': 'ada@example.com', 'plan': 'pro'})
```

- Returning `None` drops the event, including a hook that ends without a `return`.
  Module event functions and `Client` methods return `(True, None)` and `on_error` is not called.
- With a hook configured, validation waits until the hook returns, so the hook
  can fix an invalid call. The returned dict uses the call's normal field and
  serialization validation. Events over Python's 4 MB limit raise the usual
  `RuntimeError`, just as without a hook; oversize is not a hook error.
- If the hook raises an `Exception`, returns something other than a dict or
  `None`, or fails validation (including cyclic data), the SDK logs the error
  as thrown. The default `before_enqueue_on_error='send'` validates and sends
  the original event; `'drop'` drops it. Hook errors never call `on_error`.
  If the original is also invalid under `'send'`, its validation error surfaces
  as it would without a hook.
- `channel` and `context.library` are restored with one warning if changed.
  A changed `messageId` is kept; a missing or empty one is restored silently.
  Other fields, including `type`, are yours to change. IDs are not coerced
  again after the hook, and its result is not copied or cleaned.
- The hook must be synchronous and thread-safe if you call the SDK from several
  threads. It runs once per event, including when delivery retries.
- `before_enqueue` must be callable or `None`; `before_enqueue_on_error` must be
  `'send'` or `'drop'`. Invalid options fail at client construction.
- `sentAt` is absent from the hook input; the SDK sets it on the batch when sending.
  Python enriches `timestamp`; it does not add Node's `originalTimestamp` or `_metadata`.
- `KeyboardInterrupt` and `SystemExit` propagate.

## Proxy configuration

Pass `proxies` when you create a `Client`. A Requests-style mapping is preferred:

```python
from rudderstack.analytics import Client

client = Client(
    'SOURCE_WRITE_KEY',
    host='https://YOUR_DATA_PLANE_URL',
    proxies={
        'http': 'http://proxy.example:8080',
        'https': 'http://proxy.example:8080',
    },
)
```

A legacy string such as `proxy.example:8080` is also supported. The SDK applies
the string to both HTTP and HTTPS requests. If the string has no scheme, the SDK
adds `http://`. An existing scheme is preserved.

Configured proxies are used for event requests. Check that any existing proxy
configuration is reachable before upgrading.

## Migrating from 2.x to 3.0

| 2.x Behavior | 3.0 Behavior |
| :--- | :--- |
| Supports Python `>= 3.8` | Requires Python `>= 3.11` (tested on `3.11`–`3.14`) |
| `analytics.track(...)` (and `identify`, `group`, `alias`, `page`, `screen`) returned `None` | Returns `(success, message)` matching `Client` methods |
| Importing `rudderstack.analytics` called `dotenv.load_dotenv()` and read `os.getenv('TEST_DATA_PLANE_URL')` with no default; `post()` later fell back to `https://api.rudderstack.com` | No `.env` side effects on import and no default host; `analytics.dataPlaneUrl` / `Client(..., host=...)` is required (`AssertionError` when omitted or empty) |
| Deprecated module-level `analytics.host` attribute existed | Removed (`AttributeError` on get/set); configure `analytics.dataPlaneUrl` instead |
| `max_retries=10` via `backoff`, single unretried attempt in `sync_mode=True` | Shared `RetryConfig` (`max_retries=3` default, clamped bounds, `Retry-After` floor, queued `429` cooldown, `Rsa-*` headers, `RetryExhaustedError`, and `RetryableLaterError` above `5s` in `sync_mode=True`) |
| Installed `python-dotenv`, `deprecation`, `python-dateutil`, and `backoff` | Runtime `install_requires` reduced to `requests` and `idna` |
| `flush()` waited for every queued batch and all its retries; `join()` dropped undelivered events without a report | `flush()` returns after at most one `45`s retry cycle and reports a still-retrying failure with `final=False`; `shutdown()`/`join()` stop background retries and report each undelivered batch once with `final=True`; `APIError` has `status_text` |

See [**MIGRATION.md**](./MIGRATION.md) for detailed before/after code examples.

## About RudderStack

[**RudderStack**](https://rudderstack.com/) is a customer data platform for developers. Our tooling makes it easy to deploy pipelines that collect customer data from every app, website and SaaS platform, then activate it in your warehouse and business tools.

More information on RudderStack can be found [**here**](https://github.com/rudderlabs/rudder-server).

## Contact Us

For more information on any of the sections covered in this readme, you can [**contact us**](mailto:%20docs@rudderstack.com) or start a conversation on our [**Slack**](https://resources.rudderstack.com/join-rudderstack-slack) channel.
