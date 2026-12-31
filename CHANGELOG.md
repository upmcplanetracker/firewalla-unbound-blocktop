# Changelog

Breaking changes and security fixes, newest first. For everything else, see the [releases](https://github.com/upmcplanetracker/firewalla-unbound-blocktop/releases).

## v2.8.1

No breaking changes, and the app works as before.

- The tests use made-up names and addresses.

## v2.8.0

No breaking changes, and nothing to change in your Quadlet or compose file if you have one Firewalla.

**New**

- **Several Firewallas in one blocktop:** set `FW2_HOST` (up to `FW9_HOST`) and press `w` to switch. Each has its own database, so the history you have stays where it is. Raise the container's memory limit by 256 MB for each one you add. [Details](docs/CONFIG.md#several-firewallas).

## v2.7.0

No breaking changes, and nothing to change in your Quadlet or compose file.

**New**

- **`7 Hours`: a heatmap of blocks by hour**, a row per day. Enter on an hour shows what was blocked then, and from which devices. The client screen shows the same for one device. [Details](docs/CONFIG.md#hours-view).
- **Alerts per device** (`NOTIFY_CLIENTS=on`, off by default): a device is blocked far more than usual, or asked for a domain on a blocklist you watch (`NOTIFY_CLIENT_LISTS`). Needs `CLIENTS=on` and `NOTIFY_URL`. [Details](docs/CONFIG.md#alerts-per-device).

**Fixed**

- The docs said `Tab` switches views. It moves between the columns, and always did.

## v2.6.2

No breaking changes.

**Fixed**

- `.env.example` had three settings with a comment behind the value. Podman keeps such a comment as part of the value, so removing the `#` in front of `LIST_MANAGE_WEB`, `CLIENT_NAMES_FIREWALLA` or `NOTIFY_LISTS` stopped the container with a configuration error. The comments have their own lines now, and the error says what is wrong.

## v2.6.1

No breaking changes, and the app works as before.

- Pygments updated to 2.21.1.
- A weekly Trivy scan of the dependencies and the image now runs on GitHub, so new vulnerabilities are noticed between releases.

## v2.6.0

No breaking changes, and nothing to change in your Quadlet or compose file, unless you keep more than three browser pages open.

**New**

- **At most 3 browser pages at once** (`WEB_MAX_SESSIONS`). Each page is a process of its own, and too many of them ran the container out of memory, which could also stop the daemon that collects your history. If you use more than three, raise the setting and the container's memory limit.

## v2.5.0

**Breaking** (web UI, `/api/summary` and `/metrics`)

- **The web port answers only under names it knows:** an IP address, a name without a dot, or a private name such as `pihole1.lan`. If you open it at a public DNS name (say `blocktop.example.org` through a reverse proxy), set `WEB_ALLOWED_HOSTS=blocktop.example.org` or `WEB_PUBLIC_URL` **before** you update. Otherwise it answers 403, and the page says what to set.

**Security**

- The check from v2.4.3 could be bypassed with DNS rebinding: a website that points its own name at blocktop's LAN address counted as blocktop's own page. It could then read the block history and, with `LIST_MANAGE_WEB=on`, change blocklists. `/api/summary` and `/metrics` could be read the same way.

## v2.4.4

No breaking changes, and nothing to change in your Quadlet or compose file.

**Fixed**

- **Zombie processes piled up, about 50 a day, or 290 with `CLIENTS` on.** ssh leaves a process behind for reusing its connection. When that ended, blocktop inherited it as the container's first process and never cleaned it up. Zombies count towards the container's process limit (256 in the example files), and at the limit ssh can't be started any more. `tini` is now the first process and cleans them up. Restarting the container clears the ones you have.

## v2.4.3

**Breaking** (web UI only)

- **The web UI only accepts connections from its own page.** With `WEB_PUBLIC_URL` set, open it at that address; at another name that reaches the same port, the page may stay blank and the log names the address to use. A proxy that changes the `Host` header needs `WEB_PUBLIC_URL`, as before.

**Security**

- Any website open in a browser on your LAN could connect to the web UI, read the block history and, with `LIST_MANAGE_WEB=on`, change blocklists. Browsers do not stop this for websockets, so blocktop now checks where the page came from.
- The path of `NOTIFY_URL` (the ntfy topic or webhook key) is no longer written to the startup log.
- The GitHub Actions that build the image are pinned by commit.
