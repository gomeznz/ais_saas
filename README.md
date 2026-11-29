# AIS Platform

Self-hosted AIS server: receivers ("nodes") feed it, it decodes and stores what they hear, and shows it on a live map. Runs anywhere Docker runs; nothing is tied to a hosting platform.

**In this version:** database, node ingest, RTL-SDR node agent, dashboard, live map with chart layers, user accounts (administrators and receiver owners), receiver lights on the map, public owner pages.
**Still to come:** tenants and fleets (step 2), zones with crossing events and an API for the Vessel Movement Log (step 3), aggregator feeds (step 4).

```
RTL-SDR node (Pi) --HTTPS, outbound only, per-node key--\
                                                         >--> app (FastAPI) --> PostgreSQL
Dedicated AIS receiver --raw NMEA over UDP 10110--------/        |
                                                           live map (WebSocket)
```

Reception is pooled. A message heard by two nodes is stored once, and each node is still credited for hearing it, so the Nodes page shows what every receiver actually contributes (messages, share it was first to report, best range).

## Server

On an Ubuntu 24.04 VM:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
git clone https://github.com/gomeznz/ais_saas.git
cd ais_saas
sudo docker compose up -d --build
```

Open `http://<vm-address>:8000`. The first visit asks you to create the administrator account. Everything after that is done in the web pages:

- **Dashboard** (the home page): vessels in range, nodes online, messages per hour over the last day, most recently heard vessels.
- **Live map**: vessels, base stations and aids to navigation; click one for details and its last 24 h track.
- **Nodes**: add a node, get its key, see each node's status and contribution.
- **Receivers** (called "My receivers" for owners): every node, its owner, status and contribution. Add or edit a receiver, set its location by selecting a point on a map, and change its type. Changing the type changes how it connects: an RTL-SDR node gets a key, a dedicated receiver is matched on its source IP.
- **Receiver lights on the live map**: each receiver with a location shows as a green (online) or red (offline or never seen) light. Point at one for its statistics.
- **Public pages**: each owner has a page at `/p/<name>` that needs no sign-in and lists their receivers with packet counts. It never shows addresses or positions, and the owner can switch it off under their account.
- **Users**: add people, make them administrators or owners, reset passwords. Owners see the dashboard and live map and manage only their own receivers, email and public page. Everyone changes their own password by selecting their name at the top right.
- **Settings**: history retention, track point spacing, map starting view, map layers.

### Map layers

The live map has a layer switcher. The street map (OpenStreetMap) and a seamark overlay (OpenSeaMap) are built in. Two more layers appear once their tile address is pasted into Settings:

- **Nautical charts**: LINZ chart images from the LINZ Data Service (free account and API key). Open a chart set such as "South Island Charts" (set 4759), choose Services and APIs, and copy the XYZ address for Web Mercator (EPSG:3857). The charts are drawn over the street map, which fills the areas no chart covers. LINZ chart images are not corrected for Notices to Mariners and are **not for navigation**; the map says so whenever they are shown.
- **Aerial imagery**: copy the XYZ address offered at basemaps.linz.govt.nz.

Any XYZ tile service works in either box. The address includes your key and is sent to signed-in browsers, so restrict the key to your site's domain in the LINZ account if you publish the platform.

To update later: `git pull && sudo docker compose up -d --build`. Database changes are applied automatically at start-up.

### Listening address and ports

Settings has a **Listeners** section where you choose which of the server's IP addresses and which port each service listens on:

- **Web pages and RTL-SDR nodes** (TCP, default all addresses, port 8000). Saving a change restarts the platform, which takes a few seconds, and it comes back on the new address.
- **Dedicated receivers** (UDP NMEA, default all addresses, port 10110, the registered port for NMEA 0183 over IP). A change takes effect immediately.

If a saved address can't be used at start-up (for instance the server's IP changed), the platform comes up on all addresses, port 8000, and the Listeners section says why, so you are never locked out. The app container uses host networking to make this possible, so the ports are opened directly on the VM.

### Reaching it from outside

- **Web and RTL-SDR nodes** use port 8000 over HTTPS. Put a Cloudflare tunnel in front of it so no port is opened on the router. WebSockets must be allowed (they are by default).
- **Dedicated receivers** send UDP to port 10110, which does need a port forward to the VM. A sender is only accepted once its source IP is registered as a node; packets from anyone else are counted and ignored, and the Nodes page lists them so a new receiver can be registered with one click.

## RTL-SDR node (Raspberry Pi)

The node software is one package, `aisnode_<version>_all.deb`. It works on any Raspberry Pi OS or Debian-based system with Python 3.9 or newer (Raspberry Pi 3, 4, 5 and Zero 2 W; the original Pi and Zero are too slow for the decoder).

1. On the platform's **Receivers** page, add a receiver of type "RTL-SDR node" and copy the key (shown once).
2. Copy the `.deb` to the Pi, plug in the dongle, and install it:

   ```bash
   sudo apt install ./aisnode_1.1.0_all.deb
   ```

   This sets up the service, the dongle permissions, and blocks the TV driver that would otherwise claim the dongle. On first start it also downloads [AIS-catcher](https://github.com/jvde-github/AIS-catcher), the decoder, in the background, which needs internet and takes a few minutes.
3. Open `http://<pi-address>:8080`, enter the server address and the key, and set gain, PPM and bias tee if needed. Changes take effect immediately. The page shows when the decoder has finished installing.

To build the package yourself, on the Pi or any Debian or Ubuntu machine: `./node/build-deb.sh` (output in `node/dist/`). `sudo ./node/install.sh` builds and installs in one go. Pushing a tag such as `node-v1.1.0` makes GitHub build the package and attach it to a release.

The agent forwards NMEA sentences in batches every few seconds. If the link drops it holds up to 50,000 sentences in memory and sends them, with their original receive times, when the link returns (a power cut loses that buffer). The setup page shows receiver state, message rate, link state and AIS-catcher's own log, which is the first place to look if the dongle isn't found.

Notes:

- The setup page is open to the local network until you set a page password on it.
- Upgrade by installing a newer `.deb` the same way; settings are kept. `sudo apt remove aisnode` removes it, `sudo apt purge aisnode` also removes its settings.
- If the decoder download failed (no internet at the time), run `sudo aisnode-install-decoder`.
- Service control: `sudo systemctl status aisnode`, `sudo journalctl -u aisnode -f`.

## Dedicated receivers (UDP)

Point the receiver's NMEA output at `<server-address>:10110` (UDP), then register its source IP on the Nodes page. Any device that emits standard `!AIVDM` sentences works, including AIS-catcher's own `-u` output.

## Things to know

- The database listens only on the VM's own loopback address (127.0.0.1:5433), so it is not reachable from the network.
- Street map tiles come from OpenStreetMap's public tile server, which is fine for light use. A heavily used public deployment should switch to a tile provider or self-hosted tiles.
- AIS is not a safety system here: RTL-SDR reception is weaker than a dedicated receiver, and coverage has gaps.

## Development

```bash
cd server
pip install -r requirements.txt pytest
python -m pytest                      # parser and decoder tests, no database needed
DATABASE_URL=postgresql://ais:ais@localhost:5433/ais python -m app.run
```

Layout: `server/app` (API, ingest, migrations, web pages in `static/`), `node/` (Pi agent and installer).

Node ingest API, for anything else that wants to feed the platform:

```
POST /api/ingest
Authorization: Bearer <node key>
{"status": {...optional...}, "msgs": [[<unix time>, "!AIVDM,1,1,,A,...*hh"], ...]}
```
