# Jellyfin NRK TV tuner

Automatically generated M3U and XMLTV files for NRK live channels linked from NRK’s public Direkte TV page. The generator takes channel IDs, names and logos from that page, asks NRK’s own playback API for each current HLS URL, and reads schedules from the same first-party EPG endpoint used by NRK’s public TV guide.

## Playlist and guide

The daily workflow refreshes and commits these files on `main`:

- **M3U playlist:** <https://raw.githubusercontent.com/davralin/jellyfin-nrk-tv-tuner/main/dist/nrk.m3u>
- **XMLTV guide:** <https://raw.githubusercontent.com/davralin/jellyfin-nrk-tv-tuner/main/dist/guide.xml>

The M3U references the XMLTV URL and both files use the same stable NRK channel IDs. XMLTV programme times use NRK’s planned start and end times (including the Europe/Oslo UTC offset); the guide is requested for today and the next six days. Channel elements remain present even when the public guide has no schedule for that channel or date.

## Jellyfin setup

1. In Jellyfin, open **Dashboard → Live TV → Tuner Devices → Add** and choose **M3U Tuner**.
2. Set the M3U URL to the playlist above and save.
3. Add a TV guide provider of type **XMLTV** and use the guide URL above.
4. Map each NRK channel to the guide channel with the identical ID (for example, `nrk1`).
5. Refresh the guide and tune a channel. NRK controls stream availability and any geographic or other playback restrictions.

The playlist contains the channels currently linked as playable on NRK’s public Direkte page: NRK1, NRK2, NRK3, NRK TV 8, NRK Super and NRK Tegnspråk. Unlinked generic `NRK TV` slots are not included. This inventory can change if NRK changes its public page.

## Source selection and limitations

The selected source surfaces were inspected on 2026-12-15:

- **Live inventory, channel identity, logo and source page:** [NRK Direkte](https://tv.nrk.no/direkte) and its server-rendered channel data. Only channels with a playable link on the public page are included; their NRK IDs are retained as the playlist/XMLTV IDs.
- **Live HLS URLs:** `https://psapi.nrk.no/playback/manifest/channel/{channel-id}`, a first-party endpoint used by NRK’s player. The generator requires NRK to mark the channel playable and allow external embedding, and then copies NRK’s HTTPS HLS asset URL verbatim into the M3U. NRK’s response can mark an HLS asset as encrypted; this project does not inspect or rewrite the media playlist, retrieve keys or segments, proxy content, or circumvent NRK access controls. NRK remains responsible for enforcing its geographic, rights and playback restrictions; a URL in the playlist does not guarantee it will play in every location or client.
- **Schedules:** `https://psapi.nrk.no/tv/epg/{channel-ids}?date=YYYY-MM-DD`, the first-party EPG endpoint used by the public [NRK TV guide](https://tv.nrk.no/guide). The endpoint is not a versioned public integration contract and NRK may change it. Named schedule entries are included; “Ingen sending”, unspecified-content blocks and zero-length placeholders are omitted.

NRK may rotate stream URLs, change channel availability, or alter page/API schemas. A channel NRK temporarily marks unplayable is checked again twice with a short delay; if it remains unavailable, generation fails rather than publishing a partial playlist. The generator checks its source assumptions, requires all six currently linked channels, validates the output and preserves the previous `dist/` directory if a run fails. Check the failed GitHub Actions run and its `nrk-generation-diagnostics` artifact for details. Some NRK streams are marked as geographically restricted by NRK; access depends on NRK’s current rules and the client. This project does not authenticate as a user or bypass any restrictions.

The generated playlist and guide are metadata files that point to NRK-hosted material. This project is not affiliated with NRK and does not provide or host TV content.

## Updates and automation

`.github/workflows/generate.yml` runs daily at 03:23 UTC (04:23 or 05:23 in Norway depending on daylight saving time) and can also be started with **Actions → Generate NRK playlist and guide → Run workflow**. On a successful validated generation it commits changed files to `main`; a failed run leaves the previous generated files untouched. GitHub Actions logs and a diagnostics artifact are retained for 14 days.

`.github/workflows/smoke.yml` runs weekly and checks that the public channel page, one NRK stream metadata response and one EPG response remain readable. It does not publish files. Automated tests run for pushes and pull requests.

The repository includes a Renovate configuration for dependency and GitHub Actions updates. Major, minor and patch update PRs are configured to automerge after status checks pass. To receive Renovate pull requests and automerges, install/enable the Renovate GitHub App for this repository; Renovate is a hosted service and cannot be activated by repository files alone.

## Run locally

Requires Python 3.11 or newer; generation and tests use only the Python standard library.

```sh
python3 nrk_tuner.py --output-dir dist --diagnostics run-diagnostics.json
python3 -m unittest -v
```

Run the non-publishing smoke check with:

```sh
python3 nrk_tuner.py --smoke-check --diagnostics smoke-diagnostics.json
```

To request a different guide horizon (one to fourteen days):

```sh
python3 nrk_tuner.py --schedule-days 3
```

The generator replaces the output directory only after it has fetched the sources and validated both files. Keep the diagnostic JSON private if you add local information to it; the default report contains source status, channel IDs, counts and any error, not credentials.

## Troubleshooting

- **A scheduled run fails:** open the failed workflow, read its error and download `nrk-generation-diagnostics`. The existing published playlist and guide remain available.
- **A source schema changed:** compare NRK’s current [Direkte page](https://tv.nrk.no/direkte), [TV guide](https://tv.nrk.no/guide) and this project’s parser. Update the parser and fixtures, then run the tests before publishing again.
- **A channel appears unavailable in Jellyfin:** first try the canonical [NRK channel page](https://tv.nrk.no/direkte). NRK can enforce territory, rights and client restrictions on its own returned URL; this project does not work around them.
- **The guide is stale or has gaps:** the XMLTV file covers the requested seven-day window only to the extent NRK’s EPG publishes entries. Run the local generator or wait for the next successful daily refresh, then refresh the XMLTV guide in Jellyfin.
- **A new channel is added or one is removed:** the generator checks the six current public channel links and stops if any disappear, so a source change cannot silently create an incomplete playlist. Review NRK’s public page and update the expected-channel guard and tests when the public lineup changes.

## Attribution and license

This code and documentation were prepared with the repository owner and co-attributed to **OpenAI GPT-6 Luna (`azure/gpt-6-luna`) via OpenCode**. The repository owner reviewed and controls the final changes. The project is licensed under GPL-3.0; see [LICENSE](LICENSE).
