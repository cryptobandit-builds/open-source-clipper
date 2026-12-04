"""ClipPay price quotes.

The quote is a function of source length and how many clips the pipeline is
allowed to cut. Rates are decimal strings so a float never reaches PayPal.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


class QuoteError(ValueError):
    """The inputs cannot produce a PayPal order amount."""


def parse_money(value: str, *, name: str = "amount") -> Decimal:
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as e:
        raise QuoteError(f"{name} must be a money amount") from e
    if not amount.is_finite() or amount < 0:
        raise QuoteError(f"{name} must be zero or positive")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def format_money(amount: Decimal) -> str:
    return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def binding_clip_count(duration_seconds: float, *, max_clips: int = 0) -> int:
    """Maximum clips the pipeline may cut for this duration.

    The bands match ``clipper.pipeline.clip_target_for_duration``. A positive
    ``max_clips`` is that function's binding override.
    """
    try:
        seconds = float(duration_seconds)
    except (TypeError, ValueError) as e:
        raise QuoteError("duration_seconds must be numeric") from e
    if not math.isfinite(seconds) or seconds <= 0:
        raise QuoteError("duration_seconds must be a finite positive number")
    if max_clips < 0:
        raise QuoteError("max_clips must be >= 0")

    if seconds < 15 * 60:
        hi = 4
    elif seconds < 30 * 60:
        hi = 6
    elif seconds < 45 * 60:
        hi = 8
    elif seconds < 60 * 60:
        hi = 10
    elif seconds < 90 * 60:
        hi = 14
    elif seconds <= 120 * 60:
        hi = 18
    else:
        hi = 25
    if max_clips > 0:
        return max_clips
    return hi


def billed_minutes(duration_seconds: float) -> int:
    seconds = float(duration_seconds)
    if not math.isfinite(seconds) or seconds <= 0:
        raise QuoteError("duration_seconds must be a finite positive number")
    return max(1, math.ceil(seconds / 60.0))


@dataclass(frozen=True)
class Quote:
    currency: str
    amount: str
    duration_seconds: float
    billed_minutes: int
    clip_count: int
    base: str
    per_minute_rate: str
    per_minute_total: str
    per_clip_rate: str
    per_clip_total: str
    capped: bool

    @property
    def formula(self) -> str:
        return (f"{self.base} + {self.per_minute_rate}×{self.billed_minutes} min"
                f" + {self.per_clip_rate}×{self.clip_count} clips")

    def as_dict(self) -> dict:
        return {
            "currency": self.currency,
            "amount": self.amount,
            "duration_seconds": self.duration_seconds,
            "billed_minutes": self.billed_minutes,
            "clip_count": self.clip_count,
            "base": self.base,
            "per_minute_rate": self.per_minute_rate,
            "per_minute_total": self.per_minute_total,
            "per_clip_rate": self.per_clip_rate,
            "per_clip_total": self.per_clip_total,
            "capped": self.capped,
            "formula": self.formula,
        }


def quote(*, duration_seconds: float, clip_count: int | None = None, max_clips: int = 0,
          base: str = "1.00", per_minute: str = "0.25", per_clip: str = "0.50",
          minimum: str = "1.00", maximum: str = "25.00", currency: str = "USD") -> Quote:
    """Price one job. ``clip_count`` overrides the duration-based estimate."""
    currency = (currency or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise QuoteError("currency must be a 3-letter code")
    minutes = billed_minutes(duration_seconds)
    if clip_count is None:
        clips = binding_clip_count(duration_seconds, max_clips=max_clips)
    else:
        if clip_count < 0:
            raise QuoteError("clip_count must be >= 0")
        clips = int(clip_count)
    base_d = parse_money(base, name="base")
    per_min_d = parse_money(per_minute, name="per_minute")
    per_clip_d = parse_money(per_clip, name="per_clip")
    min_d = parse_money(minimum, name="minimum")
    max_d = parse_money(maximum, name="maximum")
    if min_d > max_d:
        raise QuoteError("minimum cannot exceed maximum")
    per_minute_total = (per_min_d * minutes).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    per_clip_total = (per_clip_d * clips).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = (base_d + per_minute_total + per_clip_total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    capped = False
    if total < min_d:
        total = min_d
        capped = True
    if total > max_d:
        total = max_d
        capped = True
    if total <= 0:
        raise QuoteError("quoted price must be positive")
    return Quote(
        currency=currency,
        amount=format_money(total),
        duration_seconds=float(duration_seconds),
        billed_minutes=minutes,
        clip_count=clips,
        base=format_money(base_d),
        per_minute_rate=format_money(per_min_d),
        per_minute_total=format_money(per_minute_total),
        per_clip_rate=format_money(per_clip_d),
        per_clip_total=format_money(per_clip_total),
        capped=capped,
    )


def quote_for_settings(settings, duration_seconds: float, *, max_clips: int | None = None,
                       clip_count: int | None = None) -> Quote:
    """Quote using the rates on a ``Settings`` object."""
    cap = settings.max_clips if max_clips is None else max_clips
    return quote(
        duration_seconds=duration_seconds,
        clip_count=clip_count,
        max_clips=cap or 0,
        base=settings.clippay_base,
        per_minute=settings.clippay_per_minute,
        per_clip=settings.clippay_per_clip,
        minimum=settings.clippay_minimum,
        maximum=settings.clippay_maximum,
        currency=settings.paypal_currency,
    )
