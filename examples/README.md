# Example card app

`hello/` is a complete, working card app in two files. It is not installed by default.

Try it: add its folder to `app_dirs` in your `config.json`, then restart the service
(`systemctl restart hermes-cardhub`, or `systemctl --user restart hermes-cardhub`):

```json
"app_dirs": ["/path/to/hermes-live-cards/examples/hello"]
```

Then `curl -s -X POST -H "X-Admin-Key: <admin_key>" http://127.0.0.1:<port>/x/hello/open -d '{}'` prints the card path
to post as `::preview{file="..."}`.

Read `hello/apps/hello.py` top to bottom: it uses every part of the app contract (settings, sections, state,
actions, the inbox hook and the Today hook). The full reference is `skill/references/building-apps.md`.
