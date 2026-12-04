import json
import logging
from queue import Empty
from threading import Event, Lock, RLock, Thread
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
        on_cycle_end=None,
    ):
        """Create a consumer thread.

        When a batch's first retry cycle (`retry_cycle_time` seconds) ends
        before the batch is delivered or fails, the consumer reports the
        latest failure to `on_error` as non-final and then calls
        `on_cycle_end`. The batch keeps retrying inside the elapsed budget.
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
        self._on_cycle_end = on_cycle_end
        # Guards the in-flight send, which shutdown can claim and report.
        self._inflight_lock = Lock()
        self._inflight = None
        # Serializes on_error calls for this consumer, so a non-final report
        # from flush() never arrives after the batch's final report.
        self._report_lock = RLock()

    def run(self):
        """Runs the consumer."""
        self.log.debug('consumer is running...')
        while self.running:
            self.upload()

        self.log.debug('consumer exited.')

    def pause(self):
        """Pause the consumer."""
        self.running = False
        self._stop_event.set()

    def _sleep(self, delay):
        if delay <= 0:
            if not self.running:
                raise RetryAbortedError('consumer stopped')
            return
        if self._stop_event.wait(timeout=delay) or not self.running:
            raise RetryAbortedError('consumer stopped')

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

        try:
            return self._upload_batch(batch)
        finally:
            for _ in batch:
                self.queue.task_done()

    def _upload_batch(self, batch):
        """Upload a batch, splitting on HTTP 413 when multiple items are present."""
        progress = RetryProgress(batch=batch, on_cycle_end=self._cycle_ended)
        with self._inflight_lock:
            self._inflight = {'progress': progress, 'claimed': False}
        try:
            self.request(batch)
        except Exception as e:
            if self._finish_inflight():
                # Shutdown already reported this batch as dropped.
                return False
            if isinstance(e, APIError) and e.status == 413 and len(batch) > 1:
                self.log.warning(
                    'batch rejected with 413; splitting %d items', len(batch)
                )
                return self._split_and_upload(batch)
            self.log.error('error uploading: %s', e)
            self._notify_on_error(e, batch)
            return False
        if self._finish_inflight():
            self.log.warning(
                'batch of %d items was delivered after shutdown reported it '
                'as dropped', len(batch)
            )
        return True

    def _cycle_ended(self):
        """Report the pending failure, then let flush() return."""
        self.report_retrying()
        if self._on_cycle_end is not None:
            self._on_cycle_end()

    def report_retrying(self, blocking=True):
        """Report the in-flight batch's latest failure as non-final, once.

        Nothing is reported when the batch has no failed attempt yet, already
        had its non-final report, or was claimed by shutdown. The batch keeps
        retrying. flush() calls this with blocking=False and skips the report
        while this consumer is reporting another result.
        """
        if not self._report_lock.acquire(blocking=blocking):
            return False
        try:
            with self._inflight_lock:
                inflight = self._inflight
                if inflight is None or inflight['claimed']:
                    return False
                progress = inflight['progress']
                if progress.last_error is None or progress.retrying_reported:
                    return False
                progress.retrying_reported = True
            error = progress.last_error
            _mark(error, final=False, outcome='retrying',
                  reason=progress.reason, attempts=progress.attempts)
            self.log.warning(
                'batch of %d items is still retrying after %d attempts: %s',
                len(progress.batch), progress.attempts, error)
            self._call_on_error(error, progress.batch)
            return True
        finally:
            self._report_lock.release()

    def _finish_inflight(self):
        """Clear the in-flight send; return True if shutdown claimed it."""
        with self._inflight_lock:
            inflight = self._inflight
            self._inflight = None
        return inflight is not None and inflight['claimed']

    def abandon_inflight(self):
        """Report the in-flight batch as dropped, once, with its last failure.

        Shutdown calls this when the consumer did not stop in time, for
        example while a request is still waiting for the server. The
        consumer does not report that batch again.
        """
        with self._inflight_lock:
            inflight = self._inflight
            if inflight is None or inflight['claimed']:
                return False
            inflight['claimed'] = True
        progress = inflight['progress']
        error = progress.aborted_error(self._clock_fn())
        self.log.error('error uploading: %s', error)
        # No report lock: join() must not wait for a callback on this thread.
        # The claim already makes this the batch's only final report.
        _mark(error, final=True)
        self._call_on_error(error, progress.batch)
        return True

    def _split_and_upload(self, batch):
        if not self.running:
            abort_error = RetryAbortedError('consumer stopped')
            self.log.error('error uploading: %s', abort_error)
            self._notify_on_error(abort_error, batch)
            return False
        mid = len(batch) // 2
        left = batch[:mid]
        right = batch[mid:]
        left_ok = self._upload_batch(left)
        if not self.running:
            abort_error = RetryAbortedError('consumer stopped')
            self.log.error('error uploading: %s', abort_error)
            self._notify_on_error(abort_error, right)
            return False
        right_ok = self._upload_batch(right)
        return left_ok and right_ok

    def _notify_on_error(self, error, batch):
        """Report the batch's final failure to on_error."""
        _mark(error, final=True)
        with self._report_lock:
            self._call_on_error(error, batch)

    def _call_on_error(self, error, batch):
        if not self.on_error:
            return
        # A raising callback must not kill the thread, or flush() hangs.
        try:
            self.on_error(error, batch)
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

        while len(items) < self.upload_size:
            elapsed = self._clock_fn() - start_time
            if elapsed >= self.upload_interval:
                break
            try:
                item = queue.get(block=True, timeout=self.upload_interval - elapsed)
                item_size = len(
                    json.dumps(item, cls=DatetimeSerializer).encode()
                )
                if item_size > MAX_MSG_SIZE:
                    self.log.error(
                        'Item exceeds 4mb limit, dropping. (%s)', str(item)
                    )
                    queue.task_done()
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

    def _inflight_progress(self, batch):
        with self._inflight_lock:
            inflight = self._inflight
        if inflight is not None and inflight['progress'].batch is batch:
            return inflight['progress']
        return None

    def request(self, batch):
        """Attempt to upload the batch under the shared HTTP retry contract."""
        progress = self._inflight_progress(batch)

        def send_once(effective_timeout, retry_headers, deadline=None):
            call_kwargs = {
                'gzip': self.gzip,
                'timeout': effective_timeout,
                'batch': batch,
                'proxies': self.proxies,
                'deadline': deadline,
                'clock_fn': self._clock_fn,
            }
            if retry_headers:
                call_kwargs['retry_headers'] = retry_headers
            return post(self.write_key, self.host, **call_kwargs)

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
            **extra,
        )
