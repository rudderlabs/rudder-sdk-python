"""Mock event transport for hook unit and conformance tests."""
from unittest import mock

import pytest

from rudderstack.analytics.retry import SHARED_COOLDOWN_REGISTRY


@pytest.fixture(autouse=True)
def reset_shared_cooldown_registry():
    SHARED_COOLDOWN_REGISTRY.clear()
    yield
    SHARED_COOLDOWN_REGISTRY.clear()


@pytest.fixture
def wire():
    with mock.patch('rudderstack.analytics.request._session.post') as post:
        post.return_value.status_code = 200
        yield post
