#!/usr/bin/env python3
"""Measure Kootok usage from Claude Code, Codex, and Antigravity logs (Python 3.8+)."""

import argparse
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
import errno
import fcntl
import hashlib
from http.client import HTTPException
from itertools import chain
import json
import os
from pathlib import Path
import random
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib import request
from urllib.parse import urlsplit

METER_VERSION = 2
STATE_VERSION = 6
BOUNDARY_TIMEOUT = 1.5
PROGRESS_INTERVAL = 200
HOOK_HEARTBEAT_INTERVAL = 180
HOOK_HEARTBEAT_TIMEOUT = 4
HOOK_HEARTBEAT_BATCH = 3
HOOK_HEARTBEAT_BUDGET = 10
PULSE_TIMEOUT = 30
PULSE_RETRY_PAUSES = (10, 30)
RETROACTIVE_GRACE_SECONDS = 300
MAX_TOKENS = 10**12
MAX_LINES = 200
LOG_MAX_BYTES = 128 * 1024
COUNTERS = ("tokens_in", "tokens_out", "tokens_cache_read",
            "tokens_cache_write_5m", "tokens_cache_write_1h")
LINE_FIELDS = ("source", "model", "tier", "day")
LINE_COUNTERS = ("requests", *COUNTERS)
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
MARKER = re.compile(r"^[ \t]*kootok-run:[ \t]+(" + UUID + r")[ \t\r]*$", re.MULTILINE)
FILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,179}")
CODEX_ROLLOUT = re.compile(r"rollout-.+-(" + UUID + r")\.jsonl")
CODEX_SESSION_LINE = re.compile(rb"session id: (" + UUID.encode("ascii") + rb")[ \t\r]*")
CODEX_OUTPUT_HEADER = re.compile(r"^Wall time: [^\n]*\nOutput:\s*")
CODEX_INITIAL_USER_LIMIT = 16
CODEX_CLIENT_BLOCKS = ("# AGENTS.md instructions", "<environment_context>",
                       "<user_instructions>", "<permissions instructions>")
CLAUDE_SERVICE_PREFIXES = (
    "<task-notification",
    "<teammate-message",
    "<bash-notification",
    "<agent-notification",
    "<background-task-notification",
    "<system-reminder>",
    "<command-name>",
    "<command-message>",
    "<command-args>",
    "<local-command-",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<user-prompt-submit-hook>",
    "This session is being continued from a previous conversation",
)
CODEX_SERVICE_PREFIXES = (
    *CODEX_CLIENT_BLOCKS,
    "<turn_aborted>",
    "<subagent_notification",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
    "<skills_instructions>",
    "<compaction>",
    "This session is being continued from a previous conversation",
)
ANTIGRAVITY_SERVICE_PREFIXES = (
    "<SYSTEM_MESSAGE>",
    "<system-reminder>",
)
TOOL = re.compile(r"mcp__(.+)__run_([a-z][a-z0-9_]*)")
MEASURE = ("progress", "finish", "fail", "report_usage")
CLOSE = ("finish", "fail", "abandon")
LEGACY_MODES = {"default", "acceptEdits", "dontAsk", "bypassPermissions"}
CLOSED_ERRORS = {"run_already_finished", "run_not_found", "run_stalled"}
USAGE_ERROR = re.compile(r"run_usage_[a-z0-9_]{1,48}|run_tokens_too_large")
ERROR_PREFIX = re.compile(r"^(?:Error:\s*)?(?:MCP error -?\d+:\s*)?")
STATE_ACCESS_ERRORS = {errno.EACCES, errno.EPERM, errno.EROFS}
# File state for one invocation in stateless mode.
_MEMORY_STATE = ContextVar("memory_state", default=None)


class MeterError(Exception):
    """Diagnostic without transcript text or secrets."""

    def __init__(self, code, *, confirmed_usage_lines=()):
        super().__init__(code)
        self.confirmed_usage_lines = confirmed_usage_lines


def obj(value):
    return value if isinstance(value, dict) else {}


def blocks(value):
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def run_uuid(value):
    return value.lower() if isinstance(value, str) and re.fullmatch(UUID, value) else None


def file_id(value):
    if not isinstance(value, str) or not FILE_ID.fullmatch(value):
        raise MeterError("invalid_session_or_agent_id")
    return value


def short_text(value):
    return value if isinstance(value, str) and len(value) <= 256 else ""


def model_id(value):
    text = short_text(value).strip().lower()
    try:
        return text if "\0" not in text and len(text.encode("utf-8")) <= 256 else ""
    except UnicodeError:
        return ""


def read_state_bytes(path):
    memory = _MEMORY_STATE.get()
    if memory is None:
        return path.read_bytes()
    if path not in memory:
        raise FileNotFoundError(path)
    return memory[path]


def state_files(directory, pattern):
    memory = _MEMORY_STATE.get()
    if memory is None:
        return directory.glob(pattern)
    return (path for path in memory if path.parent == directory and path.match(pattern))


def read_json(path, *, state=False):
    try:
        return obj(json.loads(read_state_bytes(path) if state else path.read_bytes()))
    except (FileNotFoundError, ValueError):
        return {}


def private_mkdir(path):
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        private_mkdir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def write_json(path, data):
    encoded = (json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    memory = _MEMORY_STATE.get()
    if memory is not None:
        memory[path] = encoded
        return
    private_mkdir(path.parent)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".meter-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def tool_reply(value):
    """An MCP result can be an object, a JSON string, or a single text block."""
    failed = False
    for _ in range(6):
        if isinstance(value, str):
            try:
                value = json.loads(ERROR_PREFIX.sub("", value.strip(), count=1))
            except ValueError:
                break
        elif isinstance(value, list):
            if len(value) != 1 or obj(value[0]).get("type") != "text":
                break
            value = value[0].get("text")
        elif isinstance(value, dict):
            failed = failed or bool(value.get("isError") or value.get("is_error") or "error" in value)
            if obj(value.get("structuredContent")):
                value = value["structuredContent"]
            elif isinstance(value.get("content"), list):
                value = value["content"]
            elif "error" in value:
                value = value["error"]
            else:
                return value, failed or "code" in value
        else:
            break
    return {}, failed


def read_tiers(result):
    tiers = obj(result.get("metering")).get("tiers")
    if not isinstance(tiers, list):
        return None
    return {model_id(row.get("model")): row["min_prompt_tokens"] for row in blocks(tiers)
            if row.get("tier") == "long" and type(row.get("min_prompt_tokens")) is int
            and row["min_prompt_tokens"] >= 0}


def stall_after(result):
    seconds = obj(result.get("metering")).get("stall_after_seconds")
    return seconds if type(seconds) is int and seconds >= 0 else None


def usage_conflict_lines(result):
    if result.get("code") != "run_usage_invalid":
        return []
    rows = blocks(obj(result.get("params")).get("confirmed_usage_lines"))
    return (rows or blocks(result.get("confirmed_usage_lines")))[:MAX_LINES]


def accepted_result(operation, run, response, failed=False):
    result, error = tool_reply(response)
    if failed or error:
        code = short_text(result.get("code"))
        confirmed = usage_conflict_lines(result)
        if (code in CLOSED_ERRORS or operation == "progress" and USAGE_ERROR.fullmatch(code)
                or operation in MEASURE and confirmed):
            values = {"error": code}
            if confirmed:
                values["confirmed_usage_lines"] = confirmed
            return values
        return None
    status = short_text(result.get("intent_status"))
    if operation == "start":
        run = run_uuid(result.get("run_id"))
        kind = short_text(result.get("kind"))
        if run and kind and status:
            return dict(run=run, kind=kind, stage=short_text(result.get("stage_key")),
                        tiers=read_tiers(result), stall_after_seconds=stall_after(result),
                        reused=result.get("created") is False)
        return None
    state = result.get("run_state")
    closes = status and (operation == "finish" or operation == "fail" and state in ("failed", "stopped")
                         or operation == "abandon" and state == "stopped")
    if (closes or operation == "progress" and type(result.get("stop_requested")) is bool
            or operation == "report_usage" and run_uuid(result.get("run_id")) == run and run):
        notice = obj(result.get("usage"))
        rejected = short_text(notice.get("rejected"))
        if notice.get("rejected") and not USAGE_ERROR.fullmatch(rejected):
            rejected = "usage_rejected"
        values = dict(ok=True, rejected=rejected, ignored=notice.get("ignored") == "top_level_counters")
        if rejected == "run_usage_invalid" and notice.get("confirmed_usage_lines"):
            values["confirmed_usage_lines"] = blocks(notice["confirmed_usage_lines"])[:MAX_LINES]
        return values
    return None


def timestamp(record):
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        pass
    return None


def usage_counts(usage):
    cache = obj(usage.get("cache_creation"))
    read = usage.get("cache_read_input_tokens", 0)
    creation = usage.get("cache_creation_input_tokens", 0)
    hour = cache.get("ephemeral_1h_input_tokens", 0)
    five = cache.get("ephemeral_5m_input_tokens", 0)
    values = (usage.get("input_tokens"), usage.get("output_tokens"), read, creation, five, hour)
    if any(type(value) is not int or not 0 <= value <= MAX_TOKENS for value in values):
        return None
    # Older Anthropic logs without a breakdown used the 5-minute cache write rate.
    if "cache_creation_input_tokens" in usage:
        if cache and five + hour != creation:
            return None
        if not cache:
            five = creation
    return [values[0], values[1], read, five, hour]


def prompt_markers(content, skip_prefixes=()):
    texts = ([content] if isinstance(content, str) else
             [part.get("text") for part in blocks(content) if part.get("type") in ("text", "input_text")])
    return {match.lower() for text in texts if isinstance(text, str) and not text.lstrip().startswith(skip_prefixes)
            for match in MARKER.findall(text)}


def prompt_marker(content):
    markers = prompt_markers(content)
    return next(iter(markers)) if len(markers) == 1 else None


def has_human_content(content, service_prefixes, *, non_text_types=()):
    if isinstance(content, str):
        stripped = content.lstrip()
        return bool(stripped) and not stripped.startswith(service_prefixes)
    if not isinstance(content, list):
        return False
    for part in blocks(content):
        kind = part.get("type")
        if kind in non_text_types:
            return True
        if kind in ("text", "input_text"):
            text = part.get("text")
            if isinstance(text, str):
                stripped = text.lstrip()
                if stripped and not stripped.startswith(service_prefixes):
                    return True
    return False


def claude_human_message(record, content, results):
    if (results or record.get("isMeta") or record.get("isCompactSummary")
            or record.get("isVisibleInTranscriptOnly")
            or record.get("toolUseResult") is not None
            or record.get("tool_use_result") is not None
            or record.get("mcpMeta") is not None):
        return False
    return has_human_content(content, CLAUDE_SERVICE_PREFIXES, non_text_types=("image", "document"))


def codex_human_content(content):
    return has_human_content(content, CODEX_SERVICE_PREFIXES, non_text_types=("input_image", "image"))


def antigravity_human_message(record):
    if record.get("type") != "USER_INPUT":
        return False
    source = record.get("source")
    if source is not None and source != "" and source != "USER_EXPLICIT":
        return False
    return has_human_content(record.get("content"), ANTIGRAVITY_SERVICE_PREFIXES,
                             non_text_types=("image", "document"))


def set_stream_marker(stream, markers):
    stream["marker"] = next(iter(markers)) if len(markers) == 1 else None
    if len(markers) > 1:
        stream["marker_conflict"] = True


def stream_run_marker(stream):
    if not stream.get("marker_conflict"):
        return stream.get("marker") or stream.get("declared_owner")
    return None


def kootok_home():
    configured = os.environ.get("KOOTOK_HOME")
    if configured is None:
        return Path.home() / ".kootok"
    home = Path(configured)
    if not home.is_absolute():
        raise MeterError("kootok_home_invalid")
    return home


def state_root():
    return kootok_home() / "meter"


def valid_state_directory(info):
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and (info.st_mode & 0o022) == 0


@contextmanager
def state_directory(path, *, explicit):
    try:
        private_mkdir(path)
        # lstat checks permissions and ownership even if the directory cannot be opened for reading.
        if explicit and not valid_state_directory(path.lstat()):
            raise MeterError("kootok_home_invalid")
        fd = (None if not explicit and path.is_symlink()
              else os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
    except OSError as error:
        if explicit and error.errno in (errno.EEXIST, errno.ENOTDIR, errno.ELOOP):
            raise MeterError("kootok_home_invalid") from None
        raise
    try:
        if explicit and not valid_state_directory(os.fstat(fd)):
            raise MeterError("kootok_home_invalid")
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def ensure_state_root():
    root = state_root()
    explicit = "KOOTOK_HOME" in os.environ
    try:
        with state_directory(root.parent, explicit=explicit) as home_fd, \
                state_directory(root, explicit=explicit) as root_fd:
            # Check writability before chmod so a 0500 directory stays read-only.
            directories = (root.parent, root) if explicit else (root,)
            for directory in directories:
                with tempfile.NamedTemporaryFile(dir=directory, prefix=".meter-probe-"):
                    pass
            if not explicit:
                for fd in (home_fd, root_fd):
                    if fd is not None and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                        os.fchmod(fd, 0o700)
    except OSError as error:
        if error.errno in STATE_ACCESS_ERRORS:
            raise MeterError("state_unwritable") from None
        raise
    return root


@contextmanager
def command_state(command):
    try:
        ensure_state_root()
    except MeterError as error:
        if (str(error) != "state_unwritable" or "KOOTOK_HOME" in os.environ
                or command not in ("measure", "report")):
            raise
        print("kootok-meter: stateless", file=sys.stderr)
        token = _MEMORY_STATE.set({})
        try:
            yield
        finally:
            _MEMORY_STATE.reset(token)
    else:
        yield


def utc_now():
    return datetime.now(timezone.utc)


def log_meter(code):
    if _MEMORY_STATE.get() is not None:
        return
    try:
        configured = os.environ.get("CLAUDE_PLUGIN_DATA")
        directory = Path(configured).expanduser() if configured else ensure_state_root()
        path = directory / "meter.log"
        line = (utc_now().isoformat(timespec="seconds") + " " + code + "\n").encode("ascii")
        private_mkdir(directory)
        lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if path.exists() and path.stat().st_size + len(line) > LOG_MAX_BYTES:
                path.replace(path.with_suffix(".log.1"))
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(line)
        finally:
            os.close(lock)
    except (MeterError, OSError, ValueError, RuntimeError):
        pass


SESSION_MAPS = ("streams", "calls", "responses", "runs", "bindings", "pending")


def has_fields(row, **fields):
    return isinstance(row, dict) and all(isinstance(row.get(key), kind) for key, kind in fields.items())


def valid_point(point):
    return (isinstance(point, list) and len(point) == 4 and isinstance(point[0], str) and len(point[0]) == 32
            and isinstance(point[1], str) and all(type(value) is int for value in point[2:]))


def valid_counts(counts):
    return (isinstance(counts, list) and len(counts) == len(COUNTERS)
            and all(type(value) is int and 0 <= value <= MAX_TOKENS for value in counts))


def valid_run_meta(meta):
    if not has_fields(meta, server=str, stage=str, orchestrated=bool, model=str, tiers=(dict, type(None))):
        return False
    seconds = meta.get("stall_after_seconds")
    return ((seconds is None or type(seconds) is int and seconds >= 0)
            and all(type(limit) is int and limit >= 0 for limit in (meta["tiers"] or {}).values()))


def valid_session(state):
    return (has_fields(state, transcript=str, **dict.fromkeys(SESSION_MAPS, dict))
            and all(has_fields(row, path=str, offset=int, clock=str) and row["offset"] >= 0
                    and (not row["offset"] or isinstance(row.get("tail"), str))
                    and ("human_messages" not in row or isinstance(row["human_messages"], list)
                         and all(isinstance(ts, str) and len(ts) == 32 for ts in row["human_messages"]))
                    for row in state["streams"].values())
            and all(has_fields(row, point=list) and valid_point(row["point"])
                    and ("result" not in row or isinstance(row["result"], dict))
                    and ("result_point" not in row or valid_point(row["result_point"]))
                    and ("hook_result_at" not in row or isinstance(row["hook_result_at"], str))
                    and ("reported" not in row or isinstance(row["reported"], list)
                         and all(isinstance(line, dict) for line in row["reported"]))
                    and ("usage_complete" not in row or type(row["usage_complete"]) is bool)
                    and ("quiet_until" not in row or row["quiet_until"] == ""
                         or timestamp({"timestamp": row["quiet_until"]}) is not None)
                    for row in state["calls"].values())
            and all(has_fields(row, first=list, last=list, model=str, day=str, fast=bool, counts=list)
                    and valid_point(row["first"]) and valid_point(row["last"]) and valid_counts(row["counts"])
                    for row in state["responses"].values())
            and all(valid_run_meta(row) for row in state["runs"].values())
            and all(run_uuid(run) for run in state["bindings"].values())
            and all(has_fields(row, server=str, operation=str, stream=str, result=dict, at=str)
                    for row in state["pending"].values()))


def valid_day(day):
    try:
        return date.fromisoformat(day).isoformat() == day
    except (TypeError, ValueError):
        return False


def valid_published(row):
    return (has_fields(row, run=str, dimension=list, counts=list) and run_uuid(row["run"])
            and len(row["dimension"]) == 3 and all(isinstance(part, str) for part in row["dimension"])
            and valid_day(row["dimension"][2]) and valid_counts(row["counts"]))


def decode_published(data):
    if data is None:
        return None
    rows = obj(data).get("rows", data)
    recovery_day = obj(data).get("recovery_day", "")
    if (not isinstance(rows, dict) or not all(valid_published(row) for row in rows.values())
            or recovery_day != "" and not valid_day(recovery_day)):
        raise MeterError("published_cache_invalid")
    return dict(rows=rows, recovery_day=recovery_day)


def read_meter_state(path, error):
    try:
        state = json.loads(read_state_bytes(path))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        raise MeterError(error) from None
    if not isinstance(state, dict):
        raise MeterError(error)
    return state


def run_dir(run):
    return state_root() / "runs" / run


def progress_rejection_path(run):
    return run_dir(run) / "progress-rejected"


def claim_close_retry_hint(run):
    # A run can have several sessions with independent locks.
    path = run_dir(run) / "close-retry-hinted"
    private_mkdir(path.parent)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    return True


def remember_progress_rejection(run, result, *, log_retry=False):
    code = result.get("error") or result.get("rejected") or ""
    if not USAGE_ERROR.fullmatch(code):
        return False
    if code == "run_usage_invalid" and result.get("confirmed_usage_lines"):
        if log_retry:
            log_meter(code)
        return False
    path = progress_rejection_path(run)
    if read_json(path, state=True).get("code") is None:
        write_json(path, {"code": code})
        log_meter(code)
    return True


def line_key(source, model, tier, day):
    return json.dumps([source, model, tier, day], separators=(",", ":"))


def merge_counts(old, new):
    if old is None:
        return new
    return [max(a, b) if a is not None and b is not None else a if b is None else b
            for a, b in zip(old, new)]


def merge_confirmation(observations, key, observation):
    # [response time, requires confirmation]. If times match,
    # the incomplete state takes precedence.
    previous = observations.get(key)
    if previous is None or observation > previous:
        observations[key] = observation
        return True
    return False


def line_with_counts(row, counts):
    return dict(row, **{counter: value for counter, value in zip(LINE_COUNTERS, counts) if value is not None})


def add_response(totals, counts):
    totals[0] += 1
    for index, value in enumerate(counts, 1):
        totals[index] += value


def lower_counts(counts, floor):
    return floor is not None and any(saved is not None and value is not None and value < saved
                                     for saved, value in zip(floor, counts))


def check_token_limit(totals):
    if any(sum(column) > MAX_TOKENS for column in zip(*(counts[1:] for counts in totals.values()))):
        raise MeterError("usage_snapshot_too_large")


def reported_line(row, start_day):
    row = obj(row)
    source, model = short_text(row.get("source")), model_id(row.get("model"))
    tier, day = row.get("tier"), row.get("day")
    tier = "base" if tier is None else tier
    day = start_day if day is None else day
    values = [row.get(counter) for counter in COUNTERS]
    if source and model and isinstance(tier, str) and isinstance(day, str) and valid_counts(values):
        requests = row.get("requests")
        return line_key(source, model, tier, day), [requests if type(requests) is int else None, *values]
    return None


def receipt_dir(run):
    configured = os.environ.get("KOOTOK_USAGE_DIR")
    return (Path(configured).expanduser() if configured else kootok_home() / "usage") / run


def normalized_line(row, source, start_day=None):
    parsed = reported_line(row, start_day)
    if not parsed:
        return None
    key, values = parsed
    name, model, tier, day = json.loads(key)
    if name != source or not valid_day(day) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", tier):
        return None
    line = dict(source=name, model=model, tier=tier, day=day, **dict(zip(COUNTERS, values[1:])))
    if values[0] is not None and 0 <= values[0] < 2**63:
        line["requests"] = values[0]
    return line


def read_codex_receipts(run):
    if _MEMORY_STATE.get() is not None:
        return
    for path in sorted(receipt_dir(run).glob("codex:*.json")):
        source = path.stem
        identified = run_uuid(source[6:]) == source[6:]
        if not identified and source != "codex:unidentified":
            continue
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as file:
                data = obj(json.load(file)) if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else {}
        except (OSError, ValueError, RecursionError):
            continue
        if run_uuid(data.get("run_id")) != run or data.get("source") != source:
            continue
        unique = {}
        if identified:
            for raw in blocks(data.get("usage_lines")):
                line = normalized_line(raw, source)
                if line is not None and "requests" in line:
                    unique[tuple(line[field] for field in LINE_FIELDS)] = line
        yield unique.values(), data.get("complete", data.get("usage_complete")) is True, data.get("retroactive") is True


def usage_receipt(path):
    receipt = read_meter_state(path, "usage_receipt_invalid")
    if receipt is None:
        return dict(lines={}, legacy={}, confirmations={})
    if not has_fields(receipt, lines=dict, legacy=dict):
        raise MeterError("usage_receipt_invalid")
    if any(not isinstance(values, list) or len(values) != len(LINE_COUNTERS)
           or not valid_counts(values[1:])
           or (values[0] is not None and (type(values[0]) is not int or values[0] < 0))
           for values in receipt["lines"].values()):
        raise MeterError("usage_receipt_invalid")
    if any(key not in COUNTERS or type(value) is not int or not 0 <= value <= MAX_TOKENS
           for key, value in receipt["legacy"].items()):
        raise MeterError("usage_receipt_invalid")
    confirmations = receipt.setdefault("confirmations", {})
    if (not isinstance(confirmations, dict) or any(
            key not in receipt["lines"] or not isinstance(value, list) or len(value) != 2
            or not isinstance(value[0], str) or len(value[0]) != 32 or type(value[1]) is not bool
            for key, value in confirmations.items())):
        raise MeterError("usage_receipt_invalid")
    return receipt


def main_transcript(path):
    path = Path(path).expanduser().absolute()
    if path.parent.name == "subagents" and path.stem.startswith("agent-"):
        return path.parent.parent.with_suffix(".jsonl"), file_id(path.stem[6:])
    return path, ""


def hook_streams(event, path_agent):
    reported = event.get("agent_id")
    if not reported:
        return (path_agent,)
    agent = file_id(reported)
    alternatives = (agent, agent[6:]) if agent.startswith("agent-") and len(agent) > 6 else (agent,)
    return tuple(value for value in alternatives if not path_agent or value == path_agent)


def sessions_dir(adapter):
    root = state_root()
    return (root if adapter == "claude-code" else root / adapter) / "sessions"


@contextmanager
def session_lock(path, *, prepared):
    if _MEMORY_STATE.get() is not None:
        yield
        return
    if not prepared:
        ensure_state_root()
    private_mkdir(path.parent)
    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + 8
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise MeterError("session_lock_timeout")
                time.sleep(0.05)
        yield
    finally:
        os.close(lock)


@contextmanager
def locked_session(session, transcript, adapter="claude-code", *, prepared=False):
    session = file_id(session)
    path = sessions_dir(adapter) / (session + ".json")
    with session_lock(path, prepared=prepared):
        try:
            state = read_meter_state(path, "session_cache_invalid")
        except MeterError as error:
            log_meter(str(error))
            state = None
        published_path = path.with_suffix(".published")
        rebuild = False
        try:
            published = decode_published(read_meter_state(published_path, "published_cache_invalid"))
        except MeterError as error:
            log_meter(str(error))
            published, rebuild = None, True
        if published is None:
            try:
                # Copy of assignments in the session cache. Version 1 only stored this copy.
                published = decode_published(obj(state).get("published"))
                rebuild = rebuild or published is not None
            except MeterError as error:
                log_meter(str(error))
                rebuild = True
        meter = SESSION_TYPES[adapter](session, transcript, state, published)
        before_state = (None if state is None or rebuild
                        else json.dumps(meter.state, ensure_ascii=True, separators=(",", ":"), allow_nan=False))
        if rebuild and published is None:
            # Without a copy, we cannot identify keys for responses already reported.
            # Resume from days that do not overlap previously reported usage.
            meter.scan()
            cached = obj(obj(state).get("responses"))
            days = (row["day"] for row in chain(cached.values(), meter.responses.values())
                    if valid_day(obj(row).get("day")))
            meter.recovery_day = max(utc_now().date().isoformat(), max(days, default=""))
        yield meter
        if rebuild or meter.published_dirty or published is not None:
            meter.persist_published(rebuild=rebuild)
        if not getattr(meter, "skip_persist", False):
            after_state = json.dumps(meter.state, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            if before_state is None or rebuild or meter.published_dirty or after_state != before_state:
                write_json(path, meter.state)
        for path, data in meter.receipts:
            write_json(path, data)


class MeterSession:
    state_version = STATE_VERSION
    start_at_result = False

    def __init__(self, session, transcript, state=None, published=None):
        self.session = session
        self.transcript = transcript
        self.source = self.adapter + ":" + session
        self.cache_name = session if self.adapter == "claude-code" else self.source
        self.receipts = []
        if state and isinstance(state.get("transcript"), str) and state["transcript"] != str(transcript):
            raise MeterError("session_transcript_mismatch")
        self.published_dirty = False
        self.published = published["rows"] if published is not None else {}
        self.recovery_day = published["recovery_day"] if published is not None else ""
        if state is None or state.get("version") != self.state_version or not self.valid_state(state):
            old_bindings = obj(obj(state).get("bindings"))
            if state is not None and (state.get("version") not in range(1, self.state_version)
                                      or not has_fields(state, transcript=str, **dict.fromkeys(SESSION_MAPS, dict))):
                log_meter("session_cache_invalid")
            state = dict(version=self.state_version, transcript=str(transcript),
                         **{name: {} for name in SESSION_MAPS})
            state["bindings"] = {key: run for key, run in old_bindings.items() if run_uuid(run)}
        self.state = state
        self.streams = state["streams"]
        self.calls = state["calls"]
        self.responses = state["responses"]
        self.runs = state["runs"]

    def valid_state(self, state):
        return valid_session(state)

    def journals(self):
        yield "", self.transcript

    def persist_published(self, *, rebuild=False):
        ledger = dict(rows=self.published, recovery_day=self.recovery_day)
        if rebuild or self.published_dirty:
            path = sessions_dir(self.adapter) / (self.session + ".published")
            write_json(path, ledger)
            self.published_dirty = False
        self.state["published"] = ledger

    def scan(self, boundary=None):
        """Read only complete lines. The boundary may appear after PreToolUse."""
        deadline = time.monotonic() + BOUNDARY_TIMEOUT
        paths = dict(self.journals())
        paths.update((key, Path(stream["path"])) for key, stream in self.streams.items() if key not in paths)
        while True:
            for key, path in paths.items():
                self.scan_stream(key, path)
            if not boundary or boundary in self.calls or time.monotonic() >= deadline:
                return self.calls.get(boundary)
            time.sleep(0.1)
            paths.update(self.journals())

    def scan_stream(self, key, path):
        stream = self.streams.setdefault(key, dict(path=str(path), offset=0, clock=""))
        if key and not stream.get("parent_tool"):
            meta = read_json(path.with_suffix(".meta.json"))
            stream["parent_tool"] = short_text(meta.get("toolUseId"))
        if stream.get("replaced"):
            return
        try:
            # O_NONBLOCK lets us check the file type before reading, even if a named pipe replaces it.
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise MeterError("journal_not_regular")
                identity = [info.st_dev, info.st_ino]
                offset = stream["offset"]
                if stream.get("identity", identity) != identity or info.st_size < offset:
                    stream.update(lost=True, replaced=True)
                    return
                if offset and self.tail(file, offset) != stream["tail"]:
                    stream.update(lost=True, replaced=True)
                    return
                stream["identity"] = identity
                file.seek(offset)
                remaining = info.st_size - offset
                while remaining:
                    raw = file.readline(remaining)
                    if not raw.endswith(b"\n"):
                        break
                    remaining -= len(raw)
                    self.record(key, stream, raw)
                    stream["offset"] += len(raw)
                if stream["offset"] != offset:
                    stream["tail"] = self.tail(file, stream["offset"])
        except (OSError, MeterError):
            if stream["offset"]:
                stream["lost"] = True

    @staticmethod
    def tail(file, offset):
        size = min(512, offset)
        file.seek(offset - size)
        return hashlib.sha256(file.read(size)).hexdigest()

    def record(self, key, stream, raw):
        if not raw.strip():
            return
        try:
            record = json.loads(raw)
        except (ValueError, RecursionError):
            stream["lost"] = True
            return
        if not isinstance(record, dict):
            stream["lost"] = True
            return
        self.read_record(key, stream, record)

    def read_call(self, block, point):
        tool_id = short_text(block.get("id"))
        if not tool_id or tool_id in self.calls:
            return
        call = self.calls[tool_id] = dict(point=point)
        match = TOOL.fullmatch(short_text(block.get("name")))
        if match:
            server, operation = match.groups()
            args = obj(block.get("input"))
            call.update(server=server, operation=operation)
            if operation == "start":
                call.update(model=model_id(args.get("model")), intent=short_text(args.get("intent_id")),
                            orchestrated=args.get("orchestrated") is True)
            else:
                call["run"] = run_uuid(args.get("run_id"))
                self.remember_tool_arguments(call, args, point)
            pending = self.state["pending"].pop(tool_id, None)
            if (pending and pending["server"] == server and pending["operation"] == operation
                    and pending["stream"] == point[1] and pending.get("run") == call.get("run")):
                call["hook_result_at"] = pending["at"]
                self.record_result(call, pending["result"])

    def remember_tool_arguments(self, call, args, point):
        if call["operation"] in MEASURE and call.get("run") and run_uuid(args.get("run_id")) == call["run"]:
            reported = [line for row in blocks(args.get("usage_lines"))[:MAX_LINES]
                        if (line := normalized_line(row, self.source, point[0][:10]))]
            if reported:
                call.update(reported=reported, usage_complete=args.get("usage_complete") is not False)
            if call["operation"] == "progress" and "quiet_until" in args:
                raw = args.get("quiet_until")
                if raw == "":
                    call["quiet_until"] = ""
                elif isinstance(raw, str):
                    parsed = timestamp({"timestamp": raw})
                    if parsed:
                        call["quiet_until"] = parsed

    def record_result(self, call, result):
        if call.get("result"):
            return
        if call["operation"] == "start" and "run" in result:
            run = result["run"]
            old = self.runs.get(run, {})
            if not old.get("server") or old.get("continued") and old["server"] == call["server"]:
                start_day = old.get("start_day")
                if not result.get("reused"):
                    start_day = call["point"][0][:10]
                self.runs[run] = dict(**result, server=call["server"], model=call["model"],
                                      intent=call["intent"], orchestrated=call["orchestrated"],
                                      start_day=start_day)
            if self.runs[run]["server"] == call["server"]:
                call.update(run=run, result={"ok": True})
        else:
            call["result"] = result

    def post(self, call, tool_id, stream, server, operation, run, result, at):
        if call:
            self.record_result(call, result)
            call.setdefault("hook_result_at", at)
        else:
            self.state["pending"][tool_id] = dict(stream=stream, server=server, operation=operation,
                                                  run=run, result=result, at=at)

    def progress_disabled(self, run, server):
        code = read_json(progress_rejection_path(run), state=True).get("code")
        if isinstance(code, str) and USAGE_ERROR.fullmatch(code):
            return True
        # If a read is slow or a hook was missed, the code remains in the Claude transcript.
        for call in self.calls.values():
            if call.get("run") == run and call.get("server") == server and call.get("operation") == "progress":
                if remember_progress_rejection(run, call.get("result", {})):
                    return True
        return False

    def owner_chains(self):
        """Follow parents found by toolUseId. Leave orphans unbound to the main thread."""
        parents = {}
        for key, stream in self.streams.items():
            call = self.calls.get(stream.get("parent_tool"))
            if call:
                parents[key] = call["point"][1]
        chains = {}
        for key in self.streams:
            parents_of_key = [key]
            while parents_of_key[-1] in parents:
                parent = parents[parents_of_key[-1]]
                if parent in parents_of_key:
                    break
                parents_of_key.append(parent)
            chains[key] = parents_of_key
        return chains

    def lifecycle(self):
        starts = set()
        for call in self.calls.values():
            run = call.get("run")
            meta = self.runs.get(run)
            if not meta or call["server"] != meta["server"]:
                continue
            operation = call["operation"]
            result = call.get("result", {})
            point = call["point"]
            result_point = call.get("result_point") or [max(point[0], call.get("hook_result_at", point[0])), *point[1:]]
            completion = max(result_point, call.get("usage_point", point)) if self.start_at_result else point
            if operation == "start" and result.get("ok"):
                starts.add(run)
                if not call["orchestrated"]:
                    if not self.start_at_result or self.start_ready(call):
                        yield completion, "start", run, ""
                yield result_point, "heartbeat", run, ""
            elif result.get("error") == "run_not_found":
                yield result_point, "unavailable", run, ""
            elif result.get("error") in CLOSED_ERRORS or operation in CLOSE and result.get("ok"):
                if not self.start_at_result or self.start_ready(call):
                    yield completion, "close", run, ""
            elif operation == "progress" and result.get("ok"):
                quiet = call.get("quiet_until")
                yield result_point, "heartbeat", run, ("clear" if quiet == "" else quiet or "")
        # In a new session, usage for a continued run starts with its first reference.
        first_calls = {}
        for call in self.calls.values():
            run = call.get("run")
            meta = self.runs.get(run)
            if (not meta or run in starts or not meta.get("continued") or meta["orchestrated"]
                    or meta["server"] != call["server"] or call["operation"] not in ("progress", "finish", "fail")):
                continue
            point = call["point"]
            first_calls[run] = min(point, first_calls.get(run, point))
        for run, point in first_calls.items():
            yield point, "start", run, ""
        for run in self.runs:
            for when in hook_heartbeats(run):
                yield [when, "", 0, 0], "heartbeat", run, ""

    def ownership(self, cutoff, skip, stalled=None):
        chains = self.owner_chains()
        explicit = self.state["bindings"]
        labels = {key: next((label for ancestor in ancestors
                             if (label := explicit.get(ancestor) or stream_run_marker(self.streams[ancestor]))), None)
                  for key, ancestors in chains.items()}
        live = defaultdict(dict)
        closed = set()
        unavailable = set()
        deadlines = {}
        quiet_deadlines = {}
        answers = ((row["first"], "answer", key, "") for key, row in self.responses.items())
        for point, event, key, extra in sorted(chain(self.lifecycle(), answers)):
            if cutoff is not None and point > cutoff:
                break
            stream = point[1]
            if event == "start":
                if key not in closed:
                    live[stream].setdefault(key, self.runs[key]["stage"])
            elif event == "heartbeat" and key not in closed:
                unavailable.discard(key)
                seconds = self.runs[key].get("stall_after_seconds")
                if seconds is not None:
                    hb_at = datetime.fromisoformat(point[0]).timestamp()
                    if extra == "clear":
                        quiet_deadlines.pop(key, None)
                    elif extra:
                        quiet_deadlines[key] = datetime.fromisoformat(extra).timestamp()
                    elif key in quiet_deadlines and hb_at > quiet_deadlines[key]:
                        quiet_deadlines.pop(key, None)
                    deadline = hb_at + seconds
                    if key in quiet_deadlines:
                        deadline = max(deadline, quiet_deadlines[key])
                    deadlines[key] = deadline
            elif event == "unavailable":
                unavailable.add(key)
            elif event == "close":
                closed.add(key)
                unavailable.discard(key)
                deadlines.pop(key, None)
                quiet_deadlines.pop(key, None)
                for runs in live.values():
                    runs.pop(key, None)
            elif event == "answer" and key != skip:
                when = datetime.fromisoformat(point[0]).timestamp() if deadlines else 0

                def active(run):
                    return (run not in closed and run not in unavailable
                            and (run not in deadlines or when <= deadlines[run]))

                label = labels[stream]
                owner = None
                if label and active(label):
                    owner = label
                elif label and stream:
                    service = live[""]
                    owner = next((run for run in reversed(service) if service[run] == "service" and active(run)), None)
                else:
                    for ancestor in chains[stream]:
                        active_runs = [run for run in reversed(live[ancestor]) if active(run)]
                        if active_runs:
                            owner = next((run for run in active_runs if live[ancestor][run] != "service"),
                                         active_runs[0])
                            break
                if owner is None and stalled is not None:
                    def open_run(run):
                        return run not in closed and run not in unavailable

                    stalled_owner = None
                    if label:
                        if open_run(label):
                            stalled_owner = label
                    else:
                        for ancestor in chains[stream]:
                            open_runs = [run for run in reversed(live[ancestor]) if open_run(run)]
                            if open_runs:
                                stalled_owner = next((run for run in open_runs if live[ancestor][run] != "service"),
                                                     open_runs[0])
                                break
                    if stalled_owner is not None:
                        stalled[key] = stalled_owner
                yield key, owner

    def active_runs(self, stream):
        chains = self.owner_chains()
        ancestors = chains.get(stream, [stream])
        explicit = self.state["bindings"]
        live = defaultdict(dict)
        closed = set()
        unavailable = set()
        for point, event, key, _ in sorted(self.lifecycle()):
            owner_stream = point[1]
            if event == "start":
                if key not in closed:
                    live[owner_stream].setdefault(key, self.runs[key]["stage"])
            elif event == "heartbeat" and key not in closed:
                unavailable.discard(key)
            elif event == "unavailable":
                unavailable.add(key)
            elif event == "close":
                closed.add(key)
                unavailable.discard(key)
                for runs in live.values():
                    runs.pop(key, None)
        result = []
        seen = set()

        def add(run):
            if run and run not in seen and run not in closed and run not in unavailable:
                seen.add(run)
                result.append(run)

        for ancestor in ancestors:
            add(explicit.get(ancestor) or stream_run_marker(obj(self.streams.get(ancestor))))
        for ancestor in ancestors:
            open_runs = [run for run in reversed(live[ancestor]) if run not in closed and run not in unavailable]
            for run in open_runs:
                if live[ancestor][run] != "service":
                    add(run)
            for run in open_runs:
                add(run)
        return result

    def active_run(self, stream):
        runs = self.active_runs(stream)
        return runs[0] if runs else None

    def snapshot(self, run, cutoff=None, skip=None, boundary_missing=False, copied=()):
        meta = self.runs[run]
        totals = defaultdict(lambda: [0] * len(LINE_COUNTERS))
        complete = not boundary_missing and not any(stream.get("lost") for stream in self.streams.values())
        start_day = meta.get("start_day")
        if self.recovery_day and (not start_day or start_day <= self.recovery_day):
            complete = False
        earliest = ""
        if start_day and start_day > "0001-01-01":
            earliest = (date.fromisoformat(start_day) - timedelta(days=1)).isoformat()
        current = {}
        relevant = False
        stalled = {}
        owners = dict(self.ownership(cutoff, skip, stalled=stalled))
        lost = (key for key, row in self.published.items() if key not in self.responses and row["run"] == run)
        for key in chain(self.responses, lost):
            owner = owners.get(key)
            previous = self.published.get(key)
            if not previous and key in copied:
                continue
            if owner is None and stalled.get(key) == run:
                complete = False
                relevant = True
                if not previous or previous["run"] != run:
                    continue
            row = self.responses.get(key)
            if owner != run and (not previous or previous["run"] != run):
                continue
            relevant = True
            if previous and previous["run"] != owner:
                # Keep the original run and key after rebinding or when a line is missing.
                if key in owners or row is None:
                    complete = False
                if previous["run"] != run:
                    continue
                dimension, counts = previous["dimension"], previous["counts"]
            else:
                dimension = [row["model"], self.tier(meta, row), row["day"]]
                counts = row["counts"]
                if previous:
                    if previous["dimension"] != dimension:
                        dimension, counts = previous["dimension"], previous["counts"]
                        complete = False
                    else:
                        merged = merge_counts(previous["counts"], counts)
                        complete = complete and merged == counts
                        counts = merged
            if dimension[2] < earliest or dimension[2] <= self.recovery_day:
                complete = False
                continue
            current[key] = dict(run=run, dimension=dimension, counts=counts)
            add_response(totals[tuple(dimension)], counts)
        lines = [dict(source=self.source, model=model, tier=tier, day=day, **dict(zip(LINE_COUNTERS, values)))
                 for (model, tier, day), values in sorted(totals.items())]
        return lines, complete, current, relevant

    @staticmethod
    def tier(meta, row):
        if row["fast"]:
            return "fast"
        limit = (meta["tiers"] or {}).get(row["model"])
        counts = row["counts"]
        prompt = row.get("prompt")
        if prompt is None:
            prompt = counts[0] + sum(counts[2:])
        return "long" if limit is not None and prompt > limit else "base"

    def remember_published(self, current, lines):
        dimensions = {tuple(line[field] for field in LINE_FIELDS[1:])
                      for line in lines if line["source"] == self.source}
        for key, row in current.items():
            if tuple(row["dimension"]) not in dimensions:
                continue
            old = self.published.get(key)
            if old:
                row = dict(row, counts=merge_counts(old["counts"], row["counts"]))
            if row != old:
                self.published[key] = row
                self.published_dirty = True

    def confirm_usage(self, run, args, result, *, at=None):
        confirmed_rows = result.get("confirmed_usage_lines") or ()
        if not confirmed_rows and (not result.get("ok") or result.get("error") or result.get("rejected")):
            return
        meta = self.runs[run]
        has_lines = bool(confirmed_rows) or "usage_lines" in args
        if not has_lines and (meta["tiers"] is not None or result.get("ignored")
                              or not any(counter in args for counter in COUNTERS)):
            return
        path = run_dir(run) / "usage" / (self.cache_name + ".json")
        accepted = usage_receipt(path)
        changed = False
        if has_lines:
            observation = [at or utc_now().isoformat(timespec="microseconds"),
                           bool(confirmed_rows) or args.get("usage_complete") is False]
            for row in confirmed_rows or blocks(args["usage_lines"]):
                parsed = reported_line(row, meta.get("start_day"))
                if parsed:
                    key, counts = parsed
                    old = accepted["lines"].get(key)
                    if (merged := merge_counts(old, counts)) != old:
                        accepted["lines"][key] = merged
                        changed = True
                    if merge_confirmation(accepted["confirmations"], key, observation):
                        changed = True
        else:
            for counter in COUNTERS:
                value = args.get(counter)
                if type(value) is int and 0 <= value <= MAX_TOKENS:
                    old = accepted["legacy"].get(counter)
                    if old is None or value > old:
                        accepted["legacy"][counter] = value
                        changed = True
        if changed:
            write_json(path, accepted)

    @staticmethod
    def usage_result_at(call):
        return call.get("hook_result_at") or (call.get("result_point") or call["point"])[0]

    def confirm_journal_usage(self, run, calls=None):
        server = self.runs[run]["server"]
        for call in self.calls.values() if calls is None else calls:
            result = call.get("result", {})
            if (call.get("run") == run and call.get("reported") and result.get("ok") and not result.get("rejected")
                    and (not server or call.get("server") == server)):
                args = {"usage_lines": call["reported"], "usage_complete": call.get("usage_complete")}
                self.confirm_usage(run, args, result, at=self.usage_result_at(call))
                del call["reported"]

    def confirmed_usage(self, run):
        lines, legacy, observations = {}, {}, {}
        for path in state_files(run_dir(run) / "usage", "*.json"):
            receipt = usage_receipt(path)
            for key, counts in receipt["lines"].items():
                lines[key] = merge_counts(lines.get(key), counts)
            for counter, value in receipt["legacy"].items():
                legacy[counter] = max(legacy.get(counter, 0), value)
            for key, observation in receipt["confirmations"].items():
                merge_confirmation(observations, key, observation)
        meta = self.runs[run]
        for call in self.calls.values():
            if (call.get("run") != run or call.get("operation") not in MEASURE
                    or meta["server"] and call.get("server") != meta["server"]):
                continue
            result = call.get("result", {})
            reported = blocks(call.get("reported"))
            rows = blocks(result.get("confirmed_usage_lines"))
            needs_confirmation = bool(rows) or call.get("usage_complete") is False
            submitted = None
            if not rows:
                if not reported or not result.get("ok") or result.get("rejected"):
                    continue
                rows = reported
            elif not meta["server"]:
                # A transcript without run_start provides only the UUID and rows from its own session.
                submitted = {parsed[0] for row in reported
                             if row.get("source") == self.source and (parsed := reported_line(row, meta.get("start_day")))}
            observation = [self.usage_result_at(call), needs_confirmation]
            for row in rows:
                parsed = reported_line(row, meta.get("start_day"))
                if parsed and (submitted is None or parsed[0] in submitted):
                    key, counts = parsed
                    lines[key] = merge_counts(lines.get(key), counts)
                    merge_confirmation(observations, key, observation)
        return lines, legacy, {key for key, (_, pending) in observations.items() if pending}

    def reconcile_supplied_lines(self, run, rows):
        confirmed, _, _ = self.confirmed_usage(run)
        rebuilt = []
        for row in rows:
            parsed = reported_line(row, self.runs[run].get("start_day"))
            if parsed and parsed[0] in confirmed:
                key, counts = parsed
                merged = merge_counts(confirmed[key], counts)
                if merged != counts:
                    row = line_with_counts(row, merged)
            rebuilt.append(row)
        return rebuilt

    def run_start_call(self, run):
        meta = self.runs.get(run) or {}
        if meta.get("continued") or meta.get("reused"):
            return None
        server = meta.get("server")
        starts = [call for call in self.calls.values()
                  if call.get("operation") == "start" and call.get("run") == run
                  and call.get("result", {}).get("ok")
                  and (not server or call.get("server") == server)]
        return min(starts, key=lambda call: call["point"]) if starts else None

    @staticmethod
    def record_human_message(stream, when):
        messages = stream.setdefault("human_messages", [])
        if not messages or messages[-1] != when:
            messages.append(when)

    def run_start_timestamp(self, run):
        call = self.run_start_call(run)
        return call["point"][0] if call else None

    def is_retroactive(self, run, current):
        start_call = self.run_start_call(run)
        if not start_call:
            return False
        start_point = start_call["point"]
        start_ts, start_stream = start_point[0], start_point[1]
        # 1. Subagent explicitly bound later via `bind` with responses before run_start.
        explicit = self.state["bindings"]
        if any(bound == run for bound in explicit.values()):
            chains = self.owner_chains()
            for key in current:
                row = self.responses.get(key)
                if not row or row["last"][0] >= start_ts:
                    continue
                stream = row["last"][1]
                if any(explicit.get(ancestor) == run for ancestor in chains.get(stream, (stream,))):
                    return True
        # 2. Pre-run_start work in start_stream exceeding the preparation grace window.
        meta = self.runs.get(run) or {}
        owners = dict(self.ownership(start_point, None))
        boundary_ts = None
        for point, event, key, _ in self.lifecycle():
            if point >= start_point:
                continue
            if point[1] == start_stream and key != run and event in ("start", "close"):
                if boundary_ts is None or point[0] > boundary_ts:
                    boundary_ts = point[0]
        for call in self.calls.values():
            if (call.get("operation") == "start" and call.get("result", {}).get("ok")
                    and call.get("run") != run and call["point"][1] == start_stream
                    and call["point"] < start_point):
                if boundary_ts is None or call["point"][0] > boundary_ts:
                    boundary_ts = call["point"][0]
        for key, owner in owners.items():
            if owner not in (None, run):
                row = self.responses.get(key)
                if row and row["last"][1] == start_stream and row["last"][0] < start_ts:
                    if boundary_ts is None or row["last"][0] > boundary_ts:
                        boundary_ts = row["last"][0]
        for ts in obj(self.streams.get(start_stream)).get("human_messages", ()):
            if ts < start_ts and (boundary_ts is None or ts > boundary_ts):
                boundary_ts = ts
        include_unowned = not meta.get("orchestrated")
        earliest_owned_ts = None
        unowned_epochs = []
        for key, row in self.responses.items():
            if row["last"][1] != start_stream or row["last"][0] >= start_ts:
                continue
            if boundary_ts is not None and row["first"][0] <= boundary_ts:
                continue
            owner = owners.get(key)
            if owner == run:
                if earliest_owned_ts is None or row["first"][0] < earliest_owned_ts:
                    earliest_owned_ts = row["first"][0]
            elif include_unowned and owner is None:
                unowned_epochs.append(datetime.fromisoformat(row["first"][0]).timestamp())
        start_epoch = datetime.fromisoformat(start_ts).timestamp()
        if earliest_owned_ts is not None:
            earliest_owned_epoch = datetime.fromisoformat(earliest_owned_ts).timestamp()
            if start_epoch - earliest_owned_epoch > RETROACTIVE_GRACE_SECONDS:
                return True
        if unowned_epochs:
            points = sorted(unowned_epochs) + [start_epoch]
            active_unowned = sum(
                b - a for a, b in zip(points, points[1:])
                if b - a <= RETROACTIVE_GRACE_SECONDS
            )
            if active_unowned > RETROACTIVE_GRACE_SECONDS:
                return True
        return False

    def report_payload(self, run, operation, *, foreign_lines=(), codex_receipts=(), force_partial=False,
                       reconcile=False, repeat_floor=False, sent_keys=(), copied=(), **bounds):
        if operation in CLOSE:
            reconcile = repeat_floor = True
        elif operation == "report_usage":
            repeat_floor = True
        codex_receipts = list(codex_receipts)
        force_partial = force_partial or any(not entry[1] for entry in codex_receipts)
        codex_retroactive = any(len(entry) > 2 and entry[2] for entry in codex_receipts)
        partial = {"usage_complete": False} if operation != "report_usage" else None
        limit = MAX_LINES - len(foreign_lines)
        if limit <= 0:
            return partial if force_partial else None
        lines, complete, current, relevant = self.snapshot(run, copied=copied, **bounds)
        retroactive = self.is_retroactive(run, current) or codex_retroactive
        if retroactive and partial is not None:
            partial = dict(partial, retroactive=True)
        complete = complete and not force_partial
        meta = self.runs[run]
        confirmed, legacy, unconfirmed = self.confirmed_usage(run)
        previous = [row for row in self.published.values() if row["run"] == run]
        if meta["tiers"] is None:
            if (not lines or meta.get("continued") or meta.get("reused") or operation == "fail"
                    or (operation == "report_usage" and not complete)
                    or {line["model"] for line in lines} != {meta["model"]}):
                return partial if force_partial else None
            totals = {counter: sum(line[counter] for line in lines) for counter in COUNTERS}
            if max(totals.values()) > MAX_TOKENS:
                raise MeterError("usage_snapshot_too_large")
            floor = {counter: sum(column) for counter, column in zip(COUNTERS, zip(*(row["counts"] for row in previous)))}
            if any(totals[counter] < max(floor.get(counter, 0), legacy.get(counter, 0)) for counter in COUNTERS):
                return partial if force_partial else None
            self.remember_published(current, lines)
            payload = dict(totals, usage_complete=complete)
            if retroactive:
                payload["retroactive"] = True
            return payload

        sent = defaultdict(lambda: [0] * len(LINE_COUNTERS))
        for row in previous:
            add_response(sent[line_key(self.source, *row["dimension"])], row["counts"])
        # A submitted key may have been stored without confirmation. Count it
        # toward the lower bound and limit along with confirmed keys.
        totals = confirmed.copy()
        for key, counts in sent.items():
            totals[key] = merge_counts(totals.get(key), counts)
        candidates = []

        def candidate(line, key):
            floor = confirmed.get(key)
            measured = [line.get(counter) for counter in LINE_COUNTERS]
            needs_confirmation = repeat_floor and key in unconfirmed
            counts = merge_counts(floor, measured) if reconcile or needs_confirmation else measured
            if lower_counts(counts, totals.get(key)):
                return False
            totals[key] = counts
            # Matching the lower bound does not imply completeness on the server.
            repeat = repeat_floor and key not in sent_keys and (needs_confirmation or counts != measured)
            if counts != floor or repeat:
                candidates.append(line_with_counts(line, counts) if counts != measured else line)
            return True

        for line in lines:
            key = line_key(*(line[field] for field in LINE_FIELDS))
            if not candidate(line, key):
                complete = False
        supplied = set()
        for row in foreign_lines:
            parsed = reported_line(row, meta.get("start_day"))
            if not parsed:
                return None
            key, counts = parsed
            supplied.add(key)
            totals[key] = merge_counts(totals.get(key), counts)
        for row in chain.from_iterable(entry[0] for entry in codex_receipts):
            key = line_key(*(row[field] for field in LINE_FIELDS))
            if key not in supplied:
                candidate(row, key)
        if not candidates:
            return partial if force_partial or relevant and not complete else None
        check_token_limit(totals)
        candidates.sort(key=lambda line: line["day"], reverse=True)
        batch = candidates[:limit]
        self.remember_published(current, batch)
        meter = self.adapter
        if self.adapter == "claude-code" and bounds:
            meter = "claude-code-hook" if any(row["source"] == self.source for row in batch) else "codex"
        payload = dict(usage_lines=batch, usage_meter=f"kootok-meter/{METER_VERSION} {meter}",
                       usage_complete=complete and len(candidates) <= limit)
        if retroactive:
            payload["retroactive"] = True
        return payload

    def receipt(self, run, payload):
        """The CLI receipt contains checksums only for processed prefixes."""
        if _MEMORY_STATE.get() is not None:
            return
        journals = []
        for stream in self.streams.values():
            if stream.get("lost") or "identity" not in stream:
                continue
            size = stream["offset"]
            digest = hashlib.sha256()
            with open(stream["path"], "rb") as file:
                info = os.fstat(file.fileno())
                if [info.st_dev, info.st_ino] != stream["identity"] or info.st_size < size:
                    raise MeterError("journal_changed")
                if size and self.tail(file, size) != stream["tail"]:
                    raise MeterError("journal_changed")
                file.seek(0)
                remaining = size
                while remaining:
                    chunk = file.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise MeterError("journal_changed")
                    digest.update(chunk)
                    remaining -= len(chunk)
            journals.append(dict(path=stream["path"], size=size, sha256=digest.hexdigest()))
        self.receipts.append((receipt_dir(run) / (self.source + ".json"),
                              dict(run_id=run, source=self.source, journals=journals, **payload)))


class ClaudeSession(MeterSession):
    adapter = "claude-code"

    def journals(self):
        yield "", self.transcript
        directory = self.transcript.with_suffix("") / "subagents"
        for path in sorted(directory.glob("agent-*.jsonl")):
            if FILE_ID.fullmatch(path.stem[6:]):
                yield path.stem[6:], path

    def report_payload(self, run, operation, **options):
        root = run_dir(run)
        sources = root / "claude-sources"
        # A Claude Code fork changes sessionId but keeps the message.id and
        # requestId pair. The first prepared report assigns the pair to its source.
        # The shared run lock covers selection and writes. Other sessions' files
        # are read without their locks and replaced atomically.
        with session_lock(root / "claude-publish", prepared=True):
            indexed = {path.stem for path in state_files(sources, "*.json")}
            # Run metadata lets us account for reports from older meters.
            known = indexed | {path.stem for path in state_files(root, "*.json")}
            copied = set()
            for other in known - {self.session}:
                if not FILE_ID.fullmatch(other):
                    continue
                path = sessions_dir(self.adapter) / (other + ".json")
                error = "published_cache_invalid"
                ledger_error = None
                try:
                    ledger = decode_published(read_meter_state(path.with_suffix(".published"), error))
                except MeterError as problem:
                    ledger, ledger_error = None, problem
                if ledger is None:
                    ledger = decode_published(obj(read_meter_state(path, error)).get("published"))
                    if ledger is None and ledger_error:
                        raise ledger_error
                if ledger is not None:
                    copied.update(key for key, row in ledger["rows"].items() if row["run"] == run)
            payload = super().report_payload(run, operation, copied=copied, **options)
            if self.published_dirty:
                if self.session not in indexed:
                    write_json(sources / (self.session + ".json"), {})
                self.persist_published()
            return payload

    def read_record(self, key, stream, record):
        message = obj(record.get("message"))
        content = message.get("content")
        kind = record.get("type")
        if kind == "user":
            self.read_user(key, stream, record, content)
        if kind != "assistant":
            return

        when = timestamp(record)
        if not when:
            stream["lost"] = True
            return
        stream["clock"] = max(stream["clock"], when)
        point = [stream["clock"], key, stream["offset"], -1]
        self.read_response(stream, record, message, point, when[:10])
        for index, block in enumerate(blocks(content)):
            if block.get("type") == "tool_use":
                self.read_call(block, point[:3] + [index])

    def read_response(self, stream, record, message, point, day):
        model = model_id(message.get("model"))
        usage = obj(message.get("usage"))
        message_id = short_text(message.get("id"))
        if model == "<synthetic>" or not usage:
            return
        counts = usage_counts(usage)
        if not model or not message_id or counts is None:
            stream["lost"] = True
            return
        request_id = short_text(record.get("requestId"))
        key = json.dumps([message_id, request_id], separators=(",", ":"))
        row = self.responses.setdefault(key, dict(first=point, last=point, day=day))
        if point < row["first"]:
            row.update(first=point, day=day)
        if point >= row["last"]:
            row.update(last=point, model=model, fast=usage.get("speed") == "fast", counts=counts)

    def read_user(self, key, stream, record, content):
        results = [part for part in blocks(content) if part.get("type") == "tool_result"]
        if not results and not stream.get("first_user") and not record.get("isMeta") and not record.get("isCompactSummary"):
            stream.update(first_user=True, marker=prompt_marker(content))
        when = timestamp(record)
        if when and claude_human_message(record, content, results):
            self.record_human_message(stream, when)
        for index, part in enumerate(results):
            meta = obj(record.get("mcpMeta")) if len(results) == 1 else {}
            failed = part.get("is_error") or meta.get("isError") or meta.get("is_error")
            call = self.calls.get(short_text(part.get("tool_use_id")))
            if not call or call["point"][1] != key or not call.get("operation"):
                continue
            # mcpMeta and toolUseResult belong to the whole line, regardless of the block.
            values = [part.get("content")]
            if len(results) == 1:
                values.insert(0, meta)
                values.insert(1, record.get("toolUseResult"))
            for value in values:
                result = accepted_result(call["operation"], call.get("run"), value, failed)
                if result:
                    self.record_result(call, result)
                    if when:
                        call.setdefault("result_point", [max(when, call["point"][0]), key, stream["offset"], index])
                    break


class ExternalSession(MeterSession):
    state_version = 7
    start_at_result = True

    def valid_state(self, state):
        return super().valid_state(state) and all(
            (row.get("prompt") is None or type(row["prompt"]) is int and row["prompt"] >= 0)
            for row in state["responses"].values())

    def declare_owner(self, run):
        stream = self.streams[""]
        if (stream.get("marker_conflict")
                or stream.get("marker") not in (None, run)
                or stream.get("declared_owner") not in (None, run)
                or any(known != run for known in self.runs)
                or any(call.get("run") not in (None, run) for call in self.calls.values())
                or any(bound != run for bound in self.state["bindings"].values())
                or any(obj(span).get("run") not in (None, run)
                       for span in obj(self.state.get("delegations")).values())):
            raise MeterError("session_owner_conflict")
        # Skip the declaration when looking for markers in the first transcript lines.
        stream["declared_owner"] = run

    def point(self, key, stream, when, index=-1):
        stream["clock"] = max(stream["clock"], when)
        return [stream["clock"], key, stream["offset"], index]

    def answer(self, stream, point, when, model, counts, prompt=None):
        if not model or not valid_counts(counts):
            stream["lost"] = True
            return
        self.responses[str(stream["offset"])] = dict(first=point, last=point, day=when[:10], model=model,
                                                     fast=False, counts=counts, prompt=prompt)

    def start_ready(self, call):
        return True

    def tool_call(self, tool_id, name, args, point):
        if not TOOL.fullmatch(short_text(name)) or not tool_id or tool_id in self.calls:
            return None
        self.read_call(dict(id=tool_id, name=name, input=args), point)
        return self.calls[tool_id]

    def tool_result(self, call, result, point):
        self.record_result(call, result)
        call.setdefault("result_point", point)

    def full_receipt(self, run, *, force_partial=False, reconcile=False):
        lines, complete, current, _ = self.snapshot(run)
        confirmed, _, unconfirmed = self.confirmed_usage(run)
        rows = []
        totals = {}
        for row in lines:
            key = line_key(*(row[field] for field in LINE_FIELDS))
            counts = [row[counter] for counter in LINE_COUNTERS]
            if lower_counts(counts, confirmed.get(key)):
                if not reconcile and key not in unconfirmed:
                    complete = False
                    continue
                counts = merge_counts(confirmed[key], counts)
                row = line_with_counts(row, counts)
            totals[key] = counts
            rows.append(row)
        check_token_limit(totals)
        if rows:
            self.remember_published(current, rows)
        complete = bool(rows) and complete and not force_partial
        receipt = dict(complete=complete, usage_complete=complete, usage_lines=rows,
                       usage_meter=f"kootok-meter/{METER_VERSION} {self.adapter}")
        if self.is_retroactive(run, current):
            receipt["retroactive"] = True
        return receipt


def json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def codex_user_content(record_type, payload):
    if record_type == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        return payload.get("content")
    if record_type == "event_msg" and payload.get("type") == "user_message":
        return payload.get("message") or payload.get("text") or payload.get("content")
    if record_type == "event_msg" and payload.get("type") == "item_completed":
        item = obj(payload.get("item"))
        if item.get("type") in ("UserMessage", "user_message"):
            return item.get("content") or item.get("text") or item.get("message")
    return None


def codex_tool_output(raw):
    if isinstance(raw, str):
        raw = CODEX_OUTPUT_HEADER.sub("", raw, count=1)
    value = json_value(raw)
    if not isinstance(value, list):
        return raw
    content = []
    for part in blocks(value):
        text = part.get("text")
        if part.get("type") not in ("text", "input_text") or not isinstance(text, str):
            continue
        text = CODEX_OUTPUT_HEADER.sub("", text, count=1)
        if text:
            content.append({"type": "text", "text": text})
    return content


class CodexSession(ExternalSession):
    adapter = "codex"

    def __init__(self, session, transcript, state=None, published=None):
        stored_path = obj(state).get("transcript")
        if isinstance(stored_path, str) and stored_path != str(transcript):
            try:
                # The hook can supply the resolved path. The CLI searches under CODEX_HOME.
                if transcript.samefile(stored_path):
                    state = dict(state, transcript=str(transcript))
            except OSError:
                pass
        super().__init__(session, transcript, state, published)
        if "delegations" not in self.state:
            old = obj(obj(state).get("delegations"))
            self.state["delegations"] = {start: span for start, span in old.items() if self.valid_delegation(span)}

    @staticmethod
    def valid_delegation(span):
        return has_fields(span, run=str, offset=int) and run_uuid(span["run"]) and span["offset"] >= 0

    def valid_state(self, state):
        if not super().valid_state(state):
            return False
        for stream in state["streams"].values():
            total = stream.get("codex_total", [0, 0, 0])
            pending = stream.get("awaiting_usage", [])
            if (not isinstance(total, list) or len(total) != 3
                    or any(type(value) is not int or value < 0 for value in total)
                    or not isinstance(pending, list)
                    or not all(isinstance(tool, str) and tool in state["calls"] for tool in pending)):
                return False
        windows = state.get("delegations", {})
        return (isinstance(windows, dict)
                and all(self.valid_delegation(span) for span in windows.values())
                and all("usage_point" not in call or valid_point(call["usage_point"])
                        for call in state["calls"].values()))

    def read_record(self, key, stream, record):
        kind = record.get("type")
        payload = obj(record.get("payload"))
        event = payload.get("type")
        item = obj(payload.get("item"))
        if not stream.get("marker_search_done"):
            self.read_marker(stream, kind, payload, item)
        user_content = codex_user_content(kind, payload)
        if user_content is not None and codex_human_content(user_content):
            user_when = timestamp(record)
            if user_when:
                self.record_human_message(stream, user_when)
        if kind == "turn_context":
            stream["model"] = model_id(payload.get("model"))
            return
        completed_tool = kind == "event_msg" and event == "item_completed" and item.get("type") == "McpToolCall"
        if not (completed_tool or kind == "event_msg" and event == "token_count" or
                kind == "response_item" and event in ("function_call", "function_call_output")):
            return
        when = timestamp(record)
        if not when:
            stream["lost"] = True
            return
        point = self.point(key, stream, when)
        if completed_tool:
            self.completed_tool(stream, item, point)
        elif kind == "event_msg":
            self.read_tokens(stream, point, when, obj(payload.get("info")))
        elif event == "function_call":
            tool_id = short_text(payload.get("call_id"))
            namespace = short_text(payload.get("namespace"))
            name = short_text(payload.get("name"))
            if namespace.startswith("mcp__") and not name.startswith("mcp__"):
                name = namespace + "__" + name
            self.tool_call(tool_id, name, obj(json_value(payload.get("arguments"))), point)
        else:
            tool_id = short_text(payload.get("call_id"))
            call = self.calls.get(tool_id)
            if call:
                result = accepted_result(call["operation"], call.get("run"), codex_tool_output(payload.get("output")))
                if result:
                    self.record_completed_tool(stream, tool_id, call, result, point)

    def read_marker(self, stream, kind, payload, item):
        event = payload.get("type")
        model_item = event in ("reasoning", "function_call", "custom_tool_call") or (
            event == "message" and payload.get("role") == "assistant")
        model_event = (event == "token_count" and payload.get("info")
                       or event == "item_completed" and item.get("type") in ("AgentMessage", "AgentReasoning", "McpToolCall"))
        if kind == "response_item" and model_item or kind == "event_msg" and model_event:
            stream["marker_search_done"] = True
            return
        content = codex_user_content(kind, payload)
        if content is None:
            return
        markers = prompt_markers(content, CODEX_CLIENT_BLOCKS)
        if stream.get("marker"):
            markers.add(stream["marker"])
        set_stream_marker(stream, markers)
        stream["opening_user_records"] = stream.get("opening_user_records", 0) + 1
        stream["marker_search_done"] = len(markers) > 1 or stream["opening_user_records"] >= CODEX_INITIAL_USER_LIMIT

    def completed_tool(self, stream, item, point):
        tool_id = short_text(item.get("id"))
        server = short_text(item.get("server"))
        name = short_text(item.get("tool"))
        if not server or not name.startswith("run_"):
            return
        args = obj(json_value(item.get("arguments")))
        call = self.calls.get(tool_id) or self.tool_call(tool_id, f"mcp__{server}__{name}", args, point)
        if not call or call["server"] != server or "run_" + call["operation"] != name:
            return
        result = accepted_result(call["operation"], call.get("run"), item.get("result") or item.get("error"))
        if result:
            self.remember_tool_arguments(call, args, point)
            self.record_completed_tool(stream, tool_id, call, result, point)

    def record_completed_tool(self, stream, tool_id, call, result, point):
        self.tool_result(call, result, point)
        if call["operation"] in ("start", *CLOSE) and "usage_point" not in call:
            pending = stream.setdefault("awaiting_usage", [])
            if tool_id not in pending:
                pending.append(tool_id)

    def read_tokens(self, stream, point, when, info):
        if not info:
            return
        last = obj(info.get("last_token_usage"))
        total = obj(info.get("total_token_usage"))
        counts = [total.get(field) for field in ("input_tokens", "cached_input_tokens", "output_tokens")]
        if any(type(value) is not int or value < 0 for value in counts):
            stream["lost"] = True
            return
        previous = stream.get("codex_total") or [0, 0, 0]
        if counts == previous:
            return
        stream["codex_total"] = counts
        delta = counts if lower_counts(counts, previous) else [value - old for value, old in zip(counts, previous)]
        for tool_id in stream.pop("awaiting_usage", []):
            self.calls[tool_id]["usage_point"] = point
        whole, cached, output = delta
        prompt = last.get("input_tokens")
        if type(prompt) is not int or prompt < 0:
            stream["lost"] = True
            return
        self.answer(stream, point, when, stream.get("model"), [whole - cached, output, cached, 0, 0], prompt)

    def start_ready(self, call):
        # Codex may append token_count after function_call_output.
        return "usage_point" in call

    def closing_answer_pending(self, run, cutoff=None):
        meta = self.runs[run]
        if not meta["server"] or meta["orchestrated"]:
            return False
        return not any(call.get("run") == run and call.get("server") == meta["server"]
                       and call["operation"] in CLOSE and call.get("result", {}).get("ok")
                       and (point := call.get("usage_point")) and (cutoff is None or point <= cutoff)
                       and str(point[2]) in self.responses for call in self.calls.values())

    def delegate(self, run, start):
        self.state.setdefault("delegations", {})[start] = dict(run=run, offset=self.streams[""]["offset"])

    def ownership(self, cutoff, skip, stalled=None):
        windows = sorted(obj(self.state.get("delegations")).items(), reverse=True)
        for key, owner in super().ownership(cutoff, skip, stalled=stalled):
            when, _, offset, _ = self.responses[key]["first"]
            assigned = next((span["run"] for start, span in windows
                             if when >= start and offset < span["offset"]), owner)
            if assigned is not None and stalled is not None:
                stalled.pop(key, None)
            yield key, assigned


class AntigravitySession(ExternalSession):
    adapter = "antigravity"

    def valid_state(self, state):
        return super().valid_state(state) and all(
            isinstance(pending := stream.get("antigravity_tools", []), list)
            and all(isinstance(tool, str) and tool in state["calls"] for tool in pending)
            for stream in state["streams"].values())

    def read_record(self, key, stream, record):
        kind = record.get("type")
        if kind == "USER_INPUT" and not stream.get("first_user"):
            stream["first_user"] = True
            set_stream_marker(stream, prompt_markers(record.get("content")))
        when = timestamp({"timestamp": record.get("created_at")})
        if not when:
            stream["lost"] = True
            return
        if antigravity_human_message(record):
            self.record_human_message(stream, when)
        point = self.point(key, stream, when)
        model = model_id(record.get("model"))
        if model:
            stream["last_model"] = model
        elif kind == "CHECKPOINT":
            model = stream.get("last_model")
        if "input_tokens" in record or "output_tokens" in record or "cache_read_tokens" in record:
            self.answer(stream, point, when, model,
                        [record.get("input_tokens"), record.get("output_tokens"), record.get("cache_read_tokens", 0), 0, 0])
        if kind == "PLANNER_RESPONSE":
            pending = stream["antigravity_tools"] = []
            for index, tool in enumerate(blocks(record.get("tool_calls"))):
                if tool.get("name") != "call_mcp_tool":
                    continue
                args = obj(tool.get("args"))
                server = short_text(json_value(args.get("ServerName")) or args.get("ServerName"))
                name = short_text(json_value(args.get("ToolName")) or args.get("ToolName"))
                if server and name.startswith("run_"):
                    tool_id = f"{stream['offset']}:{index}"
                    call = self.tool_call(tool_id, f"mcp__{server}__{name}",
                                          obj(json_value(args.get("Arguments"))), point[:3] + [index])
                    if call:
                        pending.append(tool_id)
        elif kind == "GENERIC" and stream.get("antigravity_tools"):
            self.read_generic_result(stream, record, point)

    def read_generic_result(self, stream, record, point):
        raw = record.get("content")
        if not isinstance(raw, str) or not raw.startswith("Created At: "):
            return
        rows = raw.splitlines()
        offset = 0
        while (offset + 1 < len(rows) and rows[offset].startswith("Created At: ")
               and rows[offset + 1].startswith("Completed At: ")):
            offset += 2
        value = "\n".join(rows[offset:])
        pending = stream["antigravity_tools"]
        matches = []
        for tool in pending:
            call = self.calls[tool]
            result = accepted_result(call["operation"], call.get("run"), value)
            if result:
                matches.append((tool, result))
        # Parallel replies are sometimes logged out of call order.
        if len(matches) == 1:
            tool, result = matches[0]
            self.tool_result(self.calls[tool], result, point)
            pending.remove(tool)


SESSION_TYPES = {"claude-code": ClaudeSession, "codex": CodexSession, "antigravity": AntigravitySession}


def remember_run(meter, run):
    meta = meter.runs[run]
    if not meta.get("continued"):
        path = run_dir(run) / (meter.cache_name + ".json")
        previous = read_json(path, state=True)
        if not previous or meta.get("start_day") and not previous.get("start_day"):
            write_json(path, meta)


def known_run(run, server=None):
    rows = (read_json(path, state=True) for path in sorted(state_files(run_dir(run), "*.json")))
    matches = [meta for meta in rows if meta.get("run") == run and valid_run_meta(meta)
               and (server is None or meta["server"] == server)]
    if not matches or any(meta["server"] != matches[0]["server"] for meta in matches):
        return None
    original = min(matches, key=lambda meta: meta.get("start_day") or "9999-12-31")
    return dict(original, continued=True)


def identify_run(meter, run, server):
    meta = meter.runs.get(run)
    if not meta or not meta["server"]:
        meta = known_run(run, server)
        if meta:
            meter.runs[run] = meta
    elif meta.get("reused") and not meta.get("start_day"):
        origin = known_run(run, server)
        if origin:
            meta["start_day"] = origin.get("start_day")
    return meta and meta["server"] == server


def direct_usage_payload(meter, run, operation, bounds):
    # A separate call sends rows. Top-level counters for older servers
    # are still available through the original model call or measure.
    if meter.runs[run]["tiers"] is None:
        return None
    payload = meter.report_payload(run, operation, codex_receipts=read_codex_receipts(run), **bounds)
    if operation == "progress" and not obj(payload).get("usage_lines"):
        return None
    if operation not in CLOSE or "usage_lines" in obj(payload) or obj(payload).get("usage_complete") is not False:
        return payload
    # Without a row, progress does not mark the source as partial. Resend accepted values.
    confirmed, _, _ = meter.confirmed_usage(run)
    for key, counts in confirmed.items():
        source, model, tier, day = json.loads(key)
        if source != meter.source:
            continue
        row = dict(source=source, model=model, tier=tier, day=day, **dict(zip(COUNTERS, counts[1:])))
        if counts[0] is not None:
            row["requests"] = counts[0]
        resent = dict(usage_lines=[row], usage_meter=f"kootok-meter/{METER_VERSION} claude-code-hook",
                      usage_complete=False)
        if obj(payload).get("retroactive"):
            resent["retroactive"] = True
        return resent
    log_meter("auto_partial_unreported")
    return None


def hook_context(message, phase="PreToolUse"):
    return dict(hookSpecificOutput=dict(hookEventName=phase, additionalContext=message))


def measure_context(run, transcript):
    script = shlex.quote(str(Path(__file__).resolve()))
    journal = shlex.quote(transcript)
    return hook_context(f"The meter could not report usage. Run `python3 {script} measure --run {run} "
                        f"--transcript {journal}` "
                        "and pass the resulting fields to `run_progress` for an open run "
                        "or to `run_report_usage` for a closed run. "
                        "Omit the model's top-level `tokens_*` when closing a run or sending usage rows. "
                        "If the server stores the top-level counters first, it will reject the rows with `run_usage_already_reported`.")


def deliver_hook_usage(session, transcript, run, operation, event, payload, meta):
    plugin_server = (obj(event.get("mcp_server")).get("source") == "plugin"
                     and event["tool_name"].startswith("mcp__plugin_kootok_kootok__"))
    event_transcript = event["transcript_path"]
    try:
        credentials = mcp_credentials(use_plugin_options=plugin_server)
    except MeterError:
        credentials = None
    if not credentials:
        log_meter("direct_credentials_missing")
        return measure_context(run, event_transcript)

    tool = "report_usage" if operation == "report_usage" else "progress"
    closing = operation in CLOSE
    args = obj(event.get("tool_input"))
    identifiers = {key: args[key] for key in ("run_id", "workspace_id", "executor_ref")
                   if isinstance(args.get(key), str)}
    if tool == "progress":
        # The server records a heartbeat and keeps the executor's note.
        identifiers["note"] = ""

    for attempt in range(2):
        try:
            result = mcp_tool(credentials, "run_" + tool, dict(identifiers, **payload), timeout=6)
        except MeterError as error:
            outcome = dict(error=str(error), confirmed_usage_lines=error.confirmed_usage_lines)
        else:
            outcome = accepted_result(tool, run, result) or {"error": "mcp_rejected"}
        code = outcome.get("error") or outcome.get("rejected") or ""
        if code and not USAGE_ERROR.fullmatch(code):
            log_meter(code)
            # The response to the model's call determines the run state.
            if operation != "progress" and (code not in CLOSED_ERRORS or (closing and code == "run_not_found")):
                return measure_context(run, event_transcript)
            return None

        retry = (attempt == 0 and closing and code == "run_usage_invalid"
                 and bool(outcome.get("confirmed_usage_lines")))
        with locked_session(session, transcript) as meter:
            meter.runs.setdefault(run, meta)
            if tool == "progress":
                remember_progress_rejection(run, outcome, log_retry=True)
            elif code:
                log_meter(code)
            meter.confirm_usage(run, payload, outcome)
            if retry:
                # The rejection rolled back the whole batch. Retry with the lower bound
                # for each key, including rows that were not yet written.
                payload = dict(payload, usage_lines=meter.reconcile_supplied_lines(run, payload["usage_lines"]))
        if retry:
            continue
        if code and closing:
            return measure_context(run, event_transcript)
        if not code and tool == "report_usage":
            return hook_context("The meter already reported usage in a separate `run_report_usage` call. "
                                "A `run_usage_*` rejection on the model's call without usage rows is expected.")
        return None
    return None


def hook_heartbeat_path(run):
    return run_dir(run) / "heartbeat.json"


def hook_heartbeats(run):
    state = read_json(hook_heartbeat_path(run), state=True)
    raw = state.get("heartbeats")
    if not isinstance(raw, list):
        return ()
    return tuple(ts for item in raw if isinstance(item, str) and (ts := timestamp({"timestamp": item})))


def record_hook_heartbeat(run, *, now=None, closed=False, confirmed_at=None):
    if not run:
        return
    at = time.time() if now is None else now
    path = hook_heartbeat_path(run)
    previous = read_json(path, state=True)
    data = {"at": at}
    if closed or previous.get("closed") is True:
        data["closed"] = True
    beats = [item for item in previous.get("heartbeats", [])
             if isinstance(item, str) and timestamp({"timestamp": item})]
    if isinstance(confirmed_at, str) and (ts := timestamp({"timestamp": confirmed_at})):
        if not beats or beats[-1] != ts:
            beats.append(ts)
        if len(beats) > 2000:
            beats = beats[-2000:]
    if beats:
        data["heartbeats"] = beats
    try:
        write_json(path, data)
    except (MeterError, OSError, ValueError):
        pass


def hook_heartbeat_due(run, now):
    state = read_json(hook_heartbeat_path(run), state=True)
    if state.get("closed") is True:
        return False
    last = state.get("at")
    if isinstance(last, (int, float)) and not isinstance(last, bool) and now - last < HOOK_HEARTBEAT_INTERVAL:
        return False
    return True


def send_hook_heartbeat(event):
    try:
        credentials = mcp_credentials(use_plugin_options=True)
    except MeterError as error:
        log_meter(str(error))
        return None
    if not credentials:
        return None
    transcript_raw = event.get("transcript_path")
    session_raw = event.get("session_id")
    if not isinstance(transcript_raw, str) or not transcript_raw or not isinstance(session_raw, str) or not session_raw:
        return None
    transcript = Path(transcript_raw).expanduser().absolute()
    if journal_identity(transcript, "codex"):
        return None
    transcript, path_agent = main_transcript(transcript)
    streams = hook_streams(event, path_agent)
    if not streams:
        return None
    now = time.time()
    due_runs = []
    with locked_session(session_raw, transcript, "claude-code") as meter:
        meter.scan()
        stream = next((key for key in streams if key in meter.streams), streams[0])
        candidates = meter.active_runs(stream)
        due_runs = [run for run in candidates if hook_heartbeat_due(run, now)][:HOOK_HEARTBEAT_BATCH]
        if not due_runs:
            if not candidates and not meter.runs and not meter.state["bindings"] and not any(
                    stream_run_marker(s) for s in meter.streams.values()):
                meter.skip_persist = True
            return None
        for run in due_runs:
            record_hook_heartbeat(run, now=now)
    started = time.monotonic()
    for index, run in enumerate(due_runs):
        if index and time.monotonic() - started >= HOOK_HEARTBEAT_BUDGET:
            break
        try:
            result = mcp_tool(credentials, "run_progress", {"run_id": run, "note": ""}, timeout=HOOK_HEARTBEAT_TIMEOUT)
        except MeterError as error:
            code = str(error)
            if code in CLOSED_ERRORS:
                record_hook_heartbeat(run, now=now, closed=True)
            log_meter(code)
            if code == "mcp_unavailable":
                break
        except Exception:
            log_meter("hook_heartbeat_failed")
        else:
            accepted = accepted_result("progress", run, result)
            if not accepted:
                log_meter("mcp_rejected")
            elif accepted.get("error") in CLOSED_ERRORS:
                record_hook_heartbeat(run, now=now, closed=True)
            elif accepted.get("ok"):
                record_hook_heartbeat(run, now=now, confirmed_at=utc_now().isoformat(timespec="microseconds"))
    return None


def handle_hook(event):
    phase = event.get("hook_event_name")
    match = TOOL.fullmatch(short_text(event.get("tool_name")))
    if not match:
        if phase == "PostToolUse":
            return send_hook_heartbeat(event)
        return None
    server, operation = match.groups()
    post = phase in ("PostToolUse", "PostToolUseFailure")
    if not post and (phase != "PreToolUse" or operation not in MEASURE):
        return None
    tool_id = short_text(event.get("tool_use_id"))
    args = obj(event.get("tool_input"))
    run = run_uuid(args.get("run_id"))
    if not tool_id or (operation != "start" and not run):
        return None
    result = None
    if post:
        at = utc_now().isoformat(timespec="microseconds")
        failed = phase == "PostToolUseFailure"
        result = accepted_result(operation, run, event.get("error" if failed else "tool_response"), failed)
        if not result:
            return None
    transcript = Path(event["transcript_path"]).expanduser().absolute()
    session = journal_identity(transcript, "codex")
    if session:
        if run_uuid(event["session_id"]) != session:
            return None
        adapter, streams = "codex", [""]
    else:
        session, adapter = event["session_id"], "claude-code"
        transcript, path_agent = main_transcript(transcript)
        streams = hook_streams(event, path_agent)
    if not streams:
        return None
    with locked_session(session, transcript, adapter) as meter:
        # The Codex call may not be in the JSONL file when the hook runs. The counter
        # for the current response will appear later, after the MCP call.
        meter.scan(tool_id if adapter == "claude-code" else None)
        call = meter.calls.get(tool_id)
        if call and (call["point"][1] not in streams or call.get("server") != server
                     or call.get("operation") != operation or operation != "start" and call.get("run") != run):
            return None
        stream = call["point"][1] if call else next((key for key in streams if key in meter.streams), streams[0])
        if post:
            if call:
                meter.remember_tool_arguments(call, args, call["point"])
            meter.post(call, tool_id, stream, server, operation, run, result, at)
            if operation == "start" and call and call.get("run"):
                remember_run(meter, call["run"])
                record_hook_heartbeat(call["run"])
            elif run:
                if operation == "progress" and result.get("ok"):
                    record_hook_heartbeat(run)
                if (operation in CLOSE and result.get("ok")) or result.get("error") in CLOSED_ERRORS:
                    record_hook_heartbeat(run, closed=True)
                if identify_run(meter, run, server):
                    if operation == "progress":
                        remember_progress_rejection(run, result, log_retry=True)
                    if operation in MEASURE:
                        meter.confirm_usage(run, args, result, at=at)
                        if call:
                            meter.confirm_journal_usage(run, (call,))
                    if (operation in ("finish", "fail") and result.get("error") == "run_usage_invalid"
                            and result.get("confirmed_usage_lines")):
                        log_meter("run_usage_invalid")
                        if adapter == "claude-code" and claim_close_retry_hint(run):
                            mode = event.get("permission_mode")
                            step = "The hook will rebuild the usage rows using the confirmed counters."
                            if isinstance(mode, str) and mode not in LEGACY_MODES:
                                step = ("Do not resend stale usage rows manually. Omit them if the hook reports usage, "
                                        "or raise any reduced counters to their confirmed values.")
                            return hook_context(f"Confirmed counters have been saved. Retry `run_{operation}` once. "
                                                + step, phase)
            return None
        if not identify_run(meter, run, server):
            return None
        remember_run(meter, run)
        meter.confirm_journal_usage(run)
        if operation == "progress" and meter.progress_disabled(run, server):
            return None
        mode = event.get("permission_mode")
        direct = adapter == "claude-code" and isinstance(mode, str) and mode not in LEGACY_MODES
        meta = meter.runs[run]
        supplied = args.get("usage_lines", [])
        if direct:
            if any(row.get("source") == meter.source for row in blocks(supplied)):
                return None
            if meta["tiers"] is None:
                log_meter("auto_metering_unavailable")
                return measure_context(run, event["transcript_path"])
        elif (not isinstance(supplied, list)
              or meta["tiers"] is None and {"usage_lines", "usage_meter"} & args.keys()):
            return None
        cutoff = call["point"] if call else None
        skip = None
        if not call and adapter == "claude-code":
            last = max(((row["last"], key) for key, row in meter.responses.items()
                        if row["last"][1] == stream), default=None)
            if last:
                cutoff, skip = last
        bounds = dict(cutoff=cutoff, skip=skip,
                      boundary_missing=not call and operation in CLOSE and adapter == "claude-code")
        if direct:
            payload = direct_usage_payload(meter, run, operation, bounds)
        else:
            original = supplied
            if operation in CLOSE and supplied:
                supplied = meter.reconcile_supplied_lines(run, supplied)
            foreign = [row for row in supplied if obj(row).get("source") != meter.source]
            pending_close = adapter == "codex" and operation in CLOSE and meter.closing_answer_pending(run, cutoff)
            payload = meter.report_payload(run, operation, foreign_lines=foreign, force_partial=pending_close,
                                           codex_receipts=read_codex_receipts(run) if adapter == "claude-code" else (),
                                           **bounds)
            if not payload and supplied == original:
                return None
            payload = payload or {}
            if payload.keys() - {"usage_complete", "retroactive"} or supplied != original:
                updated = {key: value for key, value in args.items()
                           if not key.startswith("tokens_") and key != "cost_usd"}
            else:
                updated = dict(args)
            if supplied != original:
                updated["usage_lines"] = supplied
            if "usage_lines" in payload and foreign:
                payload["usage_lines"] = foreign + payload["usage_lines"]
            if "usage_complete" in payload and (foreign or operation in CLOSE):
                payload["usage_complete"] = payload["usage_complete"] and args.get("usage_complete") is not False
            updated.update(payload)
            output = dict(hookEventName=phase, updatedInput=updated)
            if adapter == "codex":
                output["permissionDecision"] = "allow"
            return dict(hookSpecificOutput=output)
    if payload:
        return deliver_hook_usage(session, transcript, run, operation, event, payload, meta)
    return None


def cached_sessions():
    return (read_json(path, state=True) for path in state_files(state_root() / "sessions", "*.json"))


def candidate_transcripts():
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    return (config / "projects").glob("*/*.jsonl")


def has_run(state, run):
    return (run in obj(state.get("runs")) or run in obj(state.get("bindings")).values()
            or any(stream_run_marker(obj(stream)) == run for stream in obj(state.get("streams")).values()))


def find_transcript(run, agent=None):
    candidates = []
    cached = {Path(state["transcript"]): has_run(state, run)
              for state in cached_sessions() if has_fields(state, transcript=str)}
    continuation = known_run(run)
    for path in sorted(cached.keys() | set(candidate_transcripts())):
        if not FILE_ID.fullmatch(path.stem):
            continue
        if agent:
            if (path.with_suffix("") / "subagents" / ("agent-" + agent + ".jsonl")).is_file():
                candidates.append(path)
            continue
        if cached.get(path):
            candidates.append(path)
            continue
        meter = ClaudeSession(path.stem, path)
        journals = (journal for _, journal in meter.journals() if journal.is_file())
        # Fast filter. Only linked tool_use/result records or the first marker can confirm the run.
        needle = run.encode("ascii")
        for journal in journals:
            with journal.open("rb") as file:
                if any(needle in line.lower() for line in file):
                    meter.scan()
                    if has_run(meter.state, run) or continuation and any(
                            call.get("run") == run and call.get("server") == continuation["server"]
                            for call in meter.calls.values()):
                        candidates.append(path)
                    break
    if len(candidates) != 1:
        raise MeterError("session_not_identified" if not candidates else "session_ambiguous")
    return candidates[0]


def codex_transcripts():
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return (root / "sessions").glob("*/*/*/rollout-*.jsonl")


def antigravity_brain():
    return Path.home() / ".gemini" / "antigravity" / "brain"


def journal_identity(path, adapter):
    if adapter == "codex":
        match = CODEX_ROLLOUT.fullmatch(path.name)
        return match[1].lower() if match else None
    if adapter == "antigravity":
        try:
            root = antigravity_brain()
            parts = path.absolute().relative_to(root.absolute()).parts
            if path.resolve().relative_to(root.resolve()).parts != parts:
                return None
        except (ValueError, OSError, RuntimeError):
            return None
        if len(parts) == 4 and parts[1:] == (".system_generated", "logs", "transcript.jsonl"):
            return parts[0] if FILE_ID.fullmatch(parts[0]) else None
        return None
    return file_id(path.stem)


def external_candidates(adapter, started=None):
    paths = (codex_transcripts() if adapter == "codex" else
             antigravity_brain().glob("*/.system_generated/logs/transcript.jsonl"))
    longest = {}
    for path in sorted(paths):
        session = journal_identity(path, adapter)
        if not session:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if (stat.S_ISREG(info.st_mode) and (started is None or info.st_mtime >= started)
                and (session not in longest or info.st_size > longest[session][0])):
            longest[session] = (info.st_size, path.absolute())
    return {session: path for session, (_, path) in longest.items()}


def matching_external(adapter, run, candidates, marker_only=False):
    needle = run.encode("ascii")
    for session, path in candidates.items():
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode) or not any(
                        needle in line.lower() for line in file):
                    continue
        except OSError:
            continue
        meter = SESSION_TYPES[adapter](session, path)
        meter.scan()
        if obj(meter.streams.get("")).get("marker") == run or not marker_only and run in meter.runs:
            yield path


def locate_journal(run, adapter, transcript):
    if transcript:
        path = transcript.expanduser().absolute()
        if not adapter:
            adapter = next((name for name in ("codex", "antigravity") if journal_identity(path, name)),
                           "claude-code")
        # Check an explicit transcript.jsonl path too, to avoid reading chunks or backup roots.
        if adapter == "claude-code" and ".gemini" in path.parts and path.name == "transcript.jsonl":
            raise MeterError("invalid_transcript")
        path = main_transcript(path)[0] if adapter == "claude-code" else path
        if not journal_identity(path, adapter):
            raise MeterError("invalid_transcript")
        return adapter, path
    if adapter in (None, "claude-code"):
        try:
            return "claude-code", find_transcript(run)
        except MeterError as error:
            if adapter or str(error) != "session_not_identified":
                raise
    matches = [(name, path) for name in ([adapter] if adapter else ("codex", "antigravity"))
               for path in matching_external(name, run, external_candidates(name))]
    if len(matches) != 1:
        raise MeterError("session_not_identified" if not matches else "session_ambiguous")
    return matches[0]


def run_metadata(run, tier_result, **fields):
    return dict(run=run, stage="", model="", tiers=read_tiers(tier_result), server="", orchestrated=True,
                stall_after_seconds=stall_after(tier_result), **fields)


def mcp_credentials(*, use_plugin_options=False):
    url = key = None
    if use_plugin_options:
        url = os.environ.get("CLAUDE_PLUGIN_OPTION_KOOTOK_URL")
        key = os.environ.get("CLAUDE_PLUGIN_OPTION_KOOTOK_KEY")
    if not url or not key:
        url = os.environ.get("KOOTOK_MCP_URL")
        key = os.environ.get("KOOTOK_AGENT_KEY")
    try:
        if not url and not key:
            path = Path.home() / ".kootok" / "credentials"
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
                    raise MeterError("credentials_invalid")
                data = obj(json.loads(file.read(16 * 1024 + 1)))
            url, key = data.get("KOOTOK_MCP_URL"), data.get("KOOTOK_AGENT_KEY")
        if not isinstance(url, str) or not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key):
            raise MeterError("credentials_invalid")
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            raise MeterError("credentials_invalid")
        if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise MeterError("credentials_https_required")
    except (OSError, ValueError, RecursionError):
        raise MeterError("credentials_invalid") from None
    return url, key


def mcp_tool(credentials, name, args, *, timeout=15):
    """Send a Kootok MCP request from the meter without opening a session."""
    url, key = credentials
    body = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
    req = request.Request(url, json.dumps(body, allow_nan=False).encode("utf-8"),
                          {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    req.add_unredirected_header("Authorization", "Bearer " + key)
    # Allow local HTTP only if the key will not be sent through a proxy.
    open_request = request.build_opener(request.ProxyHandler({})).open if req.type == "http" else request.urlopen
    rpc = {}
    try:
        with open_request(req, timeout=timeout) as reply:
            if reply.headers.get_content_type() == "text/event-stream":
                event = []
                for line in reply:
                    if line.startswith(b"data:"):
                        event.append(line[5:].strip())
                    elif not line.strip() and event:
                        rpc = obj(json.loads(b"\n".join(event)))
                        if rpc.get("id") == 1:
                            break
                        event.clear()
            else:
                rpc = obj(json.loads(reply.read()))
    except (OSError, HTTPException, ValueError, RecursionError):
        raise MeterError("mcp_unavailable") from None
    result, failed = tool_reply(rpc.get("result"))
    if rpc.get("id") != 1 or rpc.get("error") or failed:
        code = short_text(result.get("code"))
        raise MeterError(code if code in CLOSED_ERRORS or USAGE_ERROR.fullmatch(code) else "mcp_rejected",
                         confirmed_usage_lines=usage_conflict_lines(result))
    return result


def send_report(run, workspace, payload):
    credentials = mcp_credentials()
    if not credentials:
        raise MeterError("report_credentials_required")
    args = dict(run_id=run, **payload)
    if workspace:
        args["workspace_id"] = workspace
    result = mcp_tool(credentials, "run_report_usage", args)
    if run_uuid(result.get("run_id")) != run or obj(result.get("usage")).get("rejected"):
        raise MeterError("report_rejected")
    return result


def capture_output(source, target, hints, channel):
    """Copy the stream byte for byte. Only short lines are needed to find the session."""
    tail = b""
    discard = False
    with source:
        while chunk := source.read1(65536):
            if target:
                try:
                    target.write(chunk)
                    target.flush()
                except OSError:
                    target = None
            if channel in hints:
                continue
            lines = (tail + chunk).split(b"\n")
            tail = lines.pop()
            if discard and lines:
                lines = lines[1:]
                discard = False
            if len(tail) > 16384:
                tail = b""
                discard = True
            if channel == "stdout":
                for line in lines:
                    if b"thread.started" not in line:
                        continue
                    event = obj(json_value(line.decode("utf-8", errors="replace")))
                    if event.get("type") == "thread.started" and run_uuid(event.get("thread_id")):
                        hints[channel] = run_uuid(event["thread_id"])
                        break
            else:
                for line in lines:
                    match = CODEX_SESSION_LINE.fullmatch(line)
                    if match:
                        hints[channel] = match[1].decode("ascii").lower()
                        break


class CodexExec:
    def __init__(self, run, args, *, metering_enabled=True):
        self.run = run
        self.workspace = args.workspace
        self.hints = {}
        self.transcript = None
        self.interrupted = None
        self.metering_enabled = metering_enabled
        self.metering = {}
        self.credentials = None
        self.usage_conflict = False
        self.executor_ref = (args.executor_ref or "").strip()
        if not self.metering_enabled:
            return
        if args.metering:
            try:
                self.metering, _ = tool_reply(read_json(args.metering))
            except (OSError, ValueError, RecursionError):
                log_meter("meter_io_or_format_error")
        try:
            self.credentials = mcp_credentials()
            if self.credentials and not self.executor_ref:
                self.credentials = None
                log_meter("executor_ref_required")
        except MeterError as error:
            log_meter(str(error))

    def locate(self):
        if self.transcript:
            return self.transcript
        candidates = external_candidates("codex", self.started.timestamp())
        for channel in ("stdout", "stderr"):
            path = candidates.get(self.hints.get(channel))
            if path:
                self.transcript = path
                return path
        matches = list(matching_external("codex", self.run, candidates, marker_only=True))
        if len(matches) != 1:
            raise MeterError("session_not_identified" if not matches else "session_ambiguous")
        self.transcript = matches[0]
        return self.transcript

    def fetch_metering(self):
        if self.credentials and read_tiers(self.metering) is None:
            try:
                self.metering = mcp_tool(self.credentials, "model_prices_list", {})
            except MeterError as error:
                log_meter(str(error))

    def sample(self, *, final=False, sent_keys=()):
        transcript = self.locate()
        session = journal_identity(transcript, "codex")
        with locked_session(session, transcript, "codex") as meter:
            meter.scan()
            meter.delegate(self.run, self.started.isoformat(timespec="microseconds"))
            meta = meter.runs.get(self.run) or known_run(self.run)
            if not meta or meta["tiers"] is None:
                tiers = read_tiers(self.metering)
                if tiers is None:
                    meter.receipt(self.run, dict(complete=False, usage_complete=False, reason="metering_not_available"))
                    log_meter("metering_not_available")
                    return None
                meta = (dict(meta, tiers=tiers) if meta else
                        run_metadata(self.run, self.metering, start_day=self.started.date().isoformat()))
            meter.runs[self.run] = meta
            meter.confirm_journal_usage(self.run)
            reconcile = final and self.usage_conflict
            payload = meter.report_payload(self.run, "progress", force_partial=bool(self.interrupted),
                                           reconcile=reconcile, repeat_floor=final, sent_keys=sent_keys)
            receipt = meter.full_receipt(self.run, force_partial=bool(self.interrupted),
                                         reconcile=reconcile)
            if self.interrupted:
                receipt["reason"] = "command_interrupted"
            elif not receipt["usage_lines"]:
                receipt["reason"] = "no_measured_usage"
            meter.receipt(self.run, receipt)
        return payload

    def failed_sample(self, code):
        log_meter(code)
        try:
            session = journal_identity(self.transcript, "codex") if self.transcript else "unidentified"
            source = "codex:" + session
            path = receipt_dir(self.run) / (source + ".json")
            # A temporary failure preserves the part of the receipt already measured.
            previous = read_json(path)
            write_json(path, dict(previous, run_id=self.run, source=source, complete=False, usage_complete=False,
                                  reason=code))
        except (MeterError, OSError, ValueError, RecursionError):
            log_meter("receipt_write_failed")

    def try_sample(self, *, final, sent_keys):
        try:
            return self.sample(final=final, sent_keys=sent_keys)
        except MeterError as error:
            self.failed_sample(str(error))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            self.failed_sample("meter_io_or_format_error")
        except Exception:
            self.failed_sample("meter_checkpoint_failed")
        return None

    def pulse(self, payload, *, retry_conflict=False, sent_keys=()):
        args = dict(run_id=self.run, executor_ref=self.executor_ref, note="")
        if self.workspace:
            args["workspace_id"] = self.workspace
        for attempt in range(2 if retry_conflict else 1):
            try:
                result = mcp_tool(self.credentials, "run_progress", dict(args, **(payload or {})),
                                  timeout=PULSE_TIMEOUT)
            except MeterError as error:
                if not payload or not USAGE_ERROR.fullmatch(str(error)):
                    raise
                log_meter(str(error))
                if not error.confirmed_usage_lines:
                    break
                self.usage_conflict = True
                # Rebuild a rejected batch only when confirmation has been saved.
                try:
                    self.confirm_usage(payload, {"confirmed_usage_lines": error.confirmed_usage_lines})
                except MeterError as confirmation_error:
                    self.failed_sample(str(confirmation_error))
                    break
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    self.failed_sample("meter_io_or_format_error")
                    break
                except Exception:
                    self.failed_sample("meter_checkpoint_failed")
                    break
                if attempt or not retry_conflict:
                    break
                payload = self.try_sample(final=True, sent_keys=sent_keys)
                if not obj(payload).get("usage_lines"):
                    break
            else:
                accepted = accepted_result("progress", self.run, result)
                if not accepted:
                    raise MeterError("mcp_rejected")
                batch = obj(payload).get("usage_lines", [])
                if batch:
                    self.confirm_usage(payload, accepted)
                return result, [] if accepted.get("rejected") else batch
        # Send a heartbeat for a live run even when usage rows are rejected.
        return mcp_tool(self.credentials, "run_progress", args, timeout=PULSE_TIMEOUT), []

    def confirm_usage(self, payload, result):
        session = journal_identity(self.transcript, "codex")
        with locked_session(session, self.transcript, "codex") as meter:
            meter.confirm_usage(self.run, payload, result)

    def checkpoint(self, final=False):
        self.pulse_unavailable = False
        try:
            self.fetch_metering()
        except Exception:
            self.failed_sample("meter_checkpoint_failed")
            return False
        first = True
        sent_keys = set()
        while True:
            payload = self.try_sample(final=final, sent_keys=sent_keys)
            batch = obj(payload).get("usage_lines", [])
            if not self.credentials or not (first or batch):
                return False
            try:
                result, sent = self.pulse(payload, retry_conflict=final, sent_keys=sent_keys)
            except MeterError as error:
                self.pulse_unavailable = str(error) == "mcp_unavailable"
                log_meter(str(error))
                return False
            except (OSError, ValueError, KeyError):
                log_meter("meter_io_or_format_error")
                return False
            except Exception:
                log_meter("meter_checkpoint_failed")
                return False
            if result.get("stop_requested") or result.get("paused"):
                log_meter("run_stop_requested" if result.get("stop_requested") else "run_paused")
                return True
            if not final or len(sent) < MAX_LINES:
                return False
            # In this final pass, already submitted keys do not displace subsequent
            # batches, even if they are still marked as partial.
            sent_keys.update(line_key(*(row[field] for field in LINE_FIELDS)) for row in sent)
            first = False

    def run_child(self, command):
        env = os.environ.copy()
        env.pop("KOOTOK_AGENT_KEY", None)
        env.pop("CLAUDE_PLUGIN_OPTION_KOOTOK_KEY", None)
        self.started = utc_now()
        child = None

        def forward(signum, _frame):
            if child is None or child.returncode is None:
                self.interrupted = signum
                if child is not None:
                    try:
                        # Popen.wait can hold a lock that send_signal acquires.
                        os.kill(child.pid, signum)
                    except ProcessLookupError:
                        pass

        # nohup and background commands must keep SIG_IGN after exec.
        handlers = {sig: signal.signal(sig, forward)
                    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
                    if signal.getsignal(sig) != signal.SIG_IGN}
        try:
            output = subprocess.PIPE if self.metering_enabled else None
            try:
                child = subprocess.Popen(command, env=env, stdout=output, stderr=output)
            except OSError as error:
                if self.metering_enabled:
                    self.failed_sample("command_start_failed")
                return 127 if isinstance(error, FileNotFoundError) else 126
            if self.interrupted:
                forward(self.interrupted, None)
            if self.metering_enabled:
                self.wait_child(child)
            else:
                child.wait()
            return child.returncode if child.returncode >= 0 else 128 - child.returncode
        finally:
            for sig, previous in handlers.items():
                signal.signal(sig, previous)

    def pulse_interval(self):
        threshold = stall_after(self.metering)
        if self.credentials and threshold:
            return min(PROGRESS_INTERVAL, max(1, threshold // 3))
        return PROGRESS_INTERVAL

    def wait_child(self, child):
        stdout, stderr = sys.stdout.buffer, sys.stderr.buffer
        readers = [threading.Thread(target=capture_output, args=(pipe, target, self.hints, channel), daemon=True)
                   for pipe, target, channel in ((child.stdout, stdout, "stdout"), (child.stderr, stderr, "stderr"))]
        for reader in readers:
            reader.start()
        try:
            self.fetch_metering()
        except Exception:
            log_meter("meter_checkpoint_failed")
        due = time.monotonic() + self.pulse_interval() * random.uniform(0.5, 1.0)
        retries = 0
        while True:
            try:
                child.wait(timeout=max(0, due - time.monotonic()))
                break
            except subprocess.TimeoutExpired:
                if retries == 0:
                    slot = time.monotonic()
                if self.checkpoint():
                    self.interrupted = self.interrupted or signal.SIGTERM
                    child.terminate()
                    child.wait()
                    self.credentials = None
                    break
                next_slot = slot + self.pulse_interval()
                now = time.monotonic()
                if (self.pulse_unavailable and retries < len(PULSE_RETRY_PAUSES)
                        and now + PULSE_RETRY_PAUSES[retries] < next_slot):
                    due = now + PULSE_RETRY_PAUSES[retries]
                    retries += 1
                else:
                    due = max(next_slot, now)
                    retries = 0
        for reader in readers:
            reader.join()
        if child.returncode < 0:
            self.interrupted = self.interrupted or -child.returncode
        self.checkpoint(final=True)


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("hook")
    wrapper = commands.add_parser("exec")
    wrapper.add_argument("--run", required=True)
    wrapper.add_argument("--executor-ref")
    wrapper.add_argument("--workspace")
    wrapper.add_argument("--metering", type=Path)
    wrapper.add_argument("child", nargs=argparse.REMAINDER)
    for name in ("measure", "report", "bind"):
        command = commands.add_parser(name)
        command.add_argument("--run", required=True)
        command.add_argument("--transcript", type=Path)
        if name == "bind":
            command.add_argument("--agent", required=True)
        else:
            command.add_argument("--adapter", choices=tuple(SESSION_TYPES))
            command.add_argument("--metering", type=Path, help="JSON response from run_start or model_prices_list")
            command.add_argument("--own-session", action="store_true",
                                 help="associate the log from --transcript with the run (Codex or Antigravity)")
        if name == "report":
            command.add_argument("--workspace")
    args = parser.parse_args(argv)
    run = run_uuid(args.run)
    if not run:
        raise MeterError("invalid_run_id")
    if args.command == "exec" and (len(args.child) < 2 or args.child[0] != "--"):
        raise MeterError("command_required_after_separator")
    if getattr(args, "own_session", False) and (not args.transcript or args.adapter == "claude-code"):
        raise MeterError("own_session_invalid")
    if args.command == "exec":
        try:
            ensure_state_root()
        except MeterError as error:
            reason = str(error)
        except (OSError, RuntimeError, ValueError):
            reason = "meter_io_or_format_error"
        else:
            reason = None
        if reason is not None:
            print(f"kootok-meter: exec without metering: {reason}", file=sys.stderr, flush=True)
        return CodexExec(run, args, metering_enabled=reason is None).run_child(args.child[1:])
    with command_state(args.command):
        return run_cli_command(run, args)


def run_cli_command(run, args):
    agent = file_id(args.agent) if args.command == "bind" else None
    if agent:
        adapter = "claude-code"
        transcript = main_transcript(args.transcript)[0] if args.transcript else find_transcript(run, agent)
    else:
        adapter, transcript = locate_journal(run, args.adapter, args.transcript)
        if args.own_session and adapter == "claude-code":
            raise MeterError("own_session_invalid")
    session = journal_identity(transcript, adapter)
    with locked_session(session, transcript, adapter, prepared=True) as meter:
        meter.scan()
        if agent:
            if agent not in meter.streams:
                raise MeterError("agent_journal_not_found")
            meter.state["bindings"][agent] = run
            return dict(run_id=run, agent_id=agent, bound=True)
        if args.own_session:
            meter.declare_owner(run)
        meta = meter.runs.get(run)
        if not meta or not meta["server"]:
            meta = known_run(run) or meta
        if args.metering and (meta or has_run(meter.state, run)):
            metering, _ = tool_reply(read_json(args.metering))
            tiers = read_tiers(metering)
            if tiers is not None:
                if not meta:
                    meta = run_metadata(run, metering)
                elif meta["tiers"] is None:
                    meta = dict(meta, tiers=tiers, stall_after_seconds=stall_after(metering))
        if not meta:
            raise MeterError("run_not_identified")
        meter.runs[run] = meta
        meter.confirm_journal_usage(run)
        if meta["server"]:
            remember_run(meter, run)
        pending_close = adapter == "codex" and meter.closing_answer_pending(run)
        payload = meter.report_payload(run, "report_usage" if args.command == "report" else "progress",
                                       force_partial=pending_close, reconcile=args.command == "measure",
                                       repeat_floor=args.command == "measure")
        if not payload:
            raise MeterError("no_measured_usage")
        meter.receipt(run, payload if adapter == "claude-code" else meter.full_receipt(run, force_partial=pending_close))
    if args.command == "measure":
        return payload
    rejected = None
    try:
        result = send_report(run, args.workspace, payload)
    except MeterError as error:
        if not error.confirmed_usage_lines:
            raise
        rejected = error
        accepted = {"confirmed_usage_lines": error.confirmed_usage_lines}
    else:
        accepted = accepted_result("report_usage", run, result)
    with locked_session(session, transcript, adapter) as meter:
        meter.runs.setdefault(run, meta)
        meter.confirm_usage(run, payload, accepted)
    if rejected:
        raise rejected
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["hook"]:
        try:
            event = json.load(sys.stdin)
            if not isinstance(event, dict):
                raise MeterError("hook_input_invalid")
            response = handle_hook(event)
            if response:
                print(json.dumps(response, allow_nan=False))
        except MeterError as error:
            log_meter(str(error))
        except (ValueError, TypeError, KeyError):
            log_meter("hook_input_or_cache_invalid")
        except OSError:
            log_meter("hook_io_error")
        except Exception:
            # Let the original MCP call proceed after any meter failure.
            log_meter("hook_failed")
        return 0
    try:
        result = cli(argv)
        if type(result) is int:
            return result
        print(json.dumps(result, allow_nan=False))
        return 0
    except MeterError as error:
        print(json.dumps(dict(usage_complete=False, reason=str(error))))
    except (OSError, ValueError, UnicodeError):
        print(json.dumps(dict(usage_complete=False, reason="meter_io_or_format_error")))
    return 1


if __name__ == "__main__":
    sys.exit(main())
