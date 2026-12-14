# Install prompt

Paste this into a chat with **your own Hermes** (the agent on your server, from the iOS or desktop app). Before you
paste, decide how the cards reach your server: **Tailscale** running on the server and on your phone or laptop (MagicDNS
and HTTPS certificates on), or **an HTTPS address you already run** that forwards to the server (then add "Use
--public-url https://your-address" to the prompt).

---

```text
Install Hermes Live Cards on this machine for me.

1. Clone https://github.com/PatrickJDoyle/hermes-live-cards into ~/hermes-live-cards (or `git pull` it if it's already there).
2. Read its README.md and install.sh, then run `./install.sh` from the repo. Don't pass --enable-takeover unless I ask for it.
   If it stops with an error, show me the error and what I need to do. Don't work around a Tailscale error (if I gave you
   an HTTPS address, pass it as --public-url instead of using Tailscale).
3. If install.sh ends with "One step left", give me the one command printed under it, exactly as printed, and tell me to
   run it in a terminal on the server, answer y, then restart Hermes. Don't run it yourself and don't edit Hermes'
   config instead: Hermes only grants a plugin's "conversation.cards" capability at its own y/N prompt on a terminal.
   Also show me the "push:" line install.sh printed, so I know whether my phone will be notified.
   Don't change `security.approval.transport` or any other Hermes setting unless I ask.
4. Read the skill at ~/.hermes/skills/live-cards/SKILL.md (or the path install.sh printed) and follow it from now on.
5. Prove it works: run the `card.py new --title "Live cards are working"` command that install.sh printed, then post the
   ::preview line it prints, on its own line, in your reply. Then run
   `card.py emit <id> result --summary "Installed and reachable"` so the card turns green.
6. Tell me in two lines what you installed and how to uninstall it.
```

---

If the demo card's dot is red and it says "can't reach the service", the phone or laptop you are chatting from isn't
on the same tailnet, or HTTPS certificates aren't enabled for it.

The one thing your agent can't do for you from the chat is that last command in step 3 (normally
`hermes plugins enable live-cards`): Hermes asks a y/N question before a plugin may post cards into your
conversations, and it only accepts the answer from a terminal. Cards work without it; they just can't arrive on
their own, without a model turn.
