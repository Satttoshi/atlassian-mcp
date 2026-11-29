"""Opt-in Tempo worklog tools, limited to the current week by default.

Registered only when TEMPO_WORKLOG_ENABLED=1. Every write is checked against
the writable window (Monday of the current week up to today, in the configured
timezone, by the server clock) in the tool logic and again in TempoClient right
before it is sent. TEMPO_WRITABLE_PAST_WEEKS can open up to 4 earlier weeks; no
tool parameter can, and future days are always refused. Nothing can be
deleted, and only worklogs carrying the marker can be changed.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .client import DEFAULT_TIMEOUT, MYSELF_PATH, AtlassianError, JiraClient
from .config import TEMPO_MAX_PAST_WEEKS, ConfigError, TempoSettings
from .render import normalize_issue_key

logger = logging.getLogger(__name__)

QUARTER_HOUR = 900
DEFAULT_START_TIME = "09:00:00"
BASE_URL = "https://api.tempo.io/4"
PAGE_SIZE = 1000
OPEN = "OPEN"
UNKNOWN = "unknown"
MAX_APPROVAL_PERIODS = 12

WRITE_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/worklogs$")),
    ("PUT", re.compile(r"^/worklogs/\d+$")),
)


class WorklogGuardError(ValueError):
    """A worklog request outside what these tools may touch."""


class TempoError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# -- the week guard (pure) ----------------------------------------------------------


@dataclass(frozen=True)
class Week:
    # Monday of the earliest writable week; the current week's unless past
    # weeks are opened by configuration.
    start: date
    monday: date
    today: date

    @property
    def sunday(self) -> date:
        return self.monday + timedelta(days=6)

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.sunday

    def writable(self, day: date) -> bool:
        return self.start <= day <= self.today


def current_week(now: datetime, tz: ZoneInfo, past_weeks: int = 0) -> Week:
    if now.tzinfo is None:
        raise ValueError("The clock must return a timezone-aware datetime.")
    if not 0 <= past_weeks <= TEMPO_MAX_PAST_WEEKS:
        raise ValueError(f"past_weeks must be 0 to {TEMPO_MAX_PAST_WEEKS}.")
    today = now.astimezone(tz).date()
    monday = today - timedelta(days=today.weekday())
    return Week(start=monday - timedelta(weeks=past_weeks), monday=monday, today=today)


def assert_writable(
    day: date, now: datetime, tz: ZoneInfo, past_weeks: int = 0
) -> None:
    """Writes are allowed from Monday of the current week (or of an earlier
    week, if past weeks are opened) up to today."""
    week = current_week(now, tz, past_weeks)
    if week.writable(day):
        return
    reason = "is in the future" if day > week.today else "is too far in the past"
    span = "the current week" if not past_weeks else f"{past_weeks} week(s) back"
    raise WorklogGuardError(
        f"{day.isoformat()} {reason}. Worklogs can only be written for "
        f"{week.start.isoformat()} to {week.today.isoformat()} (Monday of "
        f"{span} up to today, {tz.key})"
    )


# -- data ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Worklog:
    id: str
    issue_id: int
    day: date
    seconds: int
    description: str
    author: str
    billable_seconds: int
    start_time: str = DEFAULT_START_TIME
    attributes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Approval:
    """The approval state of one timesheet period (e.g. a month)."""

    start: date
    end: date
    status: str


@dataclass(frozen=True)
class Entry:
    day: date
    issue_key: str
    seconds: int
    description: str


@dataclass(frozen=True)
class Plan:
    add: tuple[Entry, ...]
    # Entries whose ticket already has a worklog that day.
    skipped: tuple[Entry, ...]
    existing_seconds: dict[date, int]
    new_seconds: dict[date, int]


def parse_worklog(raw: dict[str, Any]) -> Worklog:
    seconds = int(raw["timeSpentSeconds"])
    attributes = (raw.get("attributes") or {}).get("values") or []
    return Worklog(
        id=str(raw["tempoWorklogId"]),
        issue_id=int(raw["issue"]["id"]),
        day=date.fromisoformat(str(raw["startDate"])),
        seconds=seconds,
        description=str(raw.get("description") or ""),
        author=str((raw.get("author") or {}).get("accountId") or ""),
        billable_seconds=int(raw.get("billableSeconds", seconds)),
        start_time=str(raw.get("startTime") or DEFAULT_START_TIME),
        attributes=tuple((str(a["key"]), str(a["value"])) for a in attributes),
    )


def hours_to_seconds(hours: float) -> int:
    seconds = round(float(hours) * 3600)
    if seconds < QUARTER_HOUR or seconds % QUARTER_HOUR:
        raise ValueError(
            f"{hours} h is not valid: use quarter-hour steps, at least 0.25."
        )
    return seconds


def fmt_hours(seconds: int) -> str:
    return f"{seconds / 3600:g} h"


def parse_entries(
    raw_entries: list[dict[str, Any]],
    projects: frozenset[str],
    now: datetime,
    tz: ZoneInfo,
    past_weeks: int = 0,
) -> list[Entry]:
    """Validate the whole batch; one bad entry rejects all of it."""
    if not raw_entries:
        raise ValueError("No entries passed.")
    entries: list[Entry] = []
    problems: list[str] = []
    for index, raw in enumerate(raw_entries, start=1):
        try:
            unknown = set(raw) - {"date", "issue_key", "hours", "description"}
            if unknown:
                raise ValueError(f"unknown field(s) {', '.join(sorted(unknown))}")
            day = date.fromisoformat(str(raw["date"]))
            assert_writable(day, now, tz, past_weeks)
            key = normalize_issue_key(str(raw["issue_key"]))
            project = key.rsplit("-", 1)[0]
            if project not in projects:
                raise ValueError(
                    f"project {project} is not in TEMPO_WORKLOG_PROJECTS "
                    f"({', '.join(sorted(projects))})"
                )
            description = str(raw.get("description") or "").strip()
            if not description:
                raise ValueError("a description is required")
            entries.append(Entry(day, key, hours_to_seconds(raw["hours"]), description))
        except KeyError as exc:
            problems.append(f"entry {index}: missing field {exc}")
        except (ValueError, TypeError) as exc:
            problems.append(f"entry {index}: {exc}")
    seen: set[tuple[date, str]] = set()
    for entry in entries:
        if (entry.day, entry.issue_key) in seen:
            problems.append(
                f"{entry.issue_key} appears twice for {entry.day.isoformat()}"
            )
        seen.add((entry.day, entry.issue_key))
    if problems:
        raise WorklogGuardError(
            "Batch rejected, nothing written: " + "; ".join(problems) + "."
        )
    return entries


def plan_batch(
    existing: list[Worklog],
    entries: list[Entry],
    issue_ids: dict[str, int],
    cap_seconds: int,
) -> Plan:
    """Skip entries whose ticket is already booked that day; enforce the cap."""
    booked = {(w.day, w.issue_id) for w in existing}
    add = [e for e in entries if (e.day, issue_ids[e.issue_key]) not in booked]
    skipped = [e for e in entries if e not in add]
    existing_seconds: dict[date, int] = {}
    for worklog in existing:
        existing_seconds[worklog.day] = (
            existing_seconds.get(worklog.day, 0) + worklog.seconds
        )
    new_seconds: dict[date, int] = {}
    for entry in add:
        new_seconds[entry.day] = new_seconds.get(entry.day, 0) + entry.seconds
    over = [
        f"{day.isoformat()}: {fmt_hours(existing_seconds.get(day, 0))} existing + "
        f"{fmt_hours(seconds)} new"
        for day, seconds in sorted(new_seconds.items())
        if existing_seconds.get(day, 0) + seconds > cap_seconds
    ]
    if over:
        raise WorklogGuardError(
            f"Batch rejected, nothing written: over the daily cap of "
            f"{fmt_hours(cap_seconds)} on {'; '.join(over)}."
        )
    return Plan(tuple(add), tuple(skipped), existing_seconds, new_seconds)


# -- Tempo client -------------------------------------------------------------------


def _system_clock() -> datetime:
    return datetime.now().astimezone()


class TempoClient:
    """Tempo REST v4 client that can read, create and update, never delete.

    Every write is re-checked here against the writable window, whatever the
    caller did before.
    """

    def __init__(
        self,
        settings: TempoSettings,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] = _system_clock,
    ) -> None:
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)
        self._clock = clock
        self._http = http or httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT, headers={"Accept": "application/json"}
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def now(self) -> datetime:
        return self._clock()

    def week(self) -> Week:
        return current_week(self.now(), self.tz, self.settings.writable_past_weeks)

    def assert_writable(self, day: date) -> None:
        assert_writable(day, self.now(), self.tz, self.settings.writable_past_weeks)

    async def week_worklogs(self, account_id: str) -> tuple[Week, list[Worklog]]:
        week = self.week()
        worklogs: list[Worklog] = []
        offset = 0
        while True:
            data = await self._request(
                "GET",
                f"/worklogs/user/{account_id}",
                params={
                    "from": week.start.isoformat(),
                    "to": week.sunday.isoformat(),
                    "limit": PAGE_SIZE,
                    "offset": offset,
                },
            )
            results = list((data or {}).get("results") or [])
            worklogs.extend(parse_worklog(raw) for raw in results)
            if len(results) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        mine = [w for w in worklogs if week.contains(w.day) and w.author == account_id]
        return week, sorted(mine, key=lambda w: (w.day, w.start_time, w.id))

    async def work_attributes(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/work-attributes")
        return list((data or {}).get("results") or [])

    async def approvals(self, account_id: str) -> list[Approval]:
        """The approval periods covering the writable days; empty if Tempo
        won't say. Tempo answers a date with the period that contains it."""
        week = self.week()
        periods: list[Approval] = []
        day = week.start
        while day <= week.today and len(periods) < MAX_APPROVAL_PERIODS:
            try:
                data = await self._request(
                    "GET",
                    f"/timesheet-approvals/user/{account_id}",
                    params={"from": day.isoformat()},
                )
            except TempoError as exc:
                if exc.status_code in (403, 404):
                    logger.info("Tempo approval state unavailable: %s", exc)
                    return []
                raise
            period = (data or {}).get("period") or {}
            status = str(((data or {}).get("status") or {}).get("key") or "").upper()
            try:
                approval = Approval(
                    date.fromisoformat(str(period.get("from"))),
                    date.fromisoformat(str(period.get("to"))),
                    status,
                )
            except ValueError:
                return []
            if not status or not approval.start <= day <= approval.end:
                return []
            periods.append(approval)
            day = approval.end + timedelta(days=1)
        return periods

    async def create(self, account_id: str, issue_id: int, entry: Entry) -> Worklog:
        body: dict[str, Any] = {
            "authorAccountId": account_id,
            "issueId": issue_id,
            "startDate": entry.day.isoformat(),
            "startTime": DEFAULT_START_TIME,
            "timeSpentSeconds": entry.seconds,
            "description": self.marked(entry.description),
        }
        if self.settings.attributes:
            body["attributes"] = [
                {"key": key, "value": value} for key, value in self.settings.attributes
            ]
        return parse_worklog(await self._request("POST", "/worklogs", json_body=body))

    async def update(
        self,
        account_id: str,
        worklog_id: str,
        seconds: int | None,
        description: str | None,
    ) -> Worklog:
        """Change time or text of a tool-created worklog; its date never moves."""
        if not str(worklog_id).isdigit():
            raise WorklogGuardError(f"'{worklog_id}' is not a worklog ID.")
        stored = parse_worklog(await self._request("GET", f"/worklogs/{worklog_id}"))
        self.assert_writable(stored.day)
        if stored.author != account_id:
            raise WorklogGuardError(f"Worklog {worklog_id} is not your own.")
        if not self.settings.marker:
            raise WorklogGuardError(
                "Worklogs can't be changed: TEMPO_WORKLOG_MARKER is empty, so "
                "tool-created worklogs can't be told apart from manual ones."
            )
        if self.settings.marker not in stored.description:
            raise WorklogGuardError(
                f"Worklog {worklog_id} was not created by this tool (no "
                f"{self.settings.marker} marker), so it can't be changed here."
            )
        new_seconds = stored.seconds if seconds is None else seconds
        billable = (
            new_seconds
            if stored.billable_seconds == stored.seconds
            else min(stored.billable_seconds, new_seconds)
        )
        body: dict[str, Any] = {
            "authorAccountId": account_id,
            "issueId": stored.issue_id,
            "startDate": stored.day.isoformat(),
            "startTime": stored.start_time,
            "timeSpentSeconds": new_seconds,
            "billableSeconds": billable,
            "description": (
                stored.description if description is None else self.marked(description)
            ),
        }
        if stored.attributes:
            body["attributes"] = [
                {"key": key, "value": value} for key, value in stored.attributes
            ]
        return parse_worklog(
            await self._request("PUT", f"/worklogs/{worklog_id}", json_body=body)
        )

    def marked(self, description: str) -> str:
        marker = self.settings.marker
        text = description.strip()
        return text if not marker or marker in text else f"{text} {marker}"

    def _check_allowed(
        self, method: str, path: str, json_body: dict[str, Any] | None
    ) -> None:
        if method == "GET":
            return
        if not any(m == method and p.match(path) for m, p in WRITE_ROUTES):
            raise WorklogGuardError(f"Blocked {method} {path}: not an allowed write.")
        try:
            day = date.fromisoformat(str((json_body or {}).get("startDate")))
        except ValueError:
            raise WorklogGuardError(
                f"Blocked {method} {path}: no valid startDate."
            ) from None
        self.assert_writable(day)

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        self._check_allowed(method, path, json_body)
        try:
            response = await self._http.request(
                method,
                f"{BASE_URL}{path}",
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {self.settings.api_token}"},
            )
        except httpx.HTTPError as exc:
            raise TempoError(f"Tempo request {method} {path} failed: {exc}") from exc
        status = response.status_code
        if status == 401:
            raise TempoError(
                "401 Unauthorized: Tempo rejected TEMPO_API_TOKEN. It must be a "
                "token created in Tempo; an Atlassian API token does not work.",
                status,
            )
        if status >= 400:
            raise TempoError(
                f"Tempo returned HTTP {status} for {method} {path}: "
                f"{response.text[:300]}",
                status,
            )
        return response.json() if response.content else None


# -- implementations ----------------------------------------------------------------


@dataclass(frozen=True)
class WeekState:
    week: Week
    account_id: str
    worklogs: list[Worklog]
    # Empty if Tempo doesn't report approval states.
    approvals: list[Approval]
    # Jira issue ID -> key, for the issues that have worklogs.
    keys: dict[int, str]


async def _issue_keys(jira: JiraClient, issue_ids: set[int]) -> dict[int, str]:
    if not issue_ids:
        return {}
    try:
        result = await jira.search_jql(
            {
                "jql": f"id in ({', '.join(str(i) for i in sorted(issue_ids))})",
                "maxResults": 100,
                "fields": ["summary"],
            }
        )
    except AtlassianError as exc:
        logger.warning("Issue keys for worklogs unavailable: %s", exc)
        return {}
    return {int(i["id"]): str(i["key"]) for i in result.get("issues") or []}


async def load_week(tempo: TempoClient, jira: JiraClient) -> WeekState:
    # Tempo has no "myself": the author is the account of the Jira token.
    account_id = str((await jira.get_json(MYSELF_PATH))["accountId"])
    (week, worklogs), approvals = await asyncio.gather(
        tempo.week_worklogs(account_id), tempo.approvals(account_id)
    )
    keys = await _issue_keys(jira, {w.issue_id for w in worklogs})
    return WeekState(week, account_id, worklogs, approvals, keys)


def _day_label(day: date) -> str:
    return f"{day.strftime('%a')} {day.isoformat()}"


def render_week(state: WeekState, settings: TempoSettings) -> str:
    week = state.week
    target = round(settings.daily_target_hours * 3600)
    lines = [
        (
            f"# Tempo worklogs, {week.start.isoformat()} to "
            f"{week.sunday.isoformat()} ({settings.timezone})"
        ),
        "",
        f"**Timesheet approval:** {_approval_text(state.approvals)}",
        f"**Writable days:** {week.start.isoformat()} to {week.today.isoformat()}",
    ]
    for offset in range((week.sunday - week.start).days + 1):
        day = week.start + timedelta(days=offset)
        logs = [w for w in state.worklogs if w.day == day]
        if not logs and (day > week.today or day.weekday() >= 5):
            continue
        total = sum(w.seconds for w in logs)
        missing = target - total
        gap = (
            f" ({fmt_hours(missing)} missing to {fmt_hours(target)})"
            if missing > 0 and day.weekday() < 5 and day <= week.today
            else ""
        )
        lines += ["", f"## {_day_label(day)}: {fmt_hours(total)}{gap}", ""]
        for log in logs:
            key = state.keys.get(log.issue_id, f"issue {log.issue_id}")
            origin = ""
            if settings.marker:
                tagged = settings.marker in log.description
                origin = ", tool-created" if tagged else ", manual"
            lines.append(
                f"- {key}: {fmt_hours(log.seconds)}, {log.description or '(no text)'} "
                f"(worklog {log.id}{origin})"
            )
        if not logs:
            lines.append("*(nothing logged)*")
    return "\n".join(lines)


def _approval_text(approvals: list[Approval]) -> str:
    if not approvals:
        return UNKNOWN
    if len(approvals) == 1:
        return approvals[0].status
    return "; ".join(
        f"{a.start.isoformat()} to {a.end.isoformat()}: {a.status}" for a in approvals
    )


def _require_open(state: WeekState, days: set[date]) -> None:
    """Refuse days in a timesheet period that is submitted or approved."""
    for approval in state.approvals:
        if approval.status != OPEN and any(
            approval.start <= day <= approval.end for day in days
        ):
            raise WorklogGuardError(
                f"The timesheet period {approval.start.isoformat()} to "
                f"{approval.end.isoformat()} is {approval.status}, not open; "
                "nothing was written. Reopen it in Tempo first."
            )


def _entry_line(entry: Entry) -> str:
    return (
        f"- {_day_label(entry.day)} {entry.issue_key}: {fmt_hours(entry.seconds)}, "
        f"{entry.description}"
    )


def render_plan(plan: Plan, cap_seconds: int) -> str:
    lines = ["## To add", ""]
    lines += [_entry_line(e) for e in plan.add] or ["*(nothing)*"]
    if plan.skipped:
        lines += ["", "## Skipped: the ticket already has a worklog that day", ""]
        lines += [_entry_line(e) for e in plan.skipped]
    lines += ["", f"## Daily totals (cap {fmt_hours(cap_seconds)})", ""]
    for day in sorted(set(plan.existing_seconds) | set(plan.new_seconds)):
        existing = plan.existing_seconds.get(day, 0)
        new = plan.new_seconds.get(day, 0)
        lines.append(
            f"- {_day_label(day)}: {fmt_hours(existing)} existing + "
            f"{fmt_hours(new)} new = {fmt_hours(existing + new)}"
        )
    return "\n".join(lines)


async def get_week_worklogs_impl(tempo: TempoClient, jira: JiraClient) -> str:
    return render_week(await load_week(tempo, jira), tempo.settings)


def render_attributes(catalog: list[dict[str, Any]], worklogs: list[Worklog]) -> str:
    """The workspace's work attributes, and the sets used on existing worklogs."""
    lines = ["### Work attributes of this Tempo workspace", ""]
    for attribute in catalog:
        required = "required" if attribute.get("required") else "optional"
        lines.append(
            f"- key `{attribute.get('key')}`: {attribute.get('name')} "
            f"({attribute.get('type')}, {required})"
        )
        names = attribute.get("names") or {}
        for value in attribute.get("values") or []:
            lines.append(f"  - value `{value}`: {names.get(value, value)}")
    if not catalog:
        lines.append("*(none)*")
    used = sorted({w.attributes for w in worklogs if w.attributes})
    if used:
        lines += ["", "### As set on your existing worklogs, ready to copy", ""]
        lines += [
            "- `TEMPO_WORK_ATTRIBUTES=" + ",".join(f"{k}={v}" for k, v in pairs) + "`"
            for pairs in used
        ]
    return "\n".join(lines)


async def check_report(tempo: TempoClient, jira: JiraClient) -> str:
    """Read-only connection test for --check: reads the week, writes nothing."""
    try:
        state = await load_week(tempo, jira)
    except (TempoError, AtlassianError) as exc:
        return f"## Tempo\n\n**Not connected:** {exc}"
    try:
        attributes = render_attributes(await tempo.work_attributes(), state.worklogs)
    except TempoError as exc:
        attributes = f"**Work attributes unavailable:** {exc}"
    return (
        "## Tempo\n\nConnected with TEMPO_API_TOKEN (read-only test).\n\n"
        f"{render_week(state, tempo.settings)}\n\n{attributes}"
    )


async def _issue_id(jira: JiraClient, key: str) -> int:
    issue = await jira.get_json(
        f"/rest/api/3/issue/{key}", params={"fields": "summary"}
    )
    return int(issue["id"])


async def log_week_work_impl(
    tempo: TempoClient,
    jira: JiraClient,
    raw_entries: list[dict[str, Any]],
    confirm: bool = False,
) -> str:
    settings = tempo.settings
    entries = parse_entries(
        raw_entries,
        settings.projects,
        tempo.now(),
        tempo.tz,
        settings.writable_past_weeks,
    )
    keys = sorted({e.issue_key for e in entries})
    ids = await asyncio.gather(*(_issue_id(jira, key) for key in keys))
    issue_ids = dict(zip(keys, ids, strict=True))
    state = await load_week(tempo, jira)
    _require_open(state, {e.day for e in entries})
    cap = round(settings.daily_cap_hours * 3600)
    plan = plan_batch(state.worklogs, entries, issue_ids, cap)
    if not confirm:
        return (
            "**Dry run, nothing written.** Show this plan to the user; call "
            "again with the same entries and confirm=true to book it.\n\n"
            f"{render_plan(plan, cap)}"
        )
    written = 0
    try:
        for entry in plan.add:
            await tempo.create(state.account_id, issue_ids[entry.issue_key], entry)
            written += 1
    except (TempoError, WorklogGuardError) as exc:
        raise TempoError(
            f"Stopped after writing {written} of {len(plan.add)} worklogs: {exc} "
            "Call get_week_worklogs to see what exists; a repeated call skips "
            "what was already written."
        ) from exc
    after = await load_week(tempo, jira)
    return (
        f"Booked {written} worklog(s), skipped {len(plan.skipped)}.\n\n"
        f"{render_week(after, settings)}"
    )


async def update_week_worklog_impl(
    tempo: TempoClient,
    jira: JiraClient,
    worklog_id: str | int,
    hours: float | None = None,
    description: str | None = None,
) -> str:
    settings = tempo.settings
    if hours is None and description is None:
        raise ValueError("Nothing to update: pass hours and/or description.")
    if description is not None and not description.strip():
        raise ValueError("A description is required.")
    seconds = None if hours is None else hours_to_seconds(hours)
    state = await load_week(tempo, jira)
    stored = next((w for w in state.worklogs if w.id == str(worklog_id)), None)
    if stored is None:
        raise WorklogGuardError(
            f"Worklog {worklog_id} is not one of your worklogs within the "
            "writable days; older worklogs can't be changed."
        )
    _require_open(state, {stored.day})
    if seconds is not None:
        day_total = sum(w.seconds for w in state.worklogs if w.day == stored.day)
        cap = round(settings.daily_cap_hours * 3600)
        if day_total - stored.seconds + seconds > cap:
            raise WorklogGuardError(
                f"{fmt_hours(seconds)} would put {stored.day.isoformat()} over the "
                f"daily cap of {fmt_hours(cap)}; nothing was written."
            )
    await tempo.update(state.account_id, stored.id, seconds, description)
    after = await load_week(tempo, jira)
    return f"Updated worklog {stored.id}.\n\n{render_week(after, settings)}"


# -- tool registration --------------------------------------------------------------


def register(mcp: FastMCP, tempo: TempoClient, jira: Callable[[], JiraClient]) -> None:
    settings = tempo.settings
    projects = ", ".join(sorted(settings.projects))

    def fail(exc: Exception) -> ToolError:
        return ToolError(str(exc))

    errors = (TempoError, AtlassianError, ConfigError, ValueError, KeyError)

    @mcp.tool
    async def get_week_worklogs() -> str:
        """My Tempo worklogs of the writable window, as Markdown.

        Call this only when the user explicitly asks about their Tempo time or
        asks to book time; never as background context for other work.

        The window is the current week, plus earlier weeks only if the server
        is configured to keep them writable; the result states it.

        Per day: each worklog with ticket, hours, text and worklog ID (marked
        tool-created or manual), the daily total and the hours missing to the
        daily target; plus the approval state of the timesheet. Nothing
        outside the window can be read; there is no date parameter.
        """
        try:
            return await get_week_worklogs_impl(tempo, jira())
        except errors as exc:
            raise fail(exc) from exc

    @mcp.tool
    async def log_week_work(
        entries: list[dict[str, Any]], confirm: bool = False
    ) -> str:
        """Book my own work time to Tempo, within the writable days only.

        Call this only when the user explicitly asked to book time in this
        conversation; never on your own initiative, and don't offer it
        unprompted.

        Without confirm it is a dry run: it validates everything and returns
        the plan (what would be added, what is skipped, daily totals). Show
        that plan to the user and call again with confirm=true only after they
        agreed. After writing, the week is read back and returned.

        Rules, enforced by the server: dates within the writable days that
        get_week_worklogs reports (by default Monday of the current week up to
        today; never a future day); quarter-hour steps, at
        least 0.25 h; a description on every entry; a ticket that already has
        a worklog that day is skipped, existing worklogs are never changed;
        existing plus new time may not exceed the daily cap. One bad entry
        rejects the whole batch.

        Args:
            entries: e.g. [{"date": "2026-11-27", "issue_key": "AC-69",
                "hours": 1.5, "description": "Review and fixes"}].
            confirm: True to write. Default False (dry run).
        """
        try:
            return await log_week_work_impl(tempo, jira(), entries, confirm)
        except errors as exc:
            raise fail(exc) from exc

    async def update_week_worklog(
        worklog_id: str | int,
        hours: float | None = None,
        description: str | None = None,
    ) -> str:
        """Change hours and/or text of one worklog these tools created.

        Call this only when the user explicitly asked to change that worklog.

        Works only for a worklog within the writable days that carries the tool
        marker; worklogs typed by hand and older ones can't be changed. The
        date and ticket of a worklog can't be changed, and nothing can be
        deleted.

        Args:
            worklog_id: as shown by get_week_worklogs, e.g. 12345.
            hours: the new duration, in quarter-hour steps.
            description: the full new text.
        """
        try:
            return await update_week_worklog_impl(
                tempo, jira(), worklog_id, hours, description
            )
        except errors as exc:
            raise fail(exc) from exc

    # Without a marker nothing identifies a worklog as tool-created.
    if settings.marker:
        mcp.tool(update_week_worklog)

    window = (
        "the current week only (Monday up to today"
        if not settings.writable_past_weeks
        else f"the current week and {settings.writable_past_weeks} week(s) "
        "before it (up to today"
    )
    mcp.instructions = (mcp.instructions or "") + (
        "\n\nTempo worklogs: use get_week_worklogs, log_week_work and "
        "update_week_worklog ONLY when the user explicitly asks about their "
        "Tempo time or asks to book it. Never call them on your own "
        "initiative, and never suggest or offer time booking while working "
        "on something else (a ticket, a bug, a review), even if the work "
        "looks bookable. They read and book the user's own time, for "
        f"{window}, {settings.timezone}) and projects {projects}. Other dates "
        "and future days are refused by the server, so don't try them. "
        "Worklogs can't be deleted"
        + (
            ", and only tool-created ones can be changed. "
            if settings.marker
            else " or changed. "
        )
        + "Always run log_week_work as a dry run first, show the plan, and pass "
        "confirm=true only after the user agreed."
    )
