#!/usr/bin/env python3
"""Fetches, converts, validates, and packages Coimbra GTFS feeds for mini-repositorio."""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlparse

import gtfs_validator
import netex_to_gtfs

SIT_DIRECT_URL = "https://gtfs.itbusway.eu/GTFS_SIT_Metropolitano.zip"
SMTUC_DATASET_API_URL = (
    "https://dados.gov.pt/api/1/datasets/gtfs-estaticos-servicos-municipalizados-de-transportes-urbanos-de-coimbra/"
)
MM_AGIT_NETEX_URL = "https://api.planner.agit.pt/v1/datasets/metro-mondego/distributions/netex/download"
MM_DADOS_GOV_API_URL = "https://dados.gov.pt/api/1/datasets/metro-mondego-netex/"

DEFAULT_RELEASE_BASE_URL = "https://github.com/jmcsimoes11-afk/mini-repositorio/releases/download/gtfs-latest"
USER_AGENT = "MobilidadeCoimbraGtfs/1.0 (+https://github.com/jmcsimoes11-afk/mini-repositorio)"
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
HTTP_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3


def _require_https(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"Unsafe or non-HTTPS URL: {url!r}")
    return url.strip()


def _http_get_bytes(url: str, max_bytes: int) -> tuple[bytes, dict[str, str]]:
    safe_url = _require_https(url)
    last_error: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        req = urllib.request.Request(
            safe_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                final_url = resp.geturl()
                _require_https(final_url)
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"Response from {safe_url} exceeded {max_bytes} bytes")
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_error = exc
    raise RuntimeError(f"Failed to fetch {safe_url}: {last_error}")


def _parse_http_last_modified(headers: dict[str, str]) -> str | None:
    raw = headers.get("last-modified")
    if not raw:
        return None
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def _parse_iso_timestamp(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        cleaned = value.strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def _is_zip_resource(resource: dict) -> bool:
    fmt = str(resource.get("format") or "").lower()
    url = str(resource.get("url") or "").lower()
    latest = resource.get("latest")
    latest_str = str(latest.get("url") if isinstance(latest, dict) else latest or "").lower()
    if fmt == "zip" or url.endswith(".zip") or latest_str.endswith(".zip"):
        return True
    searchable = " ".join(
        str(resource.get(k) or "")
        for k in ("format", "mime", "mimetype", "media_type", "title", "name", "description", "url")
    ).lower()
    return "zip" in searchable or "gtfs" in searchable


def select_latest_dataset_resources(dataset_json: bytes) -> list[tuple[list[str], str | None]]:
    root = json.loads(dataset_json.decode("utf-8"))
    if isinstance(root.get("resources"), list):
        resources = root["resources"]
    elif isinstance(root.get("result"), dict) and isinstance(root["result"].get("resources"), list):
        resources = root["result"]["resources"]
    else:
        return []

    zip_resources = [r for r in resources if isinstance(r, dict) and _is_zip_resource(r)]
    if not zip_resources:
        return []

    def resource_time(res: dict) -> dt.datetime:
        for key in ("last_modified", "created_at"):
            parsed = _parse_iso_timestamp(res.get(key))
            if parsed is not None:
                return parsed
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    if len(zip_resources) > 1 and all(
        _parse_iso_timestamp(r.get("last_modified")) is None
        and _parse_iso_timestamp(r.get("created_at")) is None
        for r in zip_resources
    ):
        return []

    zip_resources.sort(key=resource_time, reverse=True)
    best = zip_resources[0]
    urls: list[str] = []
    latest = best.get("latest")
    if isinstance(latest, str) and latest.strip():
        urls.append(latest.strip())
    elif isinstance(latest, dict) and str(latest.get("url") or "").strip():
        urls.append(str(latest["url"]).strip())
    for key in ("url", "download_url", "file"):
        val = str(best.get(key) or "").strip()
        if val and val not in urls:
            urls.append(val)
    ts = resource_time(best)
    iso_ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts.year > 1 else None
    return [(urls, iso_ts)] if urls else []


def _process_sit(work_dir: Path, today: dt.date, now_iso: str, http_get=_http_get_bytes) -> dict:
    raw_zip = work_dir / "sit_raw.zip"
    table_dir = work_dir / "sit_tables"
    data, headers = http_get(SIT_DIRECT_URL, MAX_DOWNLOAD_BYTES)
    raw_zip.write_bytes(data)
    gtfs_validator.extract_gtfs_tables(raw_zip, "sit", table_dir)
    gtfs_validator.validate_structure("sit", table_dir)
    cov_start, cov_end, expired = gtfs_validator.evaluate_coverage(table_dir, today)
    if expired:
        raise gtfs_validator.GtfsValidationError("sit: feed coverage is expired")
    return {
        "table_dir": table_dir,
        "coverageStart": cov_start,
        "coverageEnd": cov_end,
        "coverageExpired": False,
        "sourceKind": "itbusway_gtfs",
        "sourceUpdatedAt": _parse_http_last_modified(headers) or now_iso,
    }


def _process_smtuc(work_dir: Path, today: dt.date, now_iso: str, http_get=_http_get_bytes) -> dict:
    api_bytes, _ = http_get(SMTUC_DATASET_API_URL, MAX_JSON_BYTES)
    candidates = select_latest_dataset_resources(api_bytes)
    if not candidates:
        raise RuntimeError("smtuc: dados.gov.pt returned no valid ZIP resource")
    urls, dataset_ts = candidates[0]
    last_error: Exception | None = None
    for idx, url in enumerate(urls):
        try:
            raw_zip = work_dir / f"smtuc_raw_{idx}.zip"
            table_dir = work_dir / f"smtuc_tables_{idx}"
            data, headers = http_get(url, MAX_DOWNLOAD_BYTES)
            raw_zip.write_bytes(data)
            gtfs_validator.extract_gtfs_tables(raw_zip, "smtuc", table_dir)
            gtfs_validator.validate_structure("smtuc", table_dir)
            cov_start, cov_end, expired = gtfs_validator.evaluate_coverage(table_dir, today)
            if expired:
                raise gtfs_validator.GtfsValidationError("smtuc: feed coverage is expired")
            return {
                "table_dir": table_dir,
                "coverageStart": cov_start,
                "coverageEnd": cov_end,
                "coverageExpired": False,
                "sourceKind": "dados_gov_gtfs",
                "sourceUpdatedAt": _parse_http_last_modified(headers) or dataset_ts or now_iso,
            }
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"smtuc: all download candidates failed ({last_error})")


def _process_mm(work_dir: Path, today: dt.date, now_iso: str, http_get=_http_get_bytes) -> dict:
    attempts: list[tuple[str, str, str | None]] = [(MM_AGIT_NETEX_URL, "agit_netex", None)]
    try:
        api_bytes, _ = http_get(MM_DADOS_GOV_API_URL, MAX_JSON_BYTES)
        for urls, dataset_ts in select_latest_dataset_resources(api_bytes):
            for url in urls:
                attempts.append((url, "dados_gov_netex", dataset_ts))
    except Exception:
        pass

    last_error: Exception | None = None
    best_expired: dict | None = None
    for idx, (url, source_kind, dataset_ts) in enumerate(attempts):
        try:
            raw_zip = work_dir / f"mm_raw_{idx}.zip"
            table_dir = work_dir / f"mm_tables_{idx}"
            data, headers = http_get(url, MAX_DOWNLOAD_BYTES)
            raw_zip.write_bytes(data)
            netex_to_gtfs.convert_zip_to_gtfs(raw_zip, table_dir)
            gtfs_validator.validate_structure("mm", table_dir)
            cov_start, cov_end, expired = gtfs_validator.evaluate_coverage(table_dir, today)
            candidate = {
                "table_dir": table_dir,
                "coverageStart": cov_start,
                "coverageEnd": cov_end,
                "coverageExpired": expired,
                "sourceKind": source_kind,
                "sourceUpdatedAt": _parse_http_last_modified(headers) or dataset_ts or now_iso,
            }
            if not expired:
                return candidate
            if best_expired is None:
                best_expired = candidate
            elif best_expired["sourceKind"] != "agit_netex" and (
                candidate["sourceKind"] == "agit_netex"
                or candidate["sourceUpdatedAt"] > best_expired["sourceUpdatedAt"]
            ):
                best_expired = candidate
        except Exception as exc:
            last_error = exc
    if best_expired is not None:
        return best_expired
    raise RuntimeError(f"mm: all NeTEx candidates failed ({last_error})")


def _is_entry_still_usable(op_id: str, entry: dict, today: dt.date) -> bool:
    if op_id == "mm":
        return True
    cov_end = str(entry.get("coverageEnd") or "")
    today_str = today.strftime("%Y%m%d")
    return len(cov_end) == 8 and cov_end >= today_str and not bool(entry.get("coverageExpired"))


def build_gtfs_release(
    output_dir: Path,
    now: dt.datetime | None = None,
    release_base_url: str = DEFAULT_RELEASE_BASE_URL,
    previous_manifest: dict | None = None,
    http_get=_http_get_bytes,
) -> tuple[dict, list[Path]]:
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    today = now.date()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    output_dir.mkdir(parents=True, exist_ok=True)
    prev_ops = (previous_manifest or {}).get("operators") or {}

    processors = (
        ("sit", _process_sit),
        ("smtuc", _process_smtuc),
        ("mm", _process_mm),
    )

    operators_out: dict[str, dict] = {}
    changed_zips: list[Path] = []
    base = release_base_url.rstrip("/")

    with tempfile.TemporaryDirectory(prefix="gtfs_agg_") as tmp_name:
        tmp_dir = Path(tmp_name)
        for op_id, fn in processors:
            prev_entry = prev_ops.get(op_id) if isinstance(prev_ops, dict) else None
            try:
                result = fn(tmp_dir, today, now_iso, http_get=http_get)
                table_dir: Path = result["table_dir"]
                tables_sha = gtfs_validator.operator_tables_sha256(op_id, table_dir)
                zip_path = output_dir / f"{op_id}.zip"
                zip_sha = gtfs_validator.write_deterministic_zip(op_id, table_dir, zip_path)

                unchanged_vs_prev = (
                    isinstance(prev_entry, dict)
                    and prev_entry.get("tablesSha256") == tables_sha
                    and prev_entry.get("zipSha256") == zip_sha
                    and prev_entry.get("coverageExpired") == result["coverageExpired"]
                )
                if unchanged_vs_prev:
                    zip_path.unlink(missing_ok=True)
                    operators_out[op_id] = prev_entry
                else:
                    changed_zips.append(zip_path)
                    operators_out[op_id] = {
                        "url": f"{base}/{op_id}.zip",
                        "zipSha256": zip_sha,
                        "tablesSha256": tables_sha,
                        "coverageStart": result["coverageStart"],
                        "coverageEnd": result["coverageEnd"],
                        "coverageExpired": result["coverageExpired"],
                        "sourceKind": result["sourceKind"],
                        "sourceUpdatedAt": result["sourceUpdatedAt"],
                    }
            except Exception as exc:
                print(f"[gtfs-aggregator] Warning: {op_id} update failed ({exc})", file=sys.stderr)
                if (
                    isinstance(prev_entry, dict)
                    and prev_entry.get("zipSha256")
                    and _is_entry_still_usable(op_id, prev_entry, today)
                ):
                    operators_out[op_id] = prev_entry

    if not operators_out:
        raise RuntimeError("No GTFS operators succeeded and no previous manifest entries exist")

    manifest = {
        "schemaVersion": 1,
        "checkedAt": now_iso,
        "operators": operators_out,
    }
    prev_prebuilt = (previous_manifest or {}).get("prebuilt")
    if not changed_zips and isinstance(prev_prebuilt, dict) and prev_prebuilt:
        manifest["prebuilt"] = prev_prebuilt
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest, changed_zips


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build GTFS release assets for mini-repositorio")
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory for manifest.json and changed ZIPs")
    parser.add_argument("--previous-manifest", type=Path, default=None, help="Existing manifest.json from previous release")
    parser.add_argument("--release-base-url", default=DEFAULT_RELEASE_BASE_URL, help="Base download URL for ZIP assets")
    args = parser.parse_args(argv)

    prev: dict | None = None
    if args.previous_manifest and args.previous_manifest.is_file():
        try:
            prev = json.loads(args.previous_manifest.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[gtfs-aggregator] Warning: ignoring unreadable previous manifest ({exc})", file=sys.stderr)

    if args.output_dir.exists():
        shutil.rmtree(args.output_dir)

    manifest, changed_zips = build_gtfs_release(
        output_dir=args.output_dir,
        release_base_url=args.release_base_url,
        previous_manifest=prev,
    )
    changed_names = [p.name for p in changed_zips]
    print(f"[gtfs-aggregator] Manifest checkedAt={manifest['checkedAt']} changedZips={changed_names}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
