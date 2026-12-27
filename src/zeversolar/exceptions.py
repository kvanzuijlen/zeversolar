import requests.exceptions


class ZeverSolarError(Exception):
    """
    Base of all exceptions thrown by this package
    """


class ZeverSolarInvalidData(ZeverSolarError):
    """
    Exception thrown when invalid inverter data is returned
    """


class ZeverSolarTimeout(ZeverSolarError, requests.exceptions.Timeout):
    """
    Exception thrown when a timeout occurs
    """


class ZeverSolarConnectionError(ZeverSolarError, requests.exceptions.ConnectionError):
    """
    Exception thrown when a connection error occurs (e.g. inverter unreachable at night)
    """


class ZeverSolarHTTPError(ZeverSolarError, requests.exceptions.HTTPError):
    """
    Exception thrown when an HTTP error occurs
    """


class ZeverSolarHTTPNotFound(ZeverSolarHTTPError):
    """
    Exception thrown when an HTTP Not Found (404) error occurs
    """


class ZeverSolarPowerLimitNotSupported(ZeverSolarError):
    """
    Exception thrown when the inverter does not support power limiting
    """
