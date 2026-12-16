"""Price one physical request in integer micro-yuan. Input includes cache hits."""

from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, localcontext

from pydantic import BaseModel, ConfigDict, NonNegativeInt

from .cases import Obj, _dump
from .profile import Bounds, Price


class _Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    input: NonNegativeInt | None = None
    output: NonNegativeInt | None = None
    cached_input: NonNegativeInt | None = None
    peak: bool | None = None


def _price(data: Obj) -> Price:
    if not isinstance(data, dict):
        raise ValueError("missing price")
    price = Price.model_validate_json(_dump(data))
    if not price.valid_from < price.valid_until or Decimal(price.fx_cny) <= 0:
        raise ValueError("invalid validity or conversion rate")
    if price.currency == "CNY" and Decimal(price.fx_cny) != 1:
        raise ValueError("invalid yuan conversion")
    return price


def _charge(price: Price, inputs: int, outputs: int, hits: int, peak: bool | None) -> int:
    # Per-million token rates are already micro-units per token.
    def rate(normal: str, high: str) -> Decimal:
        if peak is None:
            return max(Decimal(normal), Decimal(high))
        return Decimal(high if peak else normal)

    uncached = rate(price.input, price.peak_input)
    cached = Decimal(price.cached_input)
    if peak is None:
        uncached = max(uncached, cached)
    output = rate(price.output, price.peak_output)
    with localcontext() as ctx:
        # Keep the entire product exact, including very small fractional surcharges.
        ctx.prec = len(price.model_dump_json()) + len(str(inputs)) + len(str(outputs)) + 8
        total = (inputs - hits) * uncached + hits * cached + outputs * output
        converted = (total + 1_000_000 * Decimal(price.extra)) * Decimal(price.fx_cny)
        return int(converted.to_integral_value(rounding=ROUND_CEILING))


def quote(price: Obj, bounds: Obj) -> int:
    """Use documented maxima. A bare pair must already be a trusted upper bound."""
    rates = _price(price)
    if not rates.valid_from <= datetime.now(UTC) < rates.valid_until:
        raise ValueError("inactive price")
    if not isinstance(bounds, dict):
        raise ValueError("missing provider bounds")
    limit = Bounds.model_validate({"source": "provided"} | bounds)
    return _charge(rates, limit.input, limit.output, 0, None)


def differential_rates(rates: Price) -> bool:
    return Decimal(rates.input) != Decimal(rates.peak_input) or Decimal(rates.output) != Decimal(
        rates.peak_output
    )


def dispatch_quote(rates: Price, bounds: Bounds) -> int:
    """Only reserve for rates our transport can settle from provider usage."""
    if differential_rates(rates):
        raise ValueError("no verified peak period in model receipt")
    return quote(rates.model_dump(mode="json"), bounds.model_dump(mode="json"))


def actual_cost(price: Obj, usage: Obj) -> int | None:
    """Use the rate frozen at send time, even if reconciliation happens after expiry."""
    rates = _price(price)
    data = _Usage.model_validate(usage)
    if data.input is None or data.output is None:
        return None
    if data.cached_input is not None and data.cached_input > data.input:
        raise ValueError("cache count exceeds input")
    if differential_rates(rates) and data.peak is None:
        return None
    if data.cached_input is None and Decimal(rates.cached_input) != Decimal(
        rates.peak_input if data.peak else rates.input
    ):
        return None
    return _charge(rates, data.input, data.output, data.cached_input or 0, bool(data.peak))
