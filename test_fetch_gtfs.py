import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import fetch_gtfs
import gtfs_validator
from test_netex_to_gtfs import SAMPLE_NETEX_XML


def _build_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content.encode("utf-8"))
    return buf.getvalue()


def _valid_gtfs_tables(start: str, end: str, route_name: str = "L1") -> dict[str, str]:
    return {
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\nS1,Paragem 1,40.207,-8.429\nS2,Paragem 2,40.210,-8.425\n",
        "routes.txt": f"route_id,route_short_name,route_long_name,route_type\nR1,{route_name},Linha {route_name},3\n",
        "trips.txt": "route_id,service_id,trip_id,trip_headsign,direction_id\nR1,SV1,T1,Paragem 2,0\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nT1,08:00:00,08:00:00,S1,1\nT1,08:10:00,08:10:00,S2,2\n",
        "calendar.txt": f"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nSV1,1,1,1,1,1,1,1,{start},{end}\n",
        "calendar_dates.txt": f"service_id,date,exception_type\nSV1,{start},1\n",
    }


class FetchGtfsTest(unittest.TestCase):
    def test_builds_manifest_skips_unchanged_zips_and_flags_expired_mm(self):
        now = dt.datetime(2026, 11, 30, 6, 0, tzinfo=dt.timezone.utc)
        sit_zip = _build_zip(_valid_gtfs_tables("20261101", "20261231", "SIT1"))
        smtuc_zip = _build_zip(_valid_gtfs_tables("20261101", "20261231", "SMTUC1"))
        smtuc_api = json.dumps({
            "resources": [
                {
                    "format": "zip",
                    "last_modified": "2026-11-29T10:00:00Z",
                    "url": "https://dados.gov.pt/s/smtuc-nov.zip",
                }
            ]
        }).encode("utf-8")
        mm_netex_zip = _build_zip({"netex.xml": SAMPLE_NETEX_XML})

        def fake_http(url: str, max_bytes: int):
            if url == fetch_gtfs.SIT_DIRECT_URL:
                return sit_zip, {"last-modified": "Mon, 30 Nov 2026 05:00:00 GMT"}
            if url == fetch_gtfs.SMTUC_DATASET_API_URL:
                return smtuc_api, {}
            if url == "https://dados.gov.pt/s/smtuc-nov.zip":
                return smtuc_zip, {}
            if url == fetch_gtfs.MM_AGIT_NETEX_URL:
                return mm_netex_zip, {"last-modified": "Fri, 20 Nov 2026 09:00:00 GMT"}
            raise RuntimeError(f"404 {url}")

        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "run1"
            manifest1, changed1 = fetch_gtfs.build_gtfs_release(
                output_dir=out1,
                now=now,
                http_get=fake_http,
            )
            self.assertEqual([p.name for p in changed1], ["sit.zip", "smtuc.zip", "mm.zip"])
            self.assertEqual(manifest1["schemaVersion"], 1)
            self.assertEqual(manifest1["checkedAt"], "2026-11-30T06:00:00Z")
            self.assertFalse(manifest1["operators"]["sit"]["coverageExpired"])
            self.assertFalse(manifest1["operators"]["smtuc"]["coverageExpired"])
            # SAMPLE_NETEX_XML ends on 2026-11-22, so on 2026-11-30 mm is expired but still published!
            self.assertTrue(manifest1["operators"]["mm"]["coverageExpired"])
            self.assertEqual(manifest1["operators"]["mm"]["sourceKind"], "agit_netex")
            self.assertEqual(manifest1["operators"]["mm"]["sourceUpdatedAt"], "2026-11-20T09:00:00Z")
            self.assertEqual(len(manifest1["operators"]["sit"]["tablesSha256"]), 64)

            # Second run with identical upstream data emits 0 changed ZIPs and refreshes checkedAt.
            out2 = Path(tmp) / "run2"
            manifest2, changed2 = fetch_gtfs.build_gtfs_release(
                output_dir=out2,
                now=now + dt.timedelta(hours=12),
                previous_manifest=manifest1,
                http_get=fake_http,
            )
            self.assertEqual(changed2, [])
            self.assertEqual(manifest2["checkedAt"], "2026-11-30T18:00:00Z")
            self.assertEqual(manifest2["operators"], manifest1["operators"])

    def test_preserves_valid_previous_operator_on_transient_failure_and_drops_expired_sit(self):
        now = dt.datetime(2026, 11, 30, 6, 0, tzinfo=dt.timezone.utc)
        prev_manifest = {
            "schemaVersion": 1,
            "checkedAt": "2026-11-29T18:00:00Z",
            "operators": {
                "sit": {
                    "url": "https://example.test/sit.zip",
                    "zipSha256": "a" * 64,
                    "tablesSha256": "b" * 64,
                    "coverageStart": "20261101",
                    "coverageEnd": "20261231",
                    "coverageExpired": False,
                    "sourceKind": "itbusway_gtfs",
                    "sourceUpdatedAt": "2026-11-29T18:00:00Z",
                },
                "smtuc": {
                    "url": "https://example.test/smtuc.zip",
                    "zipSha256": "c" * 64,
                    "tablesSha256": "d" * 64,
                    "coverageStart": "20261101",
                    "coverageEnd": "20261129",  # Expired on 2026-11-30!
                    "coverageExpired": False,
                    "sourceKind": "dados_gov_gtfs",
                    "sourceUpdatedAt": "2026-11-29T18:00:00Z",
                },
            },
        }
        mm_netex_zip = _build_zip({"netex.xml": SAMPLE_NETEX_XML})

        def failing_sit_smtuc(url: str, max_bytes: int):
            if url == fetch_gtfs.MM_AGIT_NETEX_URL:
                return mm_netex_zip, {}
            raise RuntimeError("503 Service Unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            manifest, changed = fetch_gtfs.build_gtfs_release(
                output_dir=out,
                now=now,
                previous_manifest=prev_manifest,
                http_get=failing_sit_smtuc,
            )
            self.assertEqual([p.name for p in changed], ["mm.zip"])
            self.assertIn("sit", manifest["operators"])
            self.assertNotIn("smtuc", manifest["operators"])

    def test_prebuilt_metadata_preserved_only_when_unchanged(self):
        now = dt.datetime(2026, 11, 30, 6, 0, tzinfo=dt.timezone.utc)
        sit_zip = _build_zip(_valid_gtfs_tables("20261101", "20261231", "SIT1"))
        smtuc_zip = _build_zip(_valid_gtfs_tables("20261101", "20261231", "SMTUC1"))
        smtuc_api = json.dumps({
            "resources": [
                {
                    "format": "zip",
                    "last_modified": "2026-11-29T10:00:00Z",
                    "url": "https://dados.gov.pt/s/smtuc-nov.zip",
                }
            ]
        }).encode("utf-8")
        mm_netex_zip = _build_zip({"netex.xml": SAMPLE_NETEX_XML})

        def fake_http(url: str, max_bytes: int):
            if url == fetch_gtfs.SIT_DIRECT_URL:
                return sit_zip, {}
            if url == fetch_gtfs.SMTUC_DATASET_API_URL:
                return smtuc_api, {}
            if url == "https://dados.gov.pt/s/smtuc-nov.zip":
                return smtuc_zip, {}
            if url == fetch_gtfs.MM_AGIT_NETEX_URL:
                return mm_netex_zip, {}
            raise RuntimeError(f"404 {url}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out1 = root / "run1"
            manifest1, _ = fetch_gtfs.build_gtfs_release(output_dir=out1, now=now, http_get=fake_http)
            manifest1["prebuilt"] = {
                "v7_7": {
                    "datasetFingerprint": "a" * 64,
                    "roomSchemaVersion": 7,
                    "snapshotFormatVersion": 7,
                    "snapshotUrl": "https://example.test/snapshot-v7_7.bin",
                    "snapshotSha256": "b" * 64,
                }
            }

            out2 = root / "run2"
            manifest2, changed2 = fetch_gtfs.build_gtfs_release(
                output_dir=out2,
                now=now + dt.timedelta(hours=12),
                previous_manifest=manifest1,
                http_get=fake_http,
            )
            self.assertEqual(changed2, [])
            self.assertEqual(manifest2["prebuilt"], manifest1["prebuilt"])

            sit_zip_changed = _build_zip(_valid_gtfs_tables("20261101", "20261231", "SIT2"))

            def fake_http_changed(url: str, max_bytes: int):
                if url == fetch_gtfs.SIT_DIRECT_URL:
                    return sit_zip_changed, {}
                return fake_http(url, max_bytes)

            out3 = root / "run3"
            manifest3, changed3 = fetch_gtfs.build_gtfs_release(
                output_dir=out3,
                now=now + dt.timedelta(hours=24),
                previous_manifest=manifest2,
                http_get=fake_http_changed,
            )
            self.assertEqual([p.name for p in changed3], ["sit.zip"])
            self.assertNotIn("prebuilt", manifest3)


if __name__ == "__main__":
    unittest.main()
