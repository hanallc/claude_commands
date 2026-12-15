# natedev second door (List 2880)

The second door reaches natedev when Tailscale fails.
It is a reverse ssh tunnel from natedev to the relay `natedev-door`, a t4g.nano in us-east-2 with only an IPv6 address.
nate's Termius connects to the relay, then to 127.0.0.1:2222, where a user sshd on natedev listens.

## Parts on natedev

| Part | Place |
| --- | --- |
| User sshd | `natedev-door-sshd.service`, `~/.config/natedev-door/sshd_config`, 127.0.0.1:2222 only |
| sshd keys | `~/.config/natedev-door/ssh_host_ed25519_key`; `authorized_keys` holds only nate's Termius key |
| Tunnel | `natedev-door-tunnel.service`: `ssh -N -R 127.0.0.1:2222:127.0.0.1:2222 door-tunnel@$RELAY` |
| Relay address | `~/.config/natedev-door/relay.env` (`RELAY=<IPv6>`); `door.py on` writes it |
| Watch | `natedev-door-watch.timer` runs `door.py watch` |
| Tunnel key | `~/.ssh/natedev_door_tunnel`; on the relay it can hold only the listen port 2222 |
| Check key | `~/.ssh/natedev_door_check`; on the relay it runs only `door-update-status` |

The unit files are in `~/.config/systemd/user`. The keepalive is 30 s x 3, and the tunnel restarts every 30 s with no start limit.

## door.py

`scripts/second_door/door.py on|off|status|watch` reads `config/second_door.conf` (relay name, unit names, paths and waits) and the AWS profile `credentials_profile` of `config/aws_target.conf`.

1. `on` starts the relay, saves its address, enables the sshd and the tunnel, waits until the tunnel has run for `tunnel.settle_seconds`, then enables the watch. It prints the relay update status last.
2. `off` disables the watch first and clears its state, then disables the tunnel and the sshd, then stops the relay.
3. `status` prints the relay, tunnel, alert and update lines and changes nothing.
4. Exit 1 names the failed step. The steps before it stay done, and a second run is safe.

The scaler user starts and stops the relay through the policy `natedev-door-start-stop` (docs/as-built/builds-aws-target.md).
When AWS refuses the start or the stop (no right, or the budget block), door.py names the console step:
EC2 > Instances > natedev-door > Instance state > Start or Stop. A second run after the console step finds the relay in its new state and does only the natedev half.

## Watch and alerts

Each run reads two states:

- Tailscale: `tailscale status --json` gives `BackendState` Running and `Self.Online` true.
- Tunnel: `natedev-door-tunnel.service` is active, and its ssh process has run for `tunnel.settle_seconds`.

A state that stays bad for `alert.wait_seconds` sends one phone push: `second_door.tailscale_down` (alert 75) or `second_door.door_down` (alert 76).
The push goes once per crossing. The end of a fault sends no push; it clears the state, so the next fault can alert again.
The state is in `~/.local/state/natedev-door/watch.json`.
Once in `update_check.interval_seconds`, the watch writes the relay update status to its journal: `journalctl --user -u natedev-door-watch`.
