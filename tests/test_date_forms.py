"""Dates in compact forms and in non-Latin scripts."""
from datetime import datetime, timezone

import pytest

from liveliness import core

NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)


def day(s):
    dt = core._parse_date_loose(s, NOW)
    return dt and dt.strftime("%Y-%m-%d")


@pytest.mark.parametrize("raw, want", [
    # Compact forms: the parts joined by dots, hyphens or slashes.
    ("7.DEC.2026", "2026-12-07"),
    ("07-Dec-2026", "2026-12-07"),
    ("7/dec/2026", "2026-12-07"),
    ("3.März.2026", "2026-03-03"),
    # Year first, which no country writes with the day before the month.
    ("2026/12/07", "2026-12-07"),
    ("2026.12.7", "2026-12-07"),
    ("2026. 12. 7.", "2026-12-07"),
    ("2026-12-7", "2026-12-07"),
    # Chinese and Japanese, Korean.
    ("2026年12月7日", "2026-12-07"),
    ("２０２６年１２月７日", "2026-12-07"),
    ("2026년 12월 7일", "2026-12-07"),
    # Russian and Ukrainian, in the genitive a date uses and as abbreviations.
    ("7 декабря 2026 г.", "2026-12-07"),
    ("7 дек. 2026", "2026-12-07"),
    ("7 грудня 2026", "2026-12-07"),
    ("15 листопада 2026", "2026-11-15"),
    # Arabic, with Western and Arabic-Indic digits, and Levantine month names.
    ("7 ديسمبر 2026", "2026-12-07"),
    ("٧ ديسمبر ٢٠٢٦", "2026-12-07"),
    ("7 أيلول 2026", "2026-09-07"),
])
def test_reads(raw, want):
    assert day(raw) == want


@pytest.mark.parametrize("raw", [
    # Still unknowable or not a date.
    "05/06/2026",
    "7.13.2026",
    "2026/13/07",
    # The Latin-script Slavic names stay out: listopad is November in Polish
    # and October in Croatian.
    "7 listopad 2026",
    # A Levantine name that means two months.
    "7 تشرين 2026",
    # Ranges: a year's last digits are not a day.
    "Jan 2024 - Mar 2025",
    "Est. 2014 - Nov 2025",
    "2019-May 2026",
])
def test_leaves_alone(raw):
    assert day(raw) is None


@pytest.mark.parametrize("text, want", [
    ("SNAPSHOT 7.DEC.2026 — the state of things", "2026-12-07"),
    ("Snapshot date: Nov 30, 2026", "2026-11-30"),
    ("更新时间：2026年12月7日", "2026-12-07"),
    ("最終更新日 2026年12月7日", "2026-12-07"),
    ("게시일 2026. 12. 7.", "2026-12-07"),
    ("Обновлено: 7 декабря 2026", "2026-12-07"),
    ("Оновлено 7 грудня 2026", "2026-12-07"),
    ("آخر تحديث: ٧ ديسمبر ٢٠٢٦", "2026-12-07"),
])
def test_labelled_page_dates(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got
