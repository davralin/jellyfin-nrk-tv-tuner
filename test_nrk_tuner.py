from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import nrk_tuner


def sample_direct_page() -> str:
    channels = []
    links = []
    for channel_id in sorted(nrk_tuner.EXPECTED_PUBLIC_CHANNEL_IDS):
        title = "NRK TV" if channel_id == "nrktv8" else channel_id.upper()
        channels.append(
            {
                "id": channel_id,
                "title": title,
                "path": f"/direkte/{channel_id}",
                "playable": True,
                "images": [{"url": f"https://gfx.nrk.no/{channel_id}", "width": 300}],
            }
        )
        links.append(
            f'<a data-type="channel" data-playable="true" '
            f'data-channel-id="{channel_id}" href="/direkte/{channel_id}"></a>'
        )
    state = {"initialState": {"channels": channels}}
    return (
        "<html><body>"
        + "".join(links)
        + '<script id="pageData" type="application/json">'
        + json.dumps(state)
        + "</script></body></html>"
    )


def sample_channels() -> list[nrk_tuner.Channel]:
    return [
        replace(channel, stream_url=f"https://cdn.example/{channel.channel_id}/live.m3u8")
        for channel in nrk_tuner.discover_channels(sample_direct_page())
    ]


class DirectPageTests(unittest.TestCase):
    def test_discovers_only_linked_channels_and_normalizes_generic_nrktv_title(self) -> None:
        channels = nrk_tuner.discover_channels(sample_direct_page())
        self.assertEqual(
            {channel.channel_id for channel in channels},
            set(nrk_tuner.EXPECTED_PUBLIC_CHANNEL_IDS),
        )
        channel8 = next(channel for channel in channels if channel.channel_id == "nrktv8")
        self.assertEqual(channel8.name, "NRK TV 8")
        self.assertEqual(channel8.logo_url, "https://gfx.nrk.no/nrktv8")

    def test_refuses_to_continue_when_expected_public_link_disappears(self) -> None:
        page = sample_direct_page().replace('data-channel-id="nrk1" href="/direkte/nrk1"', "")
        with self.assertRaisesRegex(nrk_tuner.SourceError, "links are missing"):
            nrk_tuner.discover_channels(page)


class PlaybackTests(unittest.TestCase):
    def test_only_relays_nrk_marked_external_hls_url(self) -> None:
        channel = sample_channels()[0]
        payload = {
            "id": channel.channel_id,
            "playability": "playable",
            "availability": {
                "externalEmbeddingAllowed": True,
                "isGeoBlocked": True,
                "live": {"type": "channel"},
            },
            "playable": {
                "assets": [
                    {
                        "url": "https://nrk-cdn.example/live.m3u8?quality=small",
                        "format": "HLS",
                        "mimeType": "application/vnd.apple.mpegurl",
                        "encrypted": True,
                        "encryptionScheme": "statickey",
                    }
                ]
            },
        }
        with patch.object(nrk_tuner, "fetch_json", return_value=payload):
            resolved = nrk_tuner.resolve_stream(channel)
        self.assertEqual(resolved.stream_url, payload["playable"]["assets"][0]["url"])
        self.assertTrue(resolved.geo_restricted)

    def test_rejects_url_when_nrk_does_not_allow_external_embedding(self) -> None:
        channel = sample_channels()[0]
        payload = {
            "id": channel.channel_id,
            "playability": "playable",
            "availability": {"externalEmbeddingAllowed": False, "live": {"type": "channel"}},
            "playable": {"assets": []},
        }
        with patch.object(nrk_tuner, "fetch_json", return_value=payload):
            with self.assertRaisesRegex(nrk_tuner.SourceError, "external embedding"):
                nrk_tuner.resolve_stream(channel)

    def test_retries_temporary_unplayable_response(self) -> None:
        channel = sample_channels()[0]
        unavailable = {
            "id": channel.channel_id,
            "playability": "notPlayable",
            "availability": {"information": "Temporarily unavailable"},
        }
        playable = {
            "id": channel.channel_id,
            "playability": "playable",
            "availability": {
                "externalEmbeddingAllowed": True,
                "live": {"type": "channel"},
            },
            "playable": {
                "assets": [
                    {
                        "url": "https://nrk-cdn.example/live.m3u8",
                        "format": "HLS",
                        "mimeType": "application/vnd.apple.mpegurl",
                    }
                ]
            },
        }
        with (
            patch.object(nrk_tuner, "fetch_json", side_effect=[unavailable, playable]) as fetch,
            patch.object(nrk_tuner.time_module, "sleep") as sleep,
        ):
            resolved = nrk_tuner.resolve_stream(channel)
        self.assertEqual(resolved.stream_url, "https://nrk-cdn.example/live.m3u8")
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once_with(nrk_tuner.STREAM_RESOLVE_RETRY_DELAYS_SECONDS[0])

    def test_fails_after_bounded_unplayable_retries(self) -> None:
        channel = sample_channels()[0]
        unavailable = {
            "id": channel.channel_id,
            "playability": "notPlayable",
            "availability": {"information": "Temporarily unavailable"},
        }
        with (
            patch.object(
                nrk_tuner, "fetch_json", return_value=unavailable
            ) as fetch,
            patch.object(nrk_tuner.time_module, "sleep"),
        ):
            with self.assertRaisesRegex(
                nrk_tuner.SourceError,
                "remains not playable after 3 checks.*Temporarily unavailable",
            ):
                nrk_tuner.resolve_stream(channel)
        self.assertEqual(fetch.call_count, 3)


class EpgAndOutputTests(unittest.TestCase):
    def test_parses_official_planned_times_and_skips_no_transmission(self) -> None:
        payload = [
            {
                "channelId": "nrk1",
                "hasPublicEpg": True,
                "transmissionGroups": [
                    {
                        "entries": [
                            {
                                "title": "Cross-midnight & <test>",
                                "itemType": "episode",
                                "start": {"planned": "2026-12-15T23:50:00+01:00"},
                                "end": {"planned": "2026-12-16T00:35:00+01:00"},
                                "description": "A & B",
                            },
                            {
                                "title": "Ingen sending",
                                "itemType": "no-transmission",
                                "start": {"planned": "2026-12-16T00:35:00+01:00"},
                                "end": {"planned": "2026-12-16T01:00:00+01:00"},
                            },
                            {
                                "itemType": "unspecified-content",
                                "start": {"planned": "2026-12-16T01:00:00+01:00"},
                                "end": {"planned": "2026-12-16T01:05:00+01:00"},
                            },
                        ]
                    }
                ],
            }
        ]
        programs, available = nrk_tuner.parse_epg_payload(payload, {"nrk1"})
        self.assertEqual(available, {"nrk1"})
        self.assertEqual(len(programs), 1)
        self.assertEqual(programs[0].start.utcoffset().total_seconds(), 3600)
        self.assertEqual(programs[0].stop.day, 16)

    def test_schedule_window_uses_local_days_and_excludes_previous_and_later_dates(self) -> None:
        programs = [
            nrk_tuner.Program(
                channel_id="nrk1",
                title=f"Day {day}",
                start=datetime.fromisoformat(f"2026-12-{day:02}T23:30:00+01:00"),
                stop=datetime.fromisoformat(f"2026-12-{day + 1:02}T00:30:00+01:00"),
            )
            for day in (14, 15, 21, 22)
        ]
        filtered = nrk_tuner.filter_schedule_window(
            programs, today=date(2026, 12, 15), schedule_days=7
        )
        self.assertEqual([program.title for program in filtered], ["Day 15", "Day 21"])

    def test_xmltv_and_m3u_have_matching_stable_channel_ids(self) -> None:
        channels = sample_channels()
        programs = [
            nrk_tuner.Program(
                channel_id=channels[0].channel_id,
                title="News & <culture>",
                start=datetime.fromisoformat("2026-12-15T22:00:00+01:00"),
                stop=datetime.fromisoformat("2026-12-15T22:30:00+01:00"),
                description="Quoted & escaped",
            )
        ]
        m3u = nrk_tuner.serialize_m3u(channels)
        xmltv = nrk_tuner.serialize_xmltv(channels, programs)
        nrk_tuner.validate_outputs(channels, programs, m3u, xmltv)
        xml_root = ET.fromstring(xmltv)
        self.assertIn('tvg-id="nrk1"', m3u)
        self.assertIn('source-url="https://tv.nrk.no/direkte/nrk1"', m3u)
        self.assertIn("url-tvg=", m3u)
        self.assertIn(b"News &amp; &lt;culture&gt;", xmltv)
        self.assertEqual(xml_root.attrib["generator-info-name"], "NRK Jellyfin TV Tuner")
        self.assertNotIn("GPT", xml_root.attrib["generator-info-name"])

    def test_failed_validation_preserves_existing_published_directory(self) -> None:
        channels = sample_channels()
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary) / "dist"
            output_dir.mkdir()
            (output_dir / "nrk.m3u").write_text("known-good\n")
            with (
                patch.object(nrk_tuner, "fetch_text", return_value=sample_direct_page()),
                patch.object(nrk_tuner, "discover_channels", return_value=channels),
                patch.object(nrk_tuner, "resolve_stream", side_effect=lambda channel: channel),
                patch.object(nrk_tuner, "fetch_programs", return_value=([], {})),
            ):
                with self.assertRaisesRegex(nrk_tuner.SourceError, "without official programme"):
                    nrk_tuner.run_generation(
                        output_dir=output_dir,
                        diagnostics_path=None,
                        schedule_days=7,
                    )
            self.assertEqual((output_dir / "nrk.m3u").read_text(), "known-good\n")
            self.assertEqual(list(output_dir.iterdir()), [output_dir / "nrk.m3u"])


if __name__ == "__main__":
    unittest.main()
