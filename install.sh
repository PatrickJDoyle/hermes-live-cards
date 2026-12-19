#!/usr/bin/env bash
# Hermes Live Cards no longer installs from this repository. This file only says how it installs now; it changes nothing.
cat >&2 <<'MSG'
Hermes Live Cards installs in two steps since 1.3.0:

  1. The plugin, from the Hermes plugin catalog (Hermes installs, enables and updates it):
       hermes plugins install live-cards

  2. Optional: the companion card service, from the plugin Hermes just installed (same release, nothing downloaded):
       bash ~/.hermes/plugins/live-cards/companion/setup.sh
     (use your own Hermes home in place of ~/.hermes if it is elsewhere)

Upgrading an install made by this script before 1.3.0: see "Upgrading from 1.2 or older" in plugin/README.md.
MSG
exit 1
