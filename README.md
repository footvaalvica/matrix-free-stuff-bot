# GamerPower free games for Maubot

Posts free PC game giveaways to a Matrix room. The plugin checks GamerPower every
30 minutes by default, watches Steam, Epic Games Store, and GOG, and remembers
posted giveaways per room across restarts. It uses Maubot’s existing Matrix
client and instance database. Inspired by [Free Games Reporter](https://github.com/christ0s/freegames-reporter).

## Install

1. Download the `.mbp` from [GitHub Releases](https://github.com/footvaalvica/matrix-free-stuff-bot/releases/latest)
   and upload it under **Plugins** in the
   [Maubot management UI](https://docs.mau.fi/maubot/usage/basic.html).
2. Create an instance of `local.gamerpower.freegames` and select your existing
   Maubot client. Join the client to the destination room and give it permission
   to send messages.
3. In the instance config, set `room_id` to the room’s internal ID starting
   with `!`. In Element, find it under **Room settings → Advanced**.
4. Save the config. The plugin checks immediately and posts matching active
   giveaways on its first run.

```yaml
room_id: "!your-room-id:example.org"
platforms:
  - Steam
  - Epic Games Store
  - GOG
poll_interval_minutes: 30
```

Set `platforms: []` to follow all platforms in the PC game feed. Set
`room_id: ""` to pause. Configuration changes trigger a fresh check when
polling is enabled. A failed send is retried on the next check if the giveaway
is still active.

Alerts link directly to Steam, Epic Games Store, or GOG when a store URL is
available. For Epic, the plugin also checks the US storefront's active
free-game promotions. Other offers keep the original claim link so you can
redeem third-party keys.

New alerts include a bundled link preview with a game thumbnail when available.
Matrix clients that support bundled previews can show it without fetching the
store page. Preview visibility follows the client's room settings.

New alerts include a short synopsis and genres when available. The plugin
uses the store metadata from GOG or an exact Steam catalog match. It falls
back to the GamerPower description when a store synopsis is unavailable.
Alerts also show a Metacritic score out of 100 when Steam lists one for the
matching game. No API key is required.

Giveaway data is provided by [GamerPower](https://www.gamerpower.com/).
Its [API](https://www.gamerpower.com/api-read) needs no API key.
For encrypted rooms, enable [encryption for the Maubot client](https://docs.mau.fi/maubot/usage/encryption.html).

## Build from source

Run `mbc build` from this directory. The plugin uses Maubot’s built-in
dependencies and expects Maubot 0.5 or later.
