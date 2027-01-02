import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from zeversolar import (
    MINIMUM_LIMIT,
    RAMP_RATE_DOWN,
    RAMP_RATE_UP,
    AsyncZeverSolarClient,
    PowerLimitMode,
    PowerMode,
    StatusEnum,
    Watt,
    ZeverSolarConnectionError,
    ZeverSolarError,
    ZeverSolarHTTPError,
    ZeverSolarHTTPNotFound,
    ZeverSolarInvalidData,
    ZeverSolarPowerLimitNotSupported,
    ZeverSolarTimeout,
    kWh,
)

M10_RESPONSE = (
    "1 1 EAB961888888 ABWDWHTQXXXXXXXX M10 16415-562R+16413-561R "
    "15:57 02/02/2023 0 1 BS15006011999999 1234 5.50 OK Error"
)
M11_RESPONSE = (
    "1 1 EAB961555555 KS4GLDHNXXXXXXXX M11 16B21-663R+16B21-658R "
    "16:47 03/02/2023 Error 1 SX0004016666666 2425 19.70 OK Error"
)
M11_DROP_RESPONSE = (
    "1 1 EAB961555555 KS4GLDHNXXXXXXXX M11 16B21-663R+16B21-658R "
    "16:48 03/02/2023 Error 1 SX0004016666666 1500 18.00 OK Error"
)


def _adv_response(limit_pct: int = 80, mode: int = 1) -> str:
    lines = ["0"] * 15
    lines[11] = str(limit_pct)
    lines[14] = str(mode)
    return "\n".join(lines)


def _mock_response(status: int = 200, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.text = AsyncMock(return_value=text)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _mock_session(
    *,
    get_side_effect: Any = None,
    get_return: Any = None,
    post_side_effect: Any = None,
    post_return: Any = None,
) -> MagicMock:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.close = AsyncMock()
    if get_side_effect is not None:
        session.get = MagicMock(side_effect=get_side_effect)
    elif get_return is not None:
        session.get = MagicMock(return_value=get_return)
    if post_side_effect is not None:
        session.post = MagicMock(side_effect=post_side_effect)
    elif post_return is not None:
        session.post = MagicMock(return_value=post_return)
    return session


async def test_host_normalization_and_invalid_host() -> None:
    assert AsyncZeverSolarClient("192.168.1.50").host == "192.168.1.50"
    assert AsyncZeverSolarClient("http://192.168.1.50/").host == "192.168.1.50"
    with pytest.raises(ValueError):
        AsyncZeverSolarClient("[::1")


async def test_injected_session_not_closed_on_exit() -> None:
    session = _mock_session(get_return=_mock_response(200, M10_RESPONSE))
    async with AsyncZeverSolarClient("192.168.1.50", session=session) as client:
        data = await client.get_data()

    assert data.serial_number == "BS15006011999999"
    assert data.pac == Watt(1234)
    assert data.energy_today == kWh(5.5)
    assert data.status == StatusEnum.OK
    session.close.assert_not_awaited()


async def test_owned_session_created_and_closed() -> None:
    fake_session = _mock_session(get_return=_mock_response(200, M11_RESPONSE))
    with patch("zeversolar.aiohttp.ClientSession", return_value=fake_session):
        async with AsyncZeverSolarClient("192.168.1.50") as client:
            data = await client.get_data()

    assert data.hardware_version == "M11"
    fake_session.close.assert_awaited_once()


async def test_close_without_session_and_cancels_active_ramp() -> None:
    session = _mock_session(
        get_return=_mock_response(200, _adv_response(100, 1)),
        post_return=_mock_response(200, ""),
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)
    client._hardware_version = "M11"

    started = asyncio.Event()

    async def slow_sleep(_delay: float) -> None:
        started.set()
        await asyncio.Event().wait()

    with patch("zeversolar.asyncio.sleep", side_effect=slow_sleep):
        task = client.set_power_limit(50)
        await started.wait()
        await client.close()

    assert task.cancelled()
    session.close.assert_not_awaited()

    # Closing a client with no session and no ramp is a safe no-op
    idle_client = AsyncZeverSolarClient("192.168.1.50")
    await idle_client.close()


async def test_get_data_clamps_same_day_energy_drop() -> None:
    session = _mock_session(
        get_side_effect=[
            _mock_response(200, M11_RESPONSE),
            _mock_response(200, M11_DROP_RESPONSE),
        ]
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    first = await client.get_data()
    second = await client.get_data()

    assert first.energy_today == kWh(19.7)
    assert second.energy_today == kWh(19.7)
    assert second.pac == Watt(1500)


async def test_get_data_retries_on_timeout_and_invalid_data() -> None:
    session = _mock_session(
        get_side_effect=[
            TimeoutError("timeout"),
            _mock_response(200, "invalid"),
            _mock_response(200, M10_RESPONSE),
        ]
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    with patch("zeversolar.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        data = await client.get_data()

    assert data.serial_number == "BS15006011999999"
    assert mock_sleep.await_count == 2


async def test_get_data_raises_after_exhausting_retries() -> None:
    session = _mock_session(get_side_effect=TimeoutError("timeout"))
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    with (
        patch("zeversolar.asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(ZeverSolarTimeout),
    ):
        await client.get_data()

    assert session.get.call_count == 3


@pytest.mark.parametrize(
    ("get_kwargs", "expected_exc"),
    [
        ({"get_return": _mock_response(404, "")}, ZeverSolarHTTPNotFound),
        ({"get_return": _mock_response(500, "")}, ZeverSolarHTTPError),
        ({"get_side_effect": aiohttp.ClientConnectionError("offline")}, ZeverSolarConnectionError),
        ({"get_side_effect": RuntimeError("boom")}, ZeverSolarError),
    ],
)
async def test_get_data_error_mapping(
    get_kwargs: dict[str, Any],
    expected_exc: type[ZeverSolarError],
) -> None:
    session = _mock_session(**get_kwargs)
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    with pytest.raises(expected_exc):
        await client.get_data()


async def test_get_power_limit_success_and_errors() -> None:
    session = _mock_session(get_return=_mock_response(200, _adv_response(75, 1)))
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    result = await client.get_power_limit()
    assert result.limit_pct == 75
    assert result.mode == PowerLimitMode.PERCENTAGE

    session.get = MagicMock(return_value=_mock_response(404, ""))
    with pytest.raises(ZeverSolarPowerLimitNotSupported):
        await client.get_power_limit()

    session.get = MagicMock(return_value=_mock_response(200, "too\nshort"))
    with pytest.raises(ZeverSolarInvalidData):
        await client.get_power_limit()


async def test_set_power_limit_ramp_down_and_up() -> None:
    session = _mock_session(
        get_return=_mock_response(200, _adv_response(80, 1)),
        post_return=_mock_response(200, ""),
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)
    client._hardware_version = "M11"

    steps: list[int] = []
    with patch("zeversolar.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        task = client.set_power_limit(55, on_step=steps.append)
        await task

    assert steps == [70, 60, 55]
    assert all(call.args == (RAMP_RATE_DOWN,) for call in mock_sleep.await_args_list)

    # Ramp up with custom step size and no on_step callback
    session.get = MagicMock(return_value=_mock_response(200, _adv_response(85, 1)))
    with patch("zeversolar.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        task = client.set_power_limit(100, ramp_rate=10)
        await task

    assert mock_sleep.await_args_list[0].args == (RAMP_RATE_UP,)

    # Already at target: no POST calls
    session.post.reset_mock()
    session.get = MagicMock(return_value=_mock_response(200, _adv_response(50, 1)))
    await client.set_power_limit(50)
    session.post.assert_not_called()


async def test_set_power_limit_cancels_previous_ramp() -> None:
    session = _mock_session(
        get_return=_mock_response(200, _adv_response(100, 1)),
        post_return=_mock_response(200, ""),
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)
    client._hardware_version = "M11"

    first_started = asyncio.Event()

    async def pause_once(_delay: float) -> None:
        if not first_started.is_set():
            first_started.set()
            await asyncio.Event().wait()

    with patch("zeversolar.asyncio.sleep", side_effect=pause_once):
        task1 = client.set_power_limit(50)
        await first_started.wait()
        task2 = client.set_power_limit(90)
        await task2

    assert task1.cancelled()


async def test_write_power_limit_connection_error_ignored_and_errors() -> None:
    session = _mock_session(
        get_return=_mock_response(200, M11_RESPONSE),
        post_side_effect=aiohttp.ServerDisconnectedError("closed"),
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)

    # Auto-fetches hardware version (M11 -> pwrlim.cgi) and ignores disconnect
    await client._write_power_limit(60)
    assert session.post.call_args.kwargs["url"] == "http://192.168.1.50/pwrlim.cgi"

    # M10 routes to adv.cgi
    client._hardware_version = "M10"
    session.post = MagicMock(return_value=_mock_response(200, ""))
    await client._write_power_limit(60)
    assert session.post.call_args.kwargs["url"] == "http://192.168.1.50/adv.cgi"


async def test_power_on_off_m10_and_m11() -> None:
    # M10 uses ctrl_power
    session = _mock_session(
        get_return=_mock_response(200, M10_RESPONSE),
        post_return=_mock_response(200, ""),
    )
    client_m10 = AsyncZeverSolarClient("192.168.1.50", session=session)
    assert await client_m10.power_on() == PowerMode.ON
    assert await client_m10.power_off() == PowerMode.OFF

    # M11 uses set_power_limit
    session_m11 = _mock_session(
        get_return=_mock_response(200, M11_RESPONSE),
        post_return=_mock_response(200, ""),
    )
    client_m11 = AsyncZeverSolarClient("192.168.1.50", session=session_m11)
    with patch.object(client_m11, "set_power_limit") as mock_set:
        assert await client_m11.power_on() is None
        mock_set.assert_called_once_with(100)
        assert await client_m11.power_off() is None
        mock_set.assert_called_with(MINIMUM_LIMIT)


async def test_ctrl_power_retries_and_error_mapping() -> None:
    session = _mock_session(
        get_return=_mock_response(200, M10_RESPONSE),
        post_side_effect=[TimeoutError("t1"), TimeoutError("t2"), _mock_response(200, "")],
    )
    client = AsyncZeverSolarClient("192.168.1.50", session=session)
    assert await client.ctrl_power(PowerMode.ON) == PowerMode.ON
    assert session.post.call_count == 3

    # Succeeds immediately on 1st attempt as well
    session.post = MagicMock(return_value=_mock_response(200, ""))
    assert await client.ctrl_power(PowerMode.OFF) == PowerMode.OFF
    assert session.post.call_count == 1

    # Exhaust all 3 timeout attempts
    session.post = MagicMock(side_effect=TimeoutError("t"))
    with pytest.raises(ZeverSolarTimeout):
        await client.ctrl_power(PowerMode.OFF)
    assert session.post.call_count == 3

    # Other POST error mappings
    post_error_cases: list[tuple[dict[str, Any], type[ZeverSolarError]]] = [
        ({"side_effect": aiohttp.ClientConnectionError("offline")}, ZeverSolarConnectionError),
        ({"return_value": _mock_response(404, "")}, ZeverSolarHTTPNotFound),
        ({"return_value": _mock_response(500, "")}, ZeverSolarHTTPError),
        ({"side_effect": RuntimeError("boom")}, ZeverSolarError),
    ]
    for kwargs, exc in post_error_cases:
        session.post = MagicMock(**kwargs)
        with pytest.raises(exc):
            await client.ctrl_power(PowerMode.ON)


async def test_session_recreated_if_closed() -> None:
    closed_session = _mock_session()
    closed_session.closed = True
    fresh_session = _mock_session(get_return=_mock_response(200, M10_RESPONSE))

    with patch("zeversolar.aiohttp.ClientSession", return_value=fresh_session):
        client = AsyncZeverSolarClient("192.168.1.50", session=closed_session)
        data = await client.get_data()
        await client.close()

    assert data.serial_number == "BS15006011999999"
    fresh_session.close.assert_awaited_once()
