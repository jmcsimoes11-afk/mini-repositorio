#!/usr/bin/env python3
"""Streaming NeTEx (EPIP 1.1.2 / Transmodel) to GTFS converter.

Matches the Android NetexToGtfsConverter logic so outputs from mini-repositorio
and on-device fallback conversion are structurally identical.
"""
from __future__ import annotations

import datetime as dt
import io
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

MAX_XML_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_XML_ENTRIES = 64


class NetexConversionError(ValueError):
    """Raised when a NeTEx archive or XML document cannot be converted safely."""


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return "".join(elem.itertext()).strip()


def _csv_field(value: str) -> str:
    clean = value.replace("\r", " ").replace("\n", " ").strip()
    if "," in clean or '"' in clean:
        return '"' + clean.replace('"', '""') + '"'
    return clean


def format_gtfs_time(raw_time: str, day_offset: int) -> str:
    clean = raw_time.strip().split(".", 1)[0]
    parts = clean.split(":")
    if len(parts) < 2:
        return clean
    try:
        base_hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return clean
    total_hour = base_hour + max(day_offset, 0) * 24
    return f"{total_hour:02d}:{minute:02d}:{second:02d}"


def _find_key_value(elem: ET.Element, target_key: str) -> str:
    for kv in elem.iter():
        if _local_name(kv.tag) == "KeyValue":
            key_text = ""
            val_text = ""
            for child in kv:
                cname = _local_name(child.tag)
                if cname == "Key":
                    key_text = _text(child)
                elif cname == "Value":
                    val_text = _text(child)
            if key_text == target_key:
                return val_text
    return ""


def _direct_child_text(elem: ET.Element, name: str) -> str:
    for child in elem:
        if _local_name(child.tag) == name:
            return _text(child)
    return ""


def _first_descendant_text(elem: ET.Element, name: str) -> str:
    for node in elem.iter():
        if _local_name(node.tag) == name:
            val = _text(node)
            if val:
                return val
    return ""


def _last_descendant_text(elem: ET.Element, name: str) -> str:
    val = ""
    for node in elem.iter():
        if _local_name(node.tag) == name:
            val = _text(node)
    return val


def convert_xml_stream_to_gtfs(xml_stream: io.BufferedIOBase, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)

    stops_by_ssp: dict[str, tuple[str, str, str, str]] = {}
    stop_places_by_id: dict[str, tuple[str, str, str, str]] = {}
    lines_by_id: dict[str, tuple[str, str, str]] = {}
    routes_by_id: dict[str, tuple[str, str]] = {}
    pattern_route_by_id: dict[str, str] = {}
    spijp_by_id: dict[str, tuple[int, str]] = {}
    day_type_service_by_id: dict[str, str] = {}
    operating_periods_by_id: dict[str, tuple[dt.date, str]] = {}
    day_type_to_periods: dict[str, list[str]] = {}

    trips_path = target_dir / "trips.txt"
    stop_times_path = target_dir / "stop_times.txt"
    trip_count = 0
    stop_time_count = 0

    handled_elements = {
        "StopPlace",
        "ScheduledStopPoint",
        "Line",
        "Route",
        "ServiceJourneyPattern",
        "DayType",
        "UicOperatingPeriod",
        "DayTypeAssignment",
        "ServiceJourney",
    }

    with (
        trips_path.open("w", encoding="utf-8", newline="\n") as trips_out,
        stop_times_path.open("w", encoding="utf-8", newline="\n") as stop_times_out,
    ):
        trips_out.write("route_id,service_id,trip_id,trip_headsign,direction_id\n")
        stop_times_out.write("trip_id,arrival_time,departure_time,stop_id,stop_sequence\n")

        try:
            context = ET.iterparse(xml_stream, events=("start", "end"))
            stack: list[str] = []
            for event, elem in context:
                lname = _local_name(elem.tag)
                if event == "start":
                    stack.append(lname)
                    continue

                if stack:
                    stack.pop()

                if lname not in handled_elements:
                    # Keep subtrees of handled elements intact until their parent closes.
                    if not any(ancestor in handled_elements for ancestor in stack):
                        elem.clear()
                    continue

                if lname == "StopPlace":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        gtfs_id = _find_key_value(elem, "gtfs:stop_id") or oid
                        name = _direct_child_text(elem, "Name")
                        lat = _first_descendant_text(elem, "Latitude")
                        lon = _first_descendant_text(elem, "Longitude")
                        if name and lat and lon:
                            stop_places_by_id[oid] = (gtfs_id, name, lat, lon)
                elif lname == "ScheduledStopPoint":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        gtfs_id = _find_key_value(elem, "gtfs:stop_id") or oid
                        name = _direct_child_text(elem, "Name")
                        lat = _last_descendant_text(elem, "Latitude")
                        lon = _last_descendant_text(elem, "Longitude")
                        if name and lat and lon:
                            stops_by_ssp[oid] = (gtfs_id, name, lat, lon)
                elif lname == "Line":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        gtfs_id = _find_key_value(elem, "gtfs:route_id") or oid
                        name = _direct_child_text(elem, "Name")
                        short_name = _direct_child_text(elem, "ShortName")
                        public_code = _direct_child_text(elem, "PublicCode")
                        route_short = public_code or name or short_name or gtfs_id
                        route_long = (
                            short_name
                            if short_name and short_name.casefold() != route_short.casefold()
                            else ""
                        )
                        lines_by_id[oid] = (gtfs_id, route_short, route_long)
                elif lname == "Route":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        line_ref = ""
                        direction_id = "0"
                        for node in elem.iter():
                            nname = _local_name(node.tag)
                            if nname == "LineRef":
                                line_ref = (node.attrib.get("ref") or "").strip()
                            elif nname == "DirectionType":
                                direction_id = "1" if _text(node).lower() == "inbound" else "0"
                        if line_ref:
                            routes_by_id[oid] = (line_ref, direction_id)
                elif lname == "ServiceJourneyPattern":
                    pattern_id = (elem.attrib.get("id") or "").strip()
                    route_ref = ""
                    auto_order = 0
                    for node in elem.iter():
                        nname = _local_name(node.tag)
                        if nname == "RouteRef":
                            route_ref = (node.attrib.get("ref") or "").strip()
                        elif nname == "StopPointInJourneyPattern":
                            auto_order += 1
                            spijp_id = (node.attrib.get("id") or "").strip()
                            raw_order = node.attrib.get("order")
                            try:
                                spijp_order = int(raw_order) if raw_order is not None else auto_order
                            except ValueError:
                                spijp_order = auto_order
                            ssp_ref = ""
                            for child in node.iter():
                                if _local_name(child.tag) == "ScheduledStopPointRef":
                                    ssp_ref = (child.attrib.get("ref") or "").strip()
                            if spijp_id and ssp_ref:
                                spijp_by_id[spijp_id] = (spijp_order, ssp_ref)
                    if pattern_id and route_ref:
                        pattern_route_by_id[pattern_id] = route_ref
                elif lname == "DayType":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        gtfs_service_id = _find_key_value(elem, "gtfs:service_id")
                        name = _direct_child_text(elem, "Name")
                        day_type_service_by_id[oid] = gtfs_service_id or name or oid
                elif lname == "UicOperatingPeriod":
                    oid = (elem.attrib.get("id") or "").strip()
                    if oid:
                        from_date_raw = _first_descendant_text(elem, "FromDate")[:10]
                        valid_bits = _first_descendant_text(elem, "ValidDayBits")
                        if from_date_raw and valid_bits:
                            try:
                                from_date = dt.date.fromisoformat(from_date_raw)
                                operating_periods_by_id[oid] = (from_date, valid_bits)
                            except ValueError:
                                pass
                elif lname == "DayTypeAssignment":
                    day_type_ref = ""
                    period_ref = ""
                    is_available = True
                    for node in elem.iter():
                        nname = _local_name(node.tag)
                        if nname == "DayTypeRef":
                            day_type_ref = (node.attrib.get("ref") or "").strip()
                        elif nname == "OperatingPeriodRef":
                            period_ref = (node.attrib.get("ref") or "").strip()
                        elif nname == "isAvailable":
                            is_available = _text(node).lower() != "false"
                    if is_available and day_type_ref and period_ref:
                        day_type_to_periods.setdefault(day_type_ref, []).append(period_ref)
                elif lname == "ServiceJourney":
                    journey_id = (elem.attrib.get("id") or "").strip()
                    gtfs_trip_id = _find_key_value(elem, "gtfs:trip_id")
                    day_type_ref = ""
                    pattern_ref = ""
                    passing_times: list[tuple[str, str, str, int, int]] = []
                    for node in elem.iter():
                        nname = _local_name(node.tag)
                        if nname == "DayTypeRef" and not day_type_ref:
                            day_type_ref = (node.attrib.get("ref") or "").strip()
                        elif nname == "ServiceJourneyPatternRef":
                            pattern_ref = (node.attrib.get("ref") or "").strip()
                        elif nname == "TimetabledPassingTime":
                            spijp_ref = ""
                            arr = ""
                            dep = ""
                            arr_offset = 0
                            dep_offset = 0
                            for pt_node in node.iter():
                                pt_name = _local_name(pt_node.tag)
                                if pt_name == "StopPointInJourneyPatternRef":
                                    spijp_ref = (pt_node.attrib.get("ref") or "").strip()
                                elif pt_name == "ArrivalTime":
                                    arr = _text(pt_node)
                                elif pt_name == "DepartureTime":
                                    dep = _text(pt_node)
                                elif pt_name == "ArrivalDayOffset":
                                    try:
                                        arr_offset = int(_text(pt_node) or 0)
                                    except ValueError:
                                        arr_offset = 0
                                elif pt_name == "DepartureDayOffset":
                                    try:
                                        dep_offset = int(_text(pt_node) or 0)
                                    except ValueError:
                                        dep_offset = 0
                            if spijp_ref and (arr or dep):
                                passing_times.append(
                                    (spijp_ref, arr or dep, dep or arr, arr_offset, dep_offset)
                                )

                    trip_id = gtfs_trip_id or journey_id
                    service_id = day_type_service_by_id.get(day_type_ref)
                    route_ref = pattern_route_by_id.get(pattern_ref)
                    route = routes_by_id.get(route_ref) if route_ref else None
                    line = lines_by_id.get(route[0]) if route else None

                    if service_id and route and line and len(passing_times) >= 2:
                        resolved: list[tuple[int, tuple[str, str, str, str], tuple[str, str, str, int, int]]] = []
                        for idx, pt in enumerate(passing_times):
                            p_stop = spijp_by_id.get(pt[0])
                            if p_stop is None:
                                continue
                            stop = stops_by_ssp.get(p_stop[1])
                            if stop is None:
                                continue
                            seq = p_stop[0] if p_stop[0] > 0 else idx + 1
                            resolved.append((seq, stop, pt))
                        if len(resolved) >= 2:
                            headsign = resolved[-1][1][1]
                            trips_out.write(
                                f"{_csv_field(line[0])},{_csv_field(service_id)},{_csv_field(trip_id)},{_csv_field(headsign)},{route[1]}\n"
                            )
                            for seq, stop, pt in resolved:
                                arr_gtfs = format_gtfs_time(pt[1], pt[3])
                                dep_gtfs = format_gtfs_time(pt[2], pt[4])
                                stop_times_out.write(
                                    f"{_csv_field(trip_id)},{arr_gtfs},{dep_gtfs},{_csv_field(stop[0])},{seq}\n"
                                )
                            trip_count += 1
                            stop_time_count += len(resolved)

                elem.clear()
        except ET.ParseError as exc:
            raise NetexConversionError(f"Invalid NeTEx XML: {exc}") from exc

    effective_stops = list(stops_by_ssp.values()) if stops_by_ssp else list(stop_places_by_id.values())
    if not effective_stops or not lines_by_id or trip_count == 0 or stop_time_count == 0:
        raise NetexConversionError(
            f"Incomplete NeTEx conversion (stops={len(effective_stops)}, lines={len(lines_by_id)}, trips={trip_count})"
        )

    _write_stops_txt(target_dir / "stops.txt", effective_stops)
    _write_routes_txt(target_dir / "routes.txt", list(lines_by_id.values()))
    cal_dates_count = _write_calendar_dates_txt(
        target_dir / "calendar_dates.txt",
        day_type_service_by_id,
        day_type_to_periods,
        operating_periods_by_id,
    )
    if cal_dates_count == 0:
        raise NetexConversionError("NeTEx conversion produced no active calendar dates")

    (target_dir / "calendar.txt").write_text(
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n",
        encoding="utf-8",
    )


def _write_stops_txt(path: Path, stops: list[tuple[str, str, str, str]]) -> None:
    seen: set[str] = set()
    with path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("stop_id,stop_name,stop_lat,stop_lon\n")
        for gtfs_id, name, lat, lon in stops:
            if gtfs_id in seen:
                continue
            seen.add(gtfs_id)
            out.write(f"{_csv_field(gtfs_id)},{_csv_field(name)},{lat},{lon}\n")


def _write_routes_txt(path: Path, lines: list[tuple[str, str, str]]) -> None:
    seen: set[str] = set()
    with path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("route_id,route_short_name,route_long_name,route_type\n")
        for gtfs_id, short_name, long_name in lines:
            if gtfs_id in seen:
                continue
            seen.add(gtfs_id)
            out.write(f"{_csv_field(gtfs_id)},{_csv_field(short_name)},{_csv_field(long_name)},3\n")


def _write_calendar_dates_txt(
    path: Path,
    day_type_service_by_id: dict[str, str],
    day_type_to_periods: dict[str, list[str]],
    operating_periods_by_id: dict[str, tuple[dt.date, str]],
) -> int:
    count = 0
    seen: set[tuple[str, str]] = set()
    with path.open("w", encoding="utf-8", newline="\n") as out:
        out.write("service_id,date,exception_type\n")
        for day_type_id, service_id in day_type_service_by_id.items():
            for period_ref in day_type_to_periods.get(day_type_id, ()):
                period = operating_periods_by_id.get(period_ref)
                if period is None:
                    continue
                from_date, bits = period
                for offset, bit in enumerate(bits):
                    if bit != "1":
                        continue
                    date_str = (from_date + dt.timedelta(days=offset)).strftime("%Y%m%d")
                    key = (service_id, date_str)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.write(f"{_csv_field(service_id)},{date_str},1\n")
                    count += 1
    return count


def convert_zip_to_gtfs(zip_path: Path, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        infos = archive.infolist()
        if len(infos) > MAX_XML_ENTRIES:
            raise NetexConversionError("NeTEx archive exceeds maximum entry count")
        for info in infos:
            if info.is_dir():
                continue
            lower = info.filename.lower()
            if lower.endswith(".xml") and ".." not in lower:
                if info.file_size > MAX_XML_UNCOMPRESSED_BYTES:
                    raise NetexConversionError("NeTEx XML exceeds uncompressed size limit")
                with archive.open(info, "r") as raw:
                    data = raw.read(MAX_XML_UNCOMPRESSED_BYTES + 1)
                if len(data) > MAX_XML_UNCOMPRESSED_BYTES:
                    raise NetexConversionError("NeTEx XML exceeds uncompressed size limit")
                convert_xml_stream_to_gtfs(io.BytesIO(data), target_dir)
                return
    raise NetexConversionError("No NeTEx XML file found in archive")
