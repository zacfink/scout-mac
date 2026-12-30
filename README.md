# Scout for Mac

**Beta:** most features are in. If you find a bug, open an issue.

The Mac half of [Scout](https://github.com/zacfink/scout-ios). You ask on your phone, and Claude answers from your Mac, using your notes.

## Install

1. Get [Claude Code](https://claude.com/claude-code) and [Tailscale](https://tailscale.com), and sign in to both.
2. Run this:

```sh
git clone https://github.com/zacfink/scout-mac.git && cd scout-mac
./install.sh
```

3. When it says the listener is up, put [Scout on your iPhone](https://github.com/zacfink/scout-ios).

It starts by itself when you log in, and only your own Tailscale devices can reach it.

## Good to know

- **It can read and edit your notes folder.** That's `~/Notes`, unless you set `SCOUT_NOTES`.
- **Anything that sends or changes something waits** until you tap Do it on your phone. After that tap, Claude runs with your normal Claude Code permissions.
- **Boards and drills** in your notes folder open without a password on your Tailscale devices.
- **Your own instructions** go in `~/.config/scout/rules.md`.

[Every setting](docs/details.md) · [MIT licensed](LICENSE)
