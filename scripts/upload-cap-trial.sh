# A CHANGE ON THE ROUTER. NOT RUN YET. Only on the infra lead's word.
# Upload cap of 5 Mbit/s on what leaves through the bond (pbz0), for 10 minutes.
# It covers nothing that goes round the bond. No restart, no install, gone after a reboot.
# THE WAY BACK is one line in the router's cron, written, read back and SEEN TO FIRE
# before the cap goes on; its file is on the disk, so a router start does not orphan it.
# On this router '( sleep N; undo ) &' did not fire (2026-08-01).
# It counts by the router's uptime, so a clock that jumps cannot move it.
RATE=${RATE:-5mbit}; MIN=${MIN:-10}; S=${S:-/etc/zippie/state}; F=$S/upload-cap; T=${T:-/tmp/upload-cap}; UP=${UP:-/proc/uptime}; WAIT=${WAIT:-75}
CRON=${CRON:-/etc/init.d/cron}
stop() { echo "STOP: $1"; exit 1; }
up() { cut -d. -f1 "$UP"; }
# Never through a pipe: a table that cannot be read must not become an empty one.
clear_cron() {
  crontab -l > "$T.now" 2>/dev/null && [ -s "$T.now" ] || return 1
  grep -vF "$F.sh" "$T.now" > "$T.new"; [ -s "$T.new" ] || return 1
  crontab "$T.new" && $CRON reload
}

[ -d "$S" ] || stop "$S is not there"
crontab -l > "$T.before" 2>/dev/null && [ -s "$T.before" ] || stop "the cron table cannot be read"
grep -qE 'deploy-rollback|restart-once|upload-cap' "$T.before" && stop "another change is under way"
tc qdisc show dev pbz0 | grep -q '^qdisc noqueue 0: root' || stop "pbz0 is not as expected"
[ "$(uci -q get sqm.pbz0.enabled)" = 0 ] || stop "sqm.pbz0 is not off"

END=$(( $(up) + MIN*60 ))
cat > "$F.sh" <<X
#!/bin/sh
# Takes the upload cap away at uptime $END, or after a reboot. Then its own cron line.
now=\$(cut -d. -f1 "$UP"); echo "\$now" > "$T.beat"
[ "\$now" -ge $END ] || [ "\$now" -lt $((END-MIN*60)) ] || exit 0
if tc qdisc show dev pbz0 2>/dev/null | grep -q '^qdisc htb 7: root'; then
  tc qdisc del dev pbz0 root handle 7: || exit 1   # the line stays, cron tries again
fi
crontab -l > "$T.now" 2>/dev/null && [ -s "$T.now" ] || exit 1
grep -vF "$F.sh" "$T.now" > "$T.new"; [ -s "$T.new" ] || exit 1
crontab "$T.new" && $CRON reload && rm -f "$F.sh" "$T.beat" "$T.now" "$T.new" "$T.before"
X
chmod 700 "$F.sh"; rm -f "$T.beat"
{ cat "$T.before"; echo "* * * * * $F.sh"; } > "$T.new" && crontab "$T.new" && $CRON reload
crontab -l | grep -qxF "* * * * * $F.sh" || { clear_cron; stop "the way back is not in cron"; }
i=0; while [ ! -s "$T.beat" ]; do
  i=$((i+1)); [ $i -gt "$WAIT" ] && { clear_cron; rm -f "$F.sh"; stop "cron did not fire the way back in $WAIT s"; }; sleep 1
done
echo "way back: in cron, fired once, takes the cap away at uptime $END, now $(up)"
if tc qdisc add dev pbz0 root handle 7: htb default 1 &&
   tc class add dev pbz0 parent 7: classid 7:1 htb rate "$RATE" burst 15k &&
   tc qdisc add dev pbz0 parent 7:1 fq_codel noecn; then
  echo "CAP ON $RATE"
else
  tc qdisc del dev pbz0 root handle 7: 2>/dev/null; clear_cron; rm -f "$F.sh"; stop "cap refused, taken away"
fi
# By hand, any time: tc qdisc del dev pbz0 root handle 7:
