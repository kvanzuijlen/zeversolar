from collections.abc import Callable
import threading
from typing import Any
from unittest.mock import Mock

import pytest
from pytest_mock import MockFixture


@pytest.fixture(autouse=True)
def patch_retry(mocker: MockFixture) -> None:
    def no_retries(f: Callable[[], Any], *args: Any, **kw: Any) -> Any:
        return f()
    mocker.patch('retry.api.__retry_internal', no_retries)


@pytest.fixture
def instance(mocker: MockFixture) -> Mock:
    from datetime import timedelta
    from zeversolar import ZeverSolarClient
    return Mock(spec=ZeverSolarClient, **{
        "host": mocker.Mock(spec=str),
        "_serial_number": None,
        "_timeout": mocker.Mock(spec=timedelta),
        "_hardware_version": None,
        "_last_reported_datetime": None,
        "_last_energy_today": None,
        "_ramp_stop": threading.Event(),
        "_ramp_lock": threading.Lock(),
    })
