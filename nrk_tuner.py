"""Generate Jellyfin M3U and XMLTV files from NRK's public TV endpoints.

Co-attributed to OpenAI GPT-6 Luna (azure/gpt-6-luna) via OpenCode.
The program relays URLs published by NRK; it does not fetch stream playlists,
keys, segments, or otherwise alter playback or access controls.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import shutil
import sys
import tempfile
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("nrk_tuner")
DIRECT_URL = "https://tv.nrk.no/direkte"
GUIDE_URL = "https://tv.nrk.no/guide"
PSAPI_ORIGIN = "https://psapi.nrk.no"
REPOSITORY_URL = "https://github.com/davralin/jellyfin-nrk-tv-tuner"
XMLTV_URL = (
    "https://raw.githubusercontent.com/davralin/jellyfin-nrk-tv-tuner/main/"
    "dist/guide.xml"
)
USER_AGENT = "jellyfin-nrk-tv-tuner/1.0 (+https://github.com/davralin/jellyfin-nrk-tv-tuner)"
EXPECTED_PUBLIC_CHANNEL_IDS = frozenset(
    {"nrk1", "nrk2", "nrk3", "nrktv8", "nrksuper", "nrk_tegnspraak"}
)
CHANNEL_ID_RE = re.compile(r"^[a-z0-9_]+$")
PAGE_DATA_RE = re.compile(
    r"<script\b[^>]*\bid=[\"']pageData[\"'][^>]*>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
OSLO = ZoneInfo("Europe/Oslo")
MAX_RESPONSE_BYTES = 12 * 1024 * 1024
DEFAULT_SCHEDULE_DAYS = 7
STREAM_RESOLVE_RETRY_DELAYS_SECONDS = (2, 5)


class SourceError(RuntimeError):
    """Raised when an official NRK source is unavailable or has changed shape."""


@dataclass(frozen=True)
class Channel:
    channel_id: str
    name: str
    logo_url: str
    source_url: str
    stream_url: str
    geo_restricted: bool | None = None


@dataclass(frozen=True)
class Program:
    channel_id: str
    title: str
    start: datetime
    stop: datetime
    description: str = ""


class DirectLinkParser(HTMLParser):
    """Collect playable channel links visible in NRK's public Direkte page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.channel_ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        if values.get("data-type") != "channel" or values.get("data-playable") != "true":
            return
        channel_id = values.get("data-channel-id")
        href = values.get("href")
        if not channel_id or href != f"/direkte/{channel_id}":
            return
        if channel_id not in self.channel_ids:
            self.channel_ids.append(channel_id)


def _request_bytes(url: str, *, accept: str, timeout: int = 30) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"Accept": accept, "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise SourceError(f"NRK response exceeded {MAX_RESPONSE_BYTES} bytes: {url}")
            if response.status < 200 or response.status >= 300:
                raise SourceError(f"NRK returned HTTP {response.status}: {url}")
            return body
    except urllib.error.HTTPError as exc:
        raise SourceError(f"NRK returned HTTP {exc.code}: {url}") from exc
    except urllib.error.URLError as exc:
        raise SourceError(f"Could not reach NRK source {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise SourceError(f"Timed out fetching NRK source: {url}") from exc


def fetch_json(url: str, *, accept: str = "application/json") -> Any:
    raw = _request_bytes(url, accept=accept)
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SourceError(f"NRK returned invalid JSON: {url}") from exc


def fetch_text(url: str) -> str:
    try:
        return _request_bytes(url, accept="text/html,application/xhtml+xml").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceError(f"NRK page was not valid UTF-8: {url}") from exc


def parse_page_data(page: str, *, source_url: str) -> dict[str, Any]:
    match = PAGE_DATA_RE.search(page)
    if not match:
        raise SourceError(f"NRK page no longer contains the expected pageData block: {source_url}")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceError(f"NRK pageData is not valid JSON: {source_url}") from exc
    state = data.get("initialState")
    if not isinstance(state, dict):
        raise SourceError(f"NRK pageData has no initialState object: {source_url}")
    return state


def _channel_name(channel_id: str, official_title: str) -> str:
    name = html.unescape(official_title).strip()
    if name == "NRK TV" and channel_id.startswith("nrktv"):
        suffix = channel_id.removeprefix("nrktv")
        if suffix.isdigit():
            return f"NRK TV {suffix}"
    if not name:
        raise SourceError(f"NRK channel {channel_id} has no display title")
    return name


def discover_channels(page: str) -> list[Channel]:
    state = parse_page_data(page, source_url=DIRECT_URL)
    raw_channels = state.get("channels")
    if not isinstance(raw_channels, list):
        raise SourceError("NRK Direkte pageData has no channel list")

    links = DirectLinkParser()
    links.feed(page)
    visible_ids = set(links.channel_ids)
    missing = EXPECTED_PUBLIC_CHANNEL_IDS - visible_ids
    if missing:
        raise SourceError(
            "Expected public NRK Direkte channel links are missing: "
            + ", ".join(sorted(missing))
        )

    channels: list[Channel] = []
    seen: set[str] = set()
    for raw in raw_channels:
        if not isinstance(raw, dict):
            continue
        channel_id = raw.get("id")
        if channel_id not in visible_ids:
            continue
        if not isinstance(channel_id, str) or not CHANNEL_ID_RE.fullmatch(channel_id):
            raise SourceError(f"NRK published an invalid channel id: {channel_id!r}")
        if channel_id in seen:
            raise SourceError(f"NRK published duplicate channel id: {channel_id}")
        seen.add(channel_id)
        if raw.get("playable") is not True or raw.get("path") != f"/direkte/{channel_id}":
            raise SourceError(
                f"NRK channel metadata no longer matches its public link: {channel_id}"
            )
        title = raw.get("title")
        images = raw.get("images")
        if not isinstance(title, str) or not isinstance(images, list) or not images:
            raise SourceError(f"NRK channel metadata is incomplete: {channel_id}")
        image = next(
            (
                item
                for item in sorted(
                    (item for item in images if isinstance(item, dict)),
                    key=lambda item: item.get("width", 0),
                )
                if item.get("width", 0) >= 300
            ),
            None,
        )
        if image is None:
            raise SourceError(f"NRK channel has no suitable logo image: {channel_id}")
        logo_url = image.get("url")
        if not isinstance(logo_url, str) or not logo_url.startswith("https://"):
            raise SourceError(f"NRK channel logo URL is invalid: {channel_id}")
        channels.append(
            Channel(
                channel_id=channel_id,
                name=_channel_name(channel_id, title),
                logo_url=logo_url,
                source_url=f"https://tv.nrk.no/direkte/{channel_id}",
                stream_url="",
            )
        )

    if visible_ids - seen:
        raise SourceError(
            "Visible NRK channels are missing pageData metadata: "
            + ", ".join(sorted(visible_ids - seen))
        )
    if len(channels) < len(EXPECTED_PUBLIC_CHANNEL_IDS):
        raise SourceError("NRK Direkte returned fewer channels than expected")
    return channels


def resolve_stream(channel: Channel) -> Channel:
    endpoint = f"{PSAPI_ORIGIN}/playback/manifest/channel/{channel.channel_id}"
    accept = "application/vnd.nrk.psapi+json; version=9; player=tv-web; device=browser"
    for attempt in range(len(STREAM_RESOLVE_RETRY_DELAYS_SECONDS) + 1):
        payload = fetch_json(endpoint, accept=accept)
        if not isinstance(payload, dict) or payload.get("id") != channel.channel_id:
            raise SourceError(
                f"NRK playback response does not match channel {channel.channel_id}"
            )
        if payload.get("playability") == "playable":
            break

        availability = payload.get("availability")
        information = (
            availability.get("information", "")
            if isinstance(availability, dict)
            else ""
        )
        if attempt == len(STREAM_RESOLVE_RETRY_DELAYS_SECONDS):
            raise SourceError(
                f"NRK channel remains not playable after {attempt + 1} checks: "
                f"{channel.channel_id} (playability={payload.get('playability')!r}, "
                f"information={information!r})"
            )
        delay = STREAM_RESOLVE_RETRY_DELAYS_SECONDS[attempt]
        LOGGER.warning(
            "NRK has not marked %s playable yet; retrying in %s seconds",
            channel.channel_id,
            delay,
        )
        time_module.sleep(delay)

    availability = payload.get("availability")
    if (
        not isinstance(availability, dict)
        or availability.get("externalEmbeddingAllowed") is not True
    ):
        raise SourceError(f"NRK does not mark external embedding as allowed: {channel.channel_id}")
    live = availability.get("live")
    if not isinstance(live, dict) or live.get("type") != "channel":
        raise SourceError(f"NRK playback response is not a live channel: {channel.channel_id}")
    playable = payload.get("playable")
    assets = playable.get("assets") if isinstance(playable, dict) else None
    if not isinstance(assets, list):
        raise SourceError(f"NRK playback response contains no assets: {channel.channel_id}")
    asset = next(
        (
            item
            for item in assets
            if isinstance(item, dict)
            and item.get("format") == "HLS"
            and item.get("mimeType") == "application/vnd.apple.mpegurl"
        ),
        None,
    )
    if asset is None:
        raise SourceError(f"NRK has no public HLS asset for channel {channel.channel_id}")
    stream_url = asset.get("url")
    parsed = urllib.parse.urlparse(stream_url if isinstance(stream_url, str) else "")
    if parsed.scheme != "https" or not parsed.netloc or not parsed.path.lower().endswith(".m3u8"):
        raise SourceError(f"NRK returned an invalid HLS URL: {channel.channel_id}")
    geo_restricted = availability.get("isGeoBlocked")
    if geo_restricted is not None and not isinstance(geo_restricted, bool):
        raise SourceError(
            f"NRK returned an invalid geographic restriction flag: {channel.channel_id}"
        )
    return Channel(
        **{
            **asdict(channel),
            "stream_url": stream_url,
            "geo_restricted": geo_restricted,
        }
    )


def _parse_nrk_datetime(value: Any, *, channel_id: str) -> datetime:
    if not isinstance(value, str):
        raise SourceError(f"NRK schedule timestamp is missing for {channel_id}")
    value = value.removeprefix("[Date]")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SourceError(f"NRK schedule timestamp is invalid for {channel_id}: {value}") from exc
    if parsed.tzinfo is None:
        raise SourceError(f"NRK schedule timestamp has no timezone for {channel_id}: {value}")
    return parsed


def parse_epg_payload(payload: Any, expected_ids: set[str]) -> tuple[list[Program], set[str]]:
    if not isinstance(payload, list):
        raise SourceError("NRK EPG response is not a list")
    returned: set[str] = set()
    available: set[str] = set()
    programs: list[Program] = []
    for channel in payload:
        if not isinstance(channel, dict):
            raise SourceError("NRK EPG response contains an invalid channel entry")
        channel_id = channel.get("channelId")
        if not isinstance(channel_id, str) or channel_id not in expected_ids:
            raise SourceError(f"NRK EPG returned an unexpected channel id: {channel_id!r}")
        if channel_id in returned:
            raise SourceError(f"NRK EPG returned duplicate channel data: {channel_id}")
        returned.add(channel_id)
        has_public_epg = channel.get("hasPublicEpg")
        if not isinstance(has_public_epg, bool):
            raise SourceError(f"NRK EPG availability flag is invalid: {channel_id}")
        if has_public_epg:
            available.add(channel_id)
        groups = channel.get("transmissionGroups", [])
        if not isinstance(groups, list):
            raise SourceError(f"NRK EPG transmission groups are invalid: {channel_id}")
        for group in groups:
            entries = group.get("entries") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                raise SourceError(f"NRK EPG entries are invalid: {channel_id}")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise SourceError(f"NRK EPG program entry is invalid: {channel_id}")
                title = entry.get("title")
                if (
                    entry.get("itemType")
                    in {"no-transmission", "unspecified-content"}
                    or title == "Ingen sending"
                ):
                    continue
                if not isinstance(title, str) or not title.strip():
                    raise SourceError(f"NRK EPG program title is missing: {channel_id}")
                start_data, stop_data = entry.get("start"), entry.get("end")
                if not isinstance(start_data, dict) or not isinstance(stop_data, dict):
                    raise SourceError(f"NRK EPG program times are missing: {channel_id}")
                start = _parse_nrk_datetime(start_data.get("planned"), channel_id=channel_id)
                stop = _parse_nrk_datetime(stop_data.get("planned"), channel_id=channel_id)
                if stop <= start:
                    # NRK occasionally includes zero-length placeholders; they are not programmes.
                    continue
                description = entry.get("description", "")
                if not isinstance(description, str):
                    description = ""
                programs.append(
                    Program(
                        channel_id=channel_id,
                        title=title.strip(),
                        start=start,
                        stop=stop,
                        description=description.strip(),
                    )
                )
    if returned - expected_ids:
        raise SourceError("NRK EPG response contains unknown channels")
    return programs, available


def epg_url(channel_ids: list[str], day: date) -> str:
    joined_ids = urllib.parse.quote(",".join(channel_ids), safe=",_")
    return f"{PSAPI_ORIGIN}/tv/epg/{joined_ids}?date={day.isoformat()}"


def filter_schedule_window(
    programs: list[Program], *, today: date, schedule_days: int
) -> list[Program]:
    window_start = datetime.combine(today, time.min, tzinfo=OSLO)
    window_stop = datetime.combine(
        today + timedelta(days=schedule_days), time.min, tzinfo=OSLO
    )
    return [
        program
        for program in programs
        if window_start <= program.start.astimezone(OSLO) < window_stop
    ]


def fetch_programs(
    channels: list[Channel], schedule_days: int
) -> tuple[list[Program], dict[str, Any]]:
    if not 1 <= schedule_days <= 14:
        raise ValueError("schedule_days must be between 1 and 14")
    channel_ids = [channel.channel_id for channel in channels]
    expected_ids = set(channel_ids)
    today = datetime.now(OSLO).date()
    programs_by_key: dict[tuple[str, datetime, datetime, str], Program] = {}
    available_dates: dict[str, list[str]] = {channel_id: [] for channel_id in channel_ids}
    requested_dates: list[str] = []
    returned_all = True

    for offset in range(schedule_days):
        current_day = today + timedelta(days=offset)
        requested_dates.append(current_day.isoformat())
        payload = fetch_json(epg_url(channel_ids, current_day))
        programs, available = parse_epg_payload(payload, expected_ids)
        returned_ids = {
            item.get("channelId") for item in payload if isinstance(item, dict)
        }
        returned_all = returned_all and returned_ids == expected_ids
        for channel_id in available:
            available_dates[channel_id].append(current_day.isoformat())
        for program in programs:
            key = (program.channel_id, program.start, program.stop, program.title)
            programs_by_key[key] = program

    programs_out = sorted(
        programs_by_key.values(),
        key=lambda program: (program.start, program.channel_id, program.stop, program.title),
    )
    programs_out = filter_schedule_window(
        programs_out, today=today, schedule_days=schedule_days
    )
    if not programs_out:
        raise SourceError("NRK EPG returned no scheduled programmes in the requested window")
    report = {
        "requested_dates": requested_dates,
        "channels_with_public_epg": sorted(
            channel_id for channel_id, dates in available_dates.items() if dates
        ),
        "missing_channel_dates": {
            channel_id: [day for day in requested_dates if day not in dates]
            for channel_id, dates in available_dates.items()
            if len(dates) != len(requested_dates)
        },
        "all_channels_returned_each_day": returned_all,
    }
    return programs_out, report


def _xmltv_time(value: datetime) -> str:
    return value.strftime("%Y%m%d%H%M%S %z")


def serialize_m3u(channels: list[Channel]) -> str:
    lines = [f'#EXTM3U url-tvg="{XMLTV_URL}" x-tvg-url="{XMLTV_URL}"']
    for channel in channels:
        fields = {
            "tvg-id": channel.channel_id,
            "tvg-name": channel.name,
            "tvg-logo": channel.logo_url,
            "source-url": channel.source_url,
            "group-title": "NRK",
        }
        attrs = " ".join(
            f'{key}="{value.replace(chr(34), "&quot;")}"' for key, value in fields.items()
        )
        lines.append(f"#EXTINF:-1 {attrs},{channel.name}")
        lines.append(channel.stream_url)
    return "\n".join(lines) + "\n"


def serialize_xmltv(channels: list[Channel], programs: list[Program]) -> bytes:
    root = ET.Element(
        "tv",
        {
            "source-info-url": GUIDE_URL,
            "source-info-name": "NRK TV Guide",
            "generator-info-name": "NRK Jellyfin TV Tuner",
            "generator-info-url": REPOSITORY_URL,
        },
    )
    for channel in channels:
        element = ET.SubElement(
            root,
            "channel",
            {"id": channel.channel_id, "url": channel.source_url},
        )
        ET.SubElement(element, "display-name", {"lang": "no"}).text = channel.name
        ET.SubElement(element, "icon", {"src": channel.logo_url})
    for program in programs:
        element = ET.SubElement(
            root,
            "programme",
            {
                "channel": program.channel_id,
                "start": _xmltv_time(program.start),
                "stop": _xmltv_time(program.stop),
            },
        )
        ET.SubElement(element, "title", {"lang": "no"}).text = program.title
        if program.description:
            ET.SubElement(element, "desc", {"lang": "no"}).text = program.description
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def validate_outputs(
    channels: list[Channel], programs: list[Program], m3u: str, xmltv: bytes
) -> None:
    if len(channels) < len(EXPECTED_PUBLIC_CHANNEL_IDS):
        raise SourceError("Refusing to publish a playlist with too few channels")
    ids = [channel.channel_id for channel in channels]
    if len(set(ids)) != len(ids):
        raise SourceError("Refusing to publish duplicate channel IDs")
    if not EXPECTED_PUBLIC_CHANNEL_IDS.issubset(ids):
        raise SourceError("Refusing to publish without every known public NRK channel")
    for channel in channels:
        if not channel.stream_url.startswith("https://") or not channel.logo_url.startswith("https://"):
            raise SourceError(f"Refusing to publish an invalid URL for {channel.channel_id}")
    lines = m3u.splitlines()
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise SourceError("Generated M3U is missing its #EXTM3U header")
    expected_by_id = {channel.channel_id: channel for channel in channels}
    playlist_ids: list[str] = []
    pending_id: str | None = None
    for line in lines[1:]:
        if line.startswith("#EXTINF:"):
            if pending_id is not None:
                raise SourceError("Generated M3U has a channel with no stream URL")
            match = re.search(r'\btvg-id="([a-z0-9_]+)"', line)
            if match is None or match.group(1) not in expected_by_id:
                raise SourceError("Generated M3U has a missing or unknown tvg-id")
            pending_id = match.group(1)
            playlist_ids.append(pending_id)
            continue
        if not line or line.startswith("#"):
            continue
        if pending_id is None:
            raise SourceError("Generated M3U has a stream URL without channel metadata")
        if line != expected_by_id[pending_id].stream_url:
            raise SourceError(f"Generated M3U stream URL does not match {pending_id}")
        pending_id = None
    if pending_id is not None:
        raise SourceError("Generated M3U has a channel with no stream URL")
    if playlist_ids != ids:
        raise SourceError("Generated M3U channel IDs do not match the source channel order")
    if not programs:
        raise SourceError("Refusing to publish XMLTV without official programme data")
    try:
        root = ET.fromstring(xmltv)
    except ET.ParseError as exc:
        raise SourceError("Generated XMLTV is not well-formed XML") from exc
    if root.tag != "tv":
        raise SourceError("Generated XMLTV root element is not <tv>")
    xml_channel_ids = {node.attrib.get("id") for node in root.findall("channel")}
    if xml_channel_ids != set(ids):
        raise SourceError("Generated XMLTV channel IDs do not match the M3U")
    if len(root.findall("programme")) != len(programs):
        raise SourceError("Generated XMLTV programme count does not match the source EPG")
    for node in root.findall("programme"):
        if node.attrib.get("channel") not in xml_channel_ids:
            raise SourceError("Generated XMLTV programme references an unknown channel")
        try:
            start = datetime.strptime(node.attrib["start"], "%Y%m%d%H%M%S %z")
            stop = datetime.strptime(node.attrib["stop"], "%Y%m%d%H%M%S %z")
        except (KeyError, ValueError) as exc:
            raise SourceError("Generated XMLTV contains an invalid programme time") from exc
        if stop <= start:
            raise SourceError("Generated XMLTV contains a non-positive programme duration")


def _replace_output_directory(output_dir: Path, files: dict[str, bytes]) -> None:
    output_dir = output_dir.absolute()
    if output_dir == output_dir.parent or output_dir.name in {"", ".", ".."}:
        raise ValueError("Refusing to replace an unsafe output directory")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}-new-", dir=output_dir.parent))
    backup_dir = output_dir.parent / f".{output_dir.name}-old-{uuid.uuid4().hex}"
    moved_old = False
    try:
        for filename, content in files.items():
            (temp_dir / filename).write_bytes(content)
        if output_dir.exists():
            if output_dir.is_symlink() or not output_dir.is_dir():
                raise ValueError(f"Output path is not a normal directory: {output_dir}")
            existing = list(output_dir.iterdir())
            if any(
                item.is_dir() or item.name not in {"nrk.m3u", "guide.xml"}
                for item in existing
            ):
                raise ValueError(
                    "Output directory contains unrelated files; refusing to replace it: "
                    f"{output_dir}"
                )
            output_dir.rename(backup_dir)
            moved_old = True
        try:
            temp_dir.rename(output_dir)
        except OSError:
            if moved_old:
                backup_dir.rename(output_dir)
                moved_old = False
            raise
        if moved_old:
            shutil.rmtree(backup_dir)
            moved_old = False
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)
        if moved_old and backup_dir.exists() and not output_dir.exists():
            backup_dir.rename(output_dir)


def _write_diagnostics(path: Path | None, report: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def run_generation(
    *, output_dir: Path, diagnostics_path: Path | None, schedule_days: int
) -> dict[str, Any]:
    page = fetch_text(DIRECT_URL)
    channels = discover_channels(page)
    channels = [resolve_stream(channel) for channel in channels]
    programs, epg_report = fetch_programs(channels, schedule_days)
    m3u = serialize_m3u(channels)
    xmltv = serialize_xmltv(channels, programs)
    validate_outputs(channels, programs, m3u, xmltv)

    _replace_output_directory(
        output_dir,
        {"nrk.m3u": m3u.encode("utf-8"), "guide.xml": xmltv},
    )
    report = {
        "status": "ok",
        "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sources": {"channels": DIRECT_URL, "streams": PSAPI_ORIGIN, "schedule": PSAPI_ORIGIN},
        "channel_count": len(channels),
        "channel_ids": [channel.channel_id for channel in channels],
        "geo_restricted_channels": sorted(
            channel.channel_id for channel in channels if channel.geo_restricted
        ),
        "program_count": len(programs),
        "schedule": epg_report,
        "published_files": [str(output_dir / "nrk.m3u"), str(output_dir / "guide.xml")],
    }
    _write_diagnostics(diagnostics_path, report)
    return report


def run_smoke_check(*, diagnostics_path: Path | None) -> dict[str, Any]:
    page = fetch_text(DIRECT_URL)
    channels = discover_channels(page)
    sample = resolve_stream(channels[0])
    today = datetime.now(OSLO).date()
    payload = fetch_json(epg_url([sample.channel_id], today))
    programs, available = parse_epg_payload(payload, {sample.channel_id})
    if not available:
        raise SourceError("NRK EPG smoke check found no public schedule for the sample channel")
    if not programs:
        raise SourceError("NRK EPG smoke check returned no programme for the sample channel")
    report = {
        "status": "ok",
        "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "channel_count_discovered": len(channels),
        "sample_channel_id": sample.channel_id,
        "sample_stream_host": urllib.parse.urlparse(sample.stream_url).hostname,
        "sample_program_count": len(programs),
    }
    _write_diagnostics(diagnostics_path, report)
    return report


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--diagnostics", type=Path, default=Path("run-diagnostics.json"))
    parser.add_argument("--schedule-days", type=int, default=DEFAULT_SCHEDULE_DAYS)
    parser.add_argument(
        "--smoke-check",
        action="store_true",
        help="check public sources without publishing",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = _arguments(argv)
    diagnostics_path = args.diagnostics
    try:
        if args.smoke_check:
            report = run_smoke_check(diagnostics_path=diagnostics_path)
        else:
            report = run_generation(
                output_dir=args.output_dir,
                diagnostics_path=diagnostics_path,
                schedule_days=args.schedule_days,
            )
    except Exception as exc:  # produce a diagnostic artifact and preserve last good outputs
        LOGGER.error("Generation failed safely: %s", exc)
        _write_diagnostics(
            diagnostics_path,
            {
                "status": "error",
                "completed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        return 1
    LOGGER.info(
        "Completed %s; channels=%s programs=%s",
        "smoke check" if args.smoke_check else "generation",
        report.get("channel_count", report.get("channel_count_discovered")),
        report.get("program_count", report.get("sample_program_count")),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
