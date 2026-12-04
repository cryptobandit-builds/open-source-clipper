"""ClipPay quotes. No network and no PayPal keys."""
import pytest

from clipper import config, pipeline, pricing


def test_quote_for_a_short_video():
    # 90s -> 2 billed minutes, under 15 min -> 4 clips.
    # 1.00 + 0.25*2 + 0.50*4 = 3.50
    q = pricing.quote(duration_seconds=90)
    assert q.amount == "3.50"
    assert q.currency == "USD"
    assert q.billed_minutes == 2
    assert q.clip_count == 4
    assert q.capped is False
    assert "0.25×2" in q.formula


def test_max_clips_override_and_cap():
    q = pricing.quote(duration_seconds=90, max_clips=1, maximum="1.50")
    # 1.00 + 0.50 + 0.50 = 2.00, clamped to 1.50
    assert q.clip_count == 1
    assert q.amount == "1.50"
    assert q.capped is True


def test_minimum_floor():
    q = pricing.quote(duration_seconds=30, base="0.00", per_minute="0.00", per_clip="0.00", minimum="1.00")
    assert q.amount == "1.00"
    assert q.capped is True


def test_rejects_bad_duration_and_non_positive_price():
    with pytest.raises(pricing.QuoteError):
        pricing.quote(duration_seconds=0)
    with pytest.raises(pricing.QuoteError):
        pricing.quote(duration_seconds=30, base="0", per_minute="0", per_clip="0", minimum="0", maximum="0")


@pytest.mark.parametrize("seconds,max_clips", [
    (30, 0), (14 * 60, 0), (15 * 60, 0), (30 * 60, 0), (45 * 60, 0),
    (60 * 60, 0), (90 * 60, 0), (120 * 60, 0), (121 * 60, 0),
    (600, 3), (600, 1),
])
def test_clip_count_matches_pipeline(seconds, max_clips):
    pipeline.configure(config.settings.update(max_clips=max_clips))
    _lo, hi = pipeline.clip_target_for_duration(seconds)
    assert pricing.binding_clip_count(seconds, max_clips=max_clips) == hi


def test_amount_is_two_decimal_places():
    q = pricing.quote(duration_seconds=61, per_minute="0.10", per_clip="0.00", base="0.00", minimum="0.01")
    assert q.amount.count(".") == 1 and len(q.amount.split(".")[1]) == 2
