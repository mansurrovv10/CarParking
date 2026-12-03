"""Shared API-key dependencies for trusted backend and virtual-sensor calls."""

import base64
import binascii
import ipaddress
import os
import secrets
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader


anpr_key_header = APIKeyHeader(name="X-ANPR-Key", auto_error=False)
sensor_key_header = APIKeyHeader(name="X-Virtual-Sensor-Key", auto_error=False)
barrier_controller_key_header = APIKeyHeader(
    name="X-Virtual-Barrier-Key", auto_error=False
)


def _authorize(value: str | None, env_name: str, missing_message: str) -> None:
    expected = os.getenv(env_name, "")
    if not expected:
        raise HTTPException(status_code=503, detail=missing_message)
    if not value or not secrets.compare_digest(value, expected):
        raise HTTPException(status_code=401, detail="Неверный API key")


def authorize_anpr(value: str | None = Depends(anpr_key_header)) -> None:
    _authorize(value, "ANPR_API_KEY", "ANPR_API_KEY не настроен")


def authorize_virtual_sensor(value: str | None = Depends(sensor_key_header)) -> None:
    _authorize(value, "VIRTUAL_SENSOR_API_KEY", "VIRTUAL_SENSOR_API_KEY не настроен")


def authorize_virtual_barrier(value: str | None = Depends(barrier_controller_key_header)) -> None:
    _authorize(
        value,
        "VIRTUAL_BARRIER_CONTROLLER_KEY",
        "VIRTUAL_BARRIER_CONTROLLER_KEY не настроен",
    )


def authorize_operator_origin(request: Request) -> None:
    """Use browser-managed Basic auth; JavaScript never receives the API key."""
    try:
        remote = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        remote = None
    if (remote is None or not remote.is_loopback) and request.url.scheme != "https":
        raise HTTPException(status_code=403, detail="Operator access from LAN requires HTTPS")
    # Keep browser login credentials separate from service-to-service API keys.
    expected = os.getenv("OPERATOR_PASSWORD") or os.getenv("ANPR_API_KEY", "")
    if not expected:
        raise HTTPException(status_code=503, detail="ANPR_API_KEY не настроен")
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    try:
        username, _, password = base64.b64decode(encoded, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        username, password = "", ""
    if (scheme.lower() != "basic" or username != "operator"
            or not secrets.compare_digest(password, expected)):
        raise HTTPException(status_code=401, detail="Требуется авторизация оператора",
                            headers={"WWW-Authenticate": 'Basic realm="CarParking Operator"'})

    origin = request.headers.get("origin")
    if request.method == "GET" and request.url.path in {"/virtual/", "/entry", "/exit", "/journal", "/database"}:
        return
    if not origin and request.method == "GET":
        referer = request.headers.get("referer")
        site = request.headers.get("sec-fetch-site")
        if (site == "same-origin" and referer
                and (urlsplit(referer).netloc or "").lower() == request.headers.get("host", "").lower()):
            return
        raise HTTPException(status_code=403, detail="Same-origin operator request required")
    if not origin:
        raise HTTPException(status_code=403, detail="Same-origin operator request required")
    parsed = urlsplit(origin)
    expected_host = request.headers.get("host", "").lower()
    origin_host = (parsed.netloc or "").lower()
    if parsed.scheme not in {"http", "https"} or origin_host != expected_host:
        raise HTTPException(status_code=403, detail="Same-origin operator request required")


def authorize_anpr_or_operator(
    request: Request, value: str | None = Depends(anpr_key_header)
) -> None:
    """Allow API-key clients or same-origin operator UI calls."""
    if value:
        _authorize(value, "ANPR_API_KEY", "ANPR_API_KEY не настроен")
        return
    authorize_operator_origin(request)
