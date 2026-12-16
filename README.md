# worldepg

Automated worldwide XMLTV aggregation from the numbered, curated EPG feeds published by [ferteque/Curated-M3U-Repository](https://github.com/ferteque/Curated-M3U-Repository), with a seven-day target window.

## Outputs

The daily workflow builds these outputs and publishes them as downloadable assets on the repository's rolling **Latest EPG feeds** release. Country files are generated in `countries/` during the build, then uploaded to the release using their short filename (for example, `gb.xml`):

- `guide.epg` — worldwide XMLTV guide (XML content, `.epg` extension)
- `guide.xml` — worldwide XMLTV guide
- `guide.xml.gz` — compressed worldwide XMLTV guide
- `countries/<ISO-3166-1-alpha-2>.xml` — country feeds when reliable channel country metadata is available
- `status.json` — build summary, per-feed status, counts and failures

Generated feeds and `status.json` are not committed to Git. They are published as assets on the rolling release because GitHub rejects ordinary repository files over 100 MB. Release assets support files up to 2 GB each. The workflow validates every output and the country coverage report before publishing. New assets are uploaded before obsolete country assets are pruned, so a failed upload does not deliberately wipe the existing feed set. The uncompressed worldwide guide is very large; most clients should use `guide.xml.gz` when supported.

## Feed downloads

Stable public download links (the files are replaced by the daily workflow):

- Worldwide XMLTV: https://github.com/AT78/worldepg/releases/download/latest/guide.xml
- Worldwide compressed XMLTV: https://github.com/AT78/worldepg/releases/download/latest/guide.xml.gz
- Worldwide EPG alias: https://github.com/AT78/worldepg/releases/download/latest/guide.epg
- Build status: https://github.com/AT78/worldepg/releases/download/latest/status.json
- Country feeds: https://github.com/AT78/worldepg/releases/download/latest/gb.xml (replace `gb` with the desired two-letter country code).

Country assets are at the release root, not under a `countries/` URL path. For example, the UK feed is `https://github.com/AT78/worldepg/releases/download/latest/gb.xml`.

## Upstream source

The build discovers every file matching `epg<number>.xml.gz` in [ferteque/Curated-M3U-Repository](https://github.com/ferteque/Curated-M3U-Repository) and downloads them from the repository's raw GitHub URLs. For example:

- [epg6.xml.gz](https://raw.githubusercontent.com/ferteque/Curated-M3U-Repository/main/epg6.xml.gz)

The number in `epgN` is an EPGenius list identifier. It is not a country code; for example, `epg6` corresponds to list 6 (Ganjarelease) in [EPGenius](https://epgenius.org/). The builder preserves the numeric list identifier in `status.json` and never uses it as country attribution.

Each primary feed is downloaded and checked independently. A broken or unavailable feed does not prevent other valid feeds from being merged. Channels and programmes are deduplicated across feeds. Programme entries are filtered to the current seven-day target window; actual coverage depends on upstream listings and may be shorter for some channels. Channel IDs ending in the non-ISO suffix `.uk` are attributed to ISO country code `GB`, so UK channels are included in `gb.xml`.

## Supplemental short-range feeds

The builder checks the epg.lat country feeds for **Cyprus (CY)** and **Greece (GR)**, plus selected epgshare01 feeds for **Turkey (TR1 and TR3), Poland (PL1), Germany (DE1), New Zealand (NZ1) and India (IN4)**. These are short-range gap-fillers, not seven-day providers. They were selected after real downloads, XML validation, schedule-depth checks and production comparisons.

Supplemental programmes are accepted only when the channel ID already exists in the primary merged feed, the primary channel's country attribution matches the configured country, and at least one normalised display name matches. The builder does not import supplemental channel records, guess channel mappings, or extend schedules. Invalid timestamps, name mismatches, wrong-country records and duplicates are skipped and reported.

## Reviewed EPGTalk supplements

The production candidate adds only the reviewed exact-ID mappings from EPGTalk's US full, US local, UK full and Latino full feeds. Every mapping is rechecked during each build against the source ID, existing production ID, country and exact normalised display name. No fuzzy or name-only mapping is permitted. The reviewed allowlist contains 72 approved pairs; 12 ambiguous regional/market candidates remain explicitly rejected. Lite feeds are excluded as redundant, and the combined FreeTV feed is held because it cannot be safely partitioned by country.

The Sports guide remains a separate XMLTV sidecar and is not merged into country or worldwide production feeds. Its synthetic M3U fixture tests the exact `tvg-id` join mechanism only; a real playlist compatibility test is still required before sports integration.

EPGTalk source terms and third-party feed terms apply. Written permission must be obtained before any paid, ad-supported or otherwise commercial redistribution where required by those terms.

The builder also removes synthetic `TimeShift NN` placeholder programmes from channel `newvision.uk`. These were traced to primary feeds epg6, epg20, epg49 and epg51. The validator rejects any such placeholder if one reappears in a generated output.

The `status.json` report includes `supplemental_sources`, `supplemental_programmes_added`, `epgtalk_sources`, `source_health`, `timeshift_placeholder_programmes_skipped` and `country_coverage`. For each country, `programme_starts_by_day` reports valid programme starts for days 0–6, while `channels_with_programmes_by_day` reports how many channels have listings on each day. `per_channel_seven_day_coverage` records each channel's covered day offsets and 7/7, 4–6/7, 1–3/7 or 0/7 category; `channel_coverage_summary` totals those categories. Source-health totals report successful and failed primary, supplemental and EPGTalk feeds. This makes short coverage visible rather than implying that every country or channel has seven days of data.

## Updates

GitHub Actions runs daily at 03:17 UTC and can also be started manually from the Actions tab. Generated feeds and the country-by-country coverage report are validated before publication. All generated outputs, including `status.json`, are published as release assets; generated feed files are not committed to the repository.

## Attribution and limitations

This project aggregates XMLTV programme metadata from the upstream repository. Availability, accuracy, schedule depth, and permitted reuse are determined by the upstream feed maintainers and source providers. A seven-day window is a target, not a guarantee that every channel has seven days of listings.
