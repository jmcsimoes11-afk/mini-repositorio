import datetime as dt
import unittest
from unittest.mock import patch

import fetch_alerts


class FetchAlertsTest(unittest.TestCase):
    def test_strip_html_and_extract_lines(self):
        title = "DESVIO L102, 103 e 231: a partir 18/Novembro &#8211; Marco dos Pereiros"
        summary = "<p>A partir de amanhã, as <b>Linhas 6, 6F e Linha Azul</b> sofrem desvio. [&hellip;]</p>"
        clean_title = fetch_alerts.strip_html(title)
        clean_summary = fetch_alerts.strip_html(summary)
        self.assertEqual(clean_title, "DESVIO L102, 103 e 231: a partir 18/Novembro – Marco dos Pereiros")
        self.assertNotIn("<", clean_summary)
        lines = fetch_alerts.extract_affected_lines(clean_title, clean_summary)
        self.assertEqual(lines, ["Linha Azul", "102", "103", "231", "6", "6F"])

    def test_validate_official_url_rejects_untrusted_domains_and_http(self):
        self.assertIsNotNone(fetch_alerts.validate_official_url("https://www.smtuc.pt/novidades/teste/"))
        self.assertIsNotNone(fetch_alerts.validate_official_url("https://sit-regiaodecoimbra.pt/avisos/desvio/"))
        self.assertIsNone(fetch_alerts.validate_official_url("http://www.smtuc.pt/novidades/teste/"))
        self.assertIsNone(fetch_alerts.validate_official_url("https://evil.example.com/smtuc.pt"))
        self.assertIsNone(fetch_alerts.validate_official_url("javascript:alert(1)"))

    def test_parse_wp_posts_uses_modified_timestamp_and_classifies(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
        posts = [
            {
                "id": 2732,
                "date_gmt": "2026-11-17T15:50:12",
                "modified_gmt": "2026-11-17T15:50:12",
                "link": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-l102/",
                "title": {"rendered": "DESVIO L102 e 103"},
                "excerpt": {"rendered": "<p>Corte de via em Coimbra.</p>"},
            },
            {
                "id": 1887,
                "date_gmt": "2026-01-06T11:20:58",
                "modified_gmt": "2026-11-11T11:59:50",
                "link": "https://sit-regiaodecoimbra.pt/avisos/2026/tocha/",
                "title": {"rendered": "Alteração Paragem: Tocha"},
                "excerpt": {"rendered": "<p>Paragem alterada.</p>"},
            },
            {
                "id": 9999,
                "date_gmt": "2025-01-01T10:00:00",
                "link": "https://sit-regiaodecoimbra.pt/avisos/antigo/",
                "title": {"rendered": "Aviso muito antigo"},
                "excerpt": {"rendered": "<p>Antigo</p>"},
            },
        ]
        alerts = fetch_alerts.parse_wp_posts("SIT", posts, now, max_age_days=45)
        self.assertEqual([a["id"] for a in alerts], ["sit-2732", "sit-1887"])
        self.assertEqual(alerts[0]["category"], "DISRUPTION")
        self.assertEqual(alerts[0]["affectedLines"], ["102", "103"])
        self.assertEqual(alerts[1]["publishedAt"], "2026-11-11T11:59:50Z")
        self.assertEqual(alerts[1]["category"], "DISRUPTION")

    def test_build_feed_preserves_operator_from_fallback_on_failure(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
        smtuc_post = [
            {
                "id": 1,
                "date_gmt": "2026-11-19T10:00:00",
                "link": "https://www.smtuc.pt/avisos/1/",
                "title": {"rendered": "Aviso SMTUC"},
                "excerpt": {"rendered": "<p>Texto</p>"},
            }
        ]
        fallback_sit = {
            "SIT": [
                {
                    "id": "sit-2732",
                    "operator": "SIT",
                    "category": "DISRUPTION",
                    "title": "DESVIO L102, 103 e 231",
                    "summary": "Marco dos Pereiros",
                    "url": "https://sit-regiaodecoimbra.pt/avisos/desvio-l102/",
                    "publishedAt": "2026-11-17T15:50:12Z",
                    "affectedLines": ["102", "103", "231"],
                    "active": True,
                }
            ]
        }

        def fake_fetch(url, **_kwargs):
            if "sit-regiaodecoimbra" in url:
                raise TimeoutError("SIT timeout")
            return smtuc_post

        with patch.object(fetch_alerts, "fetch_json", side_effect=fake_fetch), patch.object(
            fetch_alerts, "load_fallback_alerts_by_operator", return_value=fallback_sit
        ):
            feed = fetch_alerts.build_feed(now=now, fallback_url="https://example.invalid/avisos.json")

        self.assertEqual([a["id"] for a in feed["alerts"]], ["smtuc-1", "sit-2732"])

    def test_prefer_avisos_path_filters_noticias_unless_empty(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
        mixed = [
            {
                "id": 2732,
                "date_gmt": "2026-11-17T15:50:12",
                "link": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-l102/",
                "title": {"rendered": "DESVIO L102"},
                "excerpt": {"rendered": "<p>Desvio</p>"},
            },
            {
                "id": 2319,
                "date_gmt": "2026-11-10T10:00:00",
                "link": "https://sit-regiaodecoimbra.pt/noticias/2026/linhas-rapidas/",
                "title": {"rendered": "Linhas Rápidas SIT"},
                "excerpt": {"rendered": "<p>Campanha</p>"},
            },
        ]
        filtered = fetch_alerts.parse_wp_posts("SIT", mixed, now, max_age_days=45, prefer_avisos_path=True)
        self.assertEqual([a["id"] for a in filtered], ["sit-2732"])

        only_noticias = [mixed[1]]
        fallback = fetch_alerts.parse_wp_posts("SIT", only_noticias, now, max_age_days=45, prefer_avisos_path=True)
        self.assertEqual([a["id"] for a in fallback], ["sit-2319"])

    def test_parse_public_detour_metadata_and_upcoming_blocks(self):
        html_doc = (
            '<script>window.GTFS_DESVIO_SNAPSHOT = {"drawings":{},"meta":{'
            '"id_desvio":75,"estado":"active","data_inicio":"2026-12-30 20:00:00",'
            '"data_fim":"2026-12-31 23:59:59","fim_indeterminado":0,"fim_tipo":"blocos",'
            '"date_blocks_json":"[{\\"inicio\\":\\"2026-12-30 20:00\\",\\"fim\\":\\"2026-12-30\\",\\"dia_completo\\":false},'
            '{\\"inicio\\":\\"2026-12-31 19:00\\",\\"fim\\":\\"2026-12-31\\",\\"dia_completo\\":false}]"}};</script>'
        )
        meta = fetch_alerts.parse_public_detour_metadata(html_doc)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["id_desvio"], 75)

        # Before block 1 (30 Dec 16:00 UTC) -> upcoming
        self.assertTrue(
            fetch_alerts.is_upcoming_detour(meta, dt.datetime(2026, 12, 30, 16, 0, tzinfo=dt.timezone.utc))
        )
        # Between block 1 and block 2 (31 Dec 10:00 UTC) -> block 2 is still upcoming
        self.assertTrue(
            fetch_alerts.is_upcoming_detour(meta, dt.datetime(2026, 12, 31, 10, 0, tzinfo=dt.timezone.utc))
        )
        # After block 2 ended (1 Jan 00:05 UTC) -> expired
        self.assertFalse(
            fetch_alerts.is_upcoming_detour(meta, dt.datetime(2027, 1, 1, 0, 5, tzinfo=dt.timezone.utc))
        )

    def test_is_upcoming_detour_single_window_and_inactive_states(self):
        now = dt.datetime(2026, 12, 30, 16, 0, tzinfo=dt.timezone.utc)
        future_meta = {
            "estado": "active",
            "data_inicio": "2026-12-31 08:00:00",
            "data_fim": None,
            "fim_indeterminado": 1,
            "fim_tipo": "ate_conclusao",
        }
        self.assertTrue(fetch_alerts.is_upcoming_detour(future_meta, now))
        self.assertFalse(fetch_alerts.is_upcoming_detour({**future_meta, "estado": "draft"}, now))
        self.assertFalse(fetch_alerts.is_upcoming_detour({**future_meta, "share_enabled": 0}, now))

        expired_meta = {
            "estado": "active",
            "data_inicio": "2026-12-03 08:00:00",
            "data_fim": "2026-12-03 18:00:00",
            "fim_indeterminado": 0,
            "fim_tipo": "data_fim",
        }
        self.assertFalse(fetch_alerts.is_upcoming_detour(expired_meta, now))

    def test_promote_upcoming_sit_detours_rewrites_only_unmatched_future_detours(self):
        now = dt.datetime(2026, 12, 30, 16, 0, tzinfo=dt.timezone.utc)
        alerts = [
            {
                "id": "sit-2835",
                "operator": "SIT",
                "category": "DISRUPTION",
                "title": "DESVIO: 30 e 31/Dezembro – Mosteiro Santa Clara (Coimbra)",
                "summary": "Nos dias 30 e 31 de dezembro...",
                "url": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-30-e-31-dezembro-mosteiro-santa-clara-coimbra/",
                "publishedAt": "2026-12-30T15:02:59Z",
                "affectedLines": ["101", "102"],
                "active": True,
            },
            {
                "id": "sit-2820",
                "operator": "SIT",
                "category": "DISRUPTION",
                "title": "DESVIO L217: Miranda Corvo",
                "summary": "Em vigor",
                "url": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-miranda-corvo/",
                "publishedAt": "2026-12-15T16:13:47Z",
                "affectedLines": ["217"],
                "active": True,
            },
            {
                "id": "sit-2774",
                "operator": "SIT",
                "category": "DISRUPTION",
                "title": "DESVIO L267: 3/Dezembro",
                "summary": "Já terminado",
                "url": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-l267-antigo/",
                "publishedAt": "2026-12-02T10:00:00Z",
                "affectedLines": ["267"],
                "active": True,
            },
        ]

        detours_api_payload = {
            "ok": True,
            "desvios": [
                {
                    "id_desvio": 74,
                    "estado": "active",
                    "link_consulta": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-miranda-corvo/",
                    "link_consulta_padrao": "https://desvios.itbusway.eu/p/desvio_active74",
                }
            ],
        }

        def fake_fetch_json_object(url, **_kwargs):
            if "desvios.itbusway.eu/api" in url:
                return detours_api_payload
            if "/posts/2835?" in url:
                return {
                    "id": 2835,
                    "content": {
                        "rendered": '<iframe src="https://desvios.itbusway.eu/p/desvio_future75/mapa"></iframe>'
                    },
                }
            if "/posts/2774?" in url:
                return {
                    "id": 2774,
                    "content": {
                        "rendered": '<iframe src="https://desvios.itbusway.eu/p/desvio_expired60/mapa"></iframe>'
                    },
                }
            raise AssertionError(f"Unexpected JSON URL: {url}")

        def fake_fetch_text(url, **_kwargs):
            if "desvio_future75" in url:
                return '{"meta":{"id_desvio":75,"estado":"active","data_inicio":"2026-12-30 20:00:00","data_fim":"2026-12-31 23:59:59"}}'
            if "desvio_expired60" in url:
                return '{"meta":{"id_desvio":60,"estado":"active","data_inicio":"2026-12-03 08:00:00","data_fim":"2026-12-03 18:00:00"}}'
            raise AssertionError(f"Unexpected HTML URL: {url}")

        with patch.object(fetch_alerts, "fetch_json_object", side_effect=fake_fetch_json_object), patch.object(
            fetch_alerts, "fetch_text", side_effect=fake_fetch_text
        ):
            result = fetch_alerts.promote_upcoming_sit_detours(alerts, now)

        self.assertEqual(result[0]["url"], "https://sit-regiaodecoimbra.pt/?p=2835")
        self.assertEqual(
            result[1]["url"],
            "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-miranda-corvo/",
        )
        self.assertEqual(
            result[2]["url"],
            "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-l267-antigo/",
        )

    def test_promote_upcoming_sit_detours_avoids_android_false_token_dedup(self):
        now = dt.datetime(2026, 12, 30, 16, 0, tzinfo=dt.timezone.utc)
        alerts = [
            {
                "id": "sit-2835",
                "operator": "SIT",
                "category": "DISRUPTION",
                "title": "DESVIO: 30 e 31/Dezembro – Mosteiro Santa Clara (Coimbra)",
                "summary": "As linhas 201 têm o seu percurso afetado na zona do Mosteiro Santa Clara.",
                "url": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-mosteiro/",
                "publishedAt": "2026-12-30T15:02:59Z",
                "affectedLines": ["201"],
                "active": True,
            },
            {
                "id": "sit-2900",
                "operator": "SIT",
                "category": "DISRUPTION",
                "title": "DESVIO L224: Dezembro/2026 – Solum",
                "summary": "Desvio na Solum.",
                "url": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/desvio-solum/",
                "publishedAt": "2026-12-30T15:10:00Z",
                "affectedLines": ["224"],
                "active": True,
            },
        ]

        detours_api_payload = {
            "ok": True,
            "desvios": [
                {
                    "id_desvio": 70,
                    "estado": "active",
                    "titulo": "DESVIO CHEGADA COIMBRA PELA CASA BRANCA: A partir de 1/Junho",
                    "zona_afetada": "Zona da Rua do Brasil / Interface de São José",
                    "motivo": "Intervenção na Rua do Brasil",
                    "link_consulta": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/casa-branca/",
                    "link_consulta_padrao": "https://desvios.itbusway.eu/p/desvio_active70",
                    "rotas_afetadas": [{"route_id": "201"}],
                },
                {
                    "id_desvio": 64,
                    "estado": "active",
                    "titulo": "DESVIO L224: Novembro/2026 - Cruz de Celas (Coimbra)",
                    "zona_afetada": "Cruz de Celas",
                    "motivo": "Condicionamento de trânsito",
                    "link_consulta": "https://sit-regiaodecoimbra.pt/avisos/desvio/2026/cruz-de-celas/",
                    "link_consulta_padrao": "https://desvios.itbusway.eu/p/desvio_active64",
                    "rotas_afetadas": [{"route_id": "224"}],
                },
            ],
        }

        def fake_fetch_json_object(url, **_kwargs):
            if "desvios.itbusway.eu/api" in url:
                return detours_api_payload
            if "/posts/2835?" in url:
                return {"id": 2835, "content": {"rendered": '<iframe src="https://desvios.itbusway.eu/p/desvio_f75/mapa"></iframe>'}}
            if "/posts/2900?" in url:
                return {"id": 2900, "content": {"rendered": '<iframe src="https://desvios.itbusway.eu/p/desvio_f90/mapa"></iframe>'}}
            raise AssertionError(f"Unexpected JSON URL: {url}")

        def fake_fetch_text(url, **_kwargs):
            if "desvio_f75" in url:
                return (
                    '{"meta":{"id_desvio":75,"estado":"active","data_inicio":"2026-12-30 20:00:00",'
                    '"data_fim":"2026-12-31 23:59:59"}}'
                    ' window.GTFS_DESVIO_VIEW_META = {"dates":"30 de dezembro de 2026 a partir das 20h00\\n'
                    '31 de dezembro de 2026 a partir das 19h00","reason":"Passagem de Ano 2026/2027",'
                    '"alternativeText":"Avenida de Conimbriga <-> Avenida da Guarda Inglesa"};'
                )
            if "desvio_f90" in url:
                return (
                    '{"meta":{"id_desvio":90,"estado":"active","data_inicio":"2026-12-31 10:00:00",'
                    '"data_fim":"2026-12-31 18:00:00"}}'
                )
            raise AssertionError(f"Unexpected HTML URL: {url}")

        with patch.object(fetch_alerts, "fetch_json_object", side_effect=fake_fetch_json_object), patch.object(
            fetch_alerts, "fetch_text", side_effect=fake_fetch_text
        ):
            result = fetch_alerts.promote_upcoming_sit_detours(alerts, now)

        # sit-2835 uses clean structured summary (no "zona"), keeping category DISRUPTION
        self.assertEqual(result[0]["url"], "https://sit-regiaodecoimbra.pt/?p=2835")
        self.assertEqual(result[0]["category"], "DISRUPTION")
        self.assertEqual(result[0]["status"], "UPCOMING")
        self.assertEqual(result[0]["detourId"], 75)
        self.assertEqual(result[0]["detourSlug"], "desvio_f75")
        self.assertEqual(result[0]["startsAt"], "2026-12-30T20:00:00Z")
        self.assertEqual(result[0]["endsAt"], "2026-12-31T23:59:59Z")
        self.assertNotIn("zona", result[0]["summary"].lower())
        self.assertIn("Passagem de Ano 2026/2027", result[0]["summary"])

        # sit-2900 title itself collides with detour 64 on "2026" + line 224 -> falls back to SCHEDULE
        self.assertEqual(result[1]["url"], "https://sit-regiaodecoimbra.pt/?p=2900")
        self.assertEqual(result[1]["category"], "SCHEDULE")
        self.assertEqual(result[1]["status"], "UPCOMING")
        self.assertEqual(result[1]["detourId"], 90)
        self.assertEqual(result[1]["detourSlug"], "desvio_f90")

    def test_extract_upcoming_detour_metadata_serializes_schedule_blocks(self):
        meta = {
            "id_desvio": 75,
            "estado": "active",
            "data_inicio": "2026-12-30 20:00:00",
            "data_fim": "2026-12-31 23:59:59",
            "fim_indeterminado": 0,
            "fim_tipo": "blocos",
            "date_blocks_json": (
                '[{"inicio":"2026-12-30 20:00","fim":"2026-12-30","dia_completo":false},'
                '{"inicio":"2026-12-31 19:00","fim":"2026-12-31","dia_completo":false}]'
            ),
        }
        extracted = fetch_alerts.extract_upcoming_detour_metadata(meta, "desvio_abc")
        self.assertEqual(extracted["status"], "UPCOMING")
        self.assertEqual(extracted["detourId"], 75)
        self.assertEqual(extracted["detourSlug"], "desvio_abc")
        self.assertEqual(extracted["startsAt"], "2026-12-30T20:00:00Z")
        self.assertEqual(extracted["endsAt"], "2026-12-31T23:59:59Z")
        self.assertEqual(
            extracted["scheduleBlocks"],
            [
                {"startsAt": "2026-12-30T20:00:00Z", "endsAt": "2026-12-30T23:59:59Z"},
                {"startsAt": "2026-12-31T19:00:00Z", "endsAt": "2026-12-31T23:59:59Z"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
