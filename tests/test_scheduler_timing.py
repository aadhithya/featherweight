"""When a schedule runs (docs/specs/scheduler.md#time): cron expressions, intervals and clock changes. No clock is waited for."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from featherweight.scheduler import Every, next_run
from featherweight.scheduler.timing import latest_run

BERLIN = ZoneInfo("Europe/Berlin")
# 2027 in Berlin: 28 March 02:00 jumps to 03:00 (01:00 UTC); 31 October the hour from 02:00 happens twice (00:00 and 01:00 UTC).
SPRING = datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
AUTUMN_FIRST = datetime(2027, 10, 31, 0, 0, tzinfo=UTC)
AUTUMN_SECOND = datetime(2027, 10, 31, 1, 0, tzinfo=UTC)


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def runs(timing, after: datetime, count: int, zone: str = "Europe/Berlin", **options) -> list[datetime]:
    found: list[datetime] = []
    for _ in range(count):
        after = next_run(timing, zone, after, **options)
        found.append(after)
    return found


def local(moment: datetime) -> str:
    return moment.astimezone(BERLIN).strftime("%d %H:%M %z")


def test_a_cron_expression_is_read_in_the_time_zone_and_answered_in_utc():
    found = next_run("0 8 * * *", "Europe/London", utc(2027, 6, 1, 12))
    assert found == utc(2027, 6, 2, 7) and found.tzinfo is UTC
    assert next_run("0 8 * * *", "Europe/London", utc(2027, 1, 1, 12)) == utc(2027, 1, 2, 8)


def test_the_next_time_is_after_the_one_given_not_at_it():
    assert next_run("0 8 * * *", "UTC", utc(2027, 1, 1, 8)) == utc(2027, 1, 2, 8)


def test_a_daily_cron_time_that_does_not_exist_runs_when_the_clock_jumps():
    found = runs("30 2 * * *", utc(2027, 3, 27, 12), 2)
    assert found == [SPRING, utc(2027, 3, 29, 0, 30)]
    assert local(found[0]) == "28 03:00 +0200"


def test_a_daily_cron_time_that_happens_twice_runs_the_first_time_only():
    found = runs("30 2 * * *", utc(2027, 10, 30, 12), 2)
    assert found == [utc(2027, 10, 31, 0, 30), utc(2027, 11, 1, 1, 30)]


def test_an_hourly_cron_has_one_run_fewer_in_spring_and_one_more_in_autumn():
    def of_the_day(day: date) -> int:
        """The runs between the two midnights of a local day."""
        start, end = (datetime.combine(d, time(), BERLIN).astimezone(UTC) for d in (day, day + timedelta(days=1)))
        count, moment = 0, start - timedelta(seconds=1)
        while (moment := next_run("0 * * * *", "Europe/Berlin", moment)) < end:
            count += 1
        return count

    assert of_the_day(date(2027, 6, 1)) == 24
    # a day of 23 hours and one of 25, as the clock has them
    assert of_the_day(date(2027, 3, 28)) == 23
    assert of_the_day(date(2027, 10, 31)) == 25


@pytest.mark.parametrize("expression", ["30 2 * * *", "* * * * *", "0 * * * *", "*/20 2 * * *", "45 * * * *"])
def test_a_time_that_has_passed_is_never_the_next_one_in_the_repeated_hour(expression):
    # every minute of the two passes of the hour, and around them
    moment = AUTUMN_FIRST - timedelta(minutes=10)
    while moment < AUTUMN_SECOND + timedelta(hours=1, minutes=10):
        assert next_run(expression, "Europe/Berlin", moment) > moment, f"after {moment}"
        moment += timedelta(minutes=1)


def test_the_second_pass_of_a_daily_time_is_not_asked_for_again():
    # 02:10 of the second pass: cronsim answers the first 02:30, which has passed
    assert next_run("30 2 * * *", "Europe/Berlin", AUTUMN_SECOND + timedelta(minutes=10)) == utc(2027, 11, 1, 1, 30)


@pytest.mark.parametrize(
    "expression",
    ["0 8 * *", "0 0 8 * * *", "", "61 * * * *", "0 25 * * *", "every day", "0 0 31 2 *", "@daily"],
)
def test_an_expression_that_is_not_five_valid_fields_is_refused(expression):
    with pytest.raises(ValueError):
        next_run(expression, "UTC", utc(2027, 1, 1))


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "../etc/passwd", "+01:00"])
def test_a_time_zone_that_is_not_an_iana_name_is_refused(zone):
    with pytest.raises(ValueError, match="time zone"):
        next_run("0 8 * * *", zone, utc(2027, 1, 1))


def test_times_without_a_zone_and_wrong_combinations_are_refused():
    with pytest.raises(ValueError, match="after"):
        next_run("0 8 * * *", "UTC", datetime(2027, 1, 1))
    with pytest.raises(ValueError, match="start_at"):
        next_run(Every(days=1), "UTC", utc(2027, 1, 1))
    with pytest.raises(ValueError, match="start_at"):
        next_run(Every(days=1), "UTC", utc(2027, 1, 1), start_at=datetime(2027, 1, 1))
    with pytest.raises(ValueError, match="start_at"):
        next_run("0 8 * * *", "UTC", utc(2027, 1, 1), start_at=utc(2027, 1, 1))
    with pytest.raises(ValueError, match="later than a datetime"):
        next_run(Every(days=10**9), "UTC", utc(2027, 1, 2), start_at=utc(2027, 1, 1))


@pytest.mark.parametrize(
    "values",
    [{}, {"days": 1, "hours": 1}, {"days": 0}, {"minutes": -5}, {"hours": 1.5}, {"days": "2"}, {"weeks": 1}],
)
def test_every_takes_exactly_one_whole_number_of_one_or_more(values):
    with pytest.raises(ValidationError):
        Every(**values)


def test_every_cannot_be_changed():
    with pytest.raises(ValidationError):
        Every(days=1).days = 2  # type: ignore[misc]


def test_intervals_are_counted_from_start_at_which_is_the_first_of_them():
    start = utc(2027, 1, 1, 9)
    assert next_run(Every(days=2), "UTC", start - timedelta(days=30), start_at=start) == start
    assert next_run(Every(days=2), "UTC", start, start_at=start) == utc(2027, 1, 3, 9)
    assert runs(Every(days=2), utc(2027, 1, 30), 2, "UTC", start_at=start) == [utc(2027, 1, 31, 9), utc(2027, 2, 2, 9)]
    assert next_run(Every(hours=5), "UTC", utc(2027, 1, 1, 14), start_at=start) == utc(2027, 1, 1, 19)
    assert next_run(Every(minutes=15), "UTC", utc(2027, 1, 1, 9, 16), start_at=start) == utc(2027, 1, 1, 9, 30)


def test_a_late_question_moves_no_later_run():
    start = utc(2027, 1, 1, 9)
    asked_late = next_run(Every(hours=3), "UTC", utc(2027, 1, 1, 14, 59), start_at=start)
    assert asked_late == utc(2027, 1, 1, 15)


def test_days_keep_the_time_of_day_across_both_clock_changes():
    start = datetime(2027, 3, 26, 9, 0, tzinfo=BERLIN)
    found = runs(Every(days=1), start, 3, start_at=start)
    assert [local(m) for m in found] == ["27 09:00 +0100", "28 09:00 +0200", "29 09:00 +0200"]
    start = datetime(2027, 10, 30, 9, 0, tzinfo=BERLIN)
    assert [local(m) for m in runs(Every(days=1), start, 2, start_at=start)] == ["31 09:00 +0100", "01 09:00 +0100"]


def test_a_day_whose_time_does_not_exist_runs_at_the_jump_and_the_move_does_not_stay():
    start = datetime(2027, 3, 27, 2, 30, tzinfo=BERLIN)
    found = runs(Every(days=1), start, 2, start_at=start)
    assert found[0] == SPRING
    assert local(found[1]) == "29 02:30 +0200"


def test_a_day_whose_time_happens_twice_runs_the_first_time_also_when_asked_from_the_second():
    start = datetime(2027, 10, 30, 2, 30, tzinfo=BERLIN)
    first = next_run(Every(days=1), "Europe/Berlin", start, start_at=start)
    assert first == utc(2027, 10, 31, 0, 30)
    again = next_run(Every(days=1), "Europe/Berlin", AUTUMN_SECOND + timedelta(minutes=10), start_at=start)
    assert local(again) == "01 02:30 +0100"


def test_hours_are_elapsed_time_so_their_time_of_day_moves_with_the_clocks():
    start = datetime(2027, 3, 27, 9, 0, tzinfo=BERLIN)
    assert local(next_run(Every(hours=48), "Europe/Berlin", start, start_at=start)) == "29 10:00 +0200"
    assert local(next_run(Every(days=2), "Europe/Berlin", start, start_at=start)) == "29 09:00 +0200"
    start = datetime(2027, 10, 30, 9, 0, tzinfo=BERLIN)
    assert local(next_run(Every(hours=24), "Europe/Berlin", start, start_at=start)) == "31 08:00 +0100"
    assert local(next_run(Every(days=1), "Europe/Berlin", start, start_at=start)) == "31 09:00 +0100"


@pytest.mark.parametrize(
    ("timing", "start_at"),
    [
        ("* * * * *", None),
        ("0 8 * * *", None),
        ("0 8 1 1 *", None),
        (Every(minutes=7), utc(2020, 1, 1)),
        (Every(days=3), utc(2020, 1, 1)),
    ],
)
def test_the_latest_run_is_the_last_one_that_is_not_after_now(timing, start_at):
    first = next_run(timing, "UTC", utc(2020, 6, 1), start_at=start_at)
    now = utc(2027, 3, 3, 12, 34)
    found = latest_run(timing, "UTC", first, now, start_at=start_at)
    assert first <= found <= now
    assert next_run(timing, "UTC", found, start_at=start_at) > now


def test_the_latest_run_is_the_first_one_when_none_is_later():
    first = utc(2027, 1, 1, 8)
    assert latest_run("0 8 * * *", "UTC", first, first) == first
    assert latest_run("0 8 * * *", "UTC", first, first + timedelta(hours=23)) == first


@pytest.mark.parametrize("timing", [None, 5, b"0 8 * * *", ["0 8 * * *"]])
def test_next_run_raises_value_error_for_a_timing_that_is_neither_a_string_nor_an_every(timing):
    with pytest.raises(ValueError, match="cron expression or an Every"):
        next_run(timing, "UTC", datetime(2026, 1, 1, tzinfo=UTC))


def test_the_scheduler_extra_brings_the_time_zone_data():
    import tomllib
    from pathlib import Path

    extras = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    assert any(requirement.startswith("tzdata") for requirement in extras["scheduler"])
