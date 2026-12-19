# Server health: letting the fix buttons work

This page is for the **server's owner**. It is not part of the Hermes plugin or its skill: the agent never writes
privilege rules, and the Server health card works without any of this (it reads disks, memory, load and failed units
with no privileges at all). Follow it only if you want the card's three fix buttons to work.

## The rule to add
Three fixed fixes exist: restart a unit, trim the journal to 200 MB, clean the package cache. Each shows the exact command and waits for your tap; the agent cannot approve one, and there is no free-text command. They need root: on this machine the service runs them with `sudo -n` unless it is root, on a host as `sudo -n …` unless the login is `root@`. If you want fixes to work, add a sudoers rule yourself that names each exact command, one unit at a time. Never a wildcard: `systemctl restart *` would let that login restart (or, through sudo's argument matching, do far more to) every unit on the machine. For example, to allow restarting only nginx and the API, plus the two disk fixes:
```
cardhubuser ALL=(root) NOPASSWD: /usr/bin/systemctl restart nginx.service
cardhubuser ALL=(root) NOPASSWD: /usr/bin/systemctl restart api.service
cardhubuser ALL=(root) NOPASSWD: /usr/bin/journalctl --vacuum-size=200M
cardhubuser ALL=(root) NOPASSWD: /usr/bin/apt-get clean
```
Use the absolute paths that machine reports (`command -v systemctl journalctl apt-get`), write the unit name exactly as the card shows it (with `.service`), and edit with `sudo visudo -f /etc/sudoers.d/cardhub-health` so a typo can't lock sudo. A unit that isn't listed simply can't be restarted from the card: the fix fails cleanly with sudo's message.


`cardhubuser` above stands for the user the card service runs as: the owner of the Hermes home (`setup.sh` prints
it). Every fix still waits for your own tap in the card, shows the exact command first, and there is no free-text
command: these rules only decide whether that tapped command is allowed to run.
