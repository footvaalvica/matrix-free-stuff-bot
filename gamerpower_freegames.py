import asyncio
from contextlib import suppress
from html import escape
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from aiohttp import ClientTimeout
from maubot import Plugin
from mautrix.types import EventType, Format, MessageType, RoomID, TextMessageEventContent
from mautrix.util.async_db import Connection, UpgradeTable
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper


FEED_URL = "https://www.gamerpower.com/api/giveaways"
SOURCE_URL = "https://www.gamerpower.com/"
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


def build_message(giveaway: dict) -> TextMessageEventContent:
    title = giveaway["title"].strip()
    details = [
        ("Platforms", giveaway["platforms"]),
        ("Usually worth", giveaway.get("worth")),
        ("Ends", giveaway.get("end_date")),
    ]
    plain = [f"🎮 Free game: {title}"]
    formatted = [f"<strong>{escape(plain[0])}</strong>"]
    for label, value in details:
        if isinstance(value, str) and value.strip() and value.strip().casefold() != "n/a":
            plain.append(f"{label}: {value.strip()}")
            formatted.append(f"{label}: {escape(value.strip())}")

    for key in ("open_giveaway_url", "open_giveaway", "gamerpower_url"):
        url = giveaway.get(key)
        if not isinstance(url, str):
            continue
        url = url.strip()
        try:
            parts = urlsplit(url)
            valid = parts.scheme in {"https", "http"} and parts.hostname and not parts.username
        except ValueError:
            continue
        if valid and not any(char.isspace() for char in url):
            plain.append(f"Claim: {url}")
            formatted.append(f'<a href="{escape(url, quote=True)}">Claim the game</a>')
            break

    plain.append(f"Source: GamerPower ({SOURCE_URL})")
    formatted.append(f'Source: <a href="{SOURCE_URL}">GamerPower</a>')
    return TextMessageEventContent(
        msgtype=MessageType.TEXT,
        body="\n".join(plain),
        format=Format.HTML,
        formatted_body="<br>".join(formatted),
    )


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

            # Reuse the Matrix transaction ID if sending succeeded before a restart
            # but the database write did not.
            txn_id = uuid5(NAMESPACE_URL, f"{FEED_URL}/{self.id}/{room_id}/{giveaway_id}").hex
            try:
                await asyncio.wait_for(
                    self.client.send_message_event(
                        room_id, EventType.ROOM_MESSAGE, build_message(giveaway), txn_id=txn_id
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
