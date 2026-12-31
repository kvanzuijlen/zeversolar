from collections.abc import Callable
from datetime import datetime
from typing import Any
import pytest
import requests
from unittest.mock import Mock, call

from pytest_mock import MockFixture

from zeversolar import (
    Watt,
    ZeverSolarConnectionError,
    ZeverSolarError,
    ZeverSolarHTTPError,
    ZeverSolarHTTPNotFound,
    ZeverSolarInvalidData,
    ZeverSolarTimeout,
    kWh,
)


def test_get_data(mocker: MockFixture, instance: Mock) -> None:
    patched_get = mocker.patch("zeversolar.requests.get")
    patched_parser = mocker.patch("zeversolar.ZeverSolarParser")
    from zeversolar import ZeverSolarClient
    fake = mocker.Mock(**{
        "instance": instance,
    })

    result = ZeverSolarClient.get_data(self=fake.instance)

    patched_get.assert_has_calls(calls=[
        call(
            url=f"http://{fake.instance.host}/home.cgi",
            timeout=fake.instance._timeout,
        ),
    ])
    assert result is patched_parser.return_value.parse.return_value
    patched_parser.assert_has_calls(calls=[
        call(zeversolar_response=patched_get.return_value.text),
        call().parse(),
    ])


def test_get_data_caches_hardware_version(mocker: MockFixture, instance: Mock) -> None:
    """get_data() populates _hardware_version so set_power_limit can detect hardware."""
    mocker.patch("zeversolar.requests.get")
    patched_parser = mocker.patch("zeversolar.ZeverSolarParser")
    from zeversolar import ZeverSolarClient
    fake = mocker.Mock(instance=instance)

    ZeverSolarClient.get_data(self=fake.instance)

    assert fake.instance._hardware_version is patched_parser.return_value.parse.return_value.hardware_version


@pytest.mark.parametrize(
    argnames="requests_side_effect,response_status,expected_exception",
    argvalues=(
        (
            Exception,
            None,
            ZeverSolarError,
        ),
        (
            requests.exceptions.Timeout,
            None,
            ZeverSolarTimeout,
        ),
        (
            requests.exceptions.ConnectionError,
            None,
            ZeverSolarConnectionError,
        ),
        (
            requests.exceptions.HTTPError,
            404,
            ZeverSolarHTTPNotFound,
        ),
        (
            requests.exceptions.HTTPError,
            500,
            ZeverSolarHTTPError,
        ),
    ))
def test_get_data_exception(
        mocker: MockFixture,
        requests_side_effect: type[Exception],
        response_status: int | None,
        expected_exception: type[Exception],
        instance: Mock,
) -> None:
    patched_get = mocker.patch("zeversolar.requests.get")
    patched_parser = mocker.patch("zeversolar.ZeverSolarParser")
    if response_status is None:
        patched_get.side_effect = [requests_side_effect]
    else:
        patched_get.return_value.raise_for_status.side_effect = [requests_side_effect]
        patched_get.return_value.status_code = response_status

    from zeversolar import ZeverSolarClient
    fake = mocker.Mock(**{
        "instance": instance,
    })

    with pytest.raises(expected_exception=expected_exception):
        ZeverSolarClient.get_data(self=fake.instance)

    patched_get.assert_has_calls(calls=[
        call(
            url=f"http://{fake.instance.host}/home.cgi",
            timeout=fake.instance._timeout,
        ),
    ])
    patched_parser.assert_not_called()


def test_get_data_clamps_same_day_energy_drop_and_keeps_live_power(
    mocker: MockFixture,
    instance: Mock,
) -> None:
    """Clamp a same-day drop in energy_today to the last accepted value while keeping live pac."""
    mocker.patch("zeversolar.requests.get")
    patched_parser = mocker.patch("zeversolar.ZeverSolarParser")
    patched_parser.return_value.parse.return_value.reported_datetime = datetime(2023, 2, 2, 14, 1)
    patched_parser.return_value.parse.return_value.energy_today = kWh(0.0)
    patched_parser.return_value.parse.return_value.pac = Watt(1500)
    from zeversolar import ZeverSolarClient
    fake = mocker.Mock(instance=instance)
    fake.instance._last_reported_datetime = datetime(2023, 2, 2, 14, 0)
    fake.instance._last_energy_today = kWh(12.5)

    result = ZeverSolarClient.get_data(self=fake.instance)

    assert result is patched_parser.return_value.parse.return_value
    assert result.energy_today == kWh(12.5)
    assert result.pac == Watt(1500)
    assert fake.instance._last_energy_today == kWh(12.5)
    assert fake.instance._last_reported_datetime == datetime(2023, 2, 2, 14, 1)


@pytest.mark.parametrize(
    argnames="new_datetime",
    argvalues=(
        datetime(2023, 2, 3, 7, 0),   # next calendar day reset
        datetime(2023, 2, 2, 7, 0),   # time moved backwards (e.g. stuck date overnight)
    ),
)
def test_get_data_allows_legitimate_energy_reset(
    mocker: MockFixture,
    instance: Mock,
    new_datetime: datetime,
) -> None:
    """Allow energy_today to reset on a new day or when inverter clock wraps overnight."""
    mocker.patch("zeversolar.requests.get")
    patched_parser = mocker.patch("zeversolar.ZeverSolarParser")
    patched_parser.return_value.parse.return_value.reported_datetime = new_datetime
    patched_parser.return_value.parse.return_value.energy_today = kWh(0.0)
    from zeversolar import ZeverSolarClient
    fake = mocker.Mock(instance=instance)
    fake.instance._last_reported_datetime = datetime(2023, 2, 2, 18, 0)
    fake.instance._last_energy_today = kWh(12.5)

    result = ZeverSolarClient.get_data(self=fake.instance)

    assert result is patched_parser.return_value.parse.return_value
    assert fake.instance._last_energy_today == kWh(0.0)
    assert fake.instance._last_reported_datetime == new_datetime


def test_get_data_retry_uses_delay(mocker: MockFixture, instance: Mock) -> None:
    """get_data retry decorator waits between attempts instead of retrying immediately."""
    mocker.patch("zeversolar.requests.get")
    mocker.patch("zeversolar.ZeverSolarParser")
    recorded_args: dict[str, Any] = {}

    def capture_retry(
        f: Callable[[], Any],
        exceptions: tuple[type[Exception], ...],
        tries: int,
        delay: int,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        recorded_args["exceptions"] = exceptions
        recorded_args["tries"] = tries
        recorded_args["delay"] = delay
        return f()

    mocker.patch("retry.api.__retry_internal", capture_retry)
    from zeversolar import ZeverSolarClient

    ZeverSolarClient.get_data(self=instance)

    assert recorded_args["exceptions"] == (ZeverSolarTimeout, ZeverSolarInvalidData)
    assert recorded_args["tries"] == 3
    assert recorded_args["delay"] == 1

