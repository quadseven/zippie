#!/usr/bin/env bash
# Prepare a freshly flashed, stock OpenWrt router so that
# scripts/deploy-openwrt.sh can run against it. Two phases, because the deploy
# sits between them: the agent code has to be on the router before the client
# bundle can be imported.
#
#   scripts/openwrt-first-boot.sh base    <host> [--authorized-key FILE]
#   scripts/openwrt-first-boot.sh secrets <host> [--client-bundle FILE]
#                                                [--wifi-secrets FILE]
#
# The whole path, in order, is in docs/rebuild-from-clean-openwrt.md:
#
#   1. flash the image            (hands, see the runbook)
#   2. first-boot.sh base         this file: SSH key, packages, tailnet
#   3. deploy-openwrt.sh --identity FILE
#   4. first-boot.sh secrets      this file: client bundle, Wi-Fi PSKs, telemetry
#
# SECRETS NEVER GO ON A COMMAND LINE. `ps` on the router and in a CI log can both
# read an argument. Every secret here is a file or an environment variable on the
# machine running this script, and travels to the router on ssh's stdin.
#
#   TS_AUTHKEY         tailnet pre-authorised key (base). Unset: the router is
#                      prepared and NOT joined, and the script says so.
#   TS_HOSTNAME        name the router takes on the tailnet (base). Required
#                      with TS_AUTHKEY, because the tailnet's access rules
#                      name the device.
#   NEXTDNS_PROFILE    resolver profile id (base). Required: unset, `base` refuses
#                      rather than leave the package default, which names no
#                      client and lands no query in any profile.
#   DD_API_KEY         telemetry key (secrets). Unset: telemetry stays off.
#   DD_SITE            telemetry site, default datadoghq.com. A site already
#                      set by hand in /etc/zippie/env is kept when this run
#                      gives none; the default fills only a file that has
#                      no site line.
#   ZIPPIE_TAGS        comma-separated telemetry tags (secrets).
#   MUSTER_BASE_URL    the muster base URL the router refreshes its secrets
#                      from (secrets). Written into /etc/zippie/env beside
#                      the telemetry exports. Unset: any muster line already
#                      in the file is left alone.
#   ZIPPIE_SSH_OPTS    extra ssh options, same meaning as for the deploy.
#   ZIPPIE_EXPECT_RELEASE
#                      OpenWrt release prefix `base` accepts, default 24.10.
#                      Anything else is refused during `base`: the package list
#                      and opkg tooling are for that series, and 25.12 moved to
#                      apk. `secrets` does not enforce this gate so it runs on
#                      both vendor firmware (21.02-SNAPSHOT) and stock 24.10.x.
#
# EVERY STEP READS BACK what it wrote, for the same reason the deploy does.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGES_LIST="${REPO_ROOT}/travel/gl-mt3000/packages.list"
EXPECT_RELEASE="${ZIPPIE_EXPECT_RELEASE:-24.10}"

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

PHASE="${1:-}"; HOST="${2:-}"
if [[ -z "${PHASE}" || -z "${HOST}" ]]; then
  sed -n '2,12p' "${BASH_SOURCE[0]}" >&2
  exit 2
fi
shift 2

AUTHORIZED_KEY=""
CLIENT_BUNDLE=""
WIFI_SECRETS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --authorized-key) AUTHORIZED_KEY="${2:?--authorized-key needs a file}"; shift 2 ;;
    --client-bundle)  CLIENT_BUNDLE="${2:?--client-bundle needs a file}"; shift 2 ;;
    --wifi-secrets)   WIFI_SECRETS="${2:?--wifi-secrets needs a file}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# Before the first connection, so that a refusal leaves the router as it was. Not a
# fallback: with no profile the resolver client forwards, but no query lands in any
# profile and no client is named, and nothing says so.
if [[ "${PHASE}" == "base" && -z "${NEXTDNS_PROFILE:-}" ]]; then
  die "NEXTDNS_PROFILE is required. The resolver would stay on the package default and report no clients. NOTHING has been changed."
fi

read -r -a SSH_EXTRA <<< "${ZIPPIE_SSH_OPTS:-}"
ssh_run() { ssh -o ConnectTimeout=15 -o BatchMode=yes ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" "$@"; }

# ---------------------------------------------------------------- first access
# A stock image has root with an EMPTY password and dropbear accepts it, so the
# first connection needs no credential at all. That is also a hole for as long as
# it lasts: anyone on the LAN side can log in. So the key goes in, password login
# is turned off, and only a key gets in afterwards.
#
# A KEY CANNOT BE PROVEN WHILE THE HOLE IS OPEN, and the first version of this
# step believed it had. ssh always offers "none" authentication first, and with a
# blank root password dropbear accepts it, so every connection succeeds whether
# or not the key works: the stock-OpenWrt proof's dropbear log read "Auth
# succeeded with blank password" on connections the script took for key logins.
# The only real test is after password login is off, and a key that fails that
# test locks the operator out. So a ONE-SHOT CRON ENTRY ON THE ROUTER is armed
# first that turns password login back on after four minutes, and is removed only
# once a key-only connection has worked. Same discipline as the deploy's rollback.
#
# Skipped when password login is already off and a connection works, and when no
# key is offered.
GUARD_TAG="zippie-ssh-lock-guard"
if [[ -n "${AUTHORIZED_KEY}" && "${PHASE}" == "base" ]]; then
  [[ -f "${AUTHORIZED_KEY}" ]] || die "no such file: ${AUTHORIZED_KEY}"
  if [[ "$(ssh_run "uci -q get dropbear.main.PasswordAuth" 2>/dev/null || true)" == "off" ]]; then
    say "first access"
    echo "  password login is already off and a key connection works; not touching ssh settings"
  else
    say "first access (empty root password on a stock image)"
    # Whatever connects without a key (the stock empty password, or a session the
    # operator already has) installs the key. Only if nothing connects does the
    # empty password get tried explicitly.
    if ssh_run true 2>/dev/null; then
      install_key() { ssh_run "$@"; }
    else
      ASKPASS="$(mktemp)"
      printf '#!/bin/sh\necho ""\n' > "${ASKPASS}"; chmod 700 "${ASKPASS}"
      trap 'rm -f "${ASKPASS}"' EXIT
      install_key() {
        # BatchMode off on purpose: the one connection that has no key yet.
        SSH_ASKPASS="${ASKPASS}" SSH_ASKPASS_REQUIRE=force DISPLAY=none \
          ssh -o ConnectTimeout=15 -o PubkeyAuthentication=no \
              -o PreferredAuthentications=password,keyboard-interactive -o NumberOfPasswordPrompts=1 \
              ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" "$@"
      }
    fi
    install_key "mkdir -p /etc/dropbear && touch /etc/dropbear/authorized_keys && chmod 600 /etc/dropbear/authorized_keys \
                 && while read -r k; do [ -z \"\$k\" ] || grep -qxF \"\$k\" /etc/dropbear/authorized_keys \
                      || echo \"\$k\" >> /etc/dropbear/authorized_keys; done" \
      < "${AUTHORIZED_KEY}" \
      || die "could not install the key on ${HOST}. If a root password is already set, put the key on it by hand. NOTHING has been changed."
    while read -r k; do
      [[ -z "${k}" ]] && continue
      install_key "grep -qxF '${k}' /etc/dropbear/authorized_keys" </dev/null \
        || die "the key did not read back from authorized_keys. NOTHING else has been changed."
    done < "${AUTHORIZED_KEY}"
    echo "  key installed and read back"

    # The guard first, then the change.
    install_key "when=\$(date -d @\$(( \$(date +%s) + 240 )) '+%M %H'); \
                 { crontab -l 2>/dev/null | grep -v ${GUARD_TAG}; \
                   echo \"\${when% *} \${when#* } * * * sh -c 'uci set dropbear.main.PasswordAuth=on; uci set dropbear.main.RootPasswordAuth=on; uci commit dropbear; /etc/init.d/dropbear restart; crontab -l | grep -v ${GUARD_TAG} | crontab -' # ${GUARD_TAG}\"; } | crontab - \
                 && /etc/init.d/cron enable && /etc/init.d/cron start" \
      || die "could not arm the ssh lock guard. Password login is still on and nothing else has been changed."
    install_key "crontab -l | grep -q ${GUARD_TAG}" || die "the ssh lock guard did not read back"
    echo "  lock guard armed: password login comes back on in 4 minutes unless a key login works first"

    install_key "uci set dropbear.main.PasswordAuth=off && uci set dropbear.main.RootPasswordAuth=off && uci commit dropbear" \
      || die "could not turn password login off"
    # A reload does not re-read these options. A restart does, and it may end
    # this session, so its exit status is not the check: the checks below are.
    install_key "/etc/init.d/dropbear restart" || true
    sleep 3

    # NOW a connection is a real key test: password login is off, so "none" is
    # refused and only the key can get in.
    if [[ "$(ssh_run "uci -q get dropbear.main.PasswordAuth" 2>/dev/null || true)" != "off" ]]; then
      die "key login does not work, or password login did not turn off. The lock guard is armed and will restore password login within 4 minutes; nothing else has been changed."
    fi
    ssh_run "crontab -l | grep -v ${GUARD_TAG} | crontab -" || die "key login works but the lock guard could not be removed. Remove it by hand: crontab -e"
    # And the hole is shut: with no key, nothing gets in.
    if ssh -o ConnectTimeout=15 -o BatchMode=yes -o PubkeyAuthentication=no \
         ${SSH_EXTRA[@]+"${SSH_EXTRA[@]}"} "root@${HOST}" true 2>/dev/null; then
      die "a connection with no key still gets in. Password login is NOT off."
    fi
    echo "  key login proven with password login off; guard removed; a no-key connection is refused"
  fi
fi

# ------------------------------------------------------------------ the target
say "checking what is on ${HOST}"
release="$(ssh_run ". /etc/openwrt_release; echo \${DISTRIB_RELEASE}")" \
  || die "no ssh to ${HOST} with a key. A stock image accepts no password over ssh, so
  put your public key on it first with --authorized-key (docs/rebuild-from-clean-openwrt.md,
  'first access'). NOTHING has been changed."
arch="$(ssh_run ". /etc/openwrt_release; echo \${DISTRIB_ARCH}")"
echo "  OpenWrt ${release} (${arch})"

# ------------------------------------------------------------------------ base
base() {
  case "${release}" in
    "${EXPECT_RELEASE}".*) : ;;
    *) die "release ${release} is not ${EXPECT_RELEASE}.x. NOTHING has been changed." ;;
  esac

  say "installing packages"
  [[ -f "${PACKAGES_LIST}" ]] || die "missing ${PACKAGES_LIST}"
  # `opkg update` needs an uplink and a working clock. A router with neither
  # fails here with a certificate or download error, which is the cue to fix the
  # uplink, not this script.
  ssh_run "opkg update >/dev/null" \
    || die "opkg update failed. The router needs an uplink with internet before packages can install."
  missing=()
  # A for loop, NOT `while read`: ssh reads stdin, and inside a while-read loop it
  # swallows the rest of the package list after the first package (found by the
  # stock-OpenWrt proof: only python3-light installed, then the import check failed).
  for pkg in $(grep -vE '^[[:space:]]*(#|$)' "${PACKAGES_LIST}"); do
    if ssh_run "opkg list-installed | grep -q '^${pkg} '"; then
      echo "  ${pkg}: present"
    else
      echo "  ${pkg}: installing"
      # Output is kept: an install that half-ran explains itself only here.
      ssh_run "opkg install ${pkg}" >/tmp/openwrt-first-boot.$$ 2>&1 || true
      ssh_run "opkg list-installed | grep -q '^${pkg} '" \
        || { missing+=("${pkg}"); sed 's/^/      /' /tmp/openwrt-first-boot.$$ | tail -5; }
      rm -f /tmp/openwrt-first-boot.$$
    fi
  done
  [[ ${#missing[@]} -eq 0 ]] || die "did not install: ${missing[*]}"
  ssh_run "python3 -c 'import ssl, logging, urllib.request, email, codecs; codecs.lookup(\"idna\"); import nacl'" \
    || die "python3 is installed but the agent's imports do not all work. See travel/gl-mt3000/packages.list."
  echo "  python3 imports: ssl logging urllib email idna nacl"

  say "resolver profile"
  printf '%s\n' "${NEXTDNS_PROFILE}" \
    | ssh_run "read -r p && uci set nextdns.main.config=\"\$p\" && uci commit nextdns"
  [[ "$(ssh_run "uci -q get nextdns.main.config")" == "${NEXTDNS_PROFILE}" ]] \
    || die "the resolver profile did not read back"
  echo "  nextdns.main.config set (applies when the service restarts; not restarted here)"

  say "tailnet"
  ssh_run "/etc/init.d/tailscale enable && /etc/init.d/tailscale start" \
    || die "could not start tailscaled"
  if [[ -z "${TS_AUTHKEY:-}" ]]; then
    echo "  TS_AUTHKEY is not set: tailscaled is running and the router is NOT joined."
    echo "  state: $(ssh_run "tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get(\"BackendState\"))'" || echo unknown)"
    return 0
  fi
  [[ -n "${TS_HOSTNAME:-}" ]] || die "TS_AUTHKEY is set but TS_HOSTNAME is not. The tailnet's access rules name the device."
  # The key lands in a root-only file on tmpfs, is read by tailscale, and is
  # deleted. Never an argument: ps would show it.
  printf '%s' "${TS_AUTHKEY}" \
    | ssh_run "umask 077; cat > /tmp/ts.key; tailscale up --auth-key=file:/tmp/ts.key --hostname='${TS_HOSTNAME}' --accept-dns=false --accept-routes=false; rc=\$?; rm -f /tmp/ts.key; exit \$rc" \
    || die "tailscale up failed"
  state=""
  for _ in $(seq 1 20); do
    state="$(ssh_run "tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get(\"BackendState\"))'" || true)"
    [[ "${state}" == "Running" ]] && break
    sleep 3
  done
  [[ "${state}" == "Running" ]] || die "tailscale did not reach Running (got '${state}')"
  echo "  joined as ${TS_HOSTNAME}: $(ssh_run "tailscale ip -4" | head -1)"
  echo "  CHECK that the name above was not suffixed: a stale node of the same name"
  echo "  makes the tailnet hand out '<name>-1', and the access rules would not match it."

  say "base is done"
  echo "  next: scripts/deploy-openwrt.sh ${HOST} --identity <file>"
}

# --------------------------------------------------------------------- secrets
secrets() {
  ssh_run "[ -x /usr/bin/zippie ]" \
    || die "the agent is not installed. Run scripts/deploy-openwrt.sh first."

  if [[ -n "${CLIENT_BUNDLE}" ]]; then
    say "client bundle"
    [[ -f "${CLIENT_BUNDLE}" ]] || die "no such file: ${CLIENT_BUNDLE}"
    # Imported into a scratch directory and only keys.json is kept. `zippie
    # import` also writes a zippie.toml, and the one the deploy installed is the
    # one that must stay.
    ssh_run "umask 077; rm -rf /tmp/zippie-import; cat > /tmp/zippie-import.json \
             && /usr/bin/zippie import /tmp/zippie-import.json --dest /tmp/zippie-import >/dev/null \
             && cp /tmp/zippie-import/keys.json /etc/zippie/keys.json && chmod 600 /etc/zippie/keys.json \
             && cp /tmp/zippie-import.json /etc/zippie/client.json && chmod 600 /etc/zippie/client.json; \
             rc=\$?; rm -rf /tmp/zippie-import /tmp/zippie-import.json; exit \$rc" \
      < "${CLIENT_BUNDLE}" || die "the client bundle did not import"
    ssh_run "python3 -c 'import json; d=json.load(open(\"/etc/zippie/keys.json\")); assert d[\"paths\"], \"no per-path keys\"; print(\"  keys for:\", \", \".join(sorted(d[\"paths\"])))'" \
      || die "keys.json has no per-path keys"
  else
    echo "  no --client-bundle: the bond has no keys and the agent will log 'packet mode needs a client key'."
  fi

  if [[ -n "${WIFI_SECRETS}" ]]; then
    say "Wi-Fi passphrases"
    [[ -f "${WIFI_SECRETS}" ]] || die "no such file: ${WIFI_SECRETS}"
    python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "${WIFI_SECRETS}" \
      || die "${WIFI_SECRETS} is not JSON"
    ssh_run "umask 077; cat > /etc/zippie/wifi-secrets.json" < "${WIFI_SECRETS}" \
      || die "could not write wifi-secrets.json"
    echo "  wifi-secrets.json: $(ssh_run "ls -l /etc/zippie/wifi-secrets.json" | cut -c1-10) (mode)"
  fi

  say "telemetry environment and muster URL"
  # THE MERGE, NOT THE OVERWRITE (#650). /etc/zippie/env also carries
  # MUSTER_BASE_URL, and this step used to overwrite the file with the
  # telemetry exports alone, so a router set up with it never refreshed from
  # muster. The four lines this script owns are replaced when this run gives
  # a value and left exactly as they are when it does not; every other line
  # survives. DD_SITE is the one owned line with a default: a site set by
  # hand on the router is kept, and the default is written only when the
  # file has no site line at all. The values travel on stdin, one per line,
  # never on a command line, and the rewrite lands through a same-directory
  # mv, so a half-read file is never what a boot finds; set -e stands
  # between the writes and that mv, so a failed write (a full disk) aborts
  # and leaves the old file in place. The router's busybox ash runs this; no
  # bashisms beyond what it already ships.
  env_merge="umask 077
set -e
read -r k; read -r s; read -r t; read -r m
src=/etc/zippie/env; tmp=\"\$src.new\"
: > \"\$tmp\"
seen_site=0
if [ -f \"\$src\" ]; then
  while IFS= read -r line || [ -n \"\$line\" ]; do
    case \"\$line\" in
      \"export DD_API_KEY=\"*) if [ -n \"\$k\" ]; then continue; fi ;;
      \"export DD_SITE=\"*) if [ -n \"\$s\" ]; then continue; fi; seen_site=1 ;;
      \"export ZIPPIE_TAGS=\"*) if [ -n \"\$t\" ]; then continue; fi ;;
      \"export MUSTER_BASE_URL=\"*) if [ -n \"\$m\" ]; then continue; fi ;;
    esac
    printf '%s\n' \"\$line\"
  done < \"\$src\" >> \"\$tmp\"
fi
if [ -n \"\$k\" ]; then printf 'export DD_API_KEY=%s\n' \"\$k\" >> \"\$tmp\"; fi
if [ -n \"\$s\" ]; then printf 'export DD_SITE=%s\n' \"\$s\" >> \"\$tmp\"
elif [ \"\$seen_site\" -eq 0 ]; then printf 'export DD_SITE=%s\n' \"datadoghq.com\" >> \"\$tmp\"; fi
if [ -n \"\$t\" ]; then printf 'export ZIPPIE_TAGS=%s\n' \"\$t\" >> \"\$tmp\"; fi
if [ -n \"\$m\" ]; then printf 'export MUSTER_BASE_URL=%s\n' \"\$m\" >> \"\$tmp\"; fi
mv \"\$tmp\" \"\$src\""
  if [[ -n "${DD_API_KEY:-}" || -n "${MUSTER_BASE_URL:-}" ]]; then
    printf '%s\n%s\n%s\n%s\n' "${DD_API_KEY-}" "${DD_SITE-}" "${ZIPPIE_TAGS-}" "${MUSTER_BASE_URL-}" \
      | ssh_run "$env_merge"
    if [[ -n "${DD_API_KEY:-}" ]]; then
      ssh_run "grep -c '^export DD_API_KEY=' /etc/zippie/env" >/dev/null \
        || die "/etc/zippie/env did not read back"
    fi
    if [[ -n "${MUSTER_BASE_URL:-}" ]]; then
      ssh_run "grep -c '^export MUSTER_BASE_URL=' /etc/zippie/env" >/dev/null \
        || die "the muster URL did not read back"
    fi
    echo "  /etc/zippie/env: $(ssh_run "ls -l /etc/zippie/env" | cut -c1-10) (mode), key not shown"
  else
    echo "  DD_API_KEY and MUSTER_BASE_URL are not set: telemetry stays off."
  fi

  say "secrets are done"
  echo "  The agent reads keys at start. Restart it from the router's own cron,"
  echo "  never from this ssh session: the restart drops the route this session rides."
  echo "  /etc/zippie/restart-once.sh does that; the deploy script schedules it the same way."
}

case "${PHASE}" in
  base) base ;;
  secrets) secrets ;;
  *) echo "phase must be 'base' or 'secrets'" >&2; exit 2 ;;
esac
