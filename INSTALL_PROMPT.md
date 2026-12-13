# Install prompt

Paste this into a chat with **your own Hermes** (the agent on your server, from the iOS or desktop app), with the
URL of this repository filled in. Before you paste: Tailscale must be running on that server and on your phone or
laptop, with MagicDNS and HTTPS certificates turned on in the Tailscale admin console.

---

```text
Install Hermes Live Cards on this machine for me.

1. Clone <URL of the hermes-live-cards repository> into ~/hermes-live-cards (or `git pull` it if it's already there).
2. Read its README.md and install.sh, then run `./install.sh` from the repo. Don't pass --enable-takeover unless I ask for it.
   If it stops with an error, show me the error and what I need to do. Don't work around a Tailscale error.
3. If install.sh says the plugin could not be enabled, tell me to run `hermes plugins enable live-cards` and restart Hermes.
   Don't change `security.approval.transport` or any other Hermes setting unless I ask.
4. Read the skill at ~/.hermes/skills/live-cards/SKILL.md (or the path install.sh printed) and follow it from now on.
5. Prove it works: run the `card.py new --title "Live cards are working"` command that install.sh printed, then post the
   ::preview line it prints, on its own line, in your reply. Then run
   `card.py emit <id> result --summary "Installed and reachable over Tailscale"` so the card turns green.
6. Tell me in two lines what you installed and how to uninstall it.
```

---

If the demo card's dot is red and it says "can't reach the service", the phone or laptop you are chatting from isn't
on the same tailnet, or HTTPS certificates aren't enabled for it.
