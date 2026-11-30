#!/usr/bin/env python3
"""Structural, coverage, fingerprint, and deterministic ZIP utilities for GTFS feeds."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
from pathlib import Path
import struct
import zipfile

MAX_ZIP_ENTRIES = 256
MAX_EXTRACTED_FILE_BYTES = 96 * 1024 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 160 * 1024 * 1024
FIXED_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)

OPERATOR_SPECS: dict[str, dict[str, tuple[str, ...]]] = {
    "sit": {
        "required": (
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar.txt",
            "calendar_dates.txt",
        ),
        "optional": (),
    },
    "smtuc": {
        "required": (
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar_dates.txt",
        ),
        "optional": ("calendar.txt",),
    },
    "mm": {
        "required": (
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
        ),
        "optional": ("calendar.txt", "calendar_dates.txt"),
    },
}

REQUIRED_HEADERS: dict[str, tuple[str, ...]] = {
    "stops.txt": ("stop_id", "stop_name", "stop_lat", "stop_lon"),
    "routes.txt": ("route_id",),
    "trips.txt": ("route_id", "service_id", "trip_id"),
    "stop_times.txt": ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"),
    "calendar.txt": (
        "service_id",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "start_date",
        "end_date",
    ),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
}

WEEKDAY_COLUMNS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class GtfsValidationError(ValueError):
    """Raised when a GTFS package fails structural or safety validation."""


def extract_gtfs_tables(zip_path: Path, operator_id: str, target_dir: Path) -> None:
    spec = OPERATOR_SPECS[operator_id]
    allowed = set(spec["required"]) | set(spec["optional"])
    target_dir.mkdir(parents=True, exist_ok=True)
    extracted: set[str] = set()
    total_extracted = 0

    with zipfile.ZipFile(zip_path, "r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise GtfsValidationError(f"{operator_id}: ZIP exceeds entry limit")
        for info in infos:
            normalized = info.filename.replace("\\", "/")
            if normalized.startswith("/") or ".." in normalized.split("/"):
                raise GtfsValidationError(f"{operator_id}: unsafe ZIP entry path {info.filename!r}")
            if info.is_dir():
                continue
            file_name = normalized.rsplit("/", 1)[-1]
            if file_name not in allowed:
                continue
            if file_name in extracted:
                raise GtfsValidationError(f"{operator_id}: duplicate {file_name}")
            extracted.add(file_name)
            if info.file_size > MAX_EXTRACTED_FILE_BYTES:
                raise GtfsValidationError(f"{operator_id}: {file_name} exceeds file limit")
            with archive.open(info, "r") as src:
                payload = src.read(MAX_EXTRACTED_FILE_BYTES + 1)
            if len(payload) > MAX_EXTRACTED_FILE_BYTES:
                raise GtfsValidationError(f"{operator_id}: {file_name} exceeds file limit")
            total_extracted += len(payload)
            if total_extracted > MAX_TOTAL_EXTRACTED_BYTES:
                raise GtfsValidationError(f"{operator_id}: total extracted size exceeds limit")
            (target_dir / file_name).write_bytes(payload)


def _open_csv(path: Path) -> tuple[list[str], csv.DictReader]:
    raw = path.read_text(encoding="utf-8-sig")
    stream = io.StringIO(raw, newline="")
    reader = csv.DictReader(stream)
    headers = [h.strip().strip('"') for h in (reader.fieldnames or [])]
    reader.fieldnames = headers
    return headers, reader


def _validate_date(value: str | None) -> int:
    if not value or len(value) != 8 or not value.isdigit():
        raise GtfsValidationError(f"Invalid GTFS date: {value!r}")
    try:
        dt.datetime.strptime(value, "%Y%m%d")
    except ValueError as exc:
        raise GtfsValidationError(f"Invalid GTFS date: {value!r}") from exc
    return int(value)


def _validate_time(value: str | None) -> None:
    if not value:
        raise GtfsValidationError("Missing GTFS time")
    parts = value.split(":")
    if len(parts) != 3:
        raise GtfsValidationError(f"Invalid GTFS time: {value!r}")
    try:
        hour, minute, second = (int(p) for p in parts)
    except ValueError as exc:
        raise GtfsValidationError(f"Invalid GTFS time: {value!r}") from exc
    if not (0 <= hour <= 47 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise GtfsValidationError(f"Out-of-range GTFS time: {value!r}")


def _validate_access_type(value: str | None) -> None:
    if value is None or value == "":
        return
    if value.strip() not in {"0", "1", "2", "3"}:
        raise GtfsValidationError(f"Invalid GTFS access type: {value!r}")


def validate_structure(operator_id: str, operator_dir: Path) -> None:
    spec = OPERATOR_SPECS[operator_id]
    missing = [
        name
        for name in spec["required"]
        if not (operator_dir / name).is_file() or (operator_dir / name).stat().st_size == 0
    ]
    if missing:
        raise GtfsValidationError(f"{operator_id}: missing required files {missing}")

    for name in spec["required"] + spec["optional"]:
        path = operator_dir / name
        is_optional = name in spec["optional"]
        if path.is_file() and (not is_optional or path.stat().st_size > 10):
            headers, _ = _open_csv(path)
            expected = set(REQUIRED_HEADERS[name])
            if not expected.issubset(set(headers)):
                raise GtfsValidationError(f"{operator_id}: {name} missing columns {expected - set(headers)}")

    stop_ids: set[str] = set()
    _, stops_reader = _open_csv(operator_dir / "stops.txt")
    for row in stops_reader:
        sid = (row.get("stop_id") or "").strip()
        if not sid or sid in stop_ids:
            raise GtfsValidationError(f"{operator_id}: invalid or duplicate stop_id {sid!r}")
        try:
            lat = float((row.get("stop_lat") or "").strip())
            lon = float((row.get("stop_lon") or "").strip())
        except ValueError as exc:
            raise GtfsValidationError(f"{operator_id}: invalid coordinates for {sid!r}") from exc
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise GtfsValidationError(f"{operator_id}: out-of-range coordinates for {sid!r}")
        stop_ids.add(sid)
    if not stop_ids:
        raise GtfsValidationError(f"{operator_id}: stops.txt is empty")

    route_ids: set[str] = set()
    _, routes_reader = _open_csv(operator_dir / "routes.txt")
    for row in routes_reader:
        rid = (row.get("route_id") or "").strip()
        if not rid or rid in route_ids:
            raise GtfsValidationError(f"{operator_id}: invalid or duplicate route_id {rid!r}")
        route_ids.add(rid)
    if not route_ids:
        raise GtfsValidationError(f"{operator_id}: routes.txt is empty")

    service_ids: set[str] = set()
    cal_path = operator_dir / "calendar.txt"
    if cal_path.is_file():
        cal_optional = "calendar.txt" in spec["optional"]
        _, cal_reader = _open_csv(cal_path)
        cal_rows = 0
        for row in cal_reader:
            cal_rows += 1
            svcid = (row.get("service_id") or "").strip()
            if not svcid or svcid in service_ids:
                raise GtfsValidationError(f"{operator_id}: invalid or duplicate calendar service_id {svcid!r}")
            start = _validate_date((row.get("start_date") or "").strip())
            end = _validate_date((row.get("end_date") or "").strip())
            if start > end:
                raise GtfsValidationError(f"{operator_id}: inverted calendar period for {svcid!r}")
            for day_col in WEEKDAY_COLUMNS:
                if (row.get(day_col) or "").strip() not in {"0", "1"}:
                    raise GtfsValidationError(f"{operator_id}: invalid {day_col} flag in calendar.txt")
            service_ids.add(svcid)
        if not cal_optional and cal_rows == 0:
            raise GtfsValidationError(f"{operator_id}: calendar.txt is empty")

    cal_dates_path = operator_dir / "calendar_dates.txt"
    if cal_dates_path.is_file():
        _, cd_reader = _open_csv(cal_dates_path)
        for row in cd_reader:
            svcid = (row.get("service_id") or "").strip()
            if not svcid:
                raise GtfsValidationError(f"{operator_id}: blank service_id in calendar_dates.txt")
            service_ids.add(svcid)
            _validate_date((row.get("date") or "").strip())
            if (row.get("exception_type") or "").strip() not in {"1", "2"}:
                raise GtfsValidationError(f"{operator_id}: invalid exception_type in calendar_dates.txt")

    if not service_ids:
        raise GtfsValidationError(f"{operator_id}: no services defined")

    trip_ids: set[str] = set()
    _, trips_reader = _open_csv(operator_dir / "trips.txt")
    for row in trips_reader:
        tid = (row.get("trip_id") or "").strip()
        rid = (row.get("route_id") or "").strip()
        svcid = (row.get("service_id") or "").strip()
        if not tid or tid in trip_ids:
            raise GtfsValidationError(f"{operator_id}: invalid or duplicate trip_id {tid!r}")
        if rid not in route_ids:
            raise GtfsValidationError(f"{operator_id}: trip {tid!r} references missing route {rid!r}")
        if svcid not in service_ids:
            raise GtfsValidationError(f"{operator_id}: trip {tid!r} references missing service {svcid!r}")
        trip_ids.add(tid)
    if not trip_ids:
        raise GtfsValidationError(f"{operator_id}: trips.txt is empty")

    sequences_by_trip: dict[str, set[int]] = {}
    _, st_reader = _open_csv(operator_dir / "stop_times.txt")
    for row in st_reader:
        tid = (row.get("trip_id") or "").strip()
        sid = (row.get("stop_id") or "").strip()
        if tid not in trip_ids:
            raise GtfsValidationError(f"{operator_id}: stop_times references missing trip {tid!r}")
        if sid not in stop_ids:
            raise GtfsValidationError(f"{operator_id}: stop_times references missing stop {sid!r}")
        _validate_time((row.get("arrival_time") or "").strip())
        _validate_time((row.get("departure_time") or "").strip())
        _validate_access_type(row.get("pickup_type"))
        _validate_access_type(row.get("drop_off_type"))
        try:
            seq = int((row.get("stop_sequence") or "").strip())
        except ValueError as exc:
            raise GtfsValidationError(f"{operator_id}: invalid stop_sequence") from exc
        if seq < 0:
            raise GtfsValidationError(f"{operator_id}: negative stop_sequence")
        seqs = sequences_by_trip.setdefault(tid, set())
        if seq in seqs:
            raise GtfsValidationError(f"{operator_id}: duplicate stop_sequence {seq} in trip {tid!r}")
        seqs.add(seq)

    if any(len(sequences_by_trip.get(tid, ())) < 2 for tid in trip_ids):
        raise GtfsValidationError(f"{operator_id}: trip with fewer than 2 stop_times")


def evaluate_coverage(operator_dir: Path, today: dt.date) -> tuple[str | None, str | None, bool]:
    """Return (coverage_start, coverage_end, coverage_expired) matching GtfsStagingValidator."""
    used_services: set[str] = set()
    _, trips_reader = _open_csv(operator_dir / "trips.txt")
    for row in trips_reader:
        svcid = (row.get("service_id") or "").strip()
        if svcid:
            used_services.add(svcid)

    def to_num(d: dt.date) -> int:
        return d.year * 10_000 + d.month * 100 + d.day

    today_num = to_num(today)
    window = [today + dt.timedelta(days=offset) for offset in range(14)]
    window_end_num = to_num(window[-1])
    covers_today = False
    active_days: set[tuple[str, int]] = set()
    all_dates: list[int] = []

    cal_path = operator_dir / "calendar.txt"
    if cal_path.is_file():
        _, cal_reader = _open_csv(cal_path)
        for row in cal_reader:
            svcid = (row.get("service_id") or "").strip()
            if svcid not in used_services:
                continue
            start = int((row.get("start_date") or "0").strip())
            end = int((row.get("end_date") or "0").strip())
            if start and end:
                all_dates.extend((start, end))
                if start <= today_num <= end:
                    covers_today = True
                for day in window:
                    day_num = to_num(day)
                    if start <= day_num <= end and (row.get(WEEKDAY_COLUMNS[day.weekday()]) or "").strip() == "1":
                        active_days.add((svcid, day_num))

    first_added: int | None = None
    last_added: int | None = None
    cal_dates_path = operator_dir / "calendar_dates.txt"
    if cal_dates_path.is_file():
        _, cd_reader = _open_csv(cal_dates_path)
        for row in cd_reader:
            svcid = (row.get("service_id") or "").strip()
            if svcid not in used_services:
                continue
            day_num = int((row.get("date") or "0").strip())
            if not day_num:
                continue
            exc_type = (row.get("exception_type") or "").strip()
            if exc_type == "1":
                all_dates.append(day_num)
                first_added = day_num if first_added is None else min(first_added, day_num)
                last_added = day_num if last_added is None else max(last_added, day_num)
                if today_num <= day_num <= window_end_num:
                    active_days.add((svcid, day_num))
            elif exc_type == "2":
                active_days.discard((svcid, day_num))

    in_added_span = first_added is not None and last_added is not None and first_added <= today_num <= last_added
    expired = (not covers_today and not in_added_span) or not active_days
    cov_start = str(min(all_dates)) if all_dates else None
    cov_end = str(max(all_dates)) if all_dates else None
    return cov_start, cov_end, expired


def operator_tables_sha256(operator_id: str, operator_dir: Path) -> str:
    """Compute SHA-256 matching GtfsDatasetFingerprint framing for one operator."""
    spec = OPERATOR_SPECS[operator_id]
    names = sorted(set(spec["required"]) | set(spec["optional"]))
    digest = hashlib.sha256()
    found = 0
    for name in names:
        path = operator_dir / name
        if not path.is_file():
            continue
        found += 1
        rel_bytes = f"{operator_id}/{name}".encode("utf-8")
        data = path.read_bytes()
        digest.update(struct.pack(">I", len(rel_bytes)))
        digest.update(rel_bytes)
        digest.update(struct.pack(">Q", len(data)))
        digest.update(data)
    if found == 0:
        raise GtfsValidationError(f"{operator_id}: no GTFS tables found for fingerprint")
    return digest.digest().hex()


def write_deterministic_zip(operator_id: str, operator_dir: Path, output_zip: Path) -> str:
    """Package recognized GTFS tables deterministically and return zip SHA-256."""
    spec = OPERATOR_SPECS[operator_id]
    names = sorted(set(spec["required"]) | set(spec["optional"]))
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            path = operator_dir / name
            if not path.is_file():
                continue
            info = zipfile.ZipInfo(filename=name, date_time=FIXED_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    return hashlib.sha256(output_zip.read_bytes()).hexdigest()
