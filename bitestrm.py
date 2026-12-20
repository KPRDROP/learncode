from collections import defaultdict
from collections.abc import KeysView
from typing import Any
from urllib.parse import urljoin, quote
import asyncio
import re
import json

from utils import Cache, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "BITESTRM"

REFERER = "https://sportsbite.org/"
ORIGIN = "https://sportsbite.org"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 9; G011A Build/PI) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/68.0.3440.70 Mobile Safari/537.36"
)

CACHE_FILE = Cache(TAG, exp=10_800)

API_FILE = Cache(f"{TAG}-api", exp=28_800)

BASE_URL = "https://sportsbite.org"

VLC_FILE = "bitestrm_vlc.m3u8"
TIVIMATE_FILE = "bitestrm_tivimate.m3u8"


# --- Regex patterns ---

# Any /k/<token> occurrence anywhere in the HTML (href, script, JSON, etc.)
TOKEN_ANY_RE = re.compile(r'/k/([A-Za-z0-9_\-]+)')

# Primary: /v/<token> (the real playable variant — no .m3u8 extension required)
VARIANT_PATH_RE = re.compile(r'/v/([A-Za-z0-9_\-]+)')

# Fallback: relative .m3u8, excluding the decoy _ds/all-streams
FALLBACK_M3U8_RE = re.compile(
    r'(["\'])(/[A-Za-z0-9_\-/]+\.m3u8(?:\?[^\s"\']*)?)\1'
)

# JSON-ish fields that could carry a token directly
TOKEN_FIELD_RE = re.compile(
    r'"(?:token|stream_?token|streamToken|k|key|stream_?key|streamKey)"'
    r'\s*:\s*"([A-Za-z0-9_\-]{16,})"'
)

# Blocked decoy paths
BLOCKED_PATH_FRAGMENTS = ("_ds/all-streams", "/all-streams.m3u8")


def _is_blocked(url: str) -> bool:
    return any(frag in url for frag in BLOCKED_PATH_FRAGMENTS)


def process_stream(variant_path: str) -> str:
    """Turn a relative path like /v/abc123 into an absolute URL."""
    if variant_path.startswith("http"):
        return variant_path
    return urljoin(BASE_URL, variant_path.lstrip("/"))


def extract_playable_from_token(token_html: str) -> str | None:
    if not token_html:
        return None

    # 1) Primary — the m3u8 variant line: /v/<token>
    if m := VARIANT_PATH_RE.search(token_html):
        variant = f"/v/{m.group(1)}"
        if not _is_blocked(variant):
            return process_stream(variant)

    # 2) Fallback — relative .m3u8 (excluding the decoy)
    if m := FALLBACK_M3U8_RE.search(token_html):
        path = m.group(2)
        if not _is_blocked(path):
            return process_stream(path)

    return None


def find_token_in_watch_html(watch_html: str) -> str | None:
    if not watch_html:
        return None

    # 1) Any /k/<token> occurrence
    if m := TOKEN_ANY_RE.search(watch_html):
        return m.group(1)

    # 2) JSON token field
    if m := TOKEN_FIELD_RE.search(watch_html):
        return m.group(1)

    return None


async def resolve_event_stream(watch_url: str) -> str | None:
    if not (r := await network.request(watch_url, log=log)):
        return None

    watch_html = r.text or ""

    # Maybe the page already contains a /v/ variant directly
    if "v/" in watch_html:
        direct = extract_playable_from_token(watch_html)
        if direct and not _is_blocked(direct):
            return direct

    token = find_token_in_watch_html(watch_html)
    if not token:
        # Give a hint about what the page contains for debugging
        has_k = "/k/" in watch_html
        has_v = "/v/" in watch_html
        log.warning(
            f"No token found on {watch_url} "
            f"(has /k/: {has_k}, has /v/: {has_v}, "
            f"len={len(watch_html)})"
        )
        return None

    token_url = urljoin(BASE_URL, f"k/{token}")

    if not (tr := await network.request(token_url, log=log)):
        return None

    token_html = tr.text or ""

    playable = extract_playable_from_token(token_html)
    if not playable or _is_blocked(playable):
        log.warning(f"No /v/ variant found at {token_url}")
        return None

    return playable


async def refresh_api_cache(now: Time) -> dict[str, Any]:
    api_data: dict[str, Any] = {"timestamp": now.timestamp()}

    if r := await network.request(
        urljoin(BASE_URL, "api/forestgump/matches"),
        log=log,
    ):
        try:
            api_data = r.json()
        except Exception as e:
            log.error(f"API JSON parse error: {e}")
            return api_data

        api_data["timestamp"] = now.timestamp()

    return api_data


async def get_events(cached_keys: KeysView[str]) -> dict[str, dict[str, str | float]]:
    now = Time.rn()

    events: dict[str, dict[str, str | float]] = {}

    if not (api_data := API_FILE.load(per_entry=False)):
        log.info("Refreshing API cache")

        api_data = await refresh_api_cache(now)

        API_FILE.write(api_data)

    start_ts = now.delta(hours=-24).timestamp()
    end_ts = now.delta(hours=24).timestamp()

    counter: dict[str, int] = defaultdict(int)

    i = 1

    for game_event in api_data.get("days", [{}]):
        for game_info in game_event.get("events", [{}]):
            if not all(
                values := [
                    game_info.get(x)
                    for x in (
                        "title",
                        "category",
                        "kickoffMs",
                    )
                ]
            ):
                continue

            name, sport, event_ts = values

            event_ts = int(f"{event_ts}"[:-3])

            if not start_ts <= event_ts <= end_ts:
                continue

            tvg_id, logo = leagues.get_tvg_info(sport, name)

            slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
            watch_url = urljoin(BASE_URL, f"watch/{slug}")

            counter[name] += 1

            key = f"[{sport}] {name} {counter[name]} ({TAG})"

            if key in cached_keys:
                continue

            stream = await resolve_event_stream(watch_url)
            if not stream:
                continue

            log.info(f"Event {i}) Captured stream -> {stream}")

            events[key] = {
                "source": stream,
                "logo": logo,
                "refer": BASE_URL,
                "timestamp": event_ts,
                "tvg-id": tvg_id or "Live.Event.us",
            }

            i += 1

    return events


def _display_name(key: str) -> str:
    if key.startswith("[") and "] " in key:
        sport_part, rest = key[1:].split("] ", 1)
        return f"{rest.rsplit(' ', 1)[0]} | {sport_part} ({TAG})"
    return key


def write_vlc_file(events: dict[str, dict[str, str | float]]) -> None:
    try:
        with open(VLC_FILE, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")

            for chno, (key, info) in enumerate(events.items(), start=1):
                source = info.get("source", "")
                logo = info.get("logo", "")
                tvg_id = info.get("tvg-id", "Live.Event.us")

                display_name = _display_name(key)

                f.write(
                    f'#EXTINF:-1 tvg-chno="{chno}" tvg-id="{tvg_id}" '
                    f'tvg-name="{display_name}" tvg-logo="{logo}" '
                    f'group-title="Live Events",{display_name}\n'
                )
                f.write(f"#EXTVLCOPT:http-referrer={REFERER}\n")
                f.write(f"#EXTVLCOPT:http-origin={ORIGIN}\n")
                f.write(f"#EXTVLCOPT:http-user-agent={USER_AGENT}\n")
                f.write(f"{source}\n")

        log.info(f"Wrote {len(events)} entries to {VLC_FILE}")
    except OSError as e:
        log.error(f"Failed to write {VLC_FILE}: {e}")


def write_tivimate_file(events: dict[str, dict[str, str | float]]) -> None:
    try:
        encoded_ua = quote(USER_AGENT, safe="")
        encoded_ref = quote(REFERER, safe="")
        encoded_origin = quote(ORIGIN, safe="")

        with open(TIVIMATE_FILE, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")

            for chno, (key, info) in enumerate(events.items(), start=1):
                source = info.get("source", "")
                logo = info.get("logo", "")
                tvg_id = info.get("tvg-id", "Live.Event.us")

                display_name = _display_name(key)

                f.write(
                    f'#EXTINF:-1 tvg-chno="{chno}" tvg-id="{tvg_id}" '
                    f'tvg-name="{display_name}" tvg-logo="{logo}" '
                    f'group-title="Live Events",{display_name}\n'
                )
                f.write(
                    f"{source}"
                    f"|referer={encoded_ref}"
                    f"|origin={encoded_origin}"
                    f"|user-agent={encoded_ua}\n"
                )

        log.info(f"Wrote {len(events)} entries to {TIVIMATE_FILE}")
    except OSError as e:
        log.error(f"Failed to write {TIVIMATE_FILE}: {e}")


async def scrape() -> None:
    cached_sources = CACHE_FILE.load()

    valid_count = len(
        valid_sources := {k: v for k, v in cached_sources.items() if v["source"]}
    )

    urls.update(valid_sources)

    log.info(f"Loaded {valid_count} event(s) from cache")

    log.info(f'Scraping from "{BASE_URL}"')

    urls.update(await get_events(cached_sources.keys()))

    (
        log.info(f"Collected and cached {new_count} new event(s)")
        if (new_count := len(urls) - valid_count)
        else log.info("No new events found")
    )

    CACHE_FILE.write(urls)

    write_vlc_file(urls)
    write_tivimate_file(urls)


async def main() -> None:
    try:
        await scrape()
    except Exception as e:
        log.error(f"Fatal error during scrape: {e}")
        raise


if __name__ == "__main__":
    asyncio.run(main())
