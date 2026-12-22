import asyncio
import re
import sys
from collections.abc import KeysView
from dataclasses import dataclass
from functools import partial
from itertools import chain
from urllib.parse import urljoin, quote, urlsplit

from utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "STREAMIX"

CACHE_FILE = Cache(TAG, exp=14_400)

BASE_URL = "https://streamix.pk"

REFERER = "https://streamix.pk/"
ORIGIN = "https://streamix.pk"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 9; G011A Build/PI) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/68.0.3440.70 Mobile Safari/537.36"
)

API_URL = urljoin(BASE_URL, "api/feed")

MATCHES_URL = urljoin(BASE_URL, "api/matches/")

SPORT_CATEGORIES = [
    "american-football",
    "basketball",
    "cricket",
    "fight",
    "football",
    "golf",
    "hockey",
    "motor-sports",
    "other",
    "rugby",
    "tennis",
]

M3U8_PATTERN = re.compile(r"^https?:\/\/.+\.m3u8(\?.*)?$", re.I)


@dataclass(kw_only=True, slots=True)
class StreamixEvent(Event):
    logo: str | None = None
    event_id: str | None = None


def _extract_m3u8_urls(data: object) -> list[str]:
    """
    Recursively walk arbitrary JSON data and collect every string value that
    looks like an .m3u8 URL (or is stored under a 'playUrl' key).
    """
    found: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("playUrl", "play_url", "url") and isinstance(value, str):
                    if M3U8_PATTERN.search(value):
                        found.append(value)
                else:
                    _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            if M3U8_PATTERN.search(node):
                found.append(node)

    _walk(data)

    # De-duplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for u in found:
        if u not in seen:
            seen.add(u)
            unique.append(u)

    return unique


async def get_match_streams(match_url: str, url_num: int) -> list[str]:
    """
    Request the matches endpoint for a given event id and return every
    m3u8 stream found in the plain-text JSON.
    """
    if not (
        resp := await network.request(
            match_url,
            url_num,
            headers={
                "Referer": REFERER,
                "Origin": ORIGIN,
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
            },
            log=log,
        )
    ):
        log.warning(f"URL {url_num}) Failed to load matches endpoint")
        return []

    try:
        data = resp.json()
    except Exception:
        log.warning(f"URL {url_num}) Invalid JSON from matches endpoint")
        return []

    streams = _extract_m3u8_urls(data)

    if streams:
        log.info(f"URL {url_num}) Captured {len(streams)} M3U8 stream(s)")
    else:
        log.warning(f"URL {url_num}) No M3U8 stream found")

    return streams


async def get_events(cached_keys: KeysView[str]) -> list[StreamixEvent]:
    now = Time.rn()

    events: list[StreamixEvent] = []

    if not (
        resp := await network.request(
            API_URL,
            headers={
                "Referer": REFERER,
                "Origin": ORIGIN,
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
            },
            log=log,
        )
    ):
        return events

    try:
        api_data = resp.json()
    except Exception:
        log.warning("Invalid JSON from feed endpoint")
        return events

    # The feed may be a list, or a dict containing a list under common keys.
    items: list[dict] = []
    if isinstance(api_data, list):
        items = [i for i in api_data if isinstance(i, dict)]
    elif isinstance(api_data, dict):
        for key in ("events", "streams", "items", "data", "matches"):
            value = api_data.get(key)
            if isinstance(value, list):
                items = [i for i in value if isinstance(i, dict)]
                break

    for item in items:
        event_id = item.get("id")
        title = item.get("title")
        category = item.get("category") or "other"
        poster = item.get("poster")
        watch_url = item.get("watchUrl")

        if not event_id or not title:
            continue

        if category not in SPORT_CATEGORIES:
            # still accept unknown categories, but keep tag clean
            category = category or "other"

        key = f"[{category}] {title} ({TAG})"

        if key in cached_keys:
            continue

        match_url = urljoin(MATCHES_URL, quote(str(event_id)))

        events.append(
            StreamixEvent(
                sport=category,
                name=title,
                logo=poster,
                link=match_url,
                timestamp=now.timestamp(),
                event_ts=now.timestamp(),
                event_id=str(event_id),
            )
        )

    return events


def build_vlc_output(events: dict[str, dict[str, str | float]]) -> str:
    lines = ["#EXTM3U"]

    for idx, (name, data) in enumerate(events.items(), start=1):
        logo = data.get("logo") or ""
        tvg_id = data.get("tvg-id") or "Live.Event.us"
        source = data["source"]
        refer = data.get("refer") or REFERER

        lines.append(
            f'#EXTINF:-1 tvg-chno="{idx}" tvg-id="{tvg_id}" '
            f'tvg-name="{name}" tvg-logo="{logo}" '
            f'group-title="Live Events",{name}'
        )
        lines.append(f"#EXTVLCOPT:http-referrer={refer}")
        lines.append(f"#EXTVLCOPT:http-origin={ORIGIN}")
        lines.append(f"#EXTVLCOPT:http-user-agent={USER_AGENT}")
        lines.append(source)

    return "\n".join(lines) + "\n"


def build_tivimate_output(events: dict[str, dict[str, str | float]]) -> str:
    lines = ["#EXTM3U"]

    encoded_ua = quote(USER_AGENT, safe="")

    for idx, (name, data) in enumerate(events.items(), start=1):
        logo = data.get("logo") or ""
        tvg_id = data.get("tvg-id") or "Live.Event.us"
        source = data["source"]
        refer = data.get("refer") or REFERER

        headers = (
            f"|referer={refer}"
            f"|origin={ORIGIN}"
            f"|user-agent={encoded_ua}"
        )

        lines.append(
            f'#EXTINF:-1 tvg-chno="{idx}" tvg-id="{tvg_id}" '
            f'tvg-name="{name}" tvg-logo="{logo}" '
            f'group-title="Live Events",{name}'
        )
        lines.append(f"{source}{headers}")

    return "\n".join(lines) + "\n"


def write_output_files(events: dict[str, dict[str, str | float]]) -> None:
    with open("streamix_vlc.m3u8", "w", encoding="utf-8") as f:
        f.write(build_vlc_output(events))

    with open("streamix_tivimate.m3u8", "w", encoding="utf-8") as f:
        f.write(build_tivimate_output(events))

    log.info("Wrote streamix_vlc.m3u8 and streamix_tivimate.m3u8")


async def scrape() -> None:
    cached_sources = CACHE_FILE.load()

    valid_count = cached_count = len(
        valid_sources := {k: v for k, v in cached_sources.items() if v["source"]}
    )

    urls.update(valid_sources)

    log.info(f"Loaded {valid_count} event(s) from cache")

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events(cached_sources.keys()):
        log.info(f"Processing {len(events)} new event(s)")

        for i, ev in enumerate(events, start=1):
            handler = partial(
                get_match_streams,
                match_url=ev.link,
                url_num=i,
            )

            streams = await network.safe_process(
                handler,
                url_num=i,
                semaphore=network.HTTP_S,
                log=log,
            )

            if not streams:
                continue

            tvg_id, logo_lookup = leagues.get_tvg_info(ev.sport, ev.name)

            for idx, stream in enumerate(streams, start=1):
                suffix = f" | Stream {idx}" if len(streams) > 1 else ""
                event_name = f"{ev.name}{suffix}"
                key = f"[{ev.sport}] {event_name} ({TAG})"

                entry = {
                    "source": stream,
                    "logo": ev.logo or logo_lookup,
                    "refer": REFERER,
                    "timestamp": ev.timestamp,
                    "tvg-id": tvg_id or "Live.Event.us",
                }

                cached_sources[key] = entry
                valid_count += 1
                urls[key] = entry

        log.info(f"Collected and cached {valid_count - cached_count} new event(s)")

    else:
        log.info("No new events found")

    CACHE_FILE.write(cached_sources)

    write_output_files(urls)


def main() -> None:
    try:
        asyncio.run(scrape())
    except KeyboardInterrupt:
        log.info("Interrupted by user")
    except Exception as e:
        log.exception(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
