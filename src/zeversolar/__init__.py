import asyncio
import contextlib
import dataclasses
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from enum import IntEnum, StrEnum
from types import TracebackType
from typing import Final, NewType, Self

import aiohttp
import requests
import retry

from zeversolar.exceptions import (
    ZeverSolarConnectionError,
    ZeverSolarError,
    ZeverSolarHTTPError,
    ZeverSolarHTTPNotFound,
    ZeverSolarInvalidData,
    ZeverSolarPowerLimitNotSupported,
    ZeverSolarTimeout,
)

__all__ = [
    "MINIMUM_LIMIT",
    "RAMP_RATE_DOWN",
    "RAMP_RATE_UP",
    "RAMP_STEP",
    "AsyncZeverSolarClient",
    "PowerLimitMode",
    "PowerMode",
    "StatusEnum",
    "Values",
    "Watt",
    "ZeverSolarClient",
    "ZeverSolarConnectionError",
    "ZeverSolarData",
    "ZeverSolarError",
    "ZeverSolarHTTPError",
    "ZeverSolarHTTPNotFound",
    "ZeverSolarInvalidData",
    "ZeverSolarParser",
    "ZeverSolarPowerLimitData",
    "ZeverSolarPowerLimitNotSupported",
    "ZeverSolarTimeout",
    "kWh",
]

kWh = NewType("kWh", float)  # pragma: no mutate
Watt = NewType("Watt", int)  # pragma: no mutate

MINIMUM_LIMIT: Final = 5    # % — inverter won't accept lower
RAMP_STEP: Final = 10       # % per ramp step
RAMP_RATE_UP: Final = 10    # seconds between steps when increasing output
RAMP_RATE_DOWN: Final = 20  # seconds between steps when decreasing output


class PowerMode(IntEnum):
    ON = 0
    OFF = 1


class PowerLimitMode(IntEnum):
    PERCENTAGE = 1  # % of inverter AC capacity
    WATT = 2        # W based on energy meter
    DRM7 = 3        # AS DRM7 Q command
    DRM_LOAD = 4    # AS DRMs Safety load speed


class Values(IntEnum):
    WIFI_ENABLED = 0           # bool (0|1)
    # ? = 1                    # int
    SERIAL_OR_REGISTRY_ID = 2  # string
    REGISTRY_KEY = 3           # string
    HARDWARE_VERSION = 4       # string
    SOFTWARE_VERSION = 5       # string
    REPORTED_TIME = 6          # HH:MM
    REPORTED_DATE = 7          # DD/MM/YYYY
    COMMUNICATION_STATUS = 8   # int|OK|error
    NUM_INVERTERS = 9          # int (0-4)
    INVERTERS = 10             # start of inverter data


class StatusEnum(StrEnum):
    OK = "OK"
    ERROR = "ERROR"


@dataclasses.dataclass(slots=True)
class ZeverSolarData:
    wifi_enabled: bool
    serial_or_registry_id: str
    registry_key: str
    hardware_version: str
    software_version: str
    reported_datetime: datetime
    communication_status: StatusEnum
    num_inverters: int
    serial_number: str
    pac: Watt
    energy_today: kWh
    status: StatusEnum
    meter_status: StatusEnum


@dataclasses.dataclass(slots=True)
class ZeverSolarPowerLimitData:
    mode: PowerLimitMode
    limit_pct: int


class ZeverSolarParser:
    def __init__(self, zeversolar_response: str):
        self.zeversolar_response = zeversolar_response

    def parse(self) -> ZeverSolarData:
        response_parts = self.zeversolar_response.split()

        if len(response_parts) <= Values.NUM_INVERTERS.value:
            raise ZeverSolarInvalidData()

        wifi_enabled = response_parts[Values.WIFI_ENABLED] == "1"
        serial_or_registry_id = response_parts[Values.SERIAL_OR_REGISTRY_ID]
        registry_key = response_parts[Values.REGISTRY_KEY]
        hardware_version = response_parts[Values.HARDWARE_VERSION]
        software_version = response_parts[Values.SOFTWARE_VERSION]

        reported_time = response_parts[Values.REPORTED_TIME]
        reported_date = response_parts[Values.REPORTED_DATE]
        try:
            reported_datetime = datetime.strptime(f"{reported_date} {reported_time}", "%d/%m/%Y %H:%M")
        except ValueError as exception:
            raise ZeverSolarInvalidData() from exception

        communication_status_value = response_parts[Values.COMMUNICATION_STATUS]
        try:
            communication_status = StatusEnum(communication_status_value.upper())
        except ValueError as exception:
            if not communication_status_value.isnumeric():
                raise ZeverSolarInvalidData from exception
            communication_status = StatusEnum.OK if communication_status_value == "0" else StatusEnum.ERROR

        try:
            num_inverters = int(response_parts[Values.NUM_INVERTERS])
        except ValueError as exception:
            raise ZeverSolarInvalidData() from exception

        if num_inverters < 1:
            raise ZeverSolarInvalidData()

        index = Values.INVERTERS.value
        if index >= len(response_parts):
            raise ZeverSolarInvalidData()

        serial_number = response_parts[index]
        index += 1

        # Skip optional inverter model/version token(s) before pac (e.g. "V610-01037-04" or "ZL 3000S")
        while index < len(response_parts):
            try:
                pac = Watt(int(response_parts[index]))
                break
            except ValueError:
                index += 1
        else:
            raise ZeverSolarInvalidData()
        index += 1

        if index + 2 >= len(response_parts):
            raise ZeverSolarInvalidData()

        try:
            energy_today = kWh(self._fix_leading_zero(response_parts[index]))
        except ValueError as exception:
            raise ZeverSolarInvalidData() from exception
        index += 1

        try:
            status = StatusEnum(response_parts[index].upper())
        except ValueError as exception:
            raise ZeverSolarInvalidData() from exception
        index += 1

        try:
            meter_status = StatusEnum(response_parts[index].upper())
        except ValueError as exception:
            raise ZeverSolarInvalidData() from exception

        return ZeverSolarData(
            wifi_enabled=wifi_enabled,
            serial_or_registry_id=serial_or_registry_id,
            registry_key=registry_key,
            hardware_version=hardware_version,
            software_version=software_version,
            reported_datetime=reported_datetime,
            communication_status=communication_status,
            num_inverters=num_inverters,
            serial_number=serial_number,
            pac=pac,
            energy_today=energy_today,
            status=status,
            meter_status=meter_status,
        )

    @staticmethod
    def _fix_leading_zero(string_value: str) -> float:
        split_values = string_value.split(".")
        if len(split_values) == 2 and len(decimals := split_values[1]) == 1:
            string_value = f"{split_values[0]}.0{decimals}"
        return float(string_value)


def _parse_host(host: str) -> str:
    if "http" not in host:
        # noinspection HttpUrlsUsage
        host = f"http://{host}"  # NOSONAR — local inverter CGI only supports plain HTTP
    return urllib.parse.urlparse(url=host).netloc.strip("/")


def _parse_power_limit(response_text: str) -> ZeverSolarPowerLimitData:
    # adv.cgi returns one field per line (0-indexed):
    #   line 11 = ac_value1 — current power limit %
    #   line 12 = ac_value2
    #   line 13 = ac_value3
    #   line 14 = ac_mode   — active limit mode
    lines = response_text.splitlines()
    if len(lines) < 15:
        raise ZeverSolarInvalidData()

    try:
        limit_pct = int(float(lines[11].strip()))
        mode = PowerLimitMode(int(lines[14].strip()))
    except (ValueError, KeyError) as exception:
        raise ZeverSolarInvalidData() from exception

    return ZeverSolarPowerLimitData(mode=mode, limit_pct=limit_pct)


def _build_power_limit_payload(limit_pct: int) -> dict[str, str]:
    return {
        "enlim": "on",
        "ac_sys": "0",
        "ac_mode": "1",
        "ac_value1": str(limit_pct),
        "ac_value2": "0",
        "em_ml": "0",
        "ac_value3": "60",
        "drm_sp": "16.67",
    }


def _process_data(client: _BaseZeverSolarClient, response_text: str) -> ZeverSolarData:
    data = ZeverSolarParser(zeversolar_response=response_text).parse()
    if (
        client._last_reported_datetime is not None
        and client._last_energy_today is not None
        and data.reported_datetime >= client._last_reported_datetime
        and data.reported_datetime.date() == client._last_reported_datetime.date()
        and data.energy_today < client._last_energy_today
    ):
        data.energy_today = client._last_energy_today
    else:
        client._last_energy_today = data.energy_today

    client._last_reported_datetime = data.reported_datetime
    client._hardware_version = data.hardware_version
    return data


class _BaseZeverSolarClient:
    def __init__(self, host: str, timeout: float = timedelta(seconds=10).total_seconds()) -> None:
        self.host: str = _parse_host(host)
        self._timeout: float = timeout
        self._serial_number: str | None = None
        self._hardware_version: str | None = None
        self._last_reported_datetime: datetime | None = None
        self._last_energy_today: kWh | None = None


class ZeverSolarClient(_BaseZeverSolarClient):
    def __init__(self, host: str):
        super().__init__(host=host)
        self._ramp_stop: threading.Event = threading.Event()
        self._ramp_lock: threading.Lock = threading.Lock()

    @retry.retry(exceptions=(ZeverSolarTimeout, ZeverSolarInvalidData), tries=3, delay=1)  # pragma: no mutate
    def get_data(self) -> ZeverSolarData:
        try:
            response = requests.get(url=f"http://{self.host}/home.cgi", timeout=self._timeout)  # NOSONAR
        except requests.exceptions.Timeout as exception:
            raise ZeverSolarTimeout() from exception
        except requests.exceptions.ConnectionError as exception:
            raise ZeverSolarConnectionError() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as exception:
            if response.status_code == 404:
                raise ZeverSolarHTTPNotFound() from exception
            raise ZeverSolarHTTPError() from exception

        return _process_data(self, response.text)

    def get_power_limit(self) -> ZeverSolarPowerLimitData:
        """Read current power limit from adv.cgi. Works on M10 and M11."""
        try:
            response = requests.get(url=f"http://{self.host}/adv.cgi", timeout=self._timeout)  # NOSONAR
        except requests.exceptions.Timeout as exception:
            raise ZeverSolarTimeout() from exception
        except requests.exceptions.ConnectionError as exception:
            raise ZeverSolarConnectionError() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as exception:
            if response.status_code == 404:
                raise ZeverSolarPowerLimitNotSupported() from exception
            raise ZeverSolarHTTPError() from exception

        return _parse_power_limit(response.text)

    def set_power_limit(
        self,
        limit_pct: int,
        ramp_rate: int | None = None,
        on_step: Callable[[int], None] | None = None,
    ) -> None:
        """Start ramping output to target percentage. Returns immediately.

        Cancels any ramp already in progress and starts a fresh daemon thread.
        The ramp runs in the background; on_step is called from that thread
        after each write (must be thread-safe in HA context).

        ramp_rate controls step size in %:
          - None (default): RAMP_STEP (10%) steps
          - 100: single write, jumps directly to target
          - 5: finer 5% steps for a more gradual transition

        Sleep between steps is fixed by direction: RAMP_RATE_UP when
        increasing, RAMP_RATE_DOWN when decreasing.
        """
        # Lock ensures stop+create+start is atomic — prevents two concurrent
        # calls from each reading the same _ramp_stop before it is replaced.
        with self._ramp_lock:
            self._ramp_stop.set()
            self._ramp_stop = threading.Event()

            thread = threading.Thread(
                target=self._do_ramp,
                args=(limit_pct, ramp_rate, on_step, self._ramp_stop),
                daemon=True,
            )
            thread.start()

    def _do_ramp(
        self,
        limit_pct: int,
        ramp_rate: int | None,
        on_step: Callable[[int], None] | None,
        stop: threading.Event,
    ) -> None:
        """Ramp loop running in a daemon thread. Blocking writes are intentional."""
        limit_pct = max(MINIMUM_LIMIT, min(100, limit_pct))

        current = self.get_power_limit().limit_pct
        if current == limit_pct:
            return

        ramping_down = limit_pct < current
        step_size = ramp_rate if ramp_rate is not None else RAMP_STEP
        sleep_interval = RAMP_RATE_DOWN if ramping_down else RAMP_RATE_UP
        direction = -step_size if ramping_down else step_size

        next_val = current
        while next_val != limit_pct and not stop.is_set():
            next_val += direction
            if (direction < 0 and next_val < limit_pct) or (direction > 0 and next_val > limit_pct):
                next_val = limit_pct
            next_val = max(MINIMUM_LIMIT, min(100, next_val))

            self._write_power_limit(next_val)

            if on_step is not None:
                on_step(next_val)

            if next_val != limit_pct:
                # Use Event.wait() so the sleep is interruptible when stop is set.
                stop.wait(timeout=sleep_interval)

    def _write_power_limit(self, limit_pct: int) -> None:
        """POST a single power limit step to the inverter.

        M11 uses pwrlim.cgi; M10 uses adv.cgi. Hardware version is populated
        after the first get_data() call.
        """
        endpoint = "adv.cgi" if self._is_m10() else "pwrlim.cgi"
        data = _build_power_limit_payload(limit_pct)
        try:
            response = requests.post(
                url=f"http://{self.host}/{endpoint}",  # NOSONAR
                data=data,
                timeout=self._timeout,
            )
        except requests.exceptions.ConnectionError:
            # Inverter closes the TCP connection after processing the POST
            # without sending an HTTP response — treat as success.
            return
        except requests.exceptions.Timeout as exception:
            raise ZeverSolarTimeout() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as exception:
            if response.status_code == 404:
                raise ZeverSolarHTTPNotFound() from exception
            raise ZeverSolarHTTPError() from exception

    def _is_m10(self) -> bool:
        if self._hardware_version is None:
            self.get_data()
        return self._hardware_version is not None and self._hardware_version.startswith("M10")

    def power_on(self) -> PowerMode | None:
        """Restore full output.

        M10: hard on via inv_ctrl.cgi (existing behaviour).
        M11: ramp to 100% via pwrlim.cgi.
        Returns PowerMode.ON on M10, None on M11.
        """
        if self._is_m10():
            return self.ctrl_power(mode=PowerMode.ON)
        self.set_power_limit(100)
        return None

    def power_off(self) -> PowerMode | None:
        """Reduce output to minimum.

        M10: hard off via inv_ctrl.cgi (existing behaviour).
        M11: ramp to MINIMUM_LIMIT% via pwrlim.cgi.
        Returns PowerMode.OFF on M10, None on M11.
        """
        if self._is_m10():
            return self.ctrl_power(mode=PowerMode.OFF)
        self.set_power_limit(MINIMUM_LIMIT)
        return None

    @retry.retry(exceptions=ZeverSolarTimeout, tries=3)  # pragma: no mutate
    def ctrl_power(self, mode: PowerMode) -> PowerMode:
        if self._serial_number is None:
            self._serial_number = self.get_data().serial_number

        try:
            response = requests.post(
                url=f"http://{self.host}/inv_ctrl.cgi",  # NOSONAR
                data={"sn": self._serial_number, "mode": mode.value},
                timeout=self._timeout,
            )
        except requests.exceptions.Timeout as exception:
            raise ZeverSolarTimeout() from exception
        except requests.exceptions.ConnectionError as exception:
            raise ZeverSolarConnectionError() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as exception:
            if response.status_code == 404:
                raise ZeverSolarHTTPNotFound() from exception
            raise ZeverSolarHTTPError() from exception

        return mode


class AsyncZeverSolarClient(_BaseZeverSolarClient):
    """Async aiohttp client for the local ZeverSolar CGI interface."""

    def __init__(
        self,
        host: str,
        session: aiohttp.ClientSession | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        super().__init__(host=host, timeout=timeout)
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None
        self._client_timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=timeout)
        self._ramp_task: asyncio.Task[None] | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """Cancel any active ramp task and close the session if owned by this client."""
        if self._ramp_task is not None and not self._ramp_task.done():
            self._ramp_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ramp_task
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _get(
        self,
        endpoint: str,
        *,
        not_found_exc: type[ZeverSolarError] = ZeverSolarHTTPNotFound,
    ) -> str:
        session = self._get_session()
        try:
            async with session.get(
                url=f"http://{self.host}/{endpoint}",  # NOSONAR — local inverter CGI only supports plain HTTP
                timeout=self._client_timeout,
            ) as response:
                if response.status == 404:
                    raise not_found_exc()
                if response.status >= 400:
                    raise ZeverSolarHTTPError()
                return await response.text()
        except ZeverSolarError:
            raise
        except TimeoutError as exception:
            raise ZeverSolarTimeout() from exception
        except aiohttp.ClientConnectionError as exception:
            raise ZeverSolarConnectionError() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

    async def _post(
        self,
        endpoint: str,
        data: Mapping[str, str | int],
        *,
        ignore_connection_error: bool = False,
    ) -> None:
        session = self._get_session()
        try:
            async with session.post(
                url=f"http://{self.host}/{endpoint}",  # NOSONAR — local inverter CGI only supports plain HTTP
                data=data,
                timeout=self._client_timeout,
            ) as response:
                if response.status == 404:
                    raise ZeverSolarHTTPNotFound()
                if response.status >= 400:
                    raise ZeverSolarHTTPError()
        except ZeverSolarError:
            raise
        except TimeoutError as exception:
            raise ZeverSolarTimeout() from exception
        except aiohttp.ClientConnectionError as exception:
            if ignore_connection_error:
                # Inverter closes the TCP connection after processing the POST
                # without sending an HTTP response — treat as success.
                return
            raise ZeverSolarConnectionError() from exception
        except Exception as exception:
            raise ZeverSolarError() from exception

    async def get_data(self) -> ZeverSolarData:
        """Fetch and parse inverter status from home.cgi."""
        for _ in range(2):
            try:
                text = await self._get("home.cgi")
                return _process_data(self, text)
            except (ZeverSolarTimeout, ZeverSolarInvalidData):
                await asyncio.sleep(1)
        text = await self._get("home.cgi")
        return _process_data(self, text)

    async def get_power_limit(self) -> ZeverSolarPowerLimitData:
        """Read current power limit from adv.cgi. Works on M10 and M11."""
        text = await self._get("adv.cgi", not_found_exc=ZeverSolarPowerLimitNotSupported)
        return _parse_power_limit(text)

    def set_power_limit(
        self,
        limit_pct: int,
        ramp_rate: int | None = None,
        on_step: Callable[[int], None] | None = None,
    ) -> asyncio.Task[None]:
        """Start ramping output to target percentage in a background asyncio task.

        Cancels any ramp already in progress and returns the new Task.
        """
        if self._ramp_task is not None and not self._ramp_task.done():
            self._ramp_task.cancel()
        self._ramp_task = asyncio.create_task(
            self._do_ramp(limit_pct, ramp_rate, on_step)
        )
        return self._ramp_task

    async def _do_ramp(
        self,
        limit_pct: int,
        ramp_rate: int | None,
        on_step: Callable[[int], None] | None,
    ) -> None:
        limit_pct = max(MINIMUM_LIMIT, min(100, limit_pct))

        current = (await self.get_power_limit()).limit_pct
        if current == limit_pct:
            return

        ramping_down = limit_pct < current
        step_size = ramp_rate if ramp_rate is not None else RAMP_STEP
        sleep_interval = RAMP_RATE_DOWN if ramping_down else RAMP_RATE_UP
        direction = -step_size if ramping_down else step_size

        next_val = current
        while next_val != limit_pct:
            next_val += direction
            if (direction < 0 and next_val < limit_pct) or (direction > 0 and next_val > limit_pct):
                next_val = limit_pct
            next_val = max(MINIMUM_LIMIT, min(100, next_val))

            await self._write_power_limit(next_val)

            if on_step is not None:
                on_step(next_val)

            if next_val != limit_pct:
                await asyncio.sleep(sleep_interval)

    async def _write_power_limit(self, limit_pct: int) -> None:
        """POST a single power limit step to the inverter."""
        endpoint = "adv.cgi" if await self._is_m10() else "pwrlim.cgi"
        await self._post(
            endpoint,
            data=_build_power_limit_payload(limit_pct),
            ignore_connection_error=True,
        )

    async def _is_m10(self) -> bool:
        if self._hardware_version is None:
            await self.get_data()
        return self._hardware_version is not None and self._hardware_version.startswith("M10")

    async def power_on(self) -> PowerMode | None:
        """Restore full output.

        M10: hard on via inv_ctrl.cgi.
        M11: ramp to 100% via pwrlim.cgi.
        Returns PowerMode.ON on M10, None on M11.
        """
        if await self._is_m10():
            return await self.ctrl_power(mode=PowerMode.ON)
        self.set_power_limit(100)
        return None

    async def power_off(self) -> PowerMode | None:
        """Reduce output to minimum.

        M10: hard off via inv_ctrl.cgi.
        M11: ramp to MINIMUM_LIMIT% via pwrlim.cgi.
        Returns PowerMode.OFF on M10, None on M11.
        """
        if await self._is_m10():
            return await self.ctrl_power(mode=PowerMode.OFF)
        self.set_power_limit(MINIMUM_LIMIT)
        return None

    async def ctrl_power(self, mode: PowerMode) -> PowerMode:
        """Send power on/off command via inv_ctrl.cgi (M10)."""
        if self._serial_number is None:
            self._serial_number = (await self.get_data()).serial_number

        payload: dict[str, str | int] = {"sn": self._serial_number, "mode": mode.value}
        for _ in range(2):
            try:
                await self._post("inv_ctrl.cgi", data=payload)
                return mode
            except ZeverSolarTimeout:
                continue
        await self._post("inv_ctrl.cgi", data=payload)
        return mode
