# Scout for Mac, in detail

[Back to the front page](../README.md)

Settings go in the `EnvironmentVariables` part of `scout-listener.plist`. Run `./install.sh` again after a change.

| Setting | What it does | If you leave it out |
|---|---|---|
| `SCOUT_NAME` | What Claude calls you | Your Mac account's first name |
| `SCOUT_NOTES` | The folder Claude reads and may edit | `~/Notes` |
| `SCOUT_MODEL` | Which Claude model answers | `sonnet` |
| `SCOUT_HOST` | The address it listens on | This Mac's Tailscale address |
| `SCOUT_BACKUP` | A command that answers when Claude is at its limit. It gets the question on stdin | No backup |
| `SCOUT_TOOLS` | Extra Claude Code tools to allow, by name | None |

- `python3 listener.py --test` checks everything with a fake Claude.
- Every chat is logged on your Mac in `~/.local/share/claude-log/chats.db`.
- The log is in `~/Library/Logs/scout-listener.log`.
- To remove it: `launchctl bootout gui/$UID/ca.zacfinkelstein.scout-listener`, then delete `~/Library/LaunchAgents/ca.zacfinkelstein.scout-listener.plist`.
