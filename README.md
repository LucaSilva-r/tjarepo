# Zucchini Connector

Zucchini Connector is the server that puts **custom songs on Taiko no Tatsujin
PS3 arcade cabinets** running the `zucchini.sprx` plugin, and lets you manage
those cabinets from a browser.

You drop songs in (osu! `.osz` files or TJA packages), the connector converts
them into the format the game actually reads, and you tick the ones each
cabinet should have. The cabinet downloads and installs them by itself, while
it is running, without anyone opening the cab.

**What you can do with it**

- **Add custom songs** — upload `.osz` or TJA packages from the browser, or
  copy them into folders on disk. Conversion to PS3 assets is automatic.
- **Pick a song list per cabinet** — each cabinet gets its own selection.
  Save it and the cabinet fetches, verifies, and swaps in the new package on
  its own; the old one keeps playing until the new one is proven good.
- **Remote control** — a virtual drum/panel for the cabinet, screenshots of
  the running game, and a "close game" button.
- **Change cabinet settings** — free play and other operator flags, plus raw
  `taiko_config.cfg` keys, applied and saved remotely.
- **Update the plugin** — upload a new `zucchini.sprx`, push it to a cabinet,
  or roll one back to an older build.

Cabinets connect *out* to the connector, so nothing needs to be forwarded to
the PS3 and it works behind any NAT or firewall.

---

## 1. What you need

- **Docker** (recommended), or **Python 3.10+** to run it directly.
- For song conversion:
  - `ffmpeg` — decodes the source audio to WAV. It cannot encode ATRAC3;
    nothing outside Sony's own tooling can, so the next item is required.
  - **`ps3_at3tool.exe`** — Sony's ATRAC3 encoder, which turns that WAV into
    the `.at3` the game reads. **Included in this repo** at
    `storage/ps3_at3tool.exe`, so there is nothing to hunt down.
  - `wine`, on Linux/macOS only (the Docker image includes it; on Windows
    at3tool runs natively).

The UI and cabinet management work without `ffmpeg` and `wine` — you just
cannot convert new songs until they are installed.

## 2. Install and run

### Docker (recommended)

```sh
git clone https://github.com/LucaSilva-r/Zucchini-Connector.git
cd Zucchini-Connector
docker compose up -d --build
```

### Without Docker

```sh
./run.sh        # Linux / macOS
.\run.ps1       # Windows (PowerShell)
```

These create a virtualenv, install dependencies, generate a self-signed TLS
certificate, and start the server. They also check whether the host firewall
allows the port and offer to open it (UFW/firewalld on Linux, Windows Defender
Firewall on Windows), always asking first. `CONNECTOR_FIREWALL=0` skips the
check.

### Open the UI

<https://localhost:8443/ui>

**HTTPS, not HTTP** — the game requires TLS, so the connector serves HTTPS
only. The certificate is self-signed on first start, so your browser will warn
about it; accept the exception. If the connector runs on another machine, use
that machine's address (`https://192.168.1.50:8443/ui`), not `localhost`.

No login by default. See [Security](#security) to put the management controls
behind a PIN.

### Point a cabinet at it

On the cabinet, set the connector's URL and (if you set one) the API token in
the zucchini plugin's configuration. On its next launch the cabinet opens a
WebSocket to the connector and appears in the **Cabinets** list by itself —
there is nothing to register here. Give it a name from its dashboard.

## 3. Adding custom songs

### The easy way: upload from the browser

1. Open the UI and click **Song library** in the header.
2. In the **Add songs** panel, pick a tab:
   - **osu! package (.osz)** — select one `.osz` file.
   - **TJA package** — select the `.tja` plus its audio file, and optionally a
     cover image (multi-select in the file picker).
3. Choose a **category** — this is the genre folder the song appears under in
   the game's song select: Pop, Anime, Vocaloid, Children and Folk, Variety,
   Classical, Game Music, Namco Original.
4. Upload. The song is indexed and queued for conversion; the library list
   shows its state, and you can retry or force a reconvert from there.

### The bulk way: copy files in

Everything lives under `./storage`:

```text
storage/SONGS/TJA/<Category>/<Song folder>/    TJA packages
storage/SONGS/OSU/<Category>/<song>.osz        osu! archives
storage/SONGS/CONVERTED/                       generated PS3 packages
```

Drop songs into a category folder (for example
`storage/SONGS/OSU/Anime/mysong.osz`) and the connector picks them up — a
watchdog rescans on a timer, or hit refresh in the library view. The eight
category folders are created for you on first start. Both source types merge
into the same category, so a category can hold TJA and osu! songs together.

**About osu! files:** only native osu!taiko charts (`Mode: 1`) are indexed.
Each `.osz` becomes one song with up to five courses. Easy, Normal, Hard, and
Oni are always filled — the closest available chart is reused for any that are
missing — and Ura is optional. Courses are matched by their calculated
osu!taiko difficulty and by common difficulty names. The Taiko level shown
in-game is `round(osu!taiko stars × 1.5)`, clamped to 1–10.

### Getting them onto a cabinet

1. **Cabinets** → pick your cabinet → **Library** tab.
2. Tick the songs you want, in whatever order you want them, and save.

From here it is hands-off. The connector converts anything not converted yet,
the cabinet downloads assets into a staging area *while the game is running*,
checks every file against the manifest's size and SHA-1, and only the brief
directory swap waits for attract mode. If anything fails, the cabinet keeps
playing the package it already had. Interrupted downloads resume, interrupted
swaps roll back, and the dashboard shows the phase, byte progress, and
transfer speed as it goes.

Edits you make while a job is running are kept as the *next* desired list, so
you never have to wait for one to finish before changing your mind. Changes
saved while a cabinet is offline are delivered when it reconnects.

**Custom songs need a supported game build.** The dashboard reports the build
code (`game=ST71`), the full build id, and `song_inject` — the plugin's answer
to whether it resolved this build's song-select injection sites. Without it
songs still download and install but never show up in song select, so the
dashboard and the song picker tell you up front instead of letting you find
out at the cabinet.

## 4. The cabinet dashboard

Select a cabinet from the list on the left. Four tabs:

- **Library** — the per-cabinet song selection described above.
- **Control** — a virtual panel that drives the cabinet (keyboard-mappable),
  a **Screenshot** button, and **Close game**. Closing drops the cabinet to
  XMB, where the drum still works as a controller, so you can relaunch from
  the same remote controls. This is also how a newly pushed plugin build takes
  effect: a cabinet never restarts itself.
- **Config** — operator flags read out of the cabinet's reported chassis
  section (free play and friends), plus a raw `section.key = value` box for
  anything else in `taiko_config.cfg`. Keys are validated to exist; **values
  are not**, so a wrong type here can break the cabinet's configuration and
  force you to fix or delete `taiko_config.cfg` by hand on the machine.
  Network keys apply live; feature and patch keys at the next boot.
- **Update** — upload a signed `zucchini.sprx` with a version and change note,
  push it, or roll back to a stored build. A HEN/GEX signing-flavor mismatch
  is rejected. The cabinet streams the file in resumable chunks, verifies its
  SHA-1, and swaps the plugin atomically, keeping the previous build until the
  swap succeeds. The acknowledgement is the SHA-1 of what is actually on disk,
  so a build installed by hand reports itself correctly too.

Also on the dashboard: **Force resync** (ask the cabinet for a fresh snapshot)
and **Forget cabinet** (drop its state here).

### Screenshots

**Screenshot** asks the plugin to capture the running game and upload it over
the cabinet's own TLS socket. The plugin lives and dies with the game, so a
capture needs a title actually running; the last capture stays viewable
afterwards.

**Under RPCS3, captures come out black.** The plugin reads the RSX local
memory the game scans out, which on real hardware is the displayed frame.
RPCS3 renders on the host GPU and only writes it back to guest memory when
*Configuration → GPU → Write Color Buffers* is on. Not a fault on hardware,
which is the case that matters.

## 5. Configuration

All settings are `CONNECTOR_*` environment variables. With Docker, put them in
a `.env` file next to `compose.yaml`.

| Variable | Default | What it does |
| --- | --- | --- |
| `CONNECTOR_HTTPS_PORT` | `8443` | Host port for the UI and API. |
| `CONNECTOR_API_TOKEN` | *(unset)* | Require `Authorization: Bearer <token>` from cabinet clients. |
| `CONNECTOR_MANAGEMENT_PIN` | *(unset)* | Gate the management controls behind a PIN. |
| `CONNECTOR_MANAGEMENT_SESSION_SECONDS` | `28800` | How long an unlock lasts. |
| `CONNECTOR_TLS_ENABLED` | `1` | Set `0` only behind a reverse proxy that terminates TLS. **The game requires TLS.** |
| `CONNECTOR_TLS_CN` | `connector.local` | CN for the generated self-signed certificate. |
| `CONNECTOR_CONVERSION_WORKERS` | `4` | Songs converted in parallel. |
| `CONNECTOR_AT3_BITRATE_KBPS` | `256` | Converted audio bitrate. |
| `CONNECTOR_CONVERSION_TIMEOUT_SECONDS` | `900` | Kill a stuck converter subprocess. |
| `CONNECTOR_LIBRARY_FULL_RESCAN_SECONDS` | `300` | Watchdog rescan of the song folders. |
| `CONNECTOR_PACKAGE_RECIPE_VERSION` | `2` | Bump to invalidate every generated package. |
| `CONNECTOR_DATABASE_PATH` | `storage/connector.db` | Move the database. |
| `CONNECTOR_FIREWALL` | `1` | `0` skips the firewall check in `run.sh` / `run.ps1`. |

Paths (`CONNECTOR_TJA_ROOT`, `CONNECTOR_OSU_ROOT`, `CONNECTOR_CONVERT_ROOT`,
`CONNECTOR_CABINETS_ROOT`, `CONNECTOR_UPDATES_ROOT`, `CONNECTOR_FFMPEG_PATH`,
`CONNECTOR_WINE_PATH`, `CONNECTOR_PS3_AT3TOOL_PATH`) all default under
`./storage` and rarely need changing.

The compose file mounts the whole `./storage` directory, which holds the song
sources, the conversion cache, cabinet state, uploaded plugin builds, the TLS
certificates, `connector.db`, and `ps3_at3tool.exe`.

### Security

Connector is built for an arcade's own LAN and defaults to open.

- **`CONNECTOR_API_TOKEN`** gates the cabinet-facing API. One shared bearer
  token; there is no per-cabinet auth.
- **`CONNECTOR_MANAGEMENT_PIN`** is unset by default, and with no PIN there is
  no gate: remote control, configuration, plugin updates, and forgetting a
  cabinet are simply available to anyone who can reach the connector. Set it
  and those actions go behind the PIN — the unlock is stored in an HttpOnly,
  SameSite cookie for eight hours, and repeated wrong attempts are rate-limited
  per client.
- The browser-facing song library and per-cabinet selection are open either
  way.

Do not expose the connector to the internet.

## 6. How it works

The cabinet is a pure client — no listening socket on the PS3. It opens one
WebSocket to `/api/connector/cabinet/control` and keeps it open, reconnecting
with capped backoff. Liveness is socket presence; there is no HTTP polling.

Frames going up:

- **`H\n`** — the full snapshot: identity (`cabinet_id` generated on first
  boot, operator-set name, game variant, dongle serial), the cached-song list,
  and the raw `taiko_config.cfg`. Event-driven, never periodic: on connect,
  after a song job changes the library, after a config is applied, and on
  request. It is ~100 KiB, and the cabinet builds it on the same thread that
  services remote input, so sending it on a timer visibly stalls gameplay.
- **`T\n`** — compact telemetry (active song, byte progress, transfer speed),
  on change and at least every 10 s.

Frames going down:

- **`M\n`** — the command snapshot, pushed whenever queued operator state
  changes: config keys, the desired song sequence, and plugin updates.
- **`R\n`** — a request for a fresh `H\n`, when the connector needs a snapshot
  this process never saw.

Conversion manifests and asset bytes ride plain HTTP; only control traffic
uses the socket. Dashboard pages subscribe to a separate read-only events
socket, so progress appears immediately.

At boot, `chassisinfo.xml` synthesis blocks until the first `M\n` arrives, so
flags queued overnight apply as the cabinet powers on. That wait is bounded at
8 s — if the connector is unreachable, the flags apply on the following boot.

Package identity is content-addressed: the source-content revision combined
with `CONNECTOR_PACKAGE_RECIPE_VERSION`, the manifest schema, chart
endianness, and audio settings. Existing packages whose asset hashes still
match a new manifest are adopted without re-downloading. Conversion attempts
and retry deadlines survive restarts in SQLite; scan, job, package, and
cabinet-package metadata live in `storage/connector.db`, while
`storage/cabinets/<cabinet_id>.json` holds rolling-compatible cabinet state.

The `tja2fumen` converter is vendored in `app/tja2fumen`.

## 7. Development

The UI is a Svelte 5 / Vite app in `frontend/`, with shadcn-svelte components
checked into `frontend/src/lib/components/ui/`. `docker compose build` builds
it automatically.

```sh
cd frontend
npm install
npm run dev
```

Vite proxies `/api` to `https://localhost:8443`; production builds are written
to `app/static/` and served by FastAPI at `/ui/`.

Tests:

```sh
python -m pytest
```

The API base for cabinet clients is `https://<host>:8443/api/connector`; the
browser UI uses `/api/ui`.

## Third-party binaries

`storage/ps3_at3tool.exe` is Sony's ATRAC3 encoder, from the PS3 SDK. It is
not ours and it is not covered by this repository's license. It is bundled
because no free encoder for the format exists and the connector is useless
without one — making every user hunt for the same file achieves nothing. If
Sony asks for it to come down, it comes down.

`app/tja2fumen` is a vendored copy of the tja2fumen converter.
