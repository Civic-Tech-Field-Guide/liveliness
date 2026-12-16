import re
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
    ("٧ ديسمبر، ٢٠٢٦", "2026-12-07"),
    ("7 ديسمبر/كانون الأول 2026", "2026-12-07"),
    # Chinese and Japanese, Korean.
    ("2026年12月7日", "2026-12-07"),
    ("２０２６年１２月７日", "2026-12-07"),
    ("2026년 12월 7일", "2026-12-07"),
    # Russian and Ukrainian, in the genitive a date uses and as abbreviations.
    ("7 декабря 2026 г.", "2026-12-07"),
    ("7 дек. 2026", "2026-12-07"),
    ("7 грудня 2026", "2026-12-07"),
    ("7 нояб. 2026", "2026-11-07"),
    ("7 сент. 2026", "2026-09-07"),
    ("7 февр. 2026", "2026-02-07"),
    ("7 лист. 2026", "2026-11-07"),
    ("7 груд. 2026", "2026-12-07"),
    ("3 трав. 2026", "2026-05-03"),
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
    "Mar 3-Dec 2025",
    "Jun 5/Dec 2026",
    # Version numbers.
    "PyCharm 2023.3.1 released",
    "Build 2024-10-2",
    "Chapter 3.May 2026",
    "See 1.5.Mar 2026",
    "2026年11月 3件",
    "2026년 11월 3건",
    "Founded in 2019. 5. 10 members",
    "Version 2024.10.2",
])

def test_leaves_alone(raw):
    assert day(raw) is None


@pytest.mark.parametrize("raw, want", [
    # Day-first ranges and times keep their first date.
    ("01.09.2026 - 05.10.2026", "2026-09-01"),
    ("16.09.2026 - 18.09.2026", "2026-09-16"),
    ("15/09/2026 - 20/09/2026", "2026-09-15"),
    ("16.09.2026. 14.30 Uhr", "2026-09-16"),
])
def test_day_first_ranges_keep_their_first_date(raw, want):
    assert day(raw) == want


@pytest.mark.parametrize("text, want", [
    ("SNAPSHOT 7.DEC.2026 — the state of things", "2026-12-07"),
    ("Snapshot date: Nov 30, 2026", "2026-11-30"),
    ("更新时间：2026年12月7日", "2026-12-07"),
    ("最終更新日 2026年12月7日", "2026-12-07"),
    ("게시일 2026. 12. 7.", "2026-12-07"),
    ("Обновлено: 7 декабря 2026", "2026-12-07"),
    ("Оновлено 7 грудня 2026", "2026-12-07"),
    ("آخر تحديث: ٧ ديسمبر ٢٠٢٦", "2026-12-07"),
    ("更新日時：2026年12月1日", "2026-12-01"),
    ("最終更新日時：2026年12月1日", "2026-12-01"),
    ("更新日時 2026/12/01", "2026-12-01"),
])
def test_labelled_page_dates(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


def test_a_bare_snapshot_label_next_to_today_s_date_counts_for_nothing():
    got = core.page_date_signals("", {}, NOW, text="Snapshot generated 12.DEC.2026")
    assert got == []
    got = core.page_date_signals("", {}, NOW, text="업데이트 2026. 12. 12.")
    assert got == []


@pytest.mark.parametrize("items", [
    "2026年12月1日 新闻 2026年11月20日 公告",
    "2026/12/01 news 2026/11/20 notes",
    "1.DEC.2026 post 20.NOV.2026 post",
    "١ ديسمبر، ٢٠٢٦ خبر ٢٠ نوفمبر، ٢٠٢٦",
    "1 ديسمبر/كانون الأول 2026 خبر 20 نوفمبر/تشرين الثاني 2026",
])
def test_news_pages_count_the_new_forms(items):
    raw = core._BARE_DATE_RE.findall(items)
    days = {core._parse_date_loose(r, NOW).strftime("%Y-%m-%d") for r in raw}
    assert days == {"2026-12-01", "2026-11-20"}


def test_snapshot_counts_only_right_before_a_date():
    assert core.page_date_signals("", {}, NOW, text="Snapshot of the network, 3 March 2019") == []


def test_version_numbers_do_not_make_a_news_page():
    raw = core._BARE_DATE_RE.findall("Release 2024.10.2 and 2025.3.1 notes")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


def test_snapshot_needs_the_date_right_after_it():
    for text in ["Snapshot 2019 report, 7 Dec 2026",
                 "Snapshot 2019: data from 3 March 2025"]:
        got = core.page_date_signals("", {}, NOW, text=text)
        assert not [l for _, l in got if "snapshot" in l]


def test_calver_releases_do_not_make_a_news_page():
    raw = core._BARE_DATE_RE.findall("Ubuntu 2024.04.01 release, pip 2024.10.12 out")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("text", ["Snapshot: December 7, 2026", "Snapshot 7 December 2026",
                                  "Snapshot: November 30, 2026"])
def test_snapshot_reads_long_form_dates(text):
    assert core.page_date_signals("", {}, NOW, text=text)


def test_hyphenated_build_tags_do_not_make_a_news_page():
    raw = core._BARE_DATE_RE.findall("Release 2024-10-2 and 2025-3-1 notes")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("text", ["Last updated (7 December 2026)", "Published — 7 December 2026",
                                  "Updated [7 Dec 2026]", 'Updated: "7 December 2026"',
                                  "Published «7 Dec 2026»"])
def test_punctuation_between_label_and_date(text):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert "2026-12-07" in got


@pytest.mark.parametrize("text", ["Updated to 2024.10.12", "Updated 2024.10.12 release"])
def test_dotted_release_numbers_in_text_are_not_dates(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


@pytest.mark.parametrize("raw, want", [
    ("16.09.2026, build 2025/01/02", "2026-09-16"),
    ("16/09/2026 – 2026/09/20", "2026-09-16"),
    ("16 September 2026 – 2026-09-20", "2026-09-16"),
    ("20 Sep 2026 (2027年1月5日)", "2026-09-20"),
])
def test_the_first_date_written_wins(raw, want):
    assert day(raw) == want


@pytest.mark.parametrize("text", ["Snapshot 30 de septiembre de 2026",
                                  "Snapshot: 7th of December, 2026",
                                  "Snapshot 16 de septiembre de 2026",
                                  "Snapshot: Wednesday, December 7, 2026"])
def test_snapshot_reads_any_length_of_date(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("text", ["Published: 2024.10.12", "Version updated 2024.10.12\nDownload"])
def test_a_dotted_release_number_ending_a_line_is_not_a_date(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


def test_a_dotted_date_in_a_meta_tag_counts():
    html = '<meta property="article:modified_time" content="2026.12.07">'
    assert core.page_date_signals(html, {}, NOW, text="")


@pytest.mark.parametrize("raw", [
    "05/06/2026 - 20/06/2026",
    "Updated: 1 Mar 2027 / 7 Dec 2019",
    "Event 20 Dec 2026, posted 1 Dec 2026",
])
def test_an_unreadable_or_future_first_date_gives_no_date(raw):
    assert day(raw) is None


def test_sentences_ending_on_a_year_do_not_make_a_news_page():
    raw = core._BARE_DATE_RE.findall("Founded in 2019. 5. 10 members and in 2020. 3. 12 new")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("text", ["Updated: *7 December 2026*", "Updated: ~7 Dec 2026",
                                  "Updated: ‘7 Dec 2026’", "Updated: ⏱ 7 Dec 2026"])
def test_any_short_punctuation_before_a_labelled_date(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("items", ["Release 2024/10/2 and 2025/3/1 notes",
                                   "v2024-10-21 and v2025-03-01"])
def test_version_tags_do_not_make_a_news_page(items):
    raw = core._BARE_DATE_RE.findall(items)
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("text", ["Snapshot: *7 Dec 2026*", "Snapshot: ‘7 Dec 2026’",
                                  "Snapshot: Mittwoch, 7. Dezember 2026"])
def test_snapshot_after_punctuation_or_a_weekday(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("text", ["Version updated 2024/10/2", "Updated to 2025/3/1"])
def test_slash_release_tags_after_a_label_are_not_dates(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


def test_a_one_digit_slash_date_in_a_meta_tag_counts():
    html = '<meta property="article:modified_time" content="2026/12/7">'
    assert core.page_date_signals(html, {}, NOW, text="")




@pytest.mark.parametrize("text, want", [
    ("Actualizado: miércoles, 16 de septiembre de 2026", "2026-09-16"),
    ("Updated: Wednesday, 16th of September, 2026", "2026-09-16"),
])
def test_long_weekday_led_dates_keep_their_year(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


@pytest.mark.parametrize("text, want", [
    ("Last updated on December 7, 2026", "2026-12-07"),
    ("Last modified on 3 March 2026", "2026-03-03"),
    ("Zuletzt aktualisiert am 5.12.2026", "2026-12-05"),
    ("Opdateret den 5. december 2026", "2026-12-05"),
    ("Aktualisiert: Samstag 7. Dezember 2026", "2026-12-07"),
    ("Última actualización: sábado 5 de diciembre de 2026", "2026-12-05"),
    ("Published by Jane Doe, 3 March 2026", "2026-03-03"),
    ("Updated | 7 December 2026", "2026-12-07"),
    ("Last updated: lunes December 7, 2026", "2026-12-07"),
])
def test_connectors_bylines_and_weekdays_before_a_labelled_date(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


@pytest.mark.parametrize("text, want", [
    ("Updated Tues., Dec. 7, 2026", "2026-12-07"),
    ("Updated: Mo., 30.11.2026", "2026-11-30"),
    ("Actualizado: lun., 30 nov. 2026", "2026-11-30"),
    ("Mis à jour : lun. 30 nov. 2026", "2026-11-30"),
    ("Posted by Jane Smith on 30 Nov 2026", "2026-11-30"),
    ("Published by Admin on November 30, 2026", "2026-11-30"),
    ("آخر تحديث: الأحد، ٧ ديسمبر ٢٠٢٦", "2026-12-07"),
])
def test_dotted_weekdays_bylines_and_arabic_weekdays(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got




@pytest.mark.parametrize("text", ["Snapshot: Tues., Dec. 7, 2026", "Snapshot: الأحد، ٧ ديسمبر ٢٠٢٦"])
def test_snapshot_after_a_dotted_or_arabic_weekday(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("raw, want", [
    ("Last updated: 12/01/2026, 2026-12-01", "2026-12-01"),
    ("12/05/2026 10:00 2026-11-30", "2026-11-30"),
    ("Mon 05/06/2026 (2026-11-30T10:00Z)", "2026-11-30"),
])
def test_an_ambiguous_numeric_date_gives_way_to_a_clear_one(raw, want):
    assert day(raw) == want


def test_an_arabic_label_with_its_connector():
    got = core.page_date_signals("", {}, NOW, text="تم التحديث في 7 ديسمبر 2026")
    assert [dt.strftime("%Y-%m-%d") for dt, _ in got] == ["2026-12-07"]


@pytest.mark.parametrize("text", ["Snapshot 12 projects tracked since 7 Dec 2026",
                                  "Snapshot: 3 countries, data to 5 Dec 2026"])
def test_snapshot_needs_its_own_date_first(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


def test_a_spanish_time_after_an_ambiguous_date_is_not_a_range():
    assert day("05/06/2026 a las 10:00 (2026-11-30)") == "2026-11-30"


@pytest.mark.parametrize("text", ["We updated the map for elections held 30 November 2026",
                                  "Publications: Annual report, 3 March 2026"])
def test_prose_after_a_label_is_not_the_page_date(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


@pytest.mark.parametrize("text, want", [
    ("Oppdatert: mandag 7. desember 2026", "2026-12-07"),
    ("Uppdaterad: måndag 7 december 2026", "2026-12-07"),
    ("Päivitetty: maanantai 7.12.2026", "2026-12-07"),
    ("Opdateret: mandag den 7. december 2026", "2026-12-07"),
    ("Actualizat: luni, 7 decembrie 2026", "2026-12-07"),
    ("Son güncelleme: Pazartesi, 7 Aralık 2026", "2026-12-07"),
    ("Last updated as of December 7, 2026", "2026-12-07"),
    ("Published in Blog on 30 Nov 2026", "2026-11-30"),
])
def test_more_weekdays_and_connectors_before_a_labelled_date(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


@pytest.mark.parametrize("text", ["Published: (annual report covering 3 March 2026)",
                                  "Updated: “we refreshed the map for 30 Nov 2026”"])
def test_prose_in_brackets_or_quotes_after_a_label(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


@pytest.mark.parametrize("raw, want", [
    ("05/12/2026 - 18h00 2026-12-05", "2026-12-05"),
    ("12/05/2026 - 10:00 2026-11-30", "2026-11-30"),
])
def test_a_time_after_a_dash_is_not_a_range(raw, want):
    assert day(raw) == want


@pytest.mark.parametrize("text", ["Updated by the team in Geneva, which met 3 March 2019",
                                  "Published 2 reports in 2025; next 3 March 2026",
                                  "Last updated: December 2026 by staff, 3 March 2026"])
def test_a_date_later_in_the_sentence_is_not_the_page_date(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


@pytest.mark.parametrize("text, want", [
    ("Updated 10:30 GMT, 7 December 2026", "2026-12-07"),
    ("Last updated: 12:00 PM, December 7, 2026", "2026-12-07"),
    ("Updated at 14:05 on 7 Dec 2026", "2026-12-07"),
    ("Last updated: the 7th of December 2026", "2026-12-07"),
    ("Updated on Sunday the 6th of December 2026", "2026-12-06"),
    ("Last updated: approximately 7 Dec 2026", "2026-12-07"),
    ("Оновлено: п'ятниця, 4 грудня 2026", "2026-12-04"),
    ("Atualizado em segunda-feira, 7 de dezembro de 2026", "2026-12-07"),
    ("게시일 2026.12.05", "2026-12-05"),
    ("작성일 2026.12.05 14:30", "2026-12-05"),
    ("发布时间：2026.12.05", "2026-12-05"),
])
def test_times_articles_hyphenated_weekdays_and_cjk_dots(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


def test_a_dotted_release_number_after_a_latin_label_still_is_not_a_date():
    assert core.page_date_signals("", {}, NOW, text="Updated 2024.10.12") == []


def test_cjk_release_tags_are_not_dates():
    text = "版本发布说明 版本发布说明 版本发布说明 版本发布说明 v2024.10.12 发布 v2025.03.01 发布"
    assert [m.group(0) for m in re.finditer(core._CJK_DOTTED, text)] == []
    for t in ["업데이트 2024.10.12 릴리스", "更新于 2025.3.1 版本"]:
        assert core.page_date_signals("", {}, NOW, text=t) == []


@pytest.mark.parametrize("text, want", [
    ("Posted in News, Events on 7 Dec 2026", "2026-12-07"),
    ("Updated: 2 days ago (7 Dec 2026)", "2026-12-07"),
    ("Last updated: Dec 2026, 3 Dec 2026", "2026-12-03"),
])
def test_categories_relative_times_and_month_years_before_a_date(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


@pytest.mark.parametrize("raw, want", [
    ("7.13.2026 then 2026-11-30", "2026-11-30"),
    ("12.25.2026 3 March 2026", "2026-03-03"),
    ("31/02/2026 3 March 2026", "2026-03-03"),
    ("2026/13/07 3 March 2026", "2026-03-03"),
])
def test_an_impossible_first_date_gives_way(raw, want):
    assert day(raw) == want


def test_capitalised_release_words_on_cjk_pages():
    text = "公告 2024.10.12 Version 发布 2025.03.01 Release"
    assert [m.group(0) for m in re.finditer(core._CJK_DOTTED, text)] == []


@pytest.mark.parametrize("raw", ["05/06/2026 - Monday 10:00 (2026-11-30)",
                                 "05/06/2026 - Mon 10:00 2026-11-30"])
def test_a_weekday_and_time_after_a_dash_is_not_a_range(raw):
    assert day(raw) == "2026-11-30"


def test_snapshot_date_label_with_today_is_a_clock():
    assert core.page_date_signals("", {}, NOW, text="Snapshot date: 12 Dec 2026") == []


@pytest.mark.parametrize("raw", ["05/06/2026 - Dec 2026", "05/06/2026 - 20 Dec 2026"])
def test_a_month_after_a_dash_is_still_a_range(raw):
    assert day(raw) is None


@pytest.mark.parametrize("text, want", [
    ("Updated 10:30:15 GMT, 7 Dec 2026", "2026-12-07"),
    ("Updated 3pm, 7 Dec 2026", "2026-12-07"),
    ("更新日：2026/12/7", "2026-12-07"),
    ("发布时间：2026-12-7", "2026-12-07"),
])
def test_seconds_bare_hours_and_cjk_year_first(text, want):
    got = [dt.strftime("%Y-%m-%d") for dt, _ in core.page_date_signals("", {}, NOW, text=text)]
    assert want in got


@pytest.mark.parametrize("text", ["Published: 3–5 December 2026", "Updated 3 - 5 Dec 2026",
                                  "Published: 30 Nov – 3 Dec 2026", "Published: Nov 30 - Dec 3, 2026"])
def test_a_range_after_a_label_still_gives_a_date(text):
    assert core.page_date_signals("", {}, NOW, text=text)


def test_two_digit_release_tags_on_cjk_pages():
    assert core.page_date_signals("", {}, NOW, text="更新于 2025-03-01 版本") == []
    raw = core._BARE_DATE_RE.findall("2024-10-12 릴리스 2025-03-01 릴리스 2025/06/01 버전")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("raw", ["05/06/2026 - Sala 3 (2026-11-30)", "05/06/2026 - Monday 9am 2026-11-30"])
def test_a_word_and_number_after_a_dash_is_not_a_range(raw):
    assert day(raw) == "2026-11-30"


@pytest.mark.parametrize("raw", ["2026-12-07 Veranstaltung", "2026/12/07 Building works",
                                 "2026-11-20 Very big news"])
def test_words_starting_like_release_words_keep_their_date(raw):
    assert day(raw)


@pytest.mark.parametrize("text", ["Published date: 7 Dec 2026", "Last updated date: 7 Dec 2026",
                                  "Published time: 7 Dec 2026", "Last updated: yesterday, 7 Dec 2026",
                                  "Updated: Today, 7 Dec 2026"])
def test_date_time_today_yesterday_before_a_labelled_date(text):
    assert core.page_date_signals("", {}, NOW, text=text)


def test_korean_spaced_dates_need_cjk_text():
    assert core._parse_date_loose("2026. 12. 7.", NOW, cjk=True).day == 7
    assert core._parse_date_loose("Founded in 2019. 5. 10. Members", NOW) is None
    raw = core._BARE_DATE_RE.findall("Top 10 of 2025. 1. 2. 3. lists")
    assert [r for r in raw if core._parse_date_loose(r, NOW)] == []


@pytest.mark.parametrize("text", ["Published: 2026-12-01 Release notes", "Last updated: 2026-12-01 build 412"])
def test_iso_dates_before_release_words_count(text):
    assert core.page_date_signals("", {}, NOW, text=text)


def test_korean_news_lists_read_on_cjk_pages():
    items = "2026. 12. 1. 소식 2026. 11. 20. 공지"
    raw = [m.group(0) for m in re.finditer(core._KO_SPACED, items)]
    days = {core._parse_date_loose(r, NOW, cjk=True).strftime("%Y-%m-%d") for r in raw}
    assert days == {"2026-12-01", "2026-11-20"}


@pytest.mark.parametrize("text", ["Updated: 10:30 ET, 7 Dec 2026", "Updated: Jane Doe, 7 Dec 2026",
                                  "Updated: News, 7 Dec 2026", "Published: 3 min read, Dec 7, 2026",
                                  "Updated: Week 49, 7 Dec 2026", "Updated: Q4 2026, 7 Dec 2026"])
def test_labels_read_what_main_read(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("raw", ["05/06/2026 - 2026 recap (2026-11-30)", "7/12/2026 - 9/12/2026 2026-11-30"])
def test_a_range_needs_its_end_to_be_the_next_date(raw):
    assert day(raw) == "2026-11-30"


@pytest.mark.parametrize("text", [
    "Posted so far: forty projects; founded 12 May 2019",
    "Updated: so the map shows elections held 30 November 2026",
    "Published: Sun Times story about our work on 3 March 2019",
    "Publications: Report, 3 March 2026",
    "Publicaties: Rapport, 3 maart 2026",
])
def test_words_that_only_look_like_weekdays_or_labels(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []


def test_release_word_before_a_cjk_number():
    text = "版本说明 版本说明 版本说明 版本说明 版本说明 Version 2024.10.12 and 版本 2025.03.01 2025.03.01-beta"
    assert list(core._cjk_dates(text)) == []
    assert core.page_date_signals("", {}, NOW, text="更新于 版本 2025.03.01") == []


@pytest.mark.parametrize("text", ["最新消息 2025.03.01发布", "2025.12.07에 발표", "本书出版 2025.03.01", "Kyiv 2025.03.01"])
def test_cjk_dates_against_words_and_publishing_words(text):
    assert list(core._cjk_dates(text))


@pytest.mark.parametrize("text", ["版本：2025.03.01", "Version: 2025.03.01", "第2版 2025.03.01"])
def test_a_release_word_with_a_colon(text):
    assert list(core._cjk_dates(text)) == []


@pytest.mark.parametrize("text", ["页面更新时间：2025年3月1日", "最后更新于 2025年3月1日", "작성일자: 2025.03.01"])
def test_cjk_labels_inside_longer_phrases(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("text", ["Actualizată: 3 martie 2026", "Publicată la 3 martie 2026",
                                  "Uppdaterades 3 mars 2026", "وتم التحديث في 3 مارس 2026",
                                  "更新日 ニュースリリース 2025.03.01", "更新日 プレスリリース 2025.03.01",
                                  "Updated: Wednesday the 16th of September 2026 at our annual meeting"])
def test_labels_and_captions_the_old_scorer_read(text):
    assert core.page_date_signals("", {}, NOW, text=text)


@pytest.mark.parametrize("text", ["更新于 版本：2025/03/01", "更新于 版本 2025-03-01", "更新于 2025-03-01-beta"])
def test_every_year_first_version_number_on_cjk_pages(text):
    assert core.page_date_signals("", {}, NOW, text=text) == []
