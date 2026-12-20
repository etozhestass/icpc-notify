#!/usr/bin/env python3
"""Первые AC по буквам: PCMS XML / ICPC Contest API -> Telegram. Python 3.11+."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import hashlib
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import socket
import sqlite3
import time
import tomllib
import unicodedata
from urllib.parse import urlsplit, urlunsplit
import xml.etree.ElementTree as ET

import aiohttp
from yarl import URL

LOG = logging.getLogger("icpc-notify")
VERSION = "2.0.1"
UNKNOWN = "—"
FIRST_COLOR_HEXES = ("#1E00FE", "#FEFF01", "#FE0000")
COLOR_HEX = re.compile(r"#[0-9A-Fa-f]{6}")
CDS_COLORS_URL = "https://cds.f.kbats.ru/api/problem-colors"


class SourceError(Exception):
    pass


class HTTPFailure(SourceError):
    def __init__(self, status: int, retry_after: float = 0):
        super().__init__(f"HTTP {status}")
        self.status, self.retry_after = status, retry_after


def retry_delay(value: str | None) -> float:
    if not value:
        return 0
    try:
        seconds = float(value)
        return max(0, seconds) if math.isfinite(seconds) else 0
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return 0


def clock(value: str | int | float | None) -> str:
    """RELTIME -> total minutes:seconds; legacy numeric values are minutes."""
    if value is None:
        return "?"
    if isinstance(value, (float, int)):
        return f"{int(value)}:00"
    negative = value.startswith("-")
    parts = value.lstrip("-").split(":")
    if len(parts) == 3:
        seconds = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))
    elif len(parts) == 2:
        seconds = int(parts[0]) * 60 + int(float(parts[1]))
    else:
        return value
    return f"{'-' if negative else ''}{seconds // 60}:{seconds % 60:02}"


def penalty_minutes(value: str | int | float) -> int:
    if isinstance(value, str) and ":" in value:
        return int(clock(value).split(":")[0])
    return int(value)


def api_submission_millis(value) -> int | None:
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise ValueError
        parts = [Decimal(part) for part in str(value).split(":")]
        if not 1 <= len(parts) <= 3 or any(not part.is_finite() or part < 0 for part in parts):
            raise ValueError
        if len(parts) > 1 and (parts[-1] >= 60 or (len(parts) == 3 and parts[1] >= 60)):
            raise ValueError
        units = {1: (60,), 2: (60, 1), 3: (3600, 60, 1)}[len(parts)]
        return int(sum(part * unit for part, unit in zip(parts, units)) * 1000)
    except (InvalidOperation, ValueError, TypeError) as error:
        raise SourceError("ICPC API: некорректное время засылки") from error


@dataclass
class Problem:
    id: str
    label: str
    solved: bool
    wrong: int = 0
    first: bool = False
    pending: bool = False
    pending_time_ms: int | None = None
    # Время засылки принятого решения относительно старта, не время вердикта/снимка.
    submission_time_ms: int | None = None

    @property
    def submission_time(self) -> str | None:
        return millis_clock(self.submission_time_ms) if self.submission_time_ms is not None else None


@dataclass
class Team:
    id: str
    name: str
    rank: int
    solved: int
    penalty: int
    problems: list[Problem]
    number: str = "???"
    hall: str = "???"


@dataclass
class Snapshot:
    contest_time: str
    teams: list[Team]
    contest_id: str = ""
    source_time_ms: int | None = None
    start_time: str | None = None
    source_revision: str | None = None
    phase: str | None = None
    directory_locations: dict | None = None


@dataclass
class MonitorHealth:
    state: str = "starting"
    polls: int = 0
    failures: int = 0
    last_success: float | None = None
    last_success_time: str = "нет"
    snapshot: Snapshot | None = None
    poll_ms: float = 0.0
    fetch_started: float | None = None
    source_changed: float | None = None
    source_revision: str | None = None


def read_json(path: Path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path.name}: повторяющийся ключ {key}")
            result[key] = value
        return result
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream, object_pairs_hook=unique_keys)


def check_fields(value, allowed: set[str], context: str):
    if not isinstance(value, dict):
        raise ValueError(f"{context}: ожидается объект/таблица")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"{context}: неизвестные параметры: {', '.join(sorted(unknown))}")


def single_line(value, context: str, max_length: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length or any(c in value for c in "\r\n"):
        raise ValueError(f"{context}: нужна непустая строка до {max_length} символов без переноса строк")
    return value.strip()


@dataclass(frozen=True)
class Color:
    name: str | None
    hex: str


@dataclass(frozen=True)
class ColorPalette:
    colors: tuple[Color, ...]
    priority: tuple[str, ...]
    fixed: dict[str, Color] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path, fixed_hexes: dict[str, str] | None = None):
        data = read_json(path)
        check_fields(data, {"colors", "priority"}, "colors JSON")
        rows, priority = data.get("colors"), data.get("priority", [])
        if not isinstance(rows, list) or not rows:
            raise ValueError("colors JSON: нужен непустой список colors")
        colors, names, hexes = [], set(), set()
        for row in rows:
            check_fields(row, {"name", "hex"}, "colors JSON: color")
            name = single_line(row.get("name"), "colors JSON: name", 64)
            code = row.get("hex")
            if not isinstance(code, str) or not COLOR_HEX.fullmatch(code):
                raise ValueError(f"colors JSON: у цвета {name} нужен hex вида #123ABC")
            code = code.upper()
            if name.casefold() in names or code in hexes:
                raise ValueError("colors JSON: названия и hex цветов должны быть уникальными")
            colors.append(Color(name, code))
            names.add(name.casefold()); hexes.add(code)
        if not isinstance(priority, list) or any(not isinstance(name, str) for name in priority):
            raise ValueError("colors JSON: priority должен быть списком названий цветов")
        if len(priority) != len(set(priority)) or not set(priority) <= {color.name for color in colors}:
            raise ValueError("colors JSON: priority должен содержать уникальные названия из colors")
        by_hex = {color.hex: color for color in colors}
        if not set(FIRST_COLOR_HEXES) <= set(by_hex):
            blue, yellow, red = FIRST_COLOR_HEXES
            raise ValueError(f"colors JSON: обязательны синий {blue}, желтый {yellow} и красный {red}")
        required = [by_hex[code].name for code in FIRST_COLOR_HEXES]
        if "priority" in data and priority != required:
            raise ValueError("colors JSON: priority должен задавать только синий, желтый, красный в этом порядке")
        fixed = {pid: by_hex[code] if code in by_hex else Color(None, code)
                 for pid, code in (fixed_hexes or {}).items()}
        return cls(tuple(colors), tuple(required), fixed)

    def validate_assignments(self, assignments: dict):
        for pid, fixed in self.fixed.items():
            saved = assignments.get(pid)
            if saved is not None and saved["hex"].upper() != fixed.hex:
                raise ValueError(f"colors.fixed: для задачи {pid} указан {fixed.hex}, "
                                 f"но в SQLite уже сохранён {saved['hex']}")
            fixed_name = fixed.name.casefold() if fixed.name is not None else None
            for other, color in assignments.items():
                if other == pid or color is None:
                    continue
                if color["hex"].upper() == fixed.hex:
                    raise ValueError(f"colors.fixed: для задачи {pid} указан {fixed.hex}, "
                                     f"но этот HEX сохранён в SQLite у задачи {other}")
                name = color["name"]
                if fixed_name is not None and name is not None and name.casefold() == fixed_name:
                    raise ValueError(f"colors.fixed: для задачи {pid} указан {fixed.hex} ({fixed.name}), "
                                     f"но в SQLite это название уже занято задачей {other} ({color['hex']})")

    def next_color(self, assignments: dict) -> Color | None:
        used = {color["hex"].upper() for color in assignments.values() if color is not None}
        used.update(color.hex for color in self.fixed.values())
        used_names = {color["name"].casefold() for color in assignments.values()
                      if color is not None and color["name"] is not None}
        available = [
            color for color in self.colors
            if color.hex not in used and (color.name is None or color.name.casefold() not in used_names)
        ]
        by_name = {color.name: color for color in available}
        for name in self.priority:
            if name in by_name:
                return by_name[name]
        return random.choice(available) if available else None


def load_rooms(path: Path) -> dict[str, str]:
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError("rooms JSON: нужен объект с номерами холлов в качестве ключей")
    rooms = {}
    for hall, room in data.items():
        if not re.fullmatch(r"[0-9]+", hall):
            raise ValueError("rooms JSON: номер холла должен состоять из цифр")
        rooms[hall] = single_line(room, f"rooms JSON: холл {hall}")
    return rooms


@dataclass(frozen=True)
class AlertOptions:
    rooms: dict[str, str] | None = None
    palette: ColorPalette | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    source: dict
    monitor: dict
    telegram: dict
    teams_json: Path | None
    alerts: AlertOptions
    publish_to_cds: bool = False
    pcms_number_prefixes: tuple[str, ...] = ()
    cds_connect_ip: str | None = None


def format_alert(problem: Problem, winners: list[Team], color: Color | None, options: AlertOptions) -> str:
    # При точной ничьей значения в строках идут в одном порядке для всех команд.
    names = "; ".join(team.name for team in winners)
    numbers = "; ".join(team.number for team in winners)
    color_name = color.name if color and color.name is not None else UNKNOWN
    text = ("🔴 Обнаружен новый FTS\n\n"
            f"Задача: {problem.label}\n"
            f"Цвет: {color_name}\n"
            f"Hex: {color.hex if color else UNKNOWN}\n"
            f"Команда: {names}\n"
            f"Номер: {numbers}")
    if options.tags:
        text += "\n\n👀 " + " ".join(options.tags)
    return text


def first_solve_order(item) -> tuple:
    pid, winners = item
    problem = next(p for p in winners[0].problems if p.id == pid)
    timestamps = [p.submission_time_ms for team in winners for p in team.problems
                  if p.id == pid and p.submission_time_ms is not None]
    return min(timestamps, default=math.inf), problem.label, pid


def publication_clock(start: str | None, elapsed_ms: int) -> tuple[str, int] | None:
    if start is None:
        return None
    if re.fullmatch(r"-?[0-9]+", start):
        return "utc", int(start) + elapsed_ms
    try:
        value = datetime.fromisoformat(start.replace("Z", "+00:00"))
        if value.tzinfo is not None:
            delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
            kind = "utc"
        else:
            delta = value - datetime(1970, 1, 1)
            kind = "local"
        return kind, delta // timedelta(milliseconds=1) + elapsed_ms
    except ValueError:
        return None


def epoch_key(start: str | None) -> tuple:
    return publication_clock(start, 0) or ("opaque", start)


def normalize_team_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def short_team_name(name: str) -> str:
    # Убираем только последний список участников; O(No!) в имени команды остаётся.
    return re.sub(r"\s+\([^()]*\)\s*$", "", name).strip()


class TeamDirectory:
    """Справочник из PDF: печатный номер, название и холл; загружается один раз."""
    def __init__(self, records: dict, pcms_number_prefixes: tuple[str, ...] = ()):
        self.by_id, self.by_name, self.by_short_name = {}, {}, {}
        self.by_number_id = {}
        self.entries, self.bindings = {}, {}
        if not isinstance(records, dict):
            raise ValueError("teams JSON: ожидается объект с номерами команд в качестве ключей")

        def index_unique(index, key, entry):
            # Неоднозначное название не должно отправить человека в чужой холл.
            index[key] = None if key in index else entry

        for number, record in records.items():
            if not isinstance(number, str) or not re.fullmatch(r"[0-9]+", number):
                raise ValueError("teams JSON: номер команды должен состоять из цифр")
            if not isinstance(record, dict) or not isinstance(record.get("name"), str) or not record["name"].strip():
                raise ValueError(f"teams JSON: у команды {number} отсутствует name")
            hall = record.get("hall", int(number[0]))
            if hall in (None, "???"):
                hall = "???"
            elif isinstance(hall, bool) or not isinstance(hall, (str, int)) or not re.fullmatch(r"[0-9]+", str(hall)):
                raise ValueError(f"teams JSON: hall команды {number} должен быть номером или null")
            elif int(hall) != int(number[0]):
                raise ValueError(f"teams JSON: hall команды {number} должен совпадать с первой цифрой номера")
            else:
                hall = str(int(hall))
            entry = {"number": number, "hall": str(hall)}
            self.entries[number] = entry
            for prefix in pcms_number_prefixes:
                tid = prefix + number
                if tid in self.by_number_id:
                    raise ValueError(f"teams.pcms_number_prefixes: неоднозначный ID {tid}")
                self.by_number_id[tid] = entry
            name = normalize_team_name(record["name"])
            index_unique(self.by_name, name, entry)
            index_unique(self.by_short_name, normalize_team_name(short_team_name(record["name"])), entry)
            if "pcms_id" in record:
                tid = record["pcms_id"]
                if not isinstance(tid, str) or not tid.strip() or tid in self.by_id:
                    raise ValueError("teams JSON: pcms_id должен быть непустым и уникальным")
                self.by_id[tid] = entry

    @classmethod
    def load(cls, path: Path, pcms_number_prefixes: tuple[str, ...] = ()):
        return cls(read_json(path), pcms_number_prefixes)

    def restore(self, locations: dict):
        owners = {e["number"]: tid for tid, e in self.by_id.items()}
        candidates = {}
        for tid, location in locations.items():
            number = location.get("number")
            if number in self.entries and owners.get(number, tid) == tid:
                candidates.setdefault(number, []).append(tid)
        for number, tids in candidates.items():
            if len(tids) == 1:
                self.bindings[tids[0]] = number

    def apply(self, snapshot: Snapshot) -> int:
        # Явные и уже доказанные ID резервируют номер даже при временном исчезновении команды.
        owners = {number: tid for tid, number in self.bindings.items() if tid not in self.by_id}
        current_number_owners = {}
        for team in snapshot.teams:
            entry = self.by_number_id.get(team.id)
            if entry is not None and team.id not in self.by_id:
                number = entry["number"]
                current_number_owners[number] = team.id if number not in current_number_owners else None
        owners.update(current_number_owners)
        owners.update({e["number"]: tid for tid, e in self.by_id.items()})
        assigned, blocked = {}, set()
        for team in snapshot.teams:
            entry = self.by_id.get(team.id) or self.by_number_id.get(team.id)
            if entry is None:
                entry = self.entries.get(self.bindings.get(team.id))
            if entry and owners.get(entry["number"]) == team.id:
                assigned[team.id] = entry

        def match(index, short=False):
            candidates = {}
            for team in snapshot.teams:
                if team.id in assigned or team.id in self.by_number_id:
                    continue
                name = normalize_team_name(team.name)
                if short and name != normalize_team_name(short_team_name(team.name)):
                    continue
                entry = index.get(name)
                if entry and entry["number"] not in owners and entry["number"] not in blocked:
                    candidates.setdefault(entry["number"], []).append(team.id)
            for number, tids in candidates.items():
                if len(tids) != 1:
                    blocked.add(number)
                    continue
                tid = tids[0]
                assigned[tid] = self.entries[number]
                owners[number] = tid

        match(self.by_name)
        match(self.by_short_name, short=True)
        for team in snapshot.teams:
            entry = assigned.get(team.id)
            team.number = entry["number"] if entry else "???"
            team.hall = entry["hall"] if entry else "???"
            if entry:
                self.bindings[team.id] = entry["number"]
        # Активный справочник целиком определяет допустимые привязки, включая отсутствующие ID.
        self.bindings = {tid: number for tid, number in self.bindings.items() if owners.get(number) == tid}
        snapshot.directory_locations = {
            tid: dict(self.entries[number]) for tid, number in self.bindings.items()
        }
        snapshot.directory_locations.update({tid: dict(entry) for tid, entry in self.by_id.items()})
        return len(assigned)


def pcms_url(url: str) -> str:
    """Меняем только расширение пути, сохраняя query string."""
    parts = urlsplit(url)
    path = re.sub(r"\.html?$", ".xml", parts.path, flags=re.I)
    return urlunsplit(parts._replace(path=path))


def millis_clock(value: int) -> str:
    seconds = abs(value) // 1000
    return f"{'-' if value < 0 else ''}{seconds // 60}:{seconds % 60:02}"


def parse_pcms(xml: bytes | str, contest_name: str | None = None,
               expected_problem_ids: frozenset[str] | None = None) -> Snapshot:
    """PCMS standings XML. session@id — команда; session@first — награда, не AC."""
    try:
        root = ET.fromstring(xml)
        if root.tag != "standings":
            raise SourceError("PCMS: ожидается XML с корнем <standings>")
        contests = root.findall("contest")
        if contest_name is not None:
            contests = [c for c in contests if c.get("name") == contest_name]
        if expected_problem_ids is not None:
            contests = [
                contest for contest in contests
                if {p.get("alias") for p in contest.findall("challenge/problem")} == expected_problem_ids
            ]
            if not contests:
                expected = ", ".join(sorted(expected_problem_ids))
                raise SourceError(f"PCMS: ожидается табло с задачами {expected}")
        if len(contests) != 1:
            raise SourceError("PCMS: нужен один contest; для нескольких задайте source.contest_name")
        contest = contests[0]
        phase = contest.get("status")
        challenge = contest.find("challenge")
        aliases = [p.attrib["alias"] for p in challenge.findall("problem")] if challenge is not None else []
        sessions = contest.findall("session")
        # PCMS может опубликовать состав команд до букв, даже со статусом running.
        roster_only = not aliases and bool(sessions) and phase in (None, "", "before", "running")
        before = phase == "before" or roster_only
        if (not aliases and not before) or len(aliases) != len(set(aliases)):
            raise SourceError("PCMS: отсутствуют или повторяются буквы задач в challenge")
        teams, times, ranking, first_times, pending_times = [], {}, {}, {}, {}
        for session in sessions:
            tid, name = session.attrib["id"], session.attrib["party"]
            if not tid or not name or tid in ranking:
                raise SourceError("PCMS: пустой или повторяющийся ID команды")
            nodes = session.findall("problem")
            by_alias = {p.attrib["alias"]: p for p in nodes}
            if len(by_alias) != len(nodes) or set(by_alias) != set(aliases):
                raise SourceError(f"PCMS: неполный набор задач у команды {tid}")
            problems, accepted_times = [], []
            for alias in aliases:
                p = by_alias[alias]
                # PCMS: 0 — не решена, 1 — AC, 2 — проверяется (?N). Это статус, не счётчик AC.
                accepted = int(p.attrib["accepted"])
                attempts = int(p.attrib["attempts"])
                solved = accepted == 1
                if accepted not in (0, 1, 2) or attempts < int(accepted != 0):
                    raise SourceError("PCMS: некорректные accepted/attempts")
                queued = [r for r in p.findall("run") if r.get("accepted") == "undefined"] if accepted else []
                pending = accepted == 2 or bool(queued)
                queued_times = [int(r.attrib["time"]) for r in queued if "time" in r.attrib]
                queued_time = min(queued_times) if queued and len(queued_times) == len(queued) else None
                if pending:
                    pending_times.setdefault(alias, []).append(queued_time)
                judged_wrong = max(0, attempts - 1) if solved else max(0, attempts - (len(queued) or int(accepted == 2)))
                problems.append(Problem(alias, alias, solved, judged_wrong, pending=pending,
                                        pending_time_ms=queued_time))
                if solved:
                    when = int(p.attrib["time"])
                    if when < 0:
                        raise SourceError("PCMS: отрицательное время AC")
                    problems[-1].submission_time_ms = when
                    times[tid, alias] = when
                    accepted_times.append(when)
                    first_times[alias] = min(first_times.get(alias, when), when)
            if roster_only:
                solved_count, penalty = int(session.get("solved", "0")), int(session.get("penalty", "0"))
            else:
                solved_count, penalty = int(session.attrib["solved"]), int(session.attrib["penalty"])
            if solved_count != len(accepted_times) or penalty < 0 or (before and (solved_count or penalty)):
                raise SourceError("PCMS: неконсистентные solved/penalty")
            team = Team(tid, name, 0, solved_count, penalty, problems)
            teams.append(team)
            # Последний AC — третий критерий NERC после числа задач и штрафа.
            ranking[tid] = (-solved_count, penalty, max(accepted_times, default=0))
        if not teams and not before:
            raise SourceError("PCMS: XML не содержит команд; состояние не изменено")
        teams.sort(key=lambda t: (ranking[t.id], t.name, t.id))
        previous, rank = None, 0
        for index, team in enumerate(teams, 1):
            if ranking[team.id] != previous:
                rank = index
            team.rank = rank
            previous = ranking[team.id]
            for p in team.problems:
                candidate_time = first_times.get(p.id)
                earlier_pending = candidate_time is not None and any(
                    t is None or t <= candidate_time for t in pending_times.get(p.id, []))
                p.first = p.solved and times[team.id, p.id] == candidate_time and not earlier_pending
        # Время старта организатор может корректировать до начала контеста.
        contest_id = contest.attrib["name"]
        source_time = None if before else int(contest.attrib["time"])
        start = contest.get("start-time-millis")
        if start in (None, "", "null"):
            start = contest.get("start-time") or None
        revision = hashlib.sha256(xml.encode("utf-8") if isinstance(xml, str) else xml).hexdigest()
        return Snapshot(millis_clock(source_time) if source_time is not None else "0:00", teams, contest_id,
                        source_time, start, source_revision=revision, phase="before" if before else phase)
    except (ET.ParseError, KeyError, ValueError, LookupError) as e:
        raise SourceError(f"PCMS: некорректный XML ({type(e).__name__})") from e


def api_id(value, context: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        raise SourceError(f"ICPC API: некорректный {context}")
    return str(value)


def api_collection(value, context: str) -> list[dict]:
    if not isinstance(value, list):
        raise SourceError(f"ICPC API: {context} должен быть массивом объектов")
    seen = set()
    for record in value:
        if not isinstance(record, dict):
            raise SourceError(f"ICPC API: {context} должен быть массивом объектов")
        identifier = api_id(record.get("id"), f"{context}.id")
        if identifier in seen:
            raise SourceError(f"ICPC API: повторяющийся {context}.id")
        seen.add(identifier)
    return value


def validate_api_board(board) -> list[dict]:
    if not isinstance(board, dict) or not isinstance(board.get("rows"), list):
        raise SourceError("ICPC API: нет массива scoreboard.rows")
    if board.get("contest_time") is not None:
        value = board["contest_time"]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or (isinstance(value, float) and not math.isfinite(value)):
            raise SourceError("ICPC API: некорректный scoreboard.contest_time")
    entries, team_ids = [], set()
    for row in board["rows"]:
        if not isinstance(row, dict) or not isinstance(row.get("problems"), list) or not isinstance(row.get("score"), dict):
            raise SourceError("ICPC API: некорректная строка scoreboard")
        tid = api_id(row.get("team_id"), "scoreboard.team_id")
        if tid in team_ids:
            raise SourceError("ICPC API: повторяющийся scoreboard.team_id")
        team_ids.add(tid)
        for value in (row.get("rank"), row["score"].get("num_solved")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SourceError("ICPC API: некорректные rank/num_solved")
        penalty = row["score"].get("total_time")
        if isinstance(penalty, bool) or not isinstance(penalty, (int, float, str)):
            raise SourceError("ICPC API: некорректный total_time")
        problem_ids = set()
        for problem in row["problems"]:
            if not isinstance(problem, dict) or not isinstance(problem.get("solved"), bool):
                raise SourceError("ICPC API: некорректная задача scoreboard")
            pid = api_id(problem.get("problem_id"), "scoreboard.problem_id")
            if pid in problem_ids:
                raise SourceError("ICPC API: повторяющийся problem_id в строке scoreboard")
            problem_ids.add(pid)
            for key in ("num_judged", "num_pending"):
                value = problem.get(key, 0)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise SourceError(f"ICPC API: некорректный {key}")
            if "first_to_solve" in problem and not isinstance(problem["first_to_solve"], bool):
                raise SourceError("ICPC API: некорректный first_to_solve")
            entries.append(problem)
    return entries


def validate_awards(awards):
    for award in api_collection(awards, "awards"):
        tids = award.get("team_ids")
        if tids is None:
            tids = []
        if not isinstance(tids, list):
            raise SourceError("ICPC API: awards.team_ids должен быть массивом")
        for tid in tids:
            api_id(tid, "awards.team_ids")


def parse_api(board: dict, teams: dict, problems: dict, awards: list) -> Snapshot:
    validate_api_board(board)
    validate_awards(awards)
    firsts = set()
    for award in awards:
        prefix = "first-to-solve-"
        if str(award["id"]).startswith(prefix):
            pid = str(award["id"])[len(prefix):]
            firsts.update((str(tid), pid) for tid in (award.get("team_ids") or []))
    awarded_by_problem = {}
    for tid, pid in firsts:
        awarded_by_problem.setdefault(pid, set()).add(tid)
    for row in board["rows"]:
        for problem in row["problems"]:
            pid = str(problem["problem_id"])
            if pid in awarded_by_problem and "first_to_solve" in problem:
                awarded = str(row["team_id"]) in awarded_by_problem[pid]
                if problem["first_to_solve"] != awarded:
                    raise SourceError(f"ICPC API: awards и scoreboard противоречат друг другу для {pid}; снимок отложен")
    rows = []
    for row in board["rows"]:
        tid = str(row["team_id"])
        ps = []
        for p in row["problems"]:
            pid = str(p["problem_id"])
            solved = p["solved"] is True
            ps.append(Problem(pid, str(problems.get(pid, {}).get("label", pid)), solved,
                              max(0, int(p.get("num_judged", 0)) - int(solved)),
                              (tid, pid) in firsts or p.get("first_to_solve") is True,
                              pending=int(p.get("num_pending", 0)) > 0,
                              submission_time_ms=api_submission_millis(p.get("time")) if solved else None))
        score = row["score"]
        if any(p.solved for p in ps) and int(score["num_solved"]) <= 0:
            raise SourceError("ICPC API: AC при нулевом числе решённых задач; снимок отклонён")
        try:
            penalty = penalty_minutes(score["total_time"])
        except (ValueError, TypeError, OverflowError) as error:
            raise SourceError("ICPC API: некорректный total_time") from error
        rows.append(Team(tid, str(teams.get(tid, {}).get("display_name") or
                                  teams.get(tid, {}).get("name") or tid), int(row["rank"]),
                         int(score["num_solved"]), penalty, ps))
    first_times = {}
    for team in rows:
        for problem in team.problems:
            if problem.first and problem.solved and problem.submission_time_ms is not None:
                first_times.setdefault(problem.id, set()).add(problem.submission_time_ms)
    if any(len(times) > 1 for times in first_times.values()):
        raise SourceError("ICPC API: разные времена у совместных победителей FTS; снимок отложен")
    revision = hashlib.sha256(json.dumps([board, teams, problems, awards], sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()
    try:
        contest_time = clock(board.get("contest_time"))
    except (ValueError, TypeError, OverflowError) as error:
        raise SourceError("ICPC API: некорректный scoreboard.contest_time") from error
    return Snapshot(contest_time, rows, source_revision=revision)


class SourceIPResolver(aiohttp.ThreadedResolver):
    """Подключаемся к заданному IP табло, сохраняя имя из URL для Host и TLS."""

    def __init__(self, hostname: str, ip: str):
        super().__init__()
        self.hostname = hostname
        self.ip = ip

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        if host != self.hostname:
            return await super().resolve(host, port, family)
        records = await super().resolve(self.ip, port, family)
        for record in records:
            record["hostname"] = host
        return records


class HTTP:
    """Conditional GET with a separate cache entry for every resource."""
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.cache: dict[str, tuple[dict, bytes]] = {}

    async def get(self, url: str) -> tuple[bytes, dict]:
        headers = {"Cache-Control": "no-cache", "User-Agent": f"icpc-notify/{VERSION}"}
        cached = self.cache.get(url)
        if cached:
            old_headers = cached[0]
            if old_headers.get("ETag"):
                headers["If-None-Match"] = old_headers["ETag"]
            elif old_headers.get("Last-Modified"):
                headers["If-Modified-Since"] = old_headers["Last-Modified"]
        async with self.session.get(url, headers=headers) as response:
            if response.status == 304 and cached:
                return cached[1], cached[0]
            if response.status != 200:
                raise HTTPFailure(response.status, retry_delay(response.headers.get("Retry-After")))
            body = await response.read()
            # Preserve case-insensitive HTTP header semantics after leaving response scope.
            metadata = {k: response.headers.get(k, "") for k in
                        ("ETag", "Last-Modified", "Content-Type", "Age", "Cache-Control")}
            self.cache[url] = metadata, body
            return body, metadata

    async def json(self, url: str):
        body, _ = await self.get(url)
        return json.loads(body)


class Source:
    def __init__(self, config: dict, http: HTTP):
        self.http, self.kind = http, config["kind"]
        self.url = pcms_url(config["url"]) if self.kind == "pcms" else config["url"].rstrip("/")
        self.contest_name = config.get("contest_name")
        self.expected_problem_ids = config.get("expected_problem_ids")
        self.teams, self.problems = {}, {}
        self.metadata_at = 0.0
        self.fts_warning_shown = False
        self.awards_error: Exception | None = None
        self.awards_retry_at = 0.0
        self.xml_body, self.xml_snapshot = None, None

    def endpoint(self, name: str) -> str:
        parts = urlsplit(self.url)
        return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/" + name))

    async def refresh_metadata(self):
        teams, problems = await asyncio.gather(self.http.json(self.endpoint("teams")),
                                               self.http.json(self.endpoint("problems")))
        validated_teams = {str(t["id"]): t for t in api_collection(teams, "teams")}
        validated_problems = {str(p["id"]): p for p in api_collection(problems, "problems")}
        self.teams, self.problems = validated_teams, validated_problems
        self.metadata_at = time.monotonic()

    async def fetch(self) -> Snapshot:
        if self.kind == "pcms":
            body, _ = await self.http.get(self.url)
            if body != self.xml_body:
                parsed = parse_pcms(body, self.contest_name, self.expected_problem_ids)
                self.xml_body, self.xml_snapshot = body, parsed
            return self.xml_snapshot
        if time.monotonic() - self.metadata_at > 60:
            await self.refresh_metadata()
        board, awards = await asyncio.gather(self.http.json(self.endpoint("scoreboard")), self.get_awards())
        entries = validate_api_board(board)
        has_first_extension = bool(entries) and all("first_to_solve" in p for p in entries)
        if awards is None:
            if not has_first_extension:
                raise self.awards_error or SourceError("API: нет данных о первых решениях")
            # Необязательный awards не блокирует самодостаточный scoreboard.
            awards = []
        unknown = lambda: (any(str(r["team_id"]) not in self.teams for r in board["rows"]) or
                           any(str(p["problem_id"]) not in self.problems for p in entries))
        if unknown():
            await self.refresh_metadata()
        if unknown():
            raise SourceError("API: новые ID ещё не появились в teams/problems; снимок отложен")
        if any(not (self.teams[str(r["team_id"])].get("display_name") or
                    self.teams[str(r["team_id"])].get("name")) for r in board["rows"]) or any(
                    not self.problems[str(p["problem_id"])].get("label") for p in entries):
            raise SourceError("API: отсутствуют названия команд или буквы задач; снимок отложен")
        if not has_first_extension and not any(str(a["id"]).startswith("first-to-solve-") for a in awards):
            if not self.fts_warning_shown:
                LOG.warning("API пока не публикует first-to-solve awards. Уведомления по буквам появятся только при официальной отметке; минимум времени по таблице не используется.")
                self.fts_warning_shown = True
        return parse_api(board, self.teams, self.problems, awards)

    async def get_awards(self) -> list | None:
        if time.monotonic() < self.awards_retry_at:
            return None
        try:
            result = await self.http.json(self.endpoint("awards"))
            validate_awards(result)
            self.awards_error = None
            return result
        except (SourceError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            self.awards_error = e
            self.awards_retry_at = time.monotonic() + max(1.0, getattr(e, "retry_after", 0))
            return None


def split_message(text: str, max_units: int = 3900) -> list[str]:
    """Длинный текст делится до записи в очередь, не блокируя другие события."""
    chunks, start, units = [], 0, 0
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > max_units:
            chunks.append(text[start:index])
            start, units = index, 0
        units += width
    if start < len(text):
        chunks.append(text[start:])
    return chunks or [text]


class Store:
    """Обработанные буквы, цвета, привязки команд и очередь — одна транзакция."""
    def __init__(self, path: str, identity: str, alerts: AlertOptions | None = None, extra_chat_ids=()):
        self.alerts = alerts if alerts is not None else AlertOptions()
        # The empty key keeps legacy deliveries bound to the original chat and topic.
        self.destinations = ("", *extra_chat_ids)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, text TEXT NOT NULL,
                created REAL NOT NULL);
        """)
        old = self.get("identity")
        if old and old != identity:
            self.db.close()
            raise ValueError("STATE_DB принадлежит другому источнику или чату; задайте отдельный файл")
        palette = self.alerts.palette
        if palette is not None and palette.fixed:
            try:
                palette.validate_assignments(json.loads(self.get("fts_colors") or "{}"))
            except ValueError:
                self.db.close()
                raise
        with self.db:
            if "destination" not in {column[1] for column in self.db.execute("PRAGMA table_info(outbox)")}:
                self.db.execute("ALTER TABLE outbox ADD COLUMN destination TEXT NOT NULL DEFAULT ''")
            self.db.execute("CREATE INDEX IF NOT EXISTS outbox_destination ON outbox(destination, id)")
            self.set("identity", identity)

    def get(self, key: str):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    @staticmethod
    def timestamp(snapshot: Snapshot) -> int | None:
        # Время для отображения не является версией снимка ICPC API.
        return snapshot.source_time_ms

    def validate_contest(self, snapshot: Snapshot):
        old_contest = self.get("contest_id")
        if old_contest and snapshot.contest_id and old_contest != snapshot.contest_id:
            raise SourceError("По этому URL опубликован другой контест; задайте отдельный state_db")

    def is_stale(self, snapshot: Snapshot) -> bool:
        if self.get("contest_id") and snapshot.contest_id != self.get("contest_id"):
            return False
        old = json.loads(self.get("source_clock") or "null")
        if snapshot.phase == "before":
            return old is not None or self.get("source_phase") in ("running", "over")
        current = self.timestamp(snapshot)
        if old is None or current is None:
            return False
        if snapshot.start_time is not None and epoch_key(snapshot.start_time) != epoch_key(old.get("start")):
            previous_clock = publication_clock(old.get("start"), old["time_ms"])
            current_clock = publication_clock(snapshot.start_time, current)
            closed_epochs = {epoch_key(start) for start in json.loads(self.get("source_closed_epochs") or "[]")}
            if previous_clock is not None and current_clock is not None and previous_clock[0] == current_clock[0]:
                if epoch_key(snapshot.start_time) in closed_epochs:
                    return current_clock[1] <= previous_clock[1]
                return current_clock[1] < previous_clock[1]
            # Если старт нельзя сравнить, не возвращаемся к уже закрытой шкале.
            return epoch_key(snapshot.start_time) in closed_epochs
        return current < old["time_ms"]

    def observe(self, snapshot: Snapshot, config: dict) -> int:
        seen_json = self.get("fts_seen")
        initial = seen_json is None
        seen = set(json.loads(seen_json or "[]"))
        self.validate_contest(snapshot)
        if self.is_stale(snapshot):
            LOG.warning("Пропущен устаревший снимок %s", snapshot.contest_time)
            return 0
        active_directory = snapshot.directory_locations is not None
        locations = dict(snapshot.directory_locations) if active_directory else json.loads(self.get("team_locations") or "{}")
        for team in snapshot.teams:
            if active_directory:
                location = locations.get(team.id)
                team.number = location["number"] if location else "???"
                team.hall = location["hall"] if location else "???"
                continue
            if team.number != "???" or team.hall != "???":
                locations[team.id] = {"number": team.number, "hall": team.hall}
            elif team.id in locations:
                team.number = locations[team.id]["number"]
                team.hall = locations[team.id]["hall"]
        messages, current = [], {}
        assignments = json.loads(self.get("fts_colors") or "{}")
        palette = self.alerts.palette
        team_filter = re.compile(config.get("team_regex", "."))
        for team in snapshot.teams:
            if team.solved <= 0:
                continue
            for p in team.problems:
                if not p.solved or not p.first:
                    continue
                current.setdefault(p.id, []).append(team)
        for pid, winners in sorted(current.items(), key=first_solve_order):
            color = None
            if palette is not None:
                fixed = palette.fixed.get(pid)
                if pid not in assignments or (fixed is not None and assignments[pid] is None):
                    assigned = fixed if fixed is not None else palette.next_color(assignments)
                    assignments[pid] = asdict(assigned) if assigned else None
                    if assigned is None:
                        LOG.warning("Для задачи %s закончились свободные цвета; в алерте будет —", pid)
                record = assignments[pid]
                color = Color(**record) if record else None
            if pid in seen:
                continue
            seen.add(pid)
            if initial and not config.get("notify_existing", False):
                continue
            matching = [t for t in winners if team_filter.search(t.name)]
            if not matching:
                continue
            # Одно событие на букву; все победители ничьей перечислены в одном алерте.
            matching.sort(key=lambda t: (t.rank, t.id))
            leader = matching[0]
            p = next(p for p in leader.problems if p.id == pid)
            messages.append(format_alert(p, matching, color, self.alerts))
        queued = [chunk for message in messages for chunk in split_message(message)]
        with self.db:
            self.db.executemany("INSERT INTO outbox(text, created, destination) VALUES (?, ?, ?)",
                                [(m, time.time(), dest) for m in queued for dest in self.destinations])
            self.set("fts_seen", json.dumps(sorted(seen), ensure_ascii=False))
            if palette is not None:
                self.set("fts_colors", json.dumps(assignments, ensure_ascii=False))
            self.set("team_locations", json.dumps(locations, ensure_ascii=False))
            timestamp = self.timestamp(snapshot)
            if timestamp is not None:
                old_clock = json.loads(self.get("source_clock") or "{}")
                start = snapshot.start_time if snapshot.start_time is not None else old_clock.get("start")
                if start is not None and start != old_clock.get("start"):
                    closed = set(json.loads(self.get("source_closed_epochs") or "[]"))
                    if old_clock.get("start") is not None and epoch_key(old_clock["start"]) != epoch_key(start):
                        closed.add(old_clock["start"])
                    closed = {value for value in closed if epoch_key(value) != epoch_key(start)}
                    self.set("source_closed_epochs", json.dumps(sorted(closed)))
                self.set("source_clock", json.dumps({"time_ms": timestamp, "start": start}))
            elif snapshot.phase == "before":
                # До старта значение time может быть отсчётом в иной шкале; это только baseline.
                self.db.execute("DELETE FROM meta WHERE key='source_clock'")
            if snapshot.contest_id:
                self.set("contest_id", snapshot.contest_id)
            if snapshot.phase is not None:
                self.set("source_phase", snapshot.phase)
        return len(queued)

    def pending(self, limit=50, *, destination=""):
        return self.db.execute("SELECT id, text FROM outbox WHERE destination=? ORDER BY id LIMIT ?",
                               (destination, limit)).fetchall()

    def pending_count(self) -> int:
        return sum(self.db.execute("SELECT COUNT(*) FROM outbox WHERE destination=?", (dest,)).fetchone()[0]
                   for dest in self.destinations)

    def ack(self, ids: list[int]):
        with self.db:
            self.db.executemany("DELETE FROM outbox WHERE id=?", [(i,) for i in ids])

    def close(self):
        self.db.close()


def pack(rows: list[tuple[int, str]], max_units=3900):
    """Limit UTF-16 units conservatively; never split an individual event."""
    ids, texts, units = [], [], 0
    for row_id, text in rows:
        length = len(text.encode("utf-16-le")) // 2
        if length > max_units:
            raise ValueError("Одно сообщение превышает лимит Telegram")
        if units + length + (2 if texts else 0) > max_units:
            break
        ids.append(row_id)
        texts.append(text)
        units += length + (2 if len(texts) > 1 else 0)
    return ids, "\n\n".join(texts)


class Telegram:
    def __init__(self, session: aiohttp.ClientSession, token: str, config: dict):
        self.session, self.token, self.config = session, token, config

    async def send(self, text: str):
        payload = {"chat_id": self.config["chat_id"], "text": text,
                   "link_preview_options": {"is_disabled": True}}
        if self.config.get("message_thread_id"):
            payload["message_thread_id"] = self.config["message_thread_id"]
        try:
            async with self.session.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json=payload) as r:
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    if r.status != 200:
                        raise HTTPFailure(r.status, retry_delay(r.headers.get("Retry-After"))) from None
                    raise SourceError("Telegram returned a non-JSON response") from None
                if not isinstance(data, dict):
                    if r.status != 200:
                        raise HTTPFailure(r.status, retry_delay(r.headers.get("Retry-After")))
                    raise SourceError("Telegram returned a non-object JSON response")
                code = r.status if r.status != 200 else data.get("error_code", 502)
                if isinstance(code, bool) or not isinstance(code, int) or not 100 <= code <= 599:
                    code = 502
                if code == 429:
                    parameters = data.get("parameters")
                    value = parameters.get("retry_after", 1) if isinstance(parameters, dict) else 1
                    try:
                        delay = float(value)
                    except (ValueError, TypeError):
                        delay = 1
                    if not math.isfinite(delay):
                        delay = 1
                    delay = max(1, delay, retry_delay(r.headers.get("Retry-After")))
                    raise HTTPFailure(429, delay)
                if r.status != 200 or data.get("ok") is not True:
                    # Never log ClientResponseError: its URL contains the bot token.
                    raise HTTPFailure(code)
                return data.get("result")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SourceError(f"Telegram transport error: {type(e).__name__}") from None


async def set_cds_color(session: aiohttp.ClientSession, token: str, problem_id: str, rgb: str):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", problem_id):
        raise SourceError("недопустимый для CDS ID задачи")
    async with session.put(f"{CDS_COLORS_URL}/{problem_id}", json={"color": rgb},
                           headers={"Authorization": f"Bearer {token}"}, allow_redirects=False) as response:
        if response.status != 200:
            raise HTTPFailure(response.status, retry_delay(response.headers.get("Retry-After")))
        result = await response.json(content_type=None)
        if not isinstance(result, dict) or result.get("id") != problem_id or result.get("rgb") != rgb:
            raise SourceError("CDS не подтвердил ID задачи и цвет")


async def publish_cds_colors(store: Store, token: str, health: MonitorHealth, connect_ip: str | None = None):
    confirmed = json.loads(store.get("cds_confirmed_colors") or "{}")
    retries = {}
    connector = None
    if connect_ip:
        resolver = SourceIPResolver(URL(CDS_COLORS_URL).raw_host, connect_ip)
        connector = aiohttp.TCPConnector(resolver=resolver)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), connector=connector,
                                     trust_env=connector is None) as session:
        while True:
            if health.snapshot is not None and health.state not in ("error", "stale"):
                assignments = json.loads(store.get("fts_colors") or "{}")
                for pid, color in assignments.items():
                    if color is None or confirmed.get(pid) == color["hex"]:
                        continue
                    failures, next_try = retries.get(pid, (0, 0))
                    if time.monotonic() < next_try:
                        continue
                    rgb = color["hex"]
                    try:
                        await set_cds_color(session, token, pid, rgb)
                    except (SourceError, aiohttp.ClientError, TimeoutError, ValueError) as error:
                        delay = max(getattr(error, "retry_after", 0), min(60, 2 ** min(failures + 1, 6)))
                        retries[pid] = (failures + 1, time.monotonic() + delay)
                        LOG.warning("CDS: задача %s, цвет %s, ошибка %s; повтор через %.1fs", pid, rgb,
                                    str(error) if isinstance(error, SourceError) else type(error).__name__, delay)
                        continue
                    confirmed[pid] = rgb
                    with store.db:
                        store.set("cds_confirmed_colors", json.dumps(confirmed))
                    retries.pop(pid, None)
                    LOG.info("CDS подтвердил цвет задачи %s: %s", pid, rgb)
            await asyncio.sleep(1)


async def sender(store: Store, telegram: Telegram | None, config: dict, wake: asyncio.Event, *, destination=""):
    interval = float(config.get("min_send_interval", 3.1))
    next_send, failures = 0.0, 0
    while True:
        wake.clear()
        rows = store.pending(destination=destination)
        if not rows:
            await wake.wait()
            continue
        await asyncio.sleep(max(0, next_send - time.monotonic()))
        ids, text = pack(store.pending(destination=destination))
        try:
            if telegram:
                await telegram.send(text)
            else:
                print(text, flush=True)
            store.ack(ids)
            failures = 0
            next_send = time.monotonic() + interval
        except (SourceError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            if (isinstance(e, HTTPFailure) and e.status in (400, 401, 403, 404)
                    and (len(store.destinations) == 1 or e.status == 401)):
                raise SourceError(f"Telegram HTTP {e.status}: проверьте token, chat_id и права бота; очередь сохранена") from None
            failures += 1
            delay = max(getattr(e, "retry_after", 0), min(30, 2 ** min(failures, 5)))
            LOG.warning("Доставка в %s не удалась (%s); повтор через %.1fs; очередь сохранена",
                        config.get("chat_id"), str(e) if isinstance(e, HTTPFailure) else type(e).__name__, delay)
            next_send = time.monotonic() + delay


async def ndjson_events(content, max_event_bytes=8 * 1024 * 1024):
    """Собираем строки из чанков: коллекция может превышать лимит readline aiohttp."""
    buffer = bytearray()

    def decode(line):
        value = json.loads(line)
        if not isinstance(value, dict):
            raise SourceError("Event feed: событие должно быть JSON-объектом")
        if value.get("type") is not None and not isinstance(value["type"], str):
            raise SourceError("Event feed: type должен быть строкой")
        if value.get("token") is not None and (isinstance(value["token"], bool) or not isinstance(value["token"], (str, int))):
            raise SourceError("Event feed: некорректный token")
        return value

    async for chunk in content.iter_chunked(65536):
        buffer.extend(chunk)
        while (end := buffer.find(b"\n")) >= 0:
            if end > max_event_bytes:
                raise SourceError("Event feed: событие превышает 8 MiB")
            line = bytes(buffer[:end])
            del buffer[:end + 1]
            if line.strip():
                yield decode(line)
        if len(buffer) > max_event_bytes:
            raise SourceError("Event feed: событие превышает 8 MiB")
    if buffer.strip():
        yield decode(buffer)


async def event_feed(http: HTTP, url: str, wake: asyncio.Event, store: Store, source: Source | None = None):
    """Optional wake-up stream. Scoreboard remains authoritative; polling is always active."""
    token = store.get("feed_token")
    failures, checkpoint_at = 0, 0.0
    while True:
        params = {"since_token": token} if token else {}
        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=150)
            async with http.session.get(url, params=params, timeout=timeout,
                                        headers={"Accept": "application/x-ndjson"}) as response:
                if response.status == 400 and token:
                    token = None
                    with store.db:
                        store.set("feed_token", "")
                    continue
                if response.status in (401, 403, 404, 405):
                    LOG.warning("Event feed недоступен (HTTP %d); остаётся polling", response.status)
                    return
                if response.status != 200:
                    raise HTTPFailure(response.status, retry_delay(response.headers.get("Retry-After")))
                LOG.info("Event feed подключён")
                async for event in ndjson_events(response.content):
                    failures = 0
                    if event.get("token") is not None:
                        token = str(event["token"])
                        # Потеря нескольких курсоров безопасна: опрос читает полный снимок.
                        if time.monotonic() >= checkpoint_at:
                            with store.db:
                                store.set("feed_token", token)
                            checkpoint_at = time.monotonic() + 1.0
                    if event.get("type") in {"judgements", "submissions", "awards", "state", "teams", "problems"}:
                        if source is not None and event["type"] in {"teams", "problems"}:
                            source.metadata_at = 0.0
                        wake.set()
                    await asyncio.sleep(0)
                raise SourceError("Event feed disconnected")
        except (SourceError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            failures += 1
            delay = max(getattr(e, "retry_after", 0), min(30, 2 ** min(failures, 5)))
            LOG.warning("Event feed: %s; reconnect через %.1fs", type(e).__name__, delay)
            await asyncio.sleep(delay)


async def heartbeat(health: MonitorHealth, store: Store, interval: float):
    """Отдельная задача: видна жизнь процесса и во время долгого запроса или backoff."""
    while True:
        await asyncio.sleep(interval)
        snapshot = health.snapshot
        now = time.monotonic()
        age = f"{now - health.last_success:.1f}" if health.last_success is not None else "нет"
        source_age = f"{now - health.source_changed:.1f}" if health.source_changed is not None else "нет"
        fetch_age = f"{now - health.fetch_started:.1f}" if health.fetch_started is not None else "0.0"
        LOG.info(
            "Бот работает: state=%s polls=%d last_success=%s age_s=%s source_age_s=%s fetch_age_s=%s phase=%s contest_time=%s "
            "teams=%s solved=%s pending=%s queue=%d poll_ms=%.0f failures=%d",
            health.state, health.polls, health.last_success_time, age, source_age, fetch_age,
            snapshot.phase if snapshot and snapshot.phase else "нет",
            snapshot.contest_time if snapshot else "нет",
            len(snapshot.teams) if snapshot else "нет",
            sum(t.solved for t in snapshot.teams) if snapshot else "нет",
            sum(p.pending for t in snapshot.teams for p in t.problems) if snapshot else "нет",
            store.pending_count(), health.poll_ms, health.failures,
        )


async def monitor(source: Source, store: Store, config: dict, wake: asyncio.Event, outgoing: asyncio.Event,
                  directory: TeamDirectory | None = None, health: MonitorHealth | None = None):
    interval = float(config.get("poll_interval", 1.0))
    minimum = float(config.get("event_min_interval", 0.25))
    failures = 0
    health = health if health is not None else MonitorHealth()
    next_fetch = 0.0
    if directory is not None:
        directory.restore(json.loads(store.get("team_locations") or "{}"))
    LOG.info("Мониторинг запущен: poll_interval=%.2fs; ожидаю первый снимок", interval)
    while True:
        await asyncio.sleep(max(0, next_fetch - time.monotonic()))
        wake.clear()
        started = time.monotonic()
        health.polls += 1
        previous_state = health.state
        health.state = "fetching"
        health.fetch_started = started
        try:
            snapshot = await source.fetch()
            store.validate_contest(snapshot)
            if store.is_stale(snapshot):
                count = 0
                health.state = "stale"
                if previous_state != "stale":
                    LOG.warning("Получен устаревший снимок %s; ожидаю актуальное табло", snapshot.contest_time)
            else:
                revision = snapshot.source_revision
                if revision is None:
                    raw = asdict(snapshot)
                    raw.pop("directory_locations", None)
                    for row in raw["teams"]:
                        row.pop("number", None)
                        row.pop("hall", None)
                    revision = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
                if directory is not None:
                    directory.apply(snapshot)
                count = store.observe(snapshot, config)
                first_success = health.last_success is None
                recovered = health.failures > 0 or previous_state == "stale"
                health.last_success = time.monotonic()
                if revision != health.source_revision:
                    health.source_changed = health.last_success
                    health.source_revision = revision
                health.last_success_time = datetime.now().astimezone().isoformat(timespec="seconds")
                health.snapshot = snapshot
                health.state = "ok"
                if first_success or recovered:
                    LOG.info("%s: contest=%s contest_time=%s teams=%d solved=%d pending=%d queue=%d",
                             "Первый снимок успешно обработан" if first_success else "Получение актуального табло восстановлено",
                             snapshot.contest_id or "ICPC API", snapshot.contest_time, len(snapshot.teams),
                             sum(t.solved for t in snapshot.teams),
                             sum(p.pending for t in snapshot.teams for p in t.problems), store.pending_count())
                failures = 0
                health.failures = 0
            health.poll_ms = (time.monotonic() - started) * 1000
            if count:
                LOG.info("Обнаружено %d уведомлений, fetch %.0fms", count, (time.monotonic() - started) * 1000)
                outgoing.set()
        except (aiohttp.ClientError, asyncio.TimeoutError, SourceError, ValueError, KeyError, TypeError) as e:
            failures += 1
            health.state, health.failures = "error", failures
            health.poll_ms = (time.monotonic() - started) * 1000
            delay = max(getattr(e, "retry_after", 0), min(30, 2 ** min(failures - 1, 5)))
            LOG.warning("Источник: %s; повтор через %.1fs; состояние сохранено", str(e) if isinstance(e, SourceError) else type(e).__name__, delay)
            # Stream wake-ups cannot bypass server backoff or Retry-After.
            next_fetch = time.monotonic() + delay + random.uniform(0, 0.2)
            continue
        finally:
            health.fetch_started = None
        next_fetch = started + minimum
        remaining = max(0, started + interval - time.monotonic())
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=remaining)


def load_config(path: Path) -> AppConfig:
    with path.open("rb") as f:
        raw = tomllib.load(f)
    allowed = {
        "source": {"kind", "url", "connect_ip", "timeout", "contest_name", "expected_problem_ids",
                   "event_feed_url", "bearer_token_env"},
        "monitor": {"poll_interval", "heartbeat_interval", "event_min_interval", "notify_existing", "state_db", "team_regex"},
        "telegram": {"token_env", "chat_id", "extra_chat_ids", "message_thread_id", "min_send_interval"},
        "teams": {"file", "pcms_number_prefixes"},
        "notifications": {"tags"},
        "rooms": {"enabled", "file"},
        "colors": {"enabled", "file", "publish_to_cds", "fixed", "cds_connect_ip"},
    }
    check_fields(raw, set(allowed), "config")
    for section, keys in allowed.items():
        check_fields(raw.get(section, {}), keys, section)
    base = path.resolve().parent

    def resolve_file(value, context):
        value = single_line(value, context, 4096)
        result = Path(value)
        return result if result.is_absolute() else base / result

    def number(value, context, minimum=0, exclusive=False):
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ValueError(f"{context}: нужно конечное число")
        if value < minimum or (exclusive and value == minimum):
            raise ValueError(f"{context}: должно быть {'>' if exclusive else '>='} {minimum}")
        return float(value)

    def enabled_file(section):
        settings = raw.get(section, {})
        enabled = settings.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError(f"{section}.enabled: требуется true или false")
        if "file" in settings:
            filename = resolve_file(settings["file"], f"{section}.file")
        elif enabled:
            raise ValueError(f"{section}.file: обязателен при {section}.enabled = true")
        else:
            filename = None
        return filename if enabled else None

    source = {"kind": "pcms", "timeout": 10, **raw.get("source", {})}
    if not isinstance(source["kind"], str) or source["kind"] not in {"pcms", "icpc-api"}:
        raise ValueError("source.kind: pcms или icpc-api")
    for key in ("url", "event_feed_url"):
        if key == "event_feed_url" and key not in source:
            continue
        value = single_line(source.get(key), f"source.{key}", 4096)
        try:
            url = urlsplit(value)
            hostname, port = url.hostname, url.port
        except ValueError as error:
            raise ValueError(f"source.{key}: некорректный адрес или порт") from error
        if url.scheme not in {"http", "https"} or not hostname or port == 0 or any(c.isspace() for c in hostname) or url.username or url.password:
            raise ValueError(f"source.{key}: нужен HTTP(S) URL без credentials")
        source[key] = value
    if "connect_ip" in source:
        value = single_line(source["connect_ip"], "source.connect_ip")
        try:
            source["connect_ip"] = str(ipaddress.ip_address(value))
        except ValueError as error:
            raise ValueError("source.connect_ip: нужен IPv4 или IPv6 адрес") from error
    source["timeout"] = number(source["timeout"], "source.timeout", exclusive=True)
    if "contest_name" in source:
        source["contest_name"] = single_line(source["contest_name"], "source.contest_name")
    if "expected_problem_ids" in source:
        expected_ids = source["expected_problem_ids"]
        if source["kind"] != "pcms" or not isinstance(expected_ids, list) or not expected_ids:
            raise ValueError("source.expected_problem_ids: нужен непустой список букв задач PCMS")
        ids = frozenset(single_line(pid, "source.expected_problem_ids") for pid in expected_ids)
        if len(ids) != len(expected_ids):
            raise ValueError("source.expected_problem_ids: буквы задач должны быть уникальными")
        source["expected_problem_ids"] = ids
    monitor_cfg = {"poll_interval": 1.0, "event_min_interval": .25, "heartbeat_interval": 60.0,
                   "notify_existing": False, "state_db": "state/xml-state.sqlite3", "team_regex": ".",
                   **raw.get("monitor", {})}
    for key in ("poll_interval", "event_min_interval"):
        monitor_cfg[key] = number(monitor_cfg[key], f"monitor.{key}", .1)
    monitor_cfg["heartbeat_interval"] = number(monitor_cfg["heartbeat_interval"], "monitor.heartbeat_interval", exclusive=True)
    if not isinstance(monitor_cfg["notify_existing"], bool):
        raise ValueError("monitor.notify_existing: требуется true или false")
    pattern = single_line(monitor_cfg["team_regex"], "monitor.team_regex", 4096)
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError("monitor.team_regex: некорректное регулярное выражение") from error
    monitor_cfg["team_regex"] = pattern
    monitor_cfg["state_db"] = str(resolve_file(monitor_cfg["state_db"], "monitor.state_db"))
    telegram = {"token_env": "BOT_TOKEN", "min_send_interval": 3.1, **raw.get("telegram", {})}
    telegram["min_send_interval"] = number(telegram["min_send_interval"], "telegram.min_send_interval")
    for section, values, key in (("telegram", telegram, "token_env"), ("source", source, "bearer_token_env")):
        if key in values and (not isinstance(values[key], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", values[key])):
            raise ValueError(f"{section}.{key}: некорректное имя переменной окружения")
    if "chat_id" in telegram:
        value = telegram["chat_id"]
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise ValueError("telegram.chat_id: нужен ID или username чата")
        telegram["chat_id"] = single_line(value, "telegram.chat_id") if isinstance(value, str) else value
    extras = telegram.get("extra_chat_ids", [])
    if not isinstance(extras, list):
        raise ValueError("telegram.extra_chat_ids: нужен список ID чатов")
    normalized = []
    used = {str(telegram.get("chat_id", "")).casefold()}
    for value in extras:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("telegram.extra_chat_ids: нужен ID или username чата")
        chat = single_line(str(value), "telegram.extra_chat_ids")
        if chat.casefold() in used:
            raise ValueError(f"telegram.extra_chat_ids: повторяющийся чат {chat}")
        normalized.append(chat)
        used.add(chat.casefold())
    telegram["extra_chat_ids"] = normalized
    if "message_thread_id" in telegram:
        value = telegram["message_thread_id"]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("telegram.message_thread_id: нужен положительный целый ID темы")
    tags = raw.get("notifications", {}).get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) or not re.fullmatch(r"@[A-Za-z0-9_]+", tag) for tag in tags):
        raise ValueError("notifications.tags: нужен список тегов вида [\"@username\"]")
    team_settings = raw.get("teams", {})
    teams_file = team_settings.get("file")
    teams_json = resolve_file(teams_file, "teams.file") if teams_file is not None else None
    prefixes = team_settings.get("pcms_number_prefixes", [])
    if not isinstance(prefixes, list) or (prefixes and source["kind"] != "pcms"):
        raise ValueError("teams.pcms_number_prefixes: нужен список префиксов ID команд PCMS")
    pcms_number_prefixes = tuple(single_line(prefix, "teams.pcms_number_prefixes") for prefix in prefixes)
    if len(set(pcms_number_prefixes)) != len(pcms_number_prefixes):
        raise ValueError("teams.pcms_number_prefixes: префиксы должны быть уникальными")
    rooms_file, colors_file = enabled_file("rooms"), enabled_file("colors")
    color_settings = raw.get("colors", {})
    publish_to_cds = color_settings.get("publish_to_cds", False)
    if not isinstance(publish_to_cds, bool) or (publish_to_cds and not colors_file):
        raise ValueError("colors.publish_to_cds: требуется true или false, для публикации включите colors.enabled")
    cds_connect_ip = None
    if "cds_connect_ip" in color_settings:
        value = single_line(color_settings["cds_connect_ip"], "colors.cds_connect_ip")
        try:
            cds_connect_ip = str(ipaddress.ip_address(value))
        except ValueError as error:
            raise ValueError("colors.cds_connect_ip: нужен IPv4 или IPv6 адрес") from error
    fixed = color_settings.get("fixed", {})
    if not isinstance(fixed, dict):
        raise ValueError("colors.fixed: ожидается таблица с ID задач и HEX")
    fixed_hexes, fixed_owners = {}, {}
    for pid, code in fixed.items():
        if not pid or pid != pid.strip() or "\r" in pid or "\n" in pid:
            raise ValueError("colors.fixed: нужен непустой ID задачи в одну строку без пробелов по краям")
        if not isinstance(code, str) or not COLOR_HEX.fullmatch(code):
            raise ValueError(f"colors.fixed: для задачи {pid} нужен HEX вида #123ABC")
        code = code.upper()
        if code in fixed_owners:
            raise ValueError(f"colors.fixed: HEX {code} указан для задач {fixed_owners[code]} и {pid}")
        fixed_hexes[pid] = code
        fixed_owners[code] = pid
    alerts = AlertOptions(rooms=load_rooms(rooms_file) if rooms_file else None,
                          palette=ColorPalette.load(colors_file, fixed_hexes) if colors_file else None,
                          tags=tuple(dict.fromkeys(tags)))
    return AppConfig(source, monitor_cfg, telegram, teams_json, alerts, publish_to_cds,
                     pcms_number_prefixes, cds_connect_ip=cds_connect_ip)


async def main(args):
    config = load_config(args.config)
    teams_json = args.teams_json if args.teams_json is not None else config.teams_json
    directory = TeamDirectory.load(teams_json, config.pcms_number_prefixes) if teams_json is not None else None
    LOG.info("icpc-notify %s: один подтверждённый FTS на букву, accepted=2 — pending", VERSION)
    source_config, settings = config.source, config.monitor
    LOG.info("Настройки: teams=%s rooms=%s colors=%s tags=%d", "да" if directory else "нет",
             "да" if config.alerts.rooms is not None else "нет",
             "да" if config.alerts.palette is not None else "нет", len(config.alerts.tags))
    timeout = aiohttp.ClientTimeout(total=source_config["timeout"])
    source_headers = {}
    if source_config.get("bearer_token_env"):
        source_headers["Authorization"] = "Bearer " + os.environ[source_config["bearer_token_env"]]
    connector = None
    if "connect_ip" in source_config:
        resolver = SourceIPResolver(URL(source_config["url"]).raw_host, source_config["connect_ip"])
        connector = aiohttp.TCPConnector(resolver=resolver)
    async with aiohttp.ClientSession(timeout=timeout, headers=source_headers, connector=connector,
                                     trust_env=connector is None) as source_session:
        http = HTTP(source_session)
        source = Source(source_config, http)
        if args.check:
            started = time.monotonic()
            snapshot = await source.fetch()
            matched = directory.apply(snapshot) if directory is not None else 0
            print(json.dumps({"fetch_ms": round((time.monotonic() - started) * 1000),
                              "version": VERSION,
                              "contest": snapshot.contest_id,
                              "teams": len(snapshot.teams), "contest_time": snapshot.contest_time,
                              "solves": sum(p.solved for t in snapshot.teams for p in t.problems),
                              "firsts": len({p.id for t in snapshot.teams for p in t.problems if p.first}),
                              "pending": sum(p.pending for t in snapshot.teams for p in t.problems),
                              "directory_matches": matched,
                              "known_halls": sum(t.hall != "???" for t in snapshot.teams),
                              "rooms_enabled": config.alerts.rooms is not None,
                              "colors_enabled": config.alerts.palette is not None,
                              "cds_enabled": config.publish_to_cds,
                              "palette_size": len(config.alerts.palette.colors) if config.alerts.palette else 0,
                              "sample": asdict(snapshot.teams[0]) if snapshot.teams else None},
                             ensure_ascii=False, indent=2))
            return
        tg_config = config.telegram
        token = "" if args.dry_run else os.environ.get(tg_config["token_env"], "")
        if not args.dry_run and (not token or not tg_config.get("chat_id")):
            raise ValueError("Задайте BOT_TOKEN в окружении и telegram.chat_id в конфиге")
        cds_token = None
        if config.publish_to_cds and not args.dry_run:
            cds_token = os.environ.get("CDS_COLOR_TOKEN")
            if not cds_token:
                raise ValueError("Задайте CDS_COLOR_TOKEN для публикации цветов")
        identity = hashlib.sha256(json.dumps([source.kind, source.url, source.contest_name,
                                  tg_config.get("chat_id"), tg_config.get("message_thread_id")]).encode()).hexdigest()
        extras = () if args.dry_run else tg_config["extra_chat_ids"]
        store = Store(":memory:" if args.dry_run else settings["state_db"], identity, config.alerts, extras)
        try:
            outgoing, changed = asyncio.Event(), asyncio.Event()
            health = MonitorHealth()
            # Do not reuse source-session credentials for Telegram.
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True) as tg_session:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(monitor(source, store, settings, changed, outgoing, directory, health))
                    tasks.create_task(heartbeat(health, store, settings["heartbeat_interval"]))
                    if cds_token:
                        tasks.create_task(publish_cds_colors(store, cds_token, health, config.cds_connect_ip))
                    for dest in store.destinations:
                        target = {**tg_config, "chat_id": dest, "message_thread_id": None} if dest else tg_config
                        telegram = None if args.dry_run else Telegram(tg_session, token, target)
                        tasks.create_task(sender(store, telegram, target, outgoing, destination=dest))
                    feed = source_config.get("event_feed_url")
                    if feed:
                        tasks.create_task(event_feed(http, feed, changed, store, source))
        finally:
            store.close()


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"icpc-notify {VERSION}")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--teams-json", type=Path, help="JSON с номерами, названиями и холлами команд")
    parser.add_argument("--check", action="store_true", help="Прочитать табло один раз, без Telegram и записи состояния")
    parser.add_argument("--dry-run", action="store_true", help="Печатать новые события; отдельное состояние в RAM")
    return parser


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
    except TimeoutError:
        parser.exit(1, "Ошибка: истекло время ожидания ответа источника\n")
    except (ValueError, SourceError, OSError, KeyError) as e:
        parser.exit(1, f"Ошибка: {e}\n")
