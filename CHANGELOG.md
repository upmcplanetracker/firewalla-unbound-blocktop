# Changelog

Breaking changes and security fixes, newest first. For everything else, see the [releases](https://github.com/upmcplanetracker/firewalla-unbound-blocktop/releases).

## v2.4.3

**Breaking** (web UI only)

- **The web UI only accepts connections from its own page.** With `WEB_PUBLIC_URL` set, open it at that address; at another name that reaches the same port, the page may stay blank and the log names the address to use. A proxy that changes the `Host` header needs `WEB_PUBLIC_URL`, as before.

**Security**

- Any website open in a browser on your LAN could connect to the web UI, read the block history and, with `LIST_MANAGE_WEB=on`, change blocklists. Browsers do not stop this for websockets, so blocktop now checks where the page came from.
- The path of `NOTIFY_URL` (the ntfy topic or webhook key) is no longer written to the startup log.
- The GitHub Actions that build the image are pinned by commit.
