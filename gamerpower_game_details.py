import asyncio
import re
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout


STEAM_STORE = "https://store.steampowered.com"
METADATA_TIMEOUT = ClientTimeout(total=5)


class GameDetails(NamedTuple):
    synopsis: str | None
    genres: list[str]
    metascore: int | None = None


class GOGGenres(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.genres: list[str] = []
        self._text: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and dict(attrs).get("data-event-genre-slug"):
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._text is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._text is not None:
            genre = " ".join("".join(self._text).split())
            if genre and genre not in self.genres:
                self.genres.append(genre)
            self._text = None


async def gog_genres(http: ClientSession, url: str) -> list[str]:
    async with http.get(url, allow_redirects=False, timeout=METADATA_TIMEOUT) as response:
        if response.status != 200:
            return []
        try:
            body = await response.content.readexactly(1024 * 1024)
        except asyncio.IncompleteReadError as error:
            body = error.partial
    parser = GOGGenres()
    parser.feed(body.decode("utf-8", errors="replace"))
    parser.close()
    return parser.genres


async def steam_json(http: ClientSession, path: str, params: dict) -> dict:
    async with http.get(
        f"{STEAM_STORE}/api/{path}/",
        params=params,
        allow_redirects=False,
        timeout=METADATA_TIMEOUT,
    ) as response:
        return await response.json() if response.status == 200 else {}


async def steam_details(
    http: ClientSession, title: str, app_id: str | None
) -> GameDetails:
    if app_id is None:
        results = await steam_json(
            http, "storesearch", {"term": title, "l": "english", "cc": "US"}
        )
        matches = {
            str(item["id"])
            for item in results.get("items", [])
            if item.get("type") == "app" and item["name"].strip().casefold() == title.casefold()
        }
        if len(matches) != 1:
            return GameDetails(None, [])
        app_id = matches.pop()

    results = await steam_json(http, "appdetails", {"appids": app_id, "l": "english"})
    game = results.get(app_id, {}).get("data", {})
    if game.get("type") != "game" or game["name"].strip().casefold() != title.casefold():
        return GameDetails(None, [])
    genres = [
        genre["description"]
        for genre in game.get("genres") or []
        if isinstance(genre.get("description"), str) and genre["description"].strip()
    ]
    metacritic = game.get("metacritic")
    score = metacritic.get("score") if isinstance(metacritic, dict) else None
    metascore = score if type(score) is int and 0 <= score <= 100 else None
    return GameDetails(game.get("short_description"), genres, metascore)


async def game_details(
    http: ClientSession, title: str, claim_url: str | None
) -> GameDetails:
    title = re.sub(
        r"\s+(?:\((?:Epic Games(?: Store)?|Steam|GOG)\)\s+)?(?:Key\s+)?Giveaway$",
        "",
        title.strip(),
        flags=re.IGNORECASE,
    )
    parts = urlsplit(claim_url or "")
    gog_game_genres = []
    if parts.scheme == "https" and parts.netloc.lower() in {"gog.com", "www.gog.com"}:
        if re.fullmatch(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?game/[a-z0-9_-]+/?", parts.path):
            try:
                gog_game_genres = await gog_genres(http, f"https://www.gog.com{parts.path}")
            except (ClientError, asyncio.TimeoutError, ValueError):
                pass

    app_id = None
    if parts.scheme == "https" and parts.netloc.lower() == "store.steampowered.com":
        if match := re.match(r"/app/([0-9]+)(?:/|$)", parts.path):
            app_id = match[1]
    try:
        details = await steam_details(http, title, app_id)
    except (ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        details = GameDetails(None, [])
    if gog_game_genres:
        return GameDetails(None, gog_game_genres, details.metascore)
    return details
