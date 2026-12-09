# Migrating from RudderStack Python SDK 2.x to 3.0

This guide covers every breaking change in `rudder-sdk-python` `3.0.0` and shows how to update `2.x` code.

## Summary of Breaking Changes

1. **Minimum Python version**: Python `>= 3.11` is required (Python `3.8`, `3.9`, and `3.10` are no longer supported).
2. **Module API return values**: Module-level event functions (`track`, `identify`, `group`, `alias`, `page`, `screen`) now return `(success, message)` instead of `None`.
3. **Import-time side effects and required data plane URL**: Importing `rudderstack.analytics` no longer loads `.env` files into `os.environ` or reads `TEST_DATA_PLANE_URL`. There is no default data plane URL; `analytics.dataPlaneUrl` (for module calls) and `host` (for `Client` and `post`) are now required non-empty strings.
4. **Removed `analytics.host` module attribute**: Reading or setting `analytics.host` raises `AttributeError`; use `analytics.dataPlaneUrl`.
5. **Shared HTTP retry contract**: Default `max_retries` changes from `10` to `3`, retry parameters are clamped via `RetryConfig`, `Retry-After` and write-key `429` cooldowns are enforced, `Rsa-*` retry headers are sent on retries, and `sync_mode=True` performs bounded retries and raises `RetryableLaterError` / `RetryExhaustedError`.
6. **Delivery client model**: `Client` (queued by default) and `sync_mode=True` remain the supported Python delivery interfaces; no separate `SyncClient` class is added in `3.0`.
7. **Runtime dependencies**: `python-dotenv`, `deprecation`, `python-dateutil`, and `backoff` are removed from `install_requires` (`requests` and `idna` remain).
8. **Bounded `flush()` and failure details**: `flush()` returns after at most one `45`s retry cycle instead of waiting for every retry. A batch that is still retrying is reported to `on_error` with `final=False`; each undelivered batch gets exactly one report with `final=True`. `shutdown()` stops background retries and reports each undelivered batch. `APIError` has a new `status_text` field.

---

## 1. Upgrade Python to `>= 3.11`

`rudder-sdk-python` `3.0.0` declares `python_requires='>=3.11'` and runs CI against Python `3.11`, `3.12`, `3.13`, and `3.14`. Applications still running on Python `3.8`–`3.10` must stay on `rudder-sdk-python` `2.x` until upgrading their Python runtime.

---

## 2. Unpack `(success, message)` from Module Event Functions

In `2.x`, `Client` methods (`client.track(...)`, etc.) returned `(success, msg)`, while module-level functions (`analytics.track(...)`, etc.) discarded the result and returned `None`.

In `3.0`, module-level event functions return the exact `(success, message)` tuple from the underlying default `Client`:

- `(True, msg)` when the event is accepted into the queue, delivered in `sync_mode=True`, or validated with `send=False` (when `send=False`, the SDK leaves the queue empty and does not upload the event).
- `(False, msg)` when the internal queue is full (`max_queue_size`).
- `(True, None)` when a `before_enqueue` hook returns `None` (or drops on hook error with `before_enqueue_on_error='drop'`).

`flush()`, `join()`, and `shutdown()` still return `None`.

### Before (2.x)

```python
import rudderstack.analytics as analytics

# Returned None in 2.x
analytics.track('user-123', 'Item Purchased', {'sku': 'SKU-1'})
```

### After (3.0)

```python
import rudderstack.analytics as analytics

# Ignore the return value if you do not need it, or unpack (success, msg):
success, msg = analytics.track('user-123', 'Item Purchased', {'sku': 'SKU-1'})
if not success:
    # Internal queue is full (max_queue_size). With send=False, track returns (True, msg)
    # and leaves the queue empty without uploading.
    print('Queue is full; event was not enqueued:', msg['messageId'])
```

> **Important:** Do not write `if analytics.track(...):`. A non-empty tuple `(False, msg)` is truthy in Python. Always unpack `success, msg = analytics.track(...)` and check `success`.

---

## 3. Load `.env` Explicitly and Pass Your Data Plane URL

In `2.x`, importing `rudderstack.analytics` imported `get_env.py`, which called `dotenv.load_dotenv()` at import time (mutating `os.environ`) and read `os.getenv('TEST_DATA_PLANE_URL')` with no default; `post()` later fell back to `https://api.rudderstack.com` when no data plane URL was configured.

In `3.0`:
- `rudderstack/analytics/get_env.py` is removed; importing the SDK has no `.env` or `os.environ` side effects.
- `TEST_DATA_PLANE_URL` is no longer read automatically.
- There is no default data plane URL (`DEFAULT_HOST` has been removed). You must pass non-empty strings for `write_key` and for `analytics.dataPlaneUrl` (module calls) or `host` (`Client` and `post`); omitting or passing an empty/whitespace value raises `AssertionError` in `Client` / module calls (even with `send=False`) and `ValueError` for `host` in `post()`.

### Before (2.x)

```python
# Relied on rudderstack.analytics calling load_dotenv() and reading TEST_DATA_PLANE_URL
import rudderstack.analytics as analytics

analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
```

### After (3.0)

```python
import os
from dotenv import load_dotenv  # Declare python-dotenv in your own app if needed
import rudderstack.analytics as analytics

load_dotenv()

analytics.write_key = os.environ['RUDDERSTACK_WRITE_KEY']
analytics.dataPlaneUrl = os.environ['RUDDERSTACK_DATA_PLANE_URL']
```

---

## 4. Replace `analytics.host` with `analytics.dataPlaneUrl`

The deprecated module-level `analytics.host` attribute has been removed. To prevent `2.x` callers from silently assigning an ignored module attribute, both reading and setting `analytics.host` raise `AttributeError` in `3.0`.

> Note: On explicit `Client` instances, the constructor parameter `Client(write_key, host='https://...')` remains supported and `host` is now required.

### Before (2.x)

```python
import rudderstack.analytics as analytics

analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.host = 'https://YOUR_DATA_PLANE_URL'
```

### After (3.0)

```python
import rudderstack.analytics as analytics

analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.dataPlaneUrl = 'https://YOUR_DATA_PLANE_URL'
```

---

## 5. Update Retry Configuration and `sync_mode=True` Error Handling

`3.0` replaces the `backoff`-based consumer loop and single-shot `sync_mode=True` send with the shared RudderStack HTTP retry policy (`RetryConfig`).

### Key Behavioral Changes

- **Default `max_retries`**: Changed from `10` to `3` (up to `4` total attempts).
- **Clamped bounds**: Out-of-range retry values are clamped rather than permitting unbounded loops. In particular, `max_retries` is clamped to `0..10` (`0` disables retries, matching PHP SDK v3), `max_elapsed_retry_time` defaults to `300.0`s for queued mode (`0.1..600.0`s) and `30.0`s for `sync_mode=True` (`0.1..300.0`s), and `base_delay` defaults to `0.1`s (`0.01..30.0`s).
- **HTTP classification**:
  - `2xx`: Success.
  - `400`, `401`, `403`, `404`, `413`, `415`, `422`, and non-`2xx`/`4xx`/`5xx` statuses: Terminal `APIError` (unchanged payloads are never retried; in queued mode, multi-event batches receiving `413` split recursively so only oversized single events are dropped and reported to `on_error`).
  - `429`, `408`, `421`, `425`, unclassified `4xx`, all `5xx`, timeouts, and connection errors: Retryable within `RetryConfig` budgets.
- **`Retry-After` and queued `429` cooldown**: Non-negative integer delay-seconds `Retry-After` headers set a minimum retry delay floor on any retryable response. In queued mode, `429` responses without a valid `Retry-After` default to a `30.0`s floor (`rate_limit_fallback_delay`) and always record a `(host, write_key)` scope cooldown so subsequent queued batches wait without burning retry attempts or sending early; if an active cooldown exceeds `max_elapsed_retry_time`, pending batches fail to `on_error` as `RetryExhaustedError` immediately without sending or blocking `flush()`/`shutdown()`. If `join()` or `shutdown()` stops a batch that is still retrying, the batch is reported to `on_error` with `RetryAbortedError` and its last failure (see [section 7](#7-handle-the-bounded-flush-and-shutdown-reports)).
- **Retry headers**: Retry attempts (`attempt >= 1`) send `Rsa-Retry-Attempt`, `Rsa-Since-Last-Attempt`, `Rsa-Since-First-Attempt`, and `Rsa-Retry-Reason`.
- **`sync_mode=True` retries and exceptions**:
  - `sync_mode=True` raises delivery exceptions directly to the caller on the calling thread without calling `on_error`. Handle `RetryableLaterError`, `RetryExhaustedError`, and `APIError` in a `try`/`except` block; `on_error` applies only to queued background delivery.
  - `sync_mode=True` now retries transient failures when the computed wait is `<= 5.0`s (`SYNC_MAX_BLOCKING_RETRY_DELAY`).
  - When a required retry wait in `sync_mode=True` exceeds `5.0`s (for example, `429` with `Retry-After: 30`), the SDK immediately raises `RetryableLaterError` (a subclass of `APIError` exposing `.retry_after` and `.retry_delay`) instead of blocking the caller thread.
  - When retry attempts or `max_elapsed_retry_time` are exhausted, the SDK raises `RetryExhaustedError` (via subclasses that also inherit from `APIError`, `requests.Timeout`, `requests.ConnectionError`, or `requests.RequestException`, so existing `except APIError:` and `except requests.RequestException:` handlers remain compatible).

### Before (2.x)

```python
from rudderstack.analytics.client import Client
from rudderstack.analytics.request import APIError

client = Client(
    'YOUR_SOURCE_WRITE_KEY',
    host='https://YOUR_DATA_PLANE_URL',
    max_retries=5,
    sync_mode=True,
)

try:
    client.track('user-1', 'Order Completed')
except APIError as err:
    print('HTTP error:', err.status, err.message)
```

### After (3.0)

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
        max_elapsed_retry_time=30.0,
        base_delay=0.1,
        max_backoff_delay=30.0,
    ),
)

event_id = 'order-1234-completed'
try:
    client.track('user-1', 'Order Completed', message_id=event_id)
except RetryableLaterError as err:
    # Required wait exceeded 5s in sync_mode=True; schedule a later retry
    # with the same message_id so downstream destinations deduplicate it.
    print(f'Retry after {err.retry_delay:.1f}s (header={err.retry_after})')
except RetryExhaustedError as err:
    print(f'Retries exhausted after {err.attempts} attempts ({err.reason})')
except APIError as err:
    # Terminal non-retryable HTTP response (e.g. 400, 401, 413, 422)
    print(f'Terminal HTTP {err.status}: {err.message}')
```

---

## 6. Declare Any Removed Transitive Dependencies Used by Your Own Code

`rudder-sdk-python` `3.0.0` removes four runtime dependencies from `install_requires`:

- `python-dotenv`
- `deprecation`
- `python-dateutil`
- `backoff`

Only `requests` and `idna` are installed as runtime dependencies of `rudder-sdk-python`. If your application imported any of the removed packages directly without listing them in its own `pyproject.toml` or `requirements.txt`, add them explicitly to your application's dependencies before upgrading.

---

## 7. Handle the Bounded `flush()` and `shutdown()` Reports

In `2.x`, `flush()` called `queue.join()`. It waited until every queued batch was delivered or had used all its retries. With an unreachable data plane, `flush()` could block for many minutes. In `3.0`, `flush()` returns control in less than a minute. Delivery failures go to `on_error`, and the SDK never exits the process or changes its exit code.

### `flush()`

`flush()` (queued mode) returns at the first of these events:

1. The queue is empty and every batch has a result (delivered, or failed and reported to `on_error`).
2. All remaining batches are waiting for retries scheduled at or beyond this call's deadline.
3. `45`s pass after the `flush()` call.

An open client keeps retrying retained batches in the background. Each batch keeps its original `max_elapsed_retry_time` budget (`300.0`s by default).

### Non-final and final `on_error` reports

Every error that `on_error` receives has a `final` field:

- **Non-final (`final=False`, `outcome='retrying'`)**: When a batch's retry cycle ends, or `flush()` returns, while the batch has at least one failed attempt and is still pending, `on_error` receives the latest failure of that batch. The report preserves the type of the failed attempt (for example an `APIError` with `status` and `status_text`, or a `requests.Timeout`), with `final=False`, `outcome='retrying'`, `reason`, `attempts`, and `elapsed` (seconds since the first attempt) set. The SDK keeps the batch and retries it in the background. A later flush can report a newer failed attempt for that batch. Each failed attempt gets at most one non-final report. A batch without a failed attempt gets no report.
- **Final (`final=True`)**: When the batch fails for good, `on_error` receives exactly one final report: a terminal error (`outcome='terminal'`), an exhausted budget (`RetryExhaustedError`, `outcome='retry_exhausted'`), or a stop by `join()`/`shutdown()` (`RetryAbortedError`, `outcome='aborted'`). A batch that is delivered after a non-final report gets no further report.

Queued clients run `on_error` on a single SDK thread. The SDK queues the report before returning from `flush()`; a blocked callback delays later callbacks. Each callback receives its own copy of the events. With a positive `max_queue_size`, pending callbacks count toward the event limit. A full client rejects new events until capacity becomes available. The five-second join budget includes the wait for callbacks. If the budget expires, queued reports can still run while the process is alive.

If shutdown interrupts a diagnostic body read, the final report keeps the received status, reason phrase and retry headers. A queued client with zero workers reports unsent events at shutdown and rejects later calls.

Count a batch as lost only after its final report. Use non-final reports for alerts and logs.

`flush()` returns at once when no consumer thread is running (`sync_mode=True`, `send=False`, or after `join()`/`shutdown()`). `sync_mode=True` does not change: each send stops after its `30.0`s budget.

### `shutdown()` and `join()`

`shutdown()` calls `flush()` and then `join()`. `join()` stops the consumer threads and stops their background retries. It then reports each undelivered batch to `on_error` exactly once, as a final report:

- A batch that was retrying: `RetryAbortedError` with `outcome='aborted'`, `last_error` (the last failure), `reason`, `attempts`, and `retry_after`. When the last failure was an HTTP response, the error is an `HTTPRetryAbortedError`, which is also an `APIError` with `status`, `status_text`, `code`, and `message`.
- A batch with a request still in flight after a short join margin (`5`s): the same `RetryAbortedError`. If that request completes later, the SDK does not call `on_error` again.
- Events still in the queue that were never sent: `RetryAbortedError` with `last_error=None` and `attempts=0`, in batches of up to `upload_size` events.

`shutdown()` therefore takes at most one retry cycle plus the join margin (about `50`s). In `2.x`, `join()` stopped the threads without reporting the events that were not delivered. An exception raised by `on_error` is logged; it does not change delivery or cause a second call.

### `APIError.status_text`

`APIError` and the errors that extend it (the HTTP form of `RetryExhaustedError`, `RetryableLaterError`, and `HTTPRetryAbortedError`) have a new `status_text` field: the HTTP status text, for example `'Service Unavailable'`. The SDK uses the server's reason phrase, or the standard text for the status code when the server sends none. The other fields keep their meaning: `message` is the server's message from the response body, and `reason` is the SDK retry reason, for example `'server-503'`. The SDK reads at most 64 KiB of an error response for diagnostics. `str(error)` now includes the status text, for example `[rudderstack] unavailable: ingestion paused (503 Service Unavailable)`.

### Before (2.x)

```python
import rudderstack.analytics as analytics

analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.dataPlaneUrl = 'https://YOUR_DATA_PLANE_URL'

analytics.track('user-1', 'Order Completed')
analytics.flush()  # could block for many minutes when delivery failed
```

### After (3.0)

```python
import sys

import rudderstack.analytics as analytics
from rudderstack.analytics import APIError, RetryAbortedError

failed = []


def on_error(error, batch):
    if not error.final:
        # The batch is still retrying in the background.
        print(f'Retrying {len(batch)} events after: {error}')
        return
    failed.append(error)
    if isinstance(error, APIError):
        print(f'HTTP {error.status} {error.status_text}: {error.message} ({error.reason})')
    elif isinstance(error, RetryAbortedError):
        print(f'Dropped {len(batch)} events at shutdown; last failure: {error.last_error}')
    else:
        print(f'Delivery failed: {error}')


analytics.write_key = 'YOUR_SOURCE_WRITE_KEY'
analytics.dataPlaneUrl = 'https://YOUR_DATA_PLANE_URL'
analytics.on_error = on_error

analytics.track('user-1', 'Order Completed')
analytics.shutdown()  # returns in less than a minute

# The application, not the SDK, decides the exit code.
sys.exit(1 if failed else 0)
```
