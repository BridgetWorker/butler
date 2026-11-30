from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from butler.duet.slots import current_slot, slots_for_day

UTC = timezone.utc
CHI = 'America/Chicago'


def local(dt):
    return dt.astimezone(ZoneInfo(CHI)).strftime('%H:%M')


def test_nine_slots_with_120_07_23():
    slots = slots_for_day(date(2026, 11, 30), CHI, '07:00', '23:00', 120)
    assert [local(s) for s in slots] == ['07:00', '09:00', '11:00', '13:00', '15:00', '17:00', '19:00', '21:00', '23:00']
    assert slots[0] == datetime(2026, 11, 30, 13, 0, tzinfo=UTC)  # CST is UTC-6


def test_no_slot_after_window_end():
    assert [local(s) for s in slots_for_day(date(2026, 11, 30), CHI, '07:00', '22:00', 120)][-1] == '21:00'


def test_slots_2026_11_01_fall_back_chicago():
    day = date(2026, 11, 1)
    slots = slots_for_day(day, CHI, '00:00', '04:00', 60)
    assert [local(s) for s in slots] == ['00:00', '01:00', '02:00', '03:00', '04:00']
    assert slots[1] == datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # ambiguous 01:00 uses the first (CDT) occurrence
    assert len(slots) == len(set(slots))
    assert slots[2] == datetime(2026, 11, 1, 8, 0, tzinfo=UTC)  # 02:00 CST
    assert len(slots_for_day(day, CHI, '07:00', '23:00', 120)) == 9


def test_slots_2027_03_14_spring_forward_chicago():
    day = date(2027, 3, 14)
    slots = slots_for_day(day, CHI, '00:00', '04:00', 60)
    assert [local(s) for s in slots] == ['00:00', '01:00', '03:00', '04:00']  # 02:00 does not exist
    assert len(slots_for_day(day, CHI, '07:00', '23:00', 120)) == 9
    assert slots_for_day(day, CHI, '07:00', '23:00', 120)[0] == datetime(2027, 3, 14, 12, 0, tzinfo=UTC)  # CDT


def test_current_slot_grace_and_key():
    at = lambda h, m: datetime(2026, 11, 30, h, m, tzinfo=UTC)  # noqa: E731
    assert current_slot(at(12, 59), CHI, '07:00', '23:00', 120) is None  # 06:59 local
    slot = current_slot(at(13, 0), CHI, '07:00', '23:00', 120)
    assert slot.key == '2026-11-30T07:00' and slot.local_day == '2026-11-30'
    assert current_slot(at(13, 30), CHI, '07:00', '23:00', 120).key == '2026-11-30T07:00'
    assert current_slot(at(13, 59), CHI, '07:00', '23:00', 120).key == '2026-11-30T07:00'
    assert current_slot(at(14, 0), CHI, '07:00', '23:00', 120) is None  # missed slots are not back-filled
    assert current_slot(at(15, 30), CHI, '07:00', '23:00', 120).key == '2026-11-30T09:00'


def test_current_slot_uses_local_day_and_dst():
    now = datetime(2027, 3, 14, 12, 10, tzinfo=UTC)  # 07:10 CDT
    assert current_slot(now, CHI, '07:00', '23:00', 120).key == '2027-03-14T07:00'
    late = datetime(2026, 12, 1, 5, 5, tzinfo=UTC)  # 23:05 CST the previous local day
    assert current_slot(late, CHI, '07:00', '23:00', 120).key == '2026-11-30T23:00'
    assert current_slot(late + timedelta(hours=2), CHI, '07:00', '23:00', 120) is None
