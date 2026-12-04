from datetime import datetime, timezone
from uuid import uuid4
import logging
import numbers
import atexit
import copy
import json
import time
from threading import Lock, Thread, current_thread

from rudderstack.analytics.utils import guess_timezone, clean
from rudderstack.analytics.consumer import Consumer, MAX_MSG_SIZE
from rudderstack.analytics.request import (
    DatetimeSerializer,
    _sanitize_text,
    post,
)
from rudderstack.analytics.retry import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_CYCLE_TIME,
    PROFILE_QUEUED,
    PROFILE_SYNC_NO_QUEUE,
    RetryAbortedError,
    RetryConfig,
    SHARED_COOLDOWN_REGISTRY,
    execute_with_retry,
)
from rudderstack.analytics.version import VERSION

import queue
from queue import Empty

ID_TYPES = (numbers.Number, str)
CHANNEL = 'server'
BEFORE_ENQUEUE_ON_ERROR = ('send', 'drop')
# How long join() and shutdown() wait for consumer threads after they stop.
# A request still in flight after this margin is reported as dropped.
DEFAULT_JOIN_TIMEOUT = 5.0


class _ErrorNotifier:
    """One FIFO for all worker and shutdown reports from this client."""

    def __init__(self, callback, write_key, log):
        self.callback = callback
        self.write_key = write_key
        self.log = log
        self.reports = queue.Queue()
        self.thread = None
        self.lock = Lock()
        self.closed = False
        self.pending_events = 0

    def submit(self, error, batch):
        with self.lock:
            if self.thread is None:
                self.thread = Thread(target=self._run, name='rudderstack-on-error', daemon=True)
                self.thread.start()
            self.pending_events += len(batch)
            self.reports.put((error, batch))

    def at_capacity(self, delivery_queue):
        # A failed batch enters the report queue before its delivery tasks end.
        with self.lock, delivery_queue.mutex:
            return (delivery_queue.maxsize > 0 and
                    delivery_queue.unfinished_tasks + self.pending_events >= delivery_queue.maxsize)

    def _run(self):
        while True:
            report = self.reports.get()
            try:
                if report is None:
                    return
                # The application may change the batch in its callback.
                count = len(report[1])
                self.callback(*report)
            except Exception as exc:
                self.log.error('error in on_error callback: %s',
                               _sanitize_text(str(exc), self.write_key))
            finally:
                if report is not None:
                    with self.lock:
                        self.pending_events -= count
                self.reports.task_done()
                del report

    def wait(self, deadline):
        if self.thread is current_thread():
            return
        with self.reports.all_tasks_done:
            self.reports.all_tasks_done.wait_for(
                lambda: self.reports.unfinished_tasks == 0,
                max(0, deadline - time.monotonic()))

    def close(self, deadline):
        with self.lock:
            if self.thread is None:
                return
            if not self.closed:
                self.closed = True
                self.reports.put(None)
        self.wait(deadline)
        with self.reports.all_tasks_done:
            pending = max(0, self.reports.unfinished_tasks - 1)
        if pending:
            self.log.warning('%s error reports still pending at shutdown', pending)


class Client(object):
    class DefaultConfig(object):
        write_key = None
        host = None
        on_error = None
        debug = False
        send = True
        sync_mode = False
        max_queue_size = 10000
        gzip = True
        timeout = 15
        max_retries = DEFAULT_MAX_RETRIES
        retry_config = None
        proxies = None
        thread = 1
        upload_interval = 0.5
        upload_size = 100
        before_enqueue = None
        before_enqueue_on_error = 'send'

    """Create a new rudderstack client."""
    log = logging.getLogger('rudderstack')
    def __init__(self,
                 write_key=DefaultConfig.write_key,
                 host=DefaultConfig.host,
                 debug=DefaultConfig.debug,
                 max_queue_size=DefaultConfig.max_queue_size,
                 send=DefaultConfig.send,
                 on_error=DefaultConfig.on_error,
                 gzip=DefaultConfig.gzip,
                 max_retries=DefaultConfig.max_retries,
                 sync_mode=DefaultConfig.sync_mode,
                 timeout=DefaultConfig.timeout,
                 proxies=DefaultConfig.proxies,
                 thread=DefaultConfig.thread,
                 upload_size=DefaultConfig.upload_size,
                 upload_interval=DefaultConfig.upload_interval,
                 before_enqueue=DefaultConfig.before_enqueue,
                 before_enqueue_on_error=DefaultConfig.before_enqueue_on_error,
                 retry_config=DefaultConfig.retry_config):
        """Configure a synchronous dict-to-dict/None hook and its 'send'/'drop' error policy.

        The hook runs once on the calling thread before queueing or sending.
        A dropped event returns (True, None); hook errors never call on_error.
        """
        if not isinstance(write_key, str) or not write_key.strip():
            raise AssertionError('write_key must be a non-empty string')
        if not isinstance(host, str) or not host.strip():
            raise AssertionError(
                'host (data plane URL) must be a non-empty string'
            )
        if before_enqueue is not None and not callable(before_enqueue):
            raise AssertionError('before_enqueue must be callable or None')
        if before_enqueue_on_error not in BEFORE_ENQUEUE_ON_ERROR:
            raise AssertionError(
                'before_enqueue_on_error must be one of {0}, got: {1}'.format(
                    BEFORE_ENQUEUE_ON_ERROR, before_enqueue_on_error))
        if retry_config is not None and not isinstance(retry_config, RetryConfig):
            raise AssertionError('retry_config must be a RetryConfig or None')

        profile = PROFILE_SYNC_NO_QUEUE if sync_mode else PROFILE_QUEUED
        raw_retry_config = (
            retry_config
            if retry_config is not None
            else RetryConfig(max_retries=max_retries)
        )
        self.retry_config = raw_retry_config.validated(profile=profile)

        self.queue = queue.Queue(max_queue_size)
        self.write_key = write_key
        self.on_error = on_error
        self.debug = debug
        self.send = send
        self.sync_mode = sync_mode
        self.host = host.strip()
        self.gzip = gzip
        self.timeout = timeout
        self.proxies = proxies
        self.before_enqueue = before_enqueue
        self.before_enqueue_on_error = before_enqueue_on_error
        self.upload_size = upload_size
        # flush() waits at most one retry cycle.
        self._retry_cycle_time = DEFAULT_RETRY_CYCLE_TIME
        self._join_timeout = DEFAULT_JOIN_TIMEOUT
        self._notifier = (_ErrorNotifier(on_error, write_key, self.log)
                          if on_error and not sync_mode else None)
        self._enqueue_lock = Lock()
        self._join_lock = Lock()
        self._stopped = False

        if debug:
            self.log.setLevel(logging.DEBUG)

        if sync_mode:
            self.consumers = None
            self._cooldown_registry = None
        else:
            self.consumers = []
            self._cooldown_registry = SHARED_COOLDOWN_REGISTRY
            # On program exit, allow the consumer thread to exit cleanly.
            # This prevents exceptions and a messy shutdown when the
            # interpreter is destroyed before the daemon thread finishes
            # execution. However, it is *not* the same as flushing the queue!
            # To guarantee all messages have been delivered, you'll still need
            # to call flush().
            if send:
                atexit.register(self.join)
            for _ in range(thread):
                consumer = Consumer(
                    self.queue, write_key, host=self.host,
                    on_error=self._notifier.submit if self._notifier else None,
                    upload_size=upload_size, upload_interval=upload_interval,
                    gzip=gzip, retries=self.retry_config.max_retries,
                    timeout=timeout, proxies=proxies,
                    retry_config=self.retry_config,
                    cooldown_registry=self._cooldown_registry,
                    retry_cycle_time=self._retry_cycle_time,
                )
                self.consumers.append(consumer)

                # if we've disabled sending, just don't start the consumer
                if send:
                    consumer.start()

    def identify(self, user_id=None, traits=None, context=None, timestamp=None,
                 anonymous_id=None, integrations=None, message_id=None):
        traits = traits or {}
        context = context or {}

        def set_traits():
            context['traits'] = traits

        # putting traits inside context
        if self.before_enqueue is None or isinstance(context, dict):
            set_traits()
        integrations = integrations or {}

        def validate():
            # Replay the context operation skipped before the hook, before ID checks.
            if self.before_enqueue is not None and not isinstance(context, dict):
                set_traits()
            require('user_id or anonymous_id', user_id or anonymous_id, ID_TYPES)
            require('traits', traits, dict)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'anonymousId': anonymous_id,
            'timestamp': timestamp,
            'context': context,
            'type': 'identify',
            'userId': user_id,
            # 'traits': traits, #traits not needed at root level
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)

    def track(self, user_id=None, event=None, properties=None, context=None,
              timestamp=None, anonymous_id=None, integrations=None,
              message_id=None):
        properties = properties or {}
        context = context or {}
        integrations = integrations or {}

        def validate():
            require('user_id or anonymous_id', user_id or anonymous_id, ID_TYPES)
            require('properties', properties, dict)
            require('event', event, str)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'anonymousId': anonymous_id,
            'properties': properties,
            'timestamp': timestamp,
            'context': context,
            'userId': user_id,
            'type': 'track',
            'event': event,
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)

    def alias(self, previous_id=None, user_id=None, context=None,
              timestamp=None, integrations=None, message_id=None):
        context = context or {}
        integrations = integrations or {}

        def validate():
            require('previous_id', previous_id, ID_TYPES)
            require('user_id', user_id, ID_TYPES)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'previousId': previous_id,
            'timestamp': timestamp,
            'context': context,
            'userId': user_id,
            'type': 'alias',
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)

    def group(self, user_id=None, group_id=None, traits=None, context=None,
              timestamp=None, anonymous_id=None, integrations=None,
              message_id=None):
        traits = traits or {}
        context = context or {}
        integrations = integrations or {}

        def validate():
            require('user_id or anonymous_id', user_id or anonymous_id, ID_TYPES)
            require('group_id', group_id, ID_TYPES)
            require('traits', traits, dict)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'anonymousId': anonymous_id,
            'timestamp': timestamp,
            'groupId': group_id,
            'context': context,
            'userId': user_id,
            'traits': traits,
            'type': 'group',
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)

    def page(self, user_id=None, category=None, name=None, properties=None,
             context=None, timestamp=None, anonymous_id=None,
             integrations=None, message_id=None):
        properties = properties or {}
        context = context or {}
        integrations = integrations or {}

        def validate():
            require('user_id or anonymous_id', user_id or anonymous_id, ID_TYPES)
            require('properties', properties, dict)

            if name:
                require('name', name, str)
            if category:
                require('category', category, str)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'anonymousId': anonymous_id,
            'properties': properties,
            'timestamp': timestamp,
            'category': category,
            'context': context,
            'userId': user_id,
            'type': 'page',
            'name': name,
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)

    def screen(self, user_id=None, category=None, name=None, properties=None,
               context=None, timestamp=None, anonymous_id=None,
               integrations=None, message_id=None):
        properties = properties or {}
        context = context or {}
        integrations = integrations or {}

        def validate():
            require('user_id or anonymous_id', user_id or anonymous_id, ID_TYPES)
            require('properties', properties, dict)

            if name:
                require('name', name, str)
            if category:
                require('category', category, str)

        if self.before_enqueue is None:
            validate()

        msg = {
            'integrations': integrations,
            'anonymousId': anonymous_id,
            'properties': properties,
            'timestamp': timestamp,
            'category': category,
            'context': context,
            'userId': user_id,
            'type': 'screen',
            'name': name,
            'messageId': message_id,
        }

        return self._enqueue(msg, validate)
    
    def _enqueue(self, msg, validate=None):
        """Push a new `msg` onto the queue, return `(success, msg)`"""
        timestamp = msg['timestamp']
        if timestamp is None:
            timestamp = datetime.now(timezone.utc)
        message_id = msg.get('messageId')
        if message_id is None:
            message_id = uuid4()

        # default integrations should be "All": True
        if msg['integrations'] == {} :
            msg['integrations'] = {"All" : True}
            
        # Capture common inputs before enrichment changes their types or values.
        common_checks = (
            ('integrations', msg['integrations'], dict),
            ('type', msg['type'], str),
            ('timestamp', timestamp, datetime),
            ('context', msg['context'], dict),
        )

        def validate_original():
            if self.before_enqueue is not None and validate is not None:
                validate()
            for check in common_checks:
                require(*check)

        if self.before_enqueue is None:
            validate_original()

        # add common
        if self.before_enqueue is None or isinstance(timestamp, datetime):
            timestamp = guess_timezone(timestamp)
            msg['timestamp'] = timestamp.isoformat()
        else:
            msg['timestamp'] = timestamp
        msg['messageId'] = stringify_id(message_id)
        if self.before_enqueue is None or isinstance(msg['context'], dict):
            msg['context']['library'] = {
                'name': 'analytics-python',
                'version': VERSION
            }
        msg['userId'] = stringify_id(msg.get('userId', None))
        msg['anonymousId'] = stringify_id(msg.get('anonymousId', None))
        msg['channel'] = CHANNEL
        msg = clean(msg)
        if self.before_enqueue is not None:
            msg = self._run_before_enqueue(msg, validate_original)
            if msg is None:
                return True, None
        self.log.debug('queueing: %s', msg)

        # Check message size.
        msg_size = len(json.dumps(msg, cls=DatetimeSerializer).encode())
        if msg_size > MAX_MSG_SIZE:
            raise RuntimeError(f'Message exceeds {str(int(MAX_MSG_SIZE / 1024))}kb limit. ({str(msg)})')

        # if send is False, return msg as if it was successfully queued
        if not self.send:
            return True, msg

        if self.sync_mode:
            self.log.debug('enqueued with blocking %s.', msg['type'])
            self._send_sync([msg])

            return True, msg

        try:
            with self._enqueue_lock:
                if self._stopped:
                    return False, msg
                if self._notifier and self._notifier.at_capacity(self.queue):
                    raise queue.Full
                self.queue.put(msg, block=False)
            self.log.debug('enqueued %s.', msg['type'])
            return True, msg
        except queue.Full:
            self.log.warning('analytics-python queue is full')
            return False, msg

    def _validate_before_enqueue(self, msg, msg_type=None):
        """Validate enriched hook results using their own event type."""
        msg_type = msg_type or msg.get('type')
        if msg_type not in ('track', 'identify', 'group', 'page', 'screen', 'alias'):
            raise AssertionError('Invalid event type: {0!r}'.format(msg_type))
        if msg_type == 'alias':
            require('previous_id', msg.get('previousId'), ID_TYPES)
            require('user_id', msg.get('userId'), ID_TYPES)
        else:
            require('user_id or anonymous_id', msg.get('userId') or msg.get('anonymousId'), ID_TYPES)
        fields = {
            'track': [('properties', msg.get('properties', {}), dict), ('event', msg.get('event'), str)],
            'group': [('group_id', msg.get('groupId'), ID_TYPES), ('traits', msg.get('traits', {}), dict)],
            'identify': ([('traits', msg.get('context', {}).get('traits', {}), dict)]
                         if msg_type == 'identify' else []),
            'page': [('properties', msg.get('properties', {}), dict)],
            'screen': [('properties', msg.get('properties', {}), dict)],
        }
        for name, value, data_type in fields.get(msg_type, []):
            require(name, value, data_type)
        if msg_type in ('page', 'screen'):
            for field in ('name', 'category'):
                if msg.get(field):
                    require(field, msg[field], str)
        require('integrations', msg.get('integrations', {}), dict)
        require('type', msg.get('type'), str)
        # Enrichment converts timestamps to ISO strings, so result strings are valid.
        require('timestamp', msg.get('timestamp'), (str, datetime))
        require('context', msg.get('context', {}), dict)
        # Serialization errors are validation failures; _enqueue's size check handles oversize
        json.dumps(msg, cls=DatetimeSerializer)

    def _run_before_enqueue(self, msg, validate_original):
        """Run the hook on a deep copy; return its event, the original, or None."""
        try:
            result = self.before_enqueue(copy.deepcopy(msg))
            if result is None:
                self.log.debug('before_enqueue dropped %s event %s.', msg['type'], msg['messageId'])
                return None
            require('before_enqueue result (dict or None)', result, dict)
            self._validate_before_enqueue(result)
            library = {'name': 'analytics-python', 'version': VERSION}
            context = result.setdefault('context', {})
            if result.get('channel') != CHANNEL or context.get('library') != library:
                self.log.warning('before_enqueue changed channel or context.library; they were restored.')
            result['channel'] = CHANNEL
            context['library'] = library
            if not result.get('messageId'):
                result['messageId'] = msg['messageId']
            return result
        except Exception as error:
            drop = self.before_enqueue_on_error == 'drop'
            self.log.error('before_enqueue failed for %s event %s, %s. %s',
                           msg['type'], msg['messageId'],
                           'dropping the event' if drop else 'sending the original event', error)
            if drop:
                return None
            validate_original()
            return msg

    def _send_sync(self, batch, clock_fn=None, sleep_fn=None, jitter_fn=None):
        """Send a batch synchronously under the sync_no_queue retry profile."""
        effective_clock = clock_fn if clock_fn is not None else time.monotonic

        def send_once(effective_timeout, retry_headers, deadline=None):
            call_kwargs = {
                'gzip': self.gzip,
                'timeout': effective_timeout,
                'proxies': self.proxies,
                'batch': batch,
                'deadline': deadline,
                'clock_fn': effective_clock,
            }
            if retry_headers:
                call_kwargs['retry_headers'] = retry_headers
            return post(self.write_key, self.host, **call_kwargs)

        extra = {}
        if clock_fn is not None:
            extra['clock_fn'] = clock_fn
        if sleep_fn is not None:
            extra['sleep_fn'] = sleep_fn
        if jitter_fn is not None:
            extra['jitter_fn'] = jitter_fn

        return execute_with_retry(
            send_once,
            config=self.retry_config,
            configured_timeout=self.timeout,
            profile=PROFILE_SYNC_NO_QUEUE,
            **extra,
        )

    def flush(self):
        """Wait for queued events to be sent, for at most one retry cycle.

        flush() returns when the queue is empty and every batch has a result,
        when all remaining retries are scheduled outside the wait, or after 45s.
        A batch that is still failing keeps retrying in the background inside
        the queued elapsed retry budget. Its latest failure goes to `on_error`
        with `final=False` and `outcome='retrying'`; its end result goes to
        `on_error` once, with `final=True`, if the batch is not delivered.
        """
        queue = self.queue
        size = queue.qsize()
        consumers = list(self.consumers or [])
        if not any(consumer.is_alive() for consumer in consumers):
            # No consumer thread can empty the queue (sync_mode, send=False,
            # or after join()), so do not wait.
            return
        deadline = time.monotonic() + self._retry_cycle_time
        with queue.all_tasks_done:
            while queue.unfinished_tasks:
                deferred = sum(c.waiting_count for c in consumers if c.waiting_until >= deadline)
                if deferred >= queue.unfinished_tasks:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                queue.all_tasks_done.wait(remaining)
            pending = queue.unfinished_tasks
        if pending:
            # A batch that failed and is still retrying gets its non-final
            # report now, if its retry cycle has not already sent it.
            for consumer in consumers:
                consumer.report_retrying()
            self.log.warning(
                'flush returned after one retry cycle; %s items are still '
                'pending delivery in the background.', pending)
        else:
            # Note that this message may not be precise, because of threading.
            self.log.debug('successfully flushed about %s items.', size)

        if self._notifier:
            self._notifier.wait(deadline)

    def join(self):
        """Stop the consumer threads and report undelivered batches.

        Pending background retries stop. Each batch that was not delivered
        goes to `on_error` with a RetryAbortedError that carries its last
        failure. join() waits at most a few seconds for the threads.
        """
        # sync_mode has no consumers (None); shutdown() must not raise there.
        if self.consumers is None:
            return
        consumers = list(self.consumers)
        deadline = time.monotonic() + self._join_timeout
        if not self._join_lock.acquire(timeout=self._join_timeout):
            return
        try:
            self._stop_consumers(consumers, deadline)
        finally:
            self._join_lock.release()

    def _stop_consumers(self, consumers, deadline):
        with self._enqueue_lock:
            self._stopped = True
        for consumer in consumers:
            consumer.pause()
        for consumer in consumers:
            try:
                consumer.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                # consumer thread has not started
                pass
        for consumer in consumers:
            if consumer.is_alive():
                # Still waiting for a response: report the batch as dropped.
                consumer.abandon_inflight()
        self._drop_queued_items()
        if self._notifier:
            self._notifier.close(deadline)

    def _drop_queued_items(self):
        """Report the events left in the queue after the consumers stopped."""
        items = self._drain_queue()
        try:
            size = max(1, int(self.upload_size))
        except (TypeError, ValueError):
            size = 1
        try:
            for start in range(0, len(items), size):
                self._report_dropped(
                    RetryAbortedError('client stopped before the batch was sent'),
                    items[start:start + size],
                )
        finally:
            for _ in items:
                self.queue.task_done()

    def _drain_queue(self):
        items = []
        while True:
            try:
                items.append(self.queue.get_nowait())
            except Empty:
                return items

    def _report_dropped(self, error, batch):
        error.final = True
        self.log.error('error uploading: %s', error)
        if self._notifier:
            self._notifier.submit(error, copy.deepcopy(batch))

    def shutdown(self):
        """Flush for at most one retry cycle, then stop the client.

        Pending background retries stop and each undelivered batch goes to
        `on_error`. The SDK never exits the process or sets an exit code.
        """
        self.flush()
        self.join()


def require(name, field, data_type):
    """Require that the named `field` has the right `data_type`"""
    if not isinstance(field, data_type):
        msg = '{0} must have {1}, got: {2}'.format(name, data_type, field)
        raise AssertionError(msg)


def stringify_id(val):
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return str(val)
