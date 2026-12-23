# Shells in the dashboard: XShell and XIDE

Both are **off by default** and only for **system admins** (role `admin`, not a domain token). A normal user uses the `cloudx` CLI on their own machine, see [user-guide-cli.md](user-guide-cli.md).

| | What it is | Setting (`/etc/cloudx/dashboard/dashboard.conf`) |
|---|---|---|
| XShell | `bash` as **root on the controller** that serves the dashboard, with the `cloudx` CLI logged in as the user | `xshell_enabled = true` |
| XIDE | the browser is passed on to a code-server that you install and run yourself | `xide_enabled = true`, `xide_backend_url` (default `http://127.0.0.1:8085`) |

```ini
[DEFAULT]
xshell_enabled = true
```

```bash
sudo systemctl restart cloudx-dashboard     # on every controller
```

Without the settings the buttons and the XIDE page are not shown, and the addresses behind them refuse everyone.

## Before you turn XShell on

- Whoever has the role `admin` in the cloud is then also root on the controllers, and can read `/etc/cloudx` and every database. Require a second factor for those accounts.
- The keys of the cloud are not in the environment of the shell. Root can still read them from the configuration.
- A shell ends within a minute after the user logs out, or loses the role. What the user started in the background with `nohup` or `systemd-run` goes on.
- Each shell is logged with the user, the user id and the address: `journalctl -u cloudx-dashboard | grep XShell`.

## XIDE

- All admins share the one code-server, so they can read and change each other's files. CloudX does not install it.
- The dashboard makes the directories of the environments in `XIDE_WORKSPACE_ROOT` (default `/var/lib/xide-workspaces`), as `<user>/<name>`; the code-server has to see the same directory as `/home/coder`.
- Deleting an environment deletes its directory. An environment made by an older version with a path somewhere else only disappears from the list.
