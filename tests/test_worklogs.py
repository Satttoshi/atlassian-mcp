"""Tests for the Tempo worklog tools: the week guard, planning, mocked HTTP."""

import json
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastmcp import FastMCP

from jira_mcp import worklogs
from jira_mcp.client import JiraClient
from jira_mcp.config import ConfigError, Settings, Site, TempoSettings, parse_tempo
from jira_mcp.worklogs import (
    Entry,
    TempoClient,
    TempoError,
    Worklog,
    WorklogGuardError,
    assert_writable,
    current_week,
    parse_entries,
    plan_batch,
)

BERLIN = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
SITE = Site("example", "https://example.atlassian.net")
ME = "abc"
ISSUE_IDS = {"AC-1": 101, "AC-2": 102}
# Wednesday of the week Mon 2026-11-23 to Sun 2026-11-29.
NOW = datetime(2026, 11, 25, 15, 0, tzinfo=BERLIN)
PROJECTS = frozenset({"AC"})


def at(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BERLIN)


# -- the week guard -------------------------------------------------------------------


def test_week_starts_monday_midnight() -> None:
    week = current_week(at(2026, 11, 23, 0, 0), BERLIN)
    assert (week.monday, week.today) == (date(2026, 11, 23), date(2026, 11, 23))
    assert week.sunday == date(2026, 11, 29)


def test_week_ends_sunday_night() -> None:
    week = current_week(at(2026, 11, 29, 23, 59), BERLIN)
    assert (week.monday, week.today) == (date(2026, 11, 23), date(2026, 11, 29))
    assert_writable(date(2026, 11, 23), at(2026, 11, 29, 23, 59), BERLIN)


def test_monday_morning_locks_last_week() -> None:
    now = at(2026, 11, 30, 0, 0)
    with pytest.raises(WorklogGuardError, match="too far in the past|in the future"):
        assert_writable(date(2026, 11, 29), now, BERLIN)
    assert_writable(date(2026, 11, 30), now, BERLIN)


def test_last_sunday_and_next_monday_are_refused() -> None:
    for day in (date(2026, 11, 22), date(2026, 11, 30), date(2025, 11, 25)):
        with pytest.raises(
            WorklogGuardError, match="too far in the past|in the future"
        ):
            assert_writable(day, NOW, BERLIN)


def test_later_day_this_week_is_refused() -> None:
    with pytest.raises(WorklogGuardError, match="in the future"):
        assert_writable(date(2026, 11, 26), NOW, BERLIN)
    assert_writable(date(2026, 11, 25), NOW, BERLIN)


def test_week_across_the_year_change() -> None:
    # Friday 2027-01-01 belongs to the week starting Monday 2026-12-28.
    now = at(2027, 1, 1)
    assert current_week(now, BERLIN).monday == date(2026, 12, 28)
    assert_writable(date(2026, 12, 28), now, BERLIN)
    with pytest.raises(WorklogGuardError):
        assert_writable(date(2026, 12, 27), now, BERLIN)


@pytest.mark.parametrize(
    "switch_sunday", [date(2026, 3, 29), date(2026, 10, 25)], ids=["spring", "autumn"]
)
def test_week_on_daylight_saving_switch(switch_sunday: date) -> None:
    monday = date.fromordinal(switch_sunday.toordinal() - 6)
    for hour in (0, 1, 2, 3, 4, 23):
        now = at(switch_sunday.year, switch_sunday.month, switch_sunday.day, hour, 30)
        week = current_week(now, BERLIN)
        assert (week.monday, week.today) == (monday, switch_sunday)


def test_week_uses_configured_timezone_not_the_clock_offset() -> None:
    # Sunday 23:30 UTC is already Monday 00:30 in Berlin.
    now = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)
    assert current_week(now, BERLIN).monday == date(2026, 11, 30)
    assert current_week(now, UTC).monday == date(2026, 11, 23)


def test_naive_clock_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        current_week(datetime(2026, 11, 25, 12, 0), BERLIN)  # noqa: DTZ001


def test_past_weeks_open_earlier_weeks_but_never_the_future() -> None:
    week = current_week(NOW, BERLIN, past_weeks=1)
    assert (week.start, week.monday, week.sunday) == (
        date(2026, 11, 16),
        date(2026, 11, 23),
        date(2026, 11, 29),
    )
    assert_writable(date(2026, 11, 16), NOW, BERLIN, past_weeks=1)
    assert_writable(date(2026, 11, 22), NOW, BERLIN, past_weeks=1)
    with pytest.raises(WorklogGuardError, match="too far in the past"):
        assert_writable(date(2026, 11, 15), NOW, BERLIN, past_weeks=1)
    with pytest.raises(WorklogGuardError, match="in the future"):
        assert_writable(date(2026, 11, 26), NOW, BERLIN, past_weeks=1)
    with pytest.raises(ValueError, match="past_weeks must be 0 to 4"):
        current_week(NOW, BERLIN, past_weeks=5)


# -- entry validation -----------------------------------------------------------------


def entry(**overrides: Any) -> dict[str, Any]:
    return {
        "date": "2026-11-24",
        "issue_key": "AC-1",
        "hours": 1.5,
        "description": "Review",
    } | overrides


def test_parse_entries_accepts_valid_batch() -> None:
    parsed = parse_entries(
        [entry(), entry(issue_key="ac-2", hours=0.25)], PROJECTS, NOW, BERLIN
    )
    assert parsed == [
        Entry(date(2026, 11, 24), "AC-1", 5400, "Review"),
        Entry(date(2026, 11, 24), "AC-2", 900, "Review"),
    ]


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"date": "2026-11-20"}, "too far in the past"),
        ({"date": "2026-11-27"}, "in the future"),
        ({"date": "yesterday"}, "entry 2"),
        ({"hours": 0.1}, "quarter-hour"),
        ({"hours": 1.4}, "quarter-hour"),
        ({"hours": 0}, "quarter-hour"),
        ({"hours": "many"}, "entry 2"),
        ({"issue_key": "ZZ-1"}, "TEMPO_WORKLOG_PROJECTS"),
        ({"description": "  "}, "description is required"),
        ({"author": "someone"}, "unknown field"),
    ],
)
def test_one_bad_entry_rejects_the_batch(bad: dict[str, Any], message: str) -> None:
    with pytest.raises(WorklogGuardError, match=message):
        parse_entries(
            [entry(), entry(**({"issue_key": "AC-2"} | bad))], PROJECTS, NOW, BERLIN
        )


def test_missing_field_and_repeated_ticket_are_rejected() -> None:
    with pytest.raises(WorklogGuardError, match="missing field 'hours'"):
        parse_entries(
            [{"date": "2026-11-24", "issue_key": "AC-1", "description": "x"}],
            PROJECTS,
            NOW,
            BERLIN,
        )
    with pytest.raises(WorklogGuardError, match="appears twice"):
        parse_entries([entry(), entry(hours=2)], PROJECTS, NOW, BERLIN)
    with pytest.raises(ValueError, match="No entries"):
        parse_entries([], PROJECTS, NOW, BERLIN)


# -- planning -------------------------------------------------------------------------


def log(
    worklog_id: str,
    issue_id: int,
    day: str,
    hours: float,
    description: str = "Meeting",
    author: str = ME,
) -> Worklog:
    seconds = round(hours * 3600)
    return Worklog(
        worklog_id,
        issue_id,
        date.fromisoformat(day),
        seconds,
        description,
        author,
        seconds,
    )


def test_plan_skips_ticket_already_booked_that_day() -> None:
    existing = [log("1", 101, "2026-11-24", 2)]
    entries = [
        Entry(date(2026, 11, 24), "AC-1", 3600, "dup"),
        Entry(date(2026, 11, 24), "AC-2", 7200, "new"),
        Entry(date(2026, 11, 25), "AC-1", 3600, "other day"),
    ]
    plan = plan_batch(existing, entries, ISSUE_IDS, 8 * 3600)
    assert [e.description for e in plan.add] == ["new", "other day"]
    assert [e.description for e in plan.skipped] == ["dup"]
    assert plan.existing_seconds == {date(2026, 11, 24): 7200}
    assert plan.new_seconds == {date(2026, 11, 24): 7200, date(2026, 11, 25): 3600}


def test_plan_rejects_batch_over_daily_cap() -> None:
    existing = [log("1", 999, "2026-11-24", 6)]
    ok = [Entry(date(2026, 11, 24), "AC-1", 2 * 3600, "fits")]
    assert plan_batch(existing, ok, ISSUE_IDS, 8 * 3600).add == tuple(ok)
    over = [*ok, Entry(date(2026, 11, 24), "AC-2", 900, "too much")]
    with pytest.raises(WorklogGuardError, match="over the daily cap of 8 h"):
        plan_batch(existing, over, ISSUE_IDS, 8 * 3600)


# -- mocked Tempo and Jira ------------------------------------------------------------


def tempo_settings(**overrides: Any) -> TempoSettings:
    values: dict[str, Any] = {
        "api_token": "tempo-secret",
        "site": SITE,
        "projects": PROJECTS,
    } | overrides
    return TempoSettings(**values)


def raw(worklog: Worklog) -> dict[str, Any]:
    return {
        "tempoWorklogId": int(worklog.id),
        "issue": {"id": worklog.issue_id},
        "timeSpentSeconds": worklog.seconds,
        "billableSeconds": worklog.billable_seconds,
        "startDate": worklog.day.isoformat(),
        "startTime": worklog.start_time,
        "description": worklog.description,
        "author": {"accountId": worklog.author},
        "attributes": {
            "values": [{"key": k, "value": v} for k, v in worklog.attributes]
        },
    }


ATTRIBUTES = [
    {
        "key": "_Competence_",
        "name": "Competence",
        "type": "STATIC_LIST",
        "required": True,
        "values": ["DevWeb"],
        "names": {"DevWeb": "Development - Web"},
    }
]


class FakeTempo:
    """An in-memory Tempo: serves stored worklogs and records every write."""

    def __init__(
        self, stored: list[Worklog], approval: str | int | dict[int, str] = "OPEN"
    ) -> None:
        self.stored = {w.id: raw(w) for w in stored}
        self.approval = approval
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.reads: list[httpx.Request] = []
        self.fail_after: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tempo-secret"
        path = request.url.path.removeprefix("/4")
        if request.method == "GET":
            self.reads.append(request)
            if path.startswith("/worklogs/user/"):
                return httpx.Response(200, json={"results": list(self.stored.values())})
            if path == "/work-attributes":
                return httpx.Response(200, json={"results": ATTRIBUTES})
            if path.startswith("/timesheet-approvals/user/"):
                if isinstance(self.approval, int):
                    return httpx.Response(self.approval, text="no")
                # Like Tempo: a date is answered with its (monthly) period.
                day = date.fromisoformat(request.url.params["from"])
                assert "to" not in request.url.params
                first = day.replace(day=1)
                last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
                status = (
                    self.approval[day.month]
                    if isinstance(self.approval, dict)
                    else self.approval
                )
                return httpx.Response(
                    200,
                    json={
                        "period": {"from": first.isoformat(), "to": last.isoformat()},
                        "status": {"key": status},
                    },
                )
            worklog = self.stored.get(path.rsplit("/", 1)[-1])
            if worklog is None:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, json=worklog)
        body = json.loads(request.content)
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            return httpx.Response(500, text="boom")
        self.writes.append((request.method, path, body))
        worklog_id = (
            path.rsplit("/", 1)[-1]
            if request.method == "PUT"
            else str(900 + len(self.writes))
        )
        self.stored[worklog_id] = {
            "tempoWorklogId": int(worklog_id),
            "issue": {"id": body["issueId"]},
            "timeSpentSeconds": body["timeSpentSeconds"],
            "startDate": body["startDate"],
            "startTime": body["startTime"],
            "description": body["description"],
            "author": {"accountId": body["authorAccountId"]},
            "attributes": {"values": body.get("attributes", [])},
        }
        return httpx.Response(200, json=self.stored[worklog_id])


def jira_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/rest/api/3/myself":
        return httpx.Response(200, json={"accountId": ME, "displayName": "Ada"})
    if path == "/rest/api/3/search/jql":
        return httpx.Response(
            200,
            json={"issues": [{"id": str(i), "key": k} for k, i in ISSUE_IDS.items()]},
        )
    key = path.rsplit("/", 1)[-1]
    if request.method == "GET" and key in ISSUE_IDS:
        return httpx.Response(200, json={"id": str(ISSUE_IDS[key]), "key": key})
    return httpx.Response(404, json={})


def clients(
    fake: FakeTempo, now: datetime = NOW, **overrides: Any
) -> tuple[TempoClient, JiraClient]:
    tempo = TempoClient(
        tempo_settings(**overrides),
        http=httpx.AsyncClient(transport=httpx.MockTransport(fake)),
        clock=lambda: now,
    )
    settings = Settings(
        email="ada@x.io",
        sites=(SITE,),
        cloud_id=None,
        env_file_found=True,
        api_token="read-secret",
    )
    jira = JiraClient(
        settings, http=httpx.AsyncClient(transport=httpx.MockTransport(jira_handler))
    )
    return tempo, jira


MEETING = log("1", 999, "2026-11-24", 2)
TOOL_LOG = log("2", 101, "2026-11-24", 1, "Review [cc]")


async def test_get_week_reads_only_the_current_week() -> None:
    foreign = log("3", 102, "2026-11-24", 4, author="someone-else")
    stale = log("4", 102, "2026-11-20", 4)
    fake = FakeTempo([MEETING, TOOL_LOG, foreign, stale])
    tempo, jira = clients(fake)
    text = await worklogs.get_week_worklogs_impl(tempo, jira)
    listing = next(r for r in fake.reads if "/worklogs/user/" in r.url.path)
    assert listing.url.path.endswith(f"/worklogs/user/{ME}")
    assert dict(listing.url.params) | {"limit": "", "offset": ""} == {
        "from": "2026-11-23",
        "to": "2026-11-29",
        "limit": "",
        "offset": "",
    }
    assert "Tempo worklogs, 2026-11-23 to 2026-11-29 (Europe/Berlin)" in text
    assert "**Timesheet approval:** OPEN" in text
    assert "## Tue 2026-11-24: 3 h (5 h missing to 8 h)" in text
    assert "- AC-1: 1 h, Review [cc] (worklog 2, tool-created)" in text
    assert "- issue 999: 2 h, Meeting (worklog 1, manual)" in text
    assert "## Mon 2026-11-23: 0 h (8 h missing to 8 h)" in text
    assert "worklog 3" not in text and "worklog 4" not in text
    assert "2026-11-26" not in text


async def test_log_is_a_dry_run_by_default() -> None:
    fake = FakeTempo([MEETING])
    tempo, jira = clients(fake)
    text = await worklogs.log_week_work_impl(tempo, jira, [entry()])
    assert fake.writes == []
    assert "Dry run, nothing written" in text
    assert "- Tue 2026-11-24 AC-1: 1.5 h, Review" in text
    assert "- Tue 2026-11-24: 2 h existing + 1.5 h new = 3.5 h" in text


async def test_log_with_confirm_writes_and_reads_back() -> None:
    fake = FakeTempo([MEETING, TOOL_LOG])
    tempo, jira = clients(fake, attributes=(("_Account_", "ACME"),))
    text = await worklogs.log_week_work_impl(
        tempo,
        jira,
        [entry(), entry(issue_key="AC-2", hours=2, date="2026-11-25")],
        confirm=True,
    )
    assert fake.writes == [
        (
            "POST",
            "/worklogs",
            {
                "authorAccountId": ME,
                "issueId": 102,
                "startDate": "2026-11-25",
                "startTime": "09:00:00",
                "timeSpentSeconds": 7200,
                "description": "Review [cc]",
                "attributes": [{"key": "_Account_", "value": "ACME"}],
            },
        )
    ]
    assert "Booked 1 worklog(s), skipped 1." in text
    assert "## Wed 2026-11-25: 2 h (6 h missing to 8 h)" in text


@pytest.mark.parametrize(
    "bad",
    [
        {"date": "2026-11-20"},
        {"date": "2026-11-26"},
        {"hours": 7},
        {"issue_key": "ZZ-9"},
    ],
)
async def test_log_writes_nothing_when_one_entry_is_bad(bad: dict[str, Any]) -> None:
    fake = FakeTempo([MEETING])
    tempo, jira = clients(fake)
    batch = [entry(date="2026-11-23"), entry(**({"issue_key": "AC-2"} | bad))]
    with pytest.raises(WorklogGuardError):
        await worklogs.log_week_work_impl(tempo, jira, batch, confirm=True)
    assert fake.writes == []


@pytest.mark.parametrize("state", ["IN_REVIEW", "APPROVED"])
async def test_submitted_or_approved_timesheet_is_refused(state: str) -> None:
    fake = FakeTempo([TOOL_LOG], approval=state)
    tempo, jira = clients(fake)
    with pytest.raises(WorklogGuardError, match=f"is {state}, not open"):
        await worklogs.log_week_work_impl(tempo, jira, [entry()], confirm=True)
    with pytest.raises(WorklogGuardError, match="not open"):
        await worklogs.update_week_worklog_impl(tempo, jira, "2", hours=2)
    assert fake.writes == []


async def test_approved_month_blocks_only_its_own_days() -> None:
    # Tuesday 2026-12-01: Monday still belongs to the approved November.
    fake = FakeTempo([], approval={11: "APPROVED", 12: "OPEN"})
    tempo, jira = clients(fake, now=at(2026, 12, 1))
    with pytest.raises(WorklogGuardError, match="2026-11-01 to 2026-11-30 is APPROVED"):
        await worklogs.log_week_work_impl(
            tempo, jira, [entry(date="2026-11-30")], confirm=True
        )
    text = await worklogs.log_week_work_impl(
        tempo, jira, [entry(date="2026-12-01")], confirm=True
    )
    assert [w[2]["startDate"] for w in fake.writes] == ["2026-12-01"]
    assert (
        "**Timesheet approval:** 2026-11-01 to 2026-11-30: APPROVED; "
        "2026-12-01 to 2026-12-31: OPEN"
    ) in text


async def test_unreadable_approval_state_does_not_block() -> None:
    fake = FakeTempo([], approval=403)
    tempo, jira = clients(fake)
    text = await worklogs.log_week_work_impl(tempo, jira, [entry()], confirm=True)
    assert len(fake.writes) == 1
    assert "**Timesheet approval:** unknown" in text


async def test_failure_midway_reports_what_was_written() -> None:
    fake = FakeTempo([])
    fake.fail_after = 1
    tempo, jira = clients(fake)
    batch = [entry(), entry(issue_key="AC-2")]
    with pytest.raises(TempoError, match="Stopped after writing 1 of 2"):
        await worklogs.log_week_work_impl(tempo, jira, batch, confirm=True)


async def test_update_changes_hours_and_keeps_date_and_ticket() -> None:
    fake = FakeTempo([MEETING, TOOL_LOG])
    tempo, jira = clients(fake)
    text = await worklogs.update_week_worklog_impl(
        tempo, jira, 2, hours=2.5, description="Review and fixes"
    )
    assert fake.writes == [
        (
            "PUT",
            "/worklogs/2",
            {
                "authorAccountId": ME,
                "issueId": 101,
                "startDate": "2026-11-24",
                "startTime": "09:00:00",
                "timeSpentSeconds": 9000,
                "billableSeconds": 9000,
                "description": "Review and fixes [cc]",
            },
        )
    ]
    assert "Updated worklog 2." in text


async def test_update_refuses_manual_old_foreign_and_over_cap() -> None:
    old = log("5", 101, "2026-11-20", 1, "Old [cc]")
    foreign = log("6", 101, "2026-11-24", 1, "Theirs [cc]", author="someone-else")
    fake = FakeTempo([MEETING, TOOL_LOG, old, foreign])
    tempo, jira = clients(fake)
    with pytest.raises(WorklogGuardError, match=r"no \[cc\] marker"):
        await worklogs.update_week_worklog_impl(tempo, jira, "1", hours=1)
    for worklog_id in ("5", "6", "404"):
        with pytest.raises(WorklogGuardError, match="not one of your worklogs"):
            await worklogs.update_week_worklog_impl(tempo, jira, worklog_id, hours=1)
    with pytest.raises(WorklogGuardError, match="over the daily cap"):
        await worklogs.update_week_worklog_impl(tempo, jira, "2", hours=6.25)
    with pytest.raises(ValueError, match="Nothing to update"):
        await worklogs.update_week_worklog_impl(tempo, jira, "2")
    assert fake.writes == []


async def test_configured_past_week_is_readable_and_writable() -> None:
    last_week = log("7", 101, "2026-11-20", 1, "Old [cc]")
    fake = FakeTempo([last_week])
    tempo, jira = clients(fake, writable_past_weeks=1)
    batch = [entry(date="2026-11-19"), entry(date="2026-11-20")]
    text = await worklogs.log_week_work_impl(tempo, jira, batch, confirm=True)
    listing = next(r for r in fake.reads if "/worklogs/user/" in r.url.path)
    assert listing.url.params["from"] == "2026-11-16"
    assert [w[2]["startDate"] for w in fake.writes] == ["2026-11-19"]
    assert "**Writable days:** 2026-11-16 to 2026-11-25" in text
    await worklogs.update_week_worklog_impl(tempo, jira, "7", hours=2)
    with pytest.raises(WorklogGuardError, match="too far in the past"):
        await worklogs.log_week_work_impl(tempo, jira, [entry(date="2026-11-15")])


async def test_check_report_shows_auth_status_without_writing() -> None:
    tagged = Worklog(
        "8",
        999,
        date(2026, 11, 24),
        900,
        "Daily",
        ME,
        900,
        attributes=(("_Competence_", "DevWeb"), ("_Activity_", "Working")),
    )
    fake = FakeTempo([MEETING, tagged])
    tempo, jira = clients(fake)
    report = await worklogs.check_report(tempo, jira)
    assert "Connected with TEMPO_API_TOKEN" in report
    assert "**Timesheet approval:** OPEN" in report
    assert "- key `_Competence_`: Competence (STATIC_LIST, required)" in report
    assert "  - value `DevWeb`: Development - Web" in report
    assert "`TEMPO_WORK_ATTRIBUTES=_Competence_=DevWeb,_Activity_=Working`" in report

    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad token")

    rejected = TempoClient(
        tempo_settings(),
        http=httpx.AsyncClient(transport=httpx.MockTransport(unauthorized)),
        clock=lambda: NOW,
    )
    report = await worklogs.check_report(rejected, jira)
    assert "**Not connected:** 401 Unauthorized" in report
    assert fake.writes == []


async def test_empty_marker_books_untagged_and_disables_updates() -> None:
    fake = FakeTempo([TOOL_LOG])
    tempo, jira = clients(fake, marker="")
    text = await worklogs.log_week_work_impl(
        tempo, jira, [entry(issue_key="AC-2")], confirm=True
    )
    assert fake.writes[0][2]["description"] == "Review"
    assert "(worklog 2)" in text and "manual" not in text
    with pytest.raises(WorklogGuardError, match="TEMPO_WORKLOG_MARKER is empty"):
        await worklogs.update_week_worklog_impl(tempo, jira, "2", hours=2)
    assert len(fake.writes) == 1
    mcp: FastMCP = FastMCP(name="t")
    worklogs.register(mcp, tempo, lambda: jira)
    names = {tool.name for tool in await mcp.list_tools()}
    assert names == {"get_week_worklogs", "log_week_work"}
    assert "can't be deleted or changed" in (mcp.instructions or "")


def test_marker_unset_is_default_and_empty_is_none() -> None:
    default = parse_tempo(ENV, (SITE,))
    empty = parse_tempo(ENV | {"TEMPO_WORKLOG_MARKER": " "}, (SITE,))
    assert default is not None and default.marker == "[cc]"
    assert empty is not None and empty.marker == ""


# -- the client's own guard -----------------------------------------------------------


async def test_client_refuses_writes_outside_the_week_on_its_own() -> None:
    fake = FakeTempo([log("5", 101, "2026-11-20", 1, "Old [cc]"), MEETING])
    tempo, _ = clients(fake)
    for day in (date(2026, 11, 22), date(2026, 11, 26), date(2026, 11, 30)):
        with pytest.raises(WorklogGuardError):
            await tempo.create(ME, 101, Entry(day, "AC-1", 3600, "x"))
    with pytest.raises(WorklogGuardError, match="too far in the past|in the future"):
        await tempo.update(ME, "5", 3600, None)
    with pytest.raises(WorklogGuardError, match="marker"):
        await tempo.update(ME, "1", 3600, None)
    with pytest.raises(WorklogGuardError, match="not your own"):
        await tempo.update("someone-else", "1", 3600, None)
    assert fake.writes == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/worklogs/2"),
        ("POST", "/worklogs/search"),
        ("PUT", "/worklogs/2/attributes"),
        ("POST", "/timesheet-approvals/user/abc/submit"),
        ("PATCH", "/worklogs/2"),
    ],
)
async def test_client_blocks_every_other_write(method: str, path: str) -> None:
    fake = FakeTempo([TOOL_LOG])
    tempo, _ = clients(fake)
    with pytest.raises(WorklogGuardError, match="not an allowed write"):
        await tempo._request(method, path, json_body={"startDate": "2026-11-24"})
    with pytest.raises(WorklogGuardError, match="no valid startDate"):
        await tempo._request("POST", "/worklogs", json_body={})
    assert fake.writes == []


async def test_week_is_read_from_the_clock_at_each_call() -> None:
    fake = FakeTempo([])
    moment = [NOW]
    tempo, jira = clients(fake)
    tempo._clock = lambda: moment[0]
    await worklogs.log_week_work_impl(tempo, jira, [entry()], confirm=True)
    moment[0] = at(2026, 11, 30, 0, 0)
    with pytest.raises(WorklogGuardError, match="too far in the past|in the future"):
        await worklogs.log_week_work_impl(tempo, jira, [entry()], confirm=True)
    assert len(fake.writes) == 1


# -- config and registration ----------------------------------------------------------

ENV = {
    "TEMPO_WORKLOG_ENABLED": "1",
    "TEMPO_API_TOKEN": "t",
    "TEMPO_WORKLOG_PROJECTS": "ac, om",
}
OTHER = Site("other", "https://other.atlassian.net")


def test_tempo_is_off_unless_enabled() -> None:
    assert parse_tempo({}, (SITE,)) is None
    assert parse_tempo(ENV | {"TEMPO_WORKLOG_ENABLED": "0"}, (SITE,)) is None


@pytest.mark.parametrize(
    "ref",
    ["other", "other.atlassian.net", "https://other.atlassian.net/", "OTHER"],
)
def test_tempo_site_by_name_host_or_url(ref: str) -> None:
    tempo = parse_tempo(ENV | {"TEMPO_JIRA_SITE": ref}, (SITE, OTHER))
    assert tempo is not None and tempo.site == OTHER


def test_tempo_defaults_and_overrides() -> None:
    default = parse_tempo(ENV, (SITE, OTHER))
    assert default == TempoSettings(
        api_token="t", site=SITE, projects=frozenset({"AC", "OM"})
    )
    assert (default.timezone, default.daily_cap_hours, default.marker) == (
        "Europe/Berlin",
        8.0,
        "[cc]",
    )
    custom = parse_tempo(
        ENV
        | {
            "TEMPO_JIRA_SITE": "other",
            "TEMPO_WRITABLE_PAST_WEEKS": "2",
            "TEMPO_TIMEZONE": "America/New_York",
            "TEMPO_DAILY_CAP_HOURS": "10",
            "TEMPO_DAILY_TARGET_HOURS": "7,5",
            "TEMPO_WORKLOG_MARKER": "[bot]",
            "TEMPO_WORK_ATTRIBUTES": "_Account_=ACME, _Type_=dev",
        },
        (SITE, OTHER),
    )
    assert custom == TempoSettings(
        api_token="t",
        site=OTHER,
        projects=frozenset({"AC", "OM"}),
        writable_past_weeks=2,
        timezone="America/New_York",
        daily_cap_hours=10.0,
        daily_target_hours=7.5,
        marker="[bot]",
        attributes=(("_Account_", "ACME"), ("_Type_", "dev")),
    )


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"TEMPO_API_TOKEN": ""}, "needs TEMPO_API_TOKEN"),
        ({"TEMPO_WORKLOG_PROJECTS": ""}, "TEMPO_WORKLOG_PROJECTS"),
        ({"TEMPO_DAILY_CAP_HOURS": "12"}, "at most 10"),
        ({"TEMPO_DAILY_CAP_HOURS": "lots"}, "number of hours"),
        ({"TEMPO_TIMEZONE": "Mars/Olympus"}, "not a known timezone"),
        ({"TEMPO_JIRA_SITE": "nowhere"}, "not one of the sites"),
        ({"TEMPO_WORK_ATTRIBUTES": "broken"}, "not key=value"),
        ({"TEMPO_WRITABLE_PAST_WEEKS": "5"}, "from 0 to 4"),
        ({"TEMPO_WRITABLE_PAST_WEEKS": "-1"}, "from 0 to 4"),
        ({"TEMPO_WRITABLE_PAST_WEEKS": "yes"}, "from 0 to 4"),
    ],
)
def test_tempo_config_errors(override: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_tempo(ENV | override, (SITE,))


async def test_register_adds_three_tools_and_no_delete() -> None:
    mcp: FastMCP = FastMCP(name="t", instructions="base")
    tempo, jira = clients(FakeTempo([]))
    worklogs.register(mcp, tempo, lambda: jira)
    names = {tool.name for tool in await mcp.list_tools()}
    assert names == {"get_week_worklogs", "log_week_work", "update_week_worklog"}
    instructions = mcp.instructions or ""
    assert "current week only" in instructions
    assert "ONLY when the user explicitly asks" in instructions
    for tool in await mcp.list_tools():
        assert "only when the user explicitly" in (tool.description or "")
