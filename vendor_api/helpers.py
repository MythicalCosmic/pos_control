"""Small request helpers shared by every vendor API module: permission checks,
field validation and the uniform 422 error shape."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from vendor_api.auth import error


MAX_MONEY = Decimal("999999999999.99")
MAX_POSITIVE_INTEGER = 2_147_483_647


def _allowed(request, permission):
    return request.user.is_superuser or request.user.has_perm(
        f"vendor_api.{permission}"
    )


def _permission(request, permission):
    if _allowed(request, permission):
        return None
    return error("permission_denied", "Insufficient staff permission.", 403)


def _field_error(field, message):
    return error("validation_error", "Validation failed.", 422, {field: message})


def _reject_unknown_fields(body, allowed):
    unknown = set(body) - set(allowed)
    if not unknown:
        return None
    return error(
        "validation_error",
        "Validation failed.",
        422,
        {field: "Unknown field." for field in sorted(unknown)},
    )


def _integer(value, field, *, minimum=1, maximum=MAX_POSITIVE_INTEGER):
    try:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError
        parsed = int(value)
        if not minimum <= parsed <= maximum:
            raise ValueError
        return parsed, None
    except (TypeError, ValueError):
        return None, _field_error(
            field, f"Enter an integer from {minimum} to {maximum}."
        )


def _query_id(request, field):
    value = request.GET.get(field)
    if value in (None, ""):
        return None, None
    return _integer(value, field)


def _decimal_amount(value, field="price"):
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
        if not amount.is_finite() or not Decimal("0") <= amount <= MAX_MONEY:
            raise InvalidOperation
        return amount, None
    except (InvalidOperation, TypeError, ValueError):
        return None, _field_error(
            field, f"Enter a decimal amount from 0.00 to {MAX_MONEY}."
        )


def _date(value, field):
    if value in (None, ""):
        return None, None
    if not isinstance(value, str):
        return None, _field_error(field, "Use an ISO 8601 timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed, None
    except (TypeError, ValueError):
        return None, error(
            "validation_error",
            "Validation failed.",
            422,
            {field: "Use an ISO 8601 timestamp."},
        )


def _window(value):
    value = value or "30d"
    if not value.endswith("d"):
        return 30
    try:
        return max(1, min(int(value[:-1]), 366))
    except ValueError:
        return 30


def _valid_email(value):
    try:
        validate_email(value)
        return len(value) <= 254
    except ValidationError:
        return False


def _latest_heartbeats(licenses):
    for key in licenses:
        key._latest_heartbeat = key.heartbeat_events.order_by("-received_at").first()
    return licenses
