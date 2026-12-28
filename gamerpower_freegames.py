import asyncio
import re
from contextlib import suppress
from html import escape, unescape
from urllib.parse import urljoin, urlsplit
from uuid import NAMESPACE_URL, uuid5

from aiohttp import ClientError, ClientTimeout
from maubot import Plugin
from mautrix.types import EventType, Format, MessageType, RoomID, TextMessageEventContent
from mautrix.util.async_db import Connection, UpgradeTable
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper

from gamerpower_game_details import game_details


FEED_URL = "https://www.gamerpower.com/api/giveaways"
EPIC_PROMOTIONS_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
GAMERPOWER_HOSTS = {"gamerpower.com", "www.gamerpower.com", "gamerpower.net", "www.gamerpower.net"}
MAX_PREVIEW_IMAGE_BYTES = 512 * 1024
PREVIEW_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
STOREFRONT_NAMES = {
    "store.epicgames.com": "Epic Games Store",
    "store.steampowered.com": "Steam",
    "gog.com": "GOG",
    "www.gog.com": "GOG",
}
upgrade_table = UpgradeTable()


@upgrade_table.register(description="Track posted GamerPower giveaways by room")
async def upgrade_v1(conn: Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE posted_giveaway (
            room_id TEXT NOT NULL,
            giveaway_id BIGINT NOT NULL,
            PRIMARY KEY (room_id, giveaway_id)
        )
        """
    )


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("room_id")
        helper.copy("platforms")
        helper.copy("poll_interval_minutes")


def web_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname and parts.username is None:
            return value
    except ValueError:
        pass
    return None


def storefront_name(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme == "https":
        return STOREFRONT_NAMES.get(parts.netloc.lower())
    return None


def epic_title(title: str) -> str:
    return re.sub(r"\s*\(epic games(?: store)?\) giveaway$", "", title.strip().casefold())


def build_message(
    giveaway: dict,
    claim_url: str | None,
    synopsis: str | None,
    genres: list[str],
    *,
    metascore: int | None = None,
    preview_image: dict | None = None,
) -> TextMessageEventContent:
    title = giveaway["title"].strip()
    details = [
        ("Platforms", giveaway["platforms"]),
        ("Usually worth", giveaway.get("worth")),
        ("Ends", giveaway.get("end_date")),
    ]
    plain = [f"🎮 Free game: {title}"]
    formatted = [f"<strong>{escape(plain[0])}</strong>"]

    if genres:
        genre_line = "Genres: " + " · ".join(dict.fromkeys(genres[:5]))
        plain.append(genre_line)
        formatted.append(escape(genre_line))

    if metascore is not None:
        score_line = f"Metacritic: {metascore}/100"
        plain.append(score_line)
        formatted.append(score_line)

    preview_description = None
    for candidate in (synopsis, giveaway.get("description")):
        if not isinstance(candidate, str):
            continue
        summary = " ".join(unescape(re.sub(r"<[^>]+>", " ", candidate)).split())
        if not summary or summary.casefold() == "n/a":
            continue
        if len(summary) > 360:
            shortened = summary[:359].rsplit(" ", 1)[0]
            summary = (shortened or summary[:359]).rstrip(".,;:") + "…"
        plain.extend(["", summary, ""])
        formatted.extend(["", escape(summary), ""])
        preview_description = summary
        break

    for label, value in details:
        if isinstance(value, str) and value.strip() and value.strip().casefold() != "n/a":
            plain.append(f"{label}: {value.strip()}")
            formatted.append(f"{label}: {escape(value.strip())}")

    if claim_url:
        store = storefront_name(claim_url)
        label = f"Claim on {store}" if store else "Claim the game"
        plain.append(f"{label}: {claim_url}")
        formatted.append(f'<a href="{escape(claim_url)}">{label}</a>')

    content = TextMessageEventContent(
        msgtype=MessageType.TEXT,
        body="\n".join(plain),
        format=Format.HTML,
        formatted_body="<br>".join(formatted),
    )
    if claim_url:
        preview = {"og:title": title, "og:url": claim_url}
        if preview_description:
            preview["og:description"] = preview_description
        if preview_image:
            preview.update(preview_image)
        content["m.url_previews"] = [{"matrix:matched_url": claim_url, **preview}]

        # Older Element releases and Beeper read the original MSC4095 keys.
        legacy_preview = {"matched_url": claim_url, **preview}
        if "matrix:image:encrypted" in legacy_preview:
            legacy_preview["beeper:image:encryption"] = legacy_preview.pop("matrix:image:encrypted")
        content["com.beeper.linkpreviews"] = [legacy_preview]
    return content


class FreeGames(Plugin):
    @classmethod
    def get_config_class(cls) -> type[Config]:
        return Config

    @classmethod
    def get_db_upgrade_table(cls) -> UpgradeTable:
        return upgrade_table

    async def start(self) -> None:
        self.config.load_and_update()
        self._settings_changed = asyncio.Event()
        self._poller = asyncio.create_task(self._poll_forever())

    async def stop(self) -> None:
        self._poller.cancel()
        with suppress(asyncio.CancelledError):
            await self._poller

    def on_external_config_update(self) -> None:
        super().on_external_config_update()
        self._settings_changed.set()

    async def _poll_forever(self) -> None:
        while True:
            self._settings_changed.clear()
            interval = None
            try:
                room_id = self.config["room_id"]
                if room_id:
                    if not isinstance(room_id, str) or not room_id.startswith("!"):
                        raise ValueError("room_id must be an internal Matrix room ID starting with !")
                    platforms = self.config["platforms"]
                    if not isinstance(platforms, list) or not all(
                        isinstance(platform, str) and platform.strip() for platform in platforms
                    ):
                        raise ValueError("platforms must be a list of platform names")
                    minutes = self.config["poll_interval_minutes"]
                    if type(minutes) is not int or minutes < 5:
                        raise ValueError("poll_interval_minutes must be an integer of at least 5")

                    interval = minutes * 60
                    await self._poll(
                        RoomID(room_id), {platform.strip().casefold() for platform in platforms}
                    )
            except Exception:
                self.log.exception("GamerPower poll failed")

            try:
                await asyncio.wait_for(self._settings_changed.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _epic_free_games(self) -> dict[str, str]:
        try:
            async with self.http.get(
                EPIC_PROMOTIONS_URL,
                params={"locale": "en-US", "country": "US", "allowCountries": "US"},
                timeout=ClientTimeout(total=5),
                allow_redirects=False,
            ) as response:
                data = await response.json() if response.status == 200 else {}
            offers = data["data"]["Catalog"]["searchStore"]["elements"]
            links = {}
            for offer in offers:
                promotions = offer.get("promotions") or {}
                slug = offer.get("productSlug")
                if (
                    promotions.get("promotionalOffers")
                    and offer["price"]["totalPrice"]["discountPrice"] == 0
                    and isinstance(slug, str)
                    and re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug)
                ):
                    links[epic_title(offer["title"])] = f"https://store.epicgames.com/p/{slug}"
            return links
        except (ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            self.log.debug("Could not read Epic Games Store promotions", exc_info=True)
            return {}

    async def _claim_url(self, giveaway: dict, epic_links: dict[str, str]) -> str | None:
        urls = [
            url
            for key in ("open_giveaway_url", "open_giveaway", "gamerpower_url")
            if (url := web_url(giveaway.get(key)))
        ]
        for url in urls:
            if storefront_name(url):
                return url

        if epic_url := epic_links.get(epic_title(giveaway["title"])):
            return epic_url
        if not urls:
            return None

        url = urls[0]
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc.lower() not in GAMERPOWER_HOSTS
            or not re.fullmatch(r"/open/[a-zA-Z0-9_-]+/?", parts.path)
        ):
            return url

        # Inspect the public redirect without making requests to its destination.
        try:
            async with self.http.get(
                url, allow_redirects=False, timeout=ClientTimeout(total=5)
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    destination = web_url(urljoin(url, response.headers.get("Location", "")))
                    if destination and storefront_name(destination):
                        return destination
        except (ClientError, asyncio.TimeoutError, ValueError):
            self.log.debug("Could not resolve GamerPower claim link", exc_info=True)
        return url

    async def _preview_image(self, room_id: RoomID, giveaway: dict) -> dict | None:
        url = web_url(giveaway.get("thumbnail"))
        if not url:
            return None
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc.lower() != "www.gamerpower.com"
            or not re.fullmatch(r"/offers/[a-zA-Z0-9]+/[a-zA-Z0-9_.-]+", parts.path)
        ):
            return None

        async with self.http.get(
            url, allow_redirects=False, timeout=ClientTimeout(total=5)
        ) as response:
            mime_type = response.content_type
            if response.status != 200 or mime_type not in PREVIEW_IMAGE_TYPES:
                return None
            try:
                await response.content.readexactly(MAX_PREVIEW_IMAGE_BYTES + 1)
                return None
            except asyncio.IncompleteReadError as error:
                image = error.partial
        if not image:
            return None

        metadata = {"og:image:type": mime_type, "matrix:image:size": len(image)}
        if await self.client.state_store.is_encrypted(room_id) is False:
            metadata["og:image"] = await self.client.upload_media(image, mime_type=mime_type)
        else:
            # Unknown room state uses the encrypted path as well.
            from mautrix.crypto.attachments import encrypt_attachment

            ciphertext, encrypted_file = encrypt_attachment(image)
            encrypted_file.url = await self.client.upload_media(
                ciphertext, mime_type="application/octet-stream"
            )
            metadata["matrix:image:encrypted"] = encrypted_file.serialize()
        return metadata

    async def _poll(self, room_id: RoomID, allowed_platforms: set[str]) -> None:
        async with self.http.get(
            FEED_URL,
            params={"type": "game", "platform": "pc"},
            timeout=ClientTimeout(total=30),
        ) as response:
            response.raise_for_status()
            if response.status == 204:
                return
            giveaways = await response.json()

        if isinstance(giveaways, dict) and giveaways.get("status") == 0:
            return
        if not isinstance(giveaways, list):
            raise ValueError("GamerPower did not return a list of giveaways")

        epic_links = None
        for giveaway in giveaways:
            if self._settings_changed.is_set():
                return
            if not isinstance(giveaway, dict):
                continue
            giveaway_id = giveaway.get("id")
            title = giveaway.get("title")
            platforms = giveaway.get("platforms")
            if (
                type(giveaway_id) is not int
                or not isinstance(title, str)
                or not title.strip()
                or not isinstance(platforms, str)
                or giveaway.get("type") != "Game"
                or giveaway.get("status") != "Active"
            ):
                continue
            listed_platforms = {name.strip().casefold() for name in platforms.split(",")}
            if allowed_platforms and allowed_platforms.isdisjoint(listed_platforms):
                continue
            if await self.database.fetchval(
                "SELECT 1 FROM posted_giveaway WHERE room_id = $1 AND giveaway_id = $2",
                room_id,
                giveaway_id,
            ):
                continue
            if self._settings_changed.is_set():
                return

            if "epic games store" in listed_platforms and epic_links is None:
                epic_links = await self._epic_free_games()
            matching_links = epic_links if "epic games store" in listed_platforms else None
            claim_url = await self._claim_url(giveaway, matching_links or {})
            if self._settings_changed.is_set():
                return
            synopsis, genres, metascore = await game_details(self.http, title, claim_url)
            if self._settings_changed.is_set():
                return
            preview_image = None
            if claim_url:
                try:
                    preview_image = await asyncio.wait_for(
                        self._preview_image(room_id, giveaway), timeout=10
                    )
                except Exception:
                    self.log.debug(
                        "Could not attach giveaway thumbnail for %s", giveaway_id, exc_info=True
                    )
            if self._settings_changed.is_set():
                return

            # Reuse the Matrix transaction ID if sending succeeded before a restart
            # but the database write did not.
            txn_id = uuid5(NAMESPACE_URL, f"{FEED_URL}/{self.id}/{room_id}/{giveaway_id}").hex
            try:
                await asyncio.wait_for(
                    self.client.send_message_event(
                        room_id,
                        EventType.ROOM_MESSAGE,
                        build_message(
                            giveaway,
                            claim_url,
                            synopsis,
                            genres,
                            metascore=metascore,
                            preview_image=preview_image,
                        ),
                        txn_id=txn_id,
                    ),
                    timeout=60,
                )
            except Exception:
                self.log.exception("Failed to post GamerPower giveaway %s", giveaway_id)
                continue
            await self.database.execute(
                """
                INSERT INTO posted_giveaway (room_id, giveaway_id) VALUES ($1, $2)
                ON CONFLICT (room_id, giveaway_id) DO NOTHING
                """,
                room_id,
                giveaway_id,
            )
            self.log.info("Posted GamerPower giveaway %s to %s", giveaway_id, room_id)
