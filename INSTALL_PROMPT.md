# Install prompt

Hermes Live Cards installs in two steps. The first is yours, in a terminal on the server, because Hermes asks you to
confirm what a plugin may do and which Python packages it brings:

```bash
hermes plugins install live-cards
```

Answer its questions (the plugin's two Python dependencies, and whether live-cards may post cards into your chats),
then restart Hermes.

The second step, the companion card service, is optional and comes inside the plugin you just installed, so it is
always the same release. Before you ask your agent to set it up, decide how the cards reach your server:
**Tailscale** running on the server and on your phone or laptop (MagicDNS and HTTPS certificates on), or **an HTTPS
address you already run** that forwards to the server (then add "Use --public-url https://your-address" to the prompt).
Then paste this into a chat with **your own Hermes** (the agent on your server, from the iOS or desktop app):

---

```text
Set up the Hermes Live Cards card service on this machine for me.

1. The live-cards plugin is already installed from the Hermes plugin catalog. Read its README.md and
   companion/setup.sh in the installed plugin's folder (<HERMES_HOME>/plugins/live-cards), then run
   `bash <HERMES_HOME>/plugins/live-cards/companion/setup.sh`. Don't pass --enable-takeover unless I ask for it.
   If it stops with an error, show me the error and what I need to do. Don't work around a Tailscale error (if I gave
   you an HTTPS address, pass it as --public-url instead of using Tailscale), and don't install, enable or edit the
   plugin yourself.
2. If the setup prints a `hermes plugins enable live-cards` command, give it to me exactly as printed and tell me to run
   it in a terminal on the server, answer y, then restart Hermes. Don't run it yourself and don't edit Hermes' config
   instead. Also show me the "push:" line it printed, so I know whether my phone will be notified.
   Don't change `security.approval.transport` or any other Hermes setting unless I ask.
3. Load the plugin's skill (skill_view live-cards:live-cards) and follow it from now on.
4. Prove it works: run the `card.py new --title "Live cards are working"` command the setup printed, then post the
   ::preview line it prints, on its own line, in your reply. Then run
   `card.py emit <id> result --summary "Installed and reachable"` so the card turns green.
5. Tell me in two lines what you set up and how to remove it.
```

---

If the demo card's dot is red and it says "can't reach the service", the phone or laptop you are chatting from isn't
on the same tailnet, or HTTPS certificates aren't enabled for it.

Keys and tokens a card needs later (Twilio and ElevenLabs for Calls, a calendar link for Today, a deploy token) are
entered by you, not the agent, in Hermes' plugin settings: `hermes plugins config live-cards`, or the Desktop's
Settings, Plugins, Live Cards. They never go through the chat.
