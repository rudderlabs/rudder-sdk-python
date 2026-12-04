from copy import copy, deepcopy
import json
import logging
from queue import Empty
from threading import Event, RLock, Thread
import time
from urllib.parse import urlsplit, urlunsplit

from rudderstack.analytics.request import (
    DatetimeSerializer,
    _sanitize_text,
    post,
)
from rudderstack.analytics.retry import (
    APIError,
    CooldownRegistry,
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_CYCLE_TIME,
    PROFILE_QUEUED,
    RetryAbortedError,
    RetryConfig,
    RetryProgress,
    classify_exception,
    execute_with_retry,
)
from rudderstack.analytics.utils import remove_trailing_slash

# Our servers only accept payloads within this limit. Here limit is set slightly
# lower to leave space for extra data that will be added later, eg. "sentAt".
MAX_MSG_SIZE = 4 << 10 << 10  # 4 mb
BATCH_SIZE_LIMIT = 4 << 10 << 10  # 4 mb


def _cooldown_scope_url(host):
    """Return the data plane URL that identifies a rate-limit cooldown scope.

    URL schemes and hostnames are case-insensitive, so the key uses lowercase
    for both. The path stays case-sensitive.
    """
    if not isinstance(host, str) or not host.strip():
        return ''
    url = remove_trailing_slash(host.strip())
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.netloc:
        return url
    userinfo, separator, host_and_port = parts.netloc.rpartition('@')
    netloc = userinfo + separator + host_and_port.lower()
    return urlunsplit(
        (parts.scheme.lower(), netloc, parts.path, parts.query, parts.fragment)
    )


def _mark(error, **fields):
    """Set report fields on an error; skip errors that refuse attributes."""
    for name, value in fields.items():
        try:
            setattr(error, name, value)
        except (AttributeError, TypeError):
            pass


class Consumer(Thread):
    """Consumes the messages from the client's queue."""

    log = logging.getLogger('rudderstack')

    def __init__(
        self,
        queue,
        write_key,
        upload_size=100,
        host=None,
        on_error=None,
        upload_interval=0.5,
        gzip=True,
        retries=DEFAULT_MAX_RETRIES,
        timeout=15,
        proxies=None,
        retry_config=None,
        cooldown_registry=None,
        clock_fn=time.monotonic,
        jitter_fn=None,
        retry_cycle_time=DEFAULT_RETRY_CYCLE_TIME,
    ):
        """Create a consumer thread.

        Each worker owns dequeued events until delivery, failure or shutdown.
        """
        Thread.__init__(self)
        # Make consumer a daemon thread so that it doesn't block program exit
        self.daemon = True
        self.upload_size = upload_size
        self.upload_interval = upload_interval
        self.write_key = write_key
        self.host = host
        self.on_error = on_error
        self.queue = queue
        self.gzip = gzip
        # Set running in the constructor so pause() called before run() is honored.
        self.running = True
        self._stop_event = Event()
        base_config = (
            retry_config
            if isinstance(retry_config, RetryConfig)
            else RetryConfig(max_retries=retries)
        )
        self.retry_config = base_config.validated(profile=PROFILE_QUEUED)
        self.retries = self.retry_config.max_retries
        self.timeout = timeout
        self.proxies = proxies
        self._cooldown_registry = (
            cooldown_registry
            if cooldown_registry is not None
            else CooldownRegistry()
        )
        self._scope_key = (
            _cooldown_scope_url(self.host),
            self.write_key,
        )
        self._clock_fn = clock_fn
        self._jitter_fn = jitter_fn
        self.retry_cycle_time = retry_cycle_time
        self._inflight_lock = RLock()
        self._inflight = None
        # The current request is always a prefix of the owned events, including
        # while processing the left and right halves of a 413 split.
        self._owned = []
        # Read under queue.all_tasks_done by a concurrent flush.
        self.waiting_until = 0.0
        self.waiting_count = 0

    def run(self):
        """Runs the consumer."""
        self.log.debug('consumer is running...')
        while self.running:
            self.upload()

        self.log.debug('consumer exited.')

    def pause(self):
        """Pause the consumer."""
        with self._inflight_lock:
            self.running = False
            self._stop_event.set()
        if self.queue is not None:
            with self.queue.not_empty:
                self.queue.not_empty.notify_all()

    def _sleep(self, delay):
        if delay <= 0:
            if not self.running:
                raise RetryAbortedError('consumer stopped')
            return
        with self._inflight_lock:
            progress = self._inflight
        if progress is None:
            if self._stop_event.wait(timeout=delay):
                raise RetryAbortedError('consumer stopped')
            return
        with self.queue.all_tasks_done:
            self.waiting_until = time.monotonic() + delay
            self.waiting_count = len(progress.batch)
            self.queue.all_tasks_done.notify_all()
        try:
            if self._stop_event.wait(timeout=delay):
                raise RetryAbortedError('consumer stopped')
        finally:
            with self.queue.all_tasks_done:
                self.waiting_count = 0
                self.queue.all_tasks_done.notify_all()

    def _wait_before_dequeue_if_cooling_down(self):
        while True:
            remaining = self._cooldown_registry.remaining(
                self._scope_key, self._clock_fn()
            )
            if remaining <= 0.0:
                return True
            if remaining >= self.retry_config.max_elapsed_retry_time:
                return True
            try:
                self._sleep(remaining)
            except RetryAbortedError:
                return False

    def upload(self):
        """Upload the next batch of items, return whether successful."""
        if not self._wait_before_dequeue_if_cooling_down():
            return False

        batch = self.next()
        if len(batch) == 0:
            return False

        return self._upload_batch(batch)

    def _complete(self, count):
        """Release a prefix of the owned events. Caller holds _inflight_lock."""
        del self._owned[:count]
        for _ in range(count):
            self.queue.task_done()
        with self.queue.all_tasks_done:
            self.queue.all_tasks_done.notify_all()

    def _upload_batch(self, batch):
        """A 413 releases neither half until each has its own outcome."""
        with self._inflight_lock:
            if not self._owned:
                return False  # shutdown already claimed these events
            if not self.running:
                self._notify_on_error(RetryAbortedError('consumer stopped'), batch)
                self._complete(len(batch))
                return False
            progress = self._inflight = RetryProgress(batch=batch, on_cycle_end=self.report_retrying)
        try:
            self.request(batch)
        except Exception as error:
            with self._inflight_lock:
                if self._inflight is not progress:
                    return False
                self._inflight = None
                if not (isinstance(error, APIError) and error.status == 413 and len(batch) > 1):
                    self._notify_on_error(error, batch)
                    self._complete(len(batch))
                    return False
                if not self.running:
                    self._notify_on_error(RetryAbortedError('consumer stopped'), batch)
                    self._complete(len(batch))
                    return False
            mid = len(batch) // 2
            left_ok = self._upload_batch(batch[:mid])
            right_ok = self._upload_batch(batch[mid:])
            return left_ok and right_ok
        with self._inflight_lock:
            if self._inflight is progress:
                self._inflight = None
                self._complete(len(batch))
        return True

    def _received_status(self, progress, error):
        with self._inflight_lock:
            if self._inflight is not progress:
                return
            if error is None:
                self._inflight = None
                self._complete(len(progress.batch))
            else:
                decision = classify_exception(error)
                error.reason = decision.reason
                error.attempts = progress.started_attempts
                if decision.classification == 'terminal':
                    error.outcome = 'terminal'
                progress.record_failure(error, decision.reason, error.retry_after, error.attempts)

    def report_retrying(self):
        """Publish the latest failed attempt once while the batch is retained."""
        with self._inflight_lock:
            progress = self._inflight
            if progress is None:
                return
            error, reason, _, attempts = progress.latest()
            if (error is None or getattr(error, 'outcome', None) == 'terminal'
                    or attempts == progress.reported_attempt):
                return
            progress.reported_attempt = attempts
            # Keep the error stored for shutdown independent of application code.
            report = copy(error)
            _mark(report, final=False, outcome='retrying', reason=reason,
                  attempts=attempts, elapsed=self._clock_fn() - progress.first_attempt_at)
            self._call_on_error(report, progress.batch)

    def abandon_inflight(self):
        """Claim each remaining event and complete its queue task exactly once."""
        with self._inflight_lock:
            progress = self._inflight
            self._inflight = None
            if progress is not None:
                self._notify_on_error(progress.aborted_error(self._clock_fn()), progress.batch)
                self._complete(len(progress.batch))
            if self._owned:
                self._notify_on_error(RetryAbortedError('consumer stopped'), self._owned)
                self._complete(len(self._owned))

    def _notify_on_error(self, error, batch):
        _mark(error, final=True)
        self.log.error('error uploading: %s', error)
        self._call_on_error(error, batch)

    def _call_on_error(self, error, batch):
        if not self.on_error:
            return
        # A raising callback must not kill the thread, or flush() hangs.
        try:
            self.on_error(error, deepcopy(batch))
        except Exception as callback_error:
            self.log.error(
                'error in on_error callback: %s',
                _sanitize_text(str(callback_error), self.write_key),
            )

    def next(self):
        """Return the next batch of items to upload."""
        queue = self.queue
        items = []

        start_time = self._clock_fn()
        total_size = 0

        while self.running and len(items) < self.upload_size:
            elapsed = self._clock_fn() - start_time
            if elapsed >= self.upload_interval:
                break
            try:
                # Wait without holding the ownership lock. Claim and dequeue in
                # one critical section so shutdown cannot miss a collected item.
                with queue.not_empty:
                    ready = queue.not_empty.wait_for(
                        lambda: bool(queue.queue) or not self.running,
                        timeout=self.upload_interval - elapsed)
                if not ready:
                    break
                with self._inflight_lock:
                    if not self.running:
                        break
                    try:
                        item = queue.get_nowait()
                    except Empty:
                        continue
                    self._owned.append(item)
                try:
                    item_size = len(json.dumps(item, cls=DatetimeSerializer).encode())
                except (TypeError, ValueError, OverflowError):
                    self.log.exception('Cannot serialize queued event')
                    self._discard_last_collected()
                    continue
                if item_size > MAX_MSG_SIZE:
                    self.log.error(
                        'Item exceeds 4mb limit, dropping. (%s)', str(item)
                    )
                    self._discard_last_collected()
                    continue
                items.append(item)
                total_size += item_size
                if total_size >= BATCH_SIZE_LIMIT:
                    self.log.debug('hit batch size limit (size: %d)', total_size)
                    break
            except Empty:
                break
            except Exception as e:
                self.log.exception('Exception: %s', e)

        return items

    def _discard_last_collected(self):
        with self._inflight_lock:
            if self._owned:
                self._owned.pop()
                self.queue.task_done()

    def _inflight_progress(self, batch):
        with self._inflight_lock:
            inflight = self._inflight
        if inflight is not None and inflight.batch is batch:
            return inflight
        return None

    def request(self, batch):
        """Attempt to upload the batch under the shared HTTP retry contract."""
        progress = self._inflight_progress(batch)

        accepted = False

        def received_status(status, error=None):
            nonlocal accepted
            accepted = 200 <= status < 300
            self._received_status(progress, error)

        def send_once(effective_timeout, retry_headers, deadline=None):
            call_kwargs = {
                'gzip': self.gzip,
                'timeout': effective_timeout,
                'batch': batch,
                'proxies': self.proxies,
                'deadline': deadline,
                'clock_fn': self._clock_fn,
            }
            if progress is not None:
                call_kwargs['_on_status'] = received_status
            if retry_headers:
                call_kwargs['retry_headers'] = retry_headers
            try:
                return post(self.write_key, self.host, **call_kwargs)
            except Exception:
                if not accepted:
                    raise
                # A failure draining or closing the accepted response cannot
                # turn the delivery into another HTTP attempt.
                return None

        extra = {}
        if self._jitter_fn is not None:
            extra['jitter_fn'] = self._jitter_fn

        return execute_with_retry(
            send_once,
            config=self.retry_config,
            configured_timeout=self.timeout,
            profile=PROFILE_QUEUED,
            cooldown_registry=self._cooldown_registry,
            scope_key=self._scope_key,
            clock_fn=self._clock_fn,
            sleep_fn=self._sleep,
            cycle_time=self.retry_cycle_time,
            progress=progress,
            abort_check=self._stop_event.is_set,
            **extra,
        )
