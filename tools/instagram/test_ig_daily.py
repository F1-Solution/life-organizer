# Run with: uv run --with pytest --with playwright pytest tools/instagram -q
from datetime import date, datetime, timedelta, timezone

from ig_daily import dm_records, is_blocked, newest_time, paused, pick_lot

ALLOW = ["Sebastian Hardy", "Chase AI", "Instagram user"]
EXCLUDED = ["Katya Coss"]


NOW = datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc)


def row(name: str, unread: bool = True, age: str = "1h") -> dict:
    return {"name": name, "preview": "", "age": age, "unread": unread}


def test_the_lot_takes_only_unread_allowlisted_threads_and_lists_new_accounts_for_approval():
    rows = [row("Katya Coss"), row("Sebastian Hardy | AI Marketing"), row("Chase AI", unread=False),
            row("Nuovo Bot AI"), row("Instagram user")]
    lot, to_approve = pick_lot(rows, ALLOW, EXCLUDED, {"Chase AI": NOW - timedelta(minutes=30)}, NOW, limit=15)
    # The approved name is passed on: the thread opener matches rows by prefix.
    assert lot == ["Sebastian Hardy", "Instagram user"]
    assert to_approve == ["Nuovo Bot AI"]


def test_the_lot_never_exceeds_the_daily_limit():
    rows = [row(f"Bot {i}") for i in range(20)]
    lot, _ = pick_lot(rows, [f"Bot {i}" for i in range(20)], [], {}, NOW, limit=15)
    assert len(lot) == 15


def test_instagram_limits_are_recognised_in_english_and_italian():
    assert is_blocked("Action Blocked\nTry again later")
    assert is_blocked("Abbiamo limitato alcune attività: riprova più tardi")
    assert not is_blocked("Chase sent an attachment.")


def test_after_a_block_the_job_skips_until_the_saved_date(tmp_path):
    f = tmp_path / "pausa.json"
    assert not paused(f, date(2026, 12, 2))
    f.write_text('{"fino_al": "2026-12-03"}', encoding="utf-8")
    assert paused(f, date(2026, 12, 3)) and not paused(f, date(2026, 12, 4))


def test_each_post_link_becomes_a_catalog_record_tagged_with_the_thread():
    rec = {"name": "Chase AI", "thread_url": "https://www.instagram.com/direct/t/1/",
           "urls": ["https://www.instagram.com/reel/AbC/", "https://www.instagram.com/reel/AbC/"],
           "letto_il": "2026-12-02T12:00:00+00:00"}
    out = dm_records(rec)
    assert len(out) == 1
    r = out[0]
    assert r["url"] == "https://instagram.com/reel/AbC" and r["fonti"] == ["instagram-dm"]
    assert r["contesti"] == [{"fonte": "instagram-dm", "data": "2026-12-02", "contesto": "Chase AI",
                              "ref": "https://www.instagram.com/direct/t/1/"}]


def test_threads_read_on_the_phone_still_enter_the_lot_when_newer_than_the_last_lot():
    last = {"Chase AI": NOW - timedelta(days=3), "Sebastian Hardy": NOW - timedelta(hours=5)}
    rows = [row("Chase AI", unread=False, age="1d"), row("Sebastian Hardy | AI Marketing", unread=False, age="1d")]
    lot, _ = pick_lot(rows, ALLOW, EXCLUDED, last, NOW)
    # Chase wrote after the last lot; Sebastian's message is older than the last time his thread was read.
    assert lot == ["Chase AI"]


def test_an_allowlisted_thread_never_read_by_the_job_is_read_once():
    lot, _ = pick_lot([row("Chase AI", unread=False, age="2w")], ALLOW, EXCLUDED, {}, NOW)
    assert lot == ["Chase AI"]


def test_recent_unknown_accounts_are_listed_for_approval_even_when_already_read():
    rows = [row("Dori AI", unread=False, age="1d"), row("Vecchio contatto", unread=False, age="3w")]
    _, to_approve = pick_lot(rows, ALLOW, EXCLUDED, {}, NOW)
    assert to_approve == ["Dori AI"]


def test_thread_ages_give_the_newest_possible_message_time():
    assert newest_time("17h", NOW) == NOW - timedelta(hours=17)
    assert newest_time("2d", NOW) == NOW - timedelta(days=2)
    assert newest_time("1w", NOW) == NOW - timedelta(weeks=1)
    assert newest_time("45m", NOW) == NOW - timedelta(minutes=45)
    assert newest_time("", NOW) is None
