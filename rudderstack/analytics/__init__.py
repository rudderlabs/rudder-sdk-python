import sys
import types
from rudderstack.analytics.version import VERSION
from rudderstack.analytics.client import Client
from rudderstack.analytics.request import (
    APIError,
    RetryExhaustedError,
    RetryableLaterError,
)
from rudderstack.analytics.retry import RetryAbortedError, RetryConfig

__version__ = VERSION

__all__ = [
    'APIError',
    'Client',
    'RetryAbortedError',
    'RetryConfig',
    'RetryExhaustedError',
    'RetryableLaterError',
    'alias',
    'flush',
    'group',
    'identify',
    'join',
    'page',
    'screen',
    'shutdown',
    'track',
]

"""Settings."""
write_key = Client.DefaultConfig.write_key
dataPlaneUrl = Client.DefaultConfig.host
on_error = Client.DefaultConfig.on_error
debug = Client.DefaultConfig.debug
send = Client.DefaultConfig.send
sync_mode = Client.DefaultConfig.sync_mode
max_queue_size = Client.DefaultConfig.max_queue_size
gzip = Client.DefaultConfig.gzip
timeout = Client.DefaultConfig.timeout
upload_interval = Client.DefaultConfig.upload_interval
upload_size = Client.DefaultConfig.upload_size
proxies = Client.DefaultConfig.proxies
thread = Client.DefaultConfig.thread
max_retries = Client.DefaultConfig.max_retries
retry_config = Client.DefaultConfig.retry_config
before_enqueue = Client.DefaultConfig.before_enqueue
before_enqueue_on_error = Client.DefaultConfig.before_enqueue_on_error

default_client = None


def track(*args, **kwargs):
    """Send a track call."""
    return _proxy('track', *args, **kwargs)


def identify(*args, **kwargs):
    """Send a identify call."""
    return _proxy('identify', *args, **kwargs)


def group(*args, **kwargs):
    """Send a group call."""
    return _proxy('group', *args, **kwargs)


def alias(*args, **kwargs):
    """Send a alias call."""
    return _proxy('alias', *args, **kwargs)


def page(*args, **kwargs):
    """Send a page call."""
    return _proxy('page', *args, **kwargs)


def screen(*args, **kwargs):
    """Send a screen call."""
    return _proxy('screen', *args, **kwargs)


def flush():
    """Wait for queued events to be sent, for at most one retry cycle (45s)."""
    _proxy('flush')


def join():
    """Stop the consumer threads and report undelivered batches to on_error."""
    _proxy('join')


def shutdown():
    """Flush for at most one retry cycle, then stop the client."""
    _proxy('shutdown')


def _proxy(method, *args, **kwargs):
    """Create an analytics client if one doesn't exist and send to it."""
    global default_client
    if not default_client:
        default_client = Client(write_key, host=dataPlaneUrl, debug=debug,
                                max_queue_size=max_queue_size,
                                send=send, on_error=on_error,
                                gzip=gzip, max_retries=max_retries,
                                sync_mode=sync_mode, timeout=timeout,
                                proxies=proxies, thread=thread,
                                upload_size=upload_size,
                                upload_interval=upload_interval,
                                before_enqueue=before_enqueue,
                                before_enqueue_on_error=before_enqueue_on_error,
                                retry_config=retry_config)

    fn = getattr(default_client, method)
    return fn(*args, **kwargs)


class _AnalyticsModule(types.ModuleType):
    def __getattr__(self, name):
        if name == 'host':
            raise AttributeError(
                "module 'rudderstack.analytics' has no attribute 'host'; "
                "use 'dataPlaneUrl' instead"
            )
        raise AttributeError(
            f"module {self.__name__!r} has no attribute {name!r}"
        )

    def __setattr__(self, name, value):
        if name == 'host':
            raise AttributeError(
                "module 'rudderstack.analytics' has no attribute 'host'; "
                "use 'dataPlaneUrl' instead"
            )
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _AnalyticsModule
