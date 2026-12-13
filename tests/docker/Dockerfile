# Throwaway "clean machine" for tests/clean_machine_test.sh: stock Ubuntu + systemd + node (for node --check).
# Deliberately WITHOUT python3-aiohttp, Tailscale or Hermes: the installer has to cope.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q && apt-get install -y -q --no-install-recommends systemd systemd-sysv python3 nodejs ca-certificates \
 && apt-get clean && rm -rf /var/lib/apt/lists/* \
 && systemctl mask getty.target console-getty.service systemd-logind.service 2>/dev/null || true
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
