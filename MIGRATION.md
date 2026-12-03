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
- **`Retry-After` and queued `429` cooldown**: Non-negative integer delay-seconds `Retry-After` headers set a minimum retry delay floor on any retryable response. In queued mode, `429` responses without a valid `Retry-After` default to a `30.0`s floor (`rate_limit_fallback_delay`) and always record a `(host, write_key)` scope cooldown so subsequent queued batches wait without burning retry attempts or sending early; if an active cooldown exceeds `max_elapsed_retry_time`, pending batches fail to `on_error` as `RetryExhaustedError` immediately without sending or blocking `flush()`/`shutdown()`. If `join()` interrupts an active retry wait, the dropped batch is reported to `on_error` with `RetryAbortedError`.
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
