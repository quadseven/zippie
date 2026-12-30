#!/bin/sh
# What the router must still be after a flash: who may log in, and whether its
# DNS names every client. Sourced, never run. Installed as
# /etc/zippie/identity-check.sh; used by the deploy (to prove what it wrote) and
# by drift-check.sh (to notice when it stops being true).
#
# NOTHING HERE PRINTS A PROFILE ID OR A KEY. A key is named by its comment and a
# profile is only ever "set" or "missing", so the output is safe in a log and in
# a monitoring event. The values themselves come from a secret source at deploy
# time and are never in this repository.
#
# Each *_drift function prints one line per problem and returns 1 when it
# printed any, so `out=$(f) || ...` and `[ -z "$(f)" ]` both work.

# key_comments FILE: the comment of every key in an authorized_keys file, one
# per line, sorted. A line that is not a key, or has no comment, is reported as
# "(invalid line N)" so it can never pass as a member of the expected set.
key_comments() {
    awk '
        /^[ \t]*(#|$)/ { next }
        {
            if ($1 !~ /^(ssh-|ecdsa-|sk-)/ || NF < 3) { printf "(invalid line %d)\n", NR; next }
            c = $3
            for (i = 4; i <= NF; i++) c = c " " $i
            print c
        }
    ' "$1" | LC_ALL=C sort
}

# ssh_keys_drift EXPECTED_COMMENTS AUTHORIZED_KEYS
ssh_keys_drift() {
    _exp="$1"; _auth="$2"; _rc=0
    if [ ! -f "$_exp" ]; then
        echo "ssh key set: no recorded expectation ($_exp); run the deploy with the key file"
        return 1
    fi
    if [ ! -f "$_auth" ]; then
        echo "ssh key set: $_auth is missing"
        return 1
    fi
    _have=$(mktemp 2>/dev/null || echo "/tmp/idc.$$")
    key_comments "$_auth" > "$_have"
    _want=$(mktemp 2>/dev/null || echo "/tmp/idc.w.$$")
    grep -v '^[[:space:]]*$' "$_exp" | LC_ALL=C sort > "$_want"
    # awk, not comm: a router's busybox may be built without comm.
    # shellcheck disable=SC2016
    _not_in='BEGIN { while ((getline line < f) > 0) seen[line] = 1 } !($0 in seen) { print m $0 }'
    awk -v f="$_have" -v m="ssh key missing: " "$_not_in" "$_want"
    awk -v f="$_want" -v m="ssh key extra: " "$_not_in" "$_have"
    if ! cmp -s "$_want" "$_have"; then _rc=1; fi
    rm -f "$_have" "$_want"
    return "$_rc"
}

# ssh_keys_drift_count EXPECTED_COMMENTS AUTHORIZED_KEYS: how many problems
# ssh_keys_drift finds, for a log that must not carry a comment. Never 0 when
# ssh_keys_drift fails, even if it printed nothing.
ssh_keys_drift_count() {
    if _drift=$(ssh_keys_drift "$1" "$2"); then echo 0; else printf '%s\n' "$_drift" | wc -l; fi
}

# key_set_problem FILE: why FILE cannot be the router's login key set, in words
# that name no key. Prints nothing and returns 0 when it can.
key_set_problem() {
    [ -f "$1" ] || { echo "is missing"; return 1; }
    _all=$(key_comments "$1") || { echo "could not be read"; return 1; }
    [ -n "$_all" ] || { echo "holds no keys"; return 1; }
    _bad=$(printf '%s\n' "$_all" | grep '^(invalid line [0-9]*)$' | tr '\n' ' ')
    [ -z "$_bad" ] || { echo "has a line that is not a key with a comment: $_bad"; return 1; }
}

# keys_adopt LIVE RECORD: record LIVE's own comments as the expected set. It
# only reads LIVE. The record appears whole or not at all.
keys_adopt() {
    key_set_problem "$1" >&2 || return 1
    (umask 077; key_comments "$1" > "$2.new") && mv "$2.new" "$2"
}

# keys_undo LIVE: put the previous file back when a swap was never confirmed, and
# do nothing otherwise. The timer calls it, the next swap calls it, and the boot
# service calls it, because the timer does not outlive a power cut.
keys_undo() {
    # Taking the marker away is what decides, so a late confirm and the timer
    # can never both win.
    mv "$1.armed" "$1.fired" 2>/dev/null || return 0
    # Never an empty file: that would lock out everybody.
    if [ -s "$1.prev" ]; then mv "$1.prev" "$1"; fi
    rm -f "$1.fired"
}

# keys_swap LIVE WAIT_S: put LIVE.new in place of LIVE, and put LIVE back after
# WAIT_S seconds unless keys_confirm is called first. The timer runs on the
# router, so a key set that locks the deploy out repairs itself with nobody at
# the console.
keys_swap() {
    _live="$1"; _wait="$2"
    [ -s "$_live.new" ] || { echo "no staged key file"; return 1; }
    # A swap nobody confirmed must not become the file this one falls back to.
    keys_undo "$_live"
    rm -f "$_live.prev"
    if [ -f "$_live" ]; then cp -p "$_live" "$_live.prev" || return 1; fi
    : > "$_live.armed" || return 1
    # On the flash before the live file changes, or a power cut leaves a marker
    # with no copy to go back to.
    sync
    (
        trap '' HUP
        sleep "$_wait"
        keys_undo "$_live"
    ) </dev/null >/dev/null 2>&1 &
    chmod 600 "$_live.new" && mv "$_live.new" "$_live"
}

# keys_confirm LIVE: keep the swapped file. Fails when the timer already put the
# previous file back.
keys_confirm() {
    mv "$1.armed" "$1.kept" 2>/dev/null || return 1
    rm -f "$1.kept" "$1.prev"
}

# dnsmasq_upstreams: everything dnsmasq is told to forward to, from its files
# and from uci, one per line.
#   ZIPPIE_UCI             uci command (default: uci)
#   ZIPPIE_DNSMASQ_FILES   files and globs holding dnsmasq's live config
dnsmasq_upstreams() {
    {
        # shellcheck disable=SC2086
        cat ${ZIPPIE_DNSMASQ_FILES:-$DNSMASQ_FILES_DEFAULT} 2>/dev/null | sed -n 's/^[[:space:]]*server=//p'
        for _s in $(${ZIPPIE_UCI:-uci} -q get 'dhcp.@dnsmasq[0].server' 2>/dev/null); do echo "$_s"; done
    } | sort -u
}
DNSMASQ_FILES_DEFAULT="/tmp/etc/dnsmasq.conf.* /tmp/dnsmasq.d/* /etc/dnsmasq.conf"

# second_upstream_ports: the port of every upstream that is not the resolver
# client, one per line, for a log that must not carry an address.
second_upstream_ports() {
    dnsmasq_upstreams | while IFS= read -r _s; do
        case "$_s" in
            "127.0.0.1#${ZIPPIE_RESOLVER_PORT:-5342}") ;;
            *"#"*) echo "${_s##*#}" ;;
            *) echo 53 ;;
        esac
    done
}

# resolver_drift: the resolver CLI client's desired state. Takes the variables
# above, and:
#   ZIPPIE_RESOLVER_PORT   the client's local listener (default 5342)
resolver_drift() {
    _uci="${ZIPPIE_UCI:-uci}"
    _port="${ZIPPIE_RESOLVER_PORT:-5342}"
    _files="${ZIPPIE_DNSMASQ_FILES:-$DNSMASQ_FILES_DEFAULT}"
    _out=""
    _nl='
'
    _add() { _out="${_out}${1}${_nl}"; }

    [ -n "$($_uci -q get nextdns.main.config 2>/dev/null)" ] || _add "resolver profile: missing"
    for _opt in enabled setup_router report_client_info; do
        [ "$($_uci -q get "nextdns.main.$_opt" 2>/dev/null)" = "1" ] \
            || _add "resolver $_opt: is not 1"
    done

    _servers=$(dnsmasq_upstreams)
    if [ -z "$_servers" ]; then
        _add "dnsmasq: forwards nowhere, the resolver client is not its upstream"
    else
        for _s in $_servers; do
            [ "$_s" = "127.0.0.1#$_port" ] || _add "dnsmasq: second upstream $_s"
        done
        echo "$_servers" | grep -qx "127.0.0.1#$_port" \
            || _add "dnsmasq: the resolver client is not an upstream"
    fi
    # shellcheck disable=SC2086
    _conf=$(cat $_files 2>/dev/null)
    echo "$_conf" | grep -Eq '^[[:space:]]*add-mac([=[:space:]]|$)' \
        || [ -n "$($_uci -q get 'dhcp.@dnsmasq[0].addmac' 2>/dev/null)" ] \
        || _add "dnsmasq: add-mac is off, so clients are not named"
    echo "$_conf" | grep -Eq '^[[:space:]]*no-resolv([[:space:]]|$)' \
        || [ "$($_uci -q get 'dhcp.@dnsmasq[0].noresolv' 2>/dev/null)" = "1" ] \
        || _add "dnsmasq: still reads the system resolver list (no-resolv is off)"

    [ -z "$_out" ] && return 0
    printf '%s' "$_out"
    return 1
}

# client_names_drift: an aliased client whose lease still reads "*". The
# resolver client names a client only from the lease file, so a "*" there is a
# client reported with no name. Only MACs the panel has an alias for are judged
# (a device that is not leased right now has no line and is not drift), and the
# MAC is shown by its last two octets only.
#   ZIPPIE_LEASES   the dnsmasq lease file (default /tmp/dhcp.leases)
client_names_drift() {
    _uci="${ZIPPIE_UCI:-uci}"
    _leases="${ZIPPIE_LEASES:-/tmp/dhcp.leases}"
    [ -r "$_leases" ] || return 0
    _out=""
    _nl='
'
    _i=0
    _count=$($_uci -q show gl-client | grep -c '^gl-client\.@client\[[0-9]*\]=client$')
    while [ "$_i" -lt "$_count" ]; do
        _mac=$($_uci -q get "gl-client.@client[$_i].mac" || true)
        _alias=$($_uci -q get "gl-client.@client[$_i].alias" || true)
        _i=$((_i + 1))
        [ -n "$_mac" ] && [ -n "$_alias" ] || continue
        _m=$(echo "$_mac" | tr 'A-F' 'a-f')
        echo "$_m" | grep -qE '^([0-9a-f]{2}:){5}[0-9a-f]{2}$' || continue
        if awk -v m="$_m" 'tolower($2) == m && $4 == "*" { found = 1 } END { exit !found }' "$_leases"; then
            _out="${_out}client names: lease for aliased mac ending $(echo "$_m" | cut -d: -f5,6) reads *${_nl}"
        fi
    done
    [ -z "$_out" ] && return 0
    printf '%s' "$_out"
    return 1
}
