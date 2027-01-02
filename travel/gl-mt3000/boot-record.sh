#!/bin/sh
# Why the router started again, and the last log lines before that.
#
# The router's log is in memory, so a restart takes the reason with it. This keeps
# a little on flash:
#
#   boots.log          one line for each start, with the reason, the newest 40
#   last-lines         the newest log lines, written again every ten minutes, and
#                      every minute for a while when no leg carries
#   before-boot.1..3   the last-lines of the runs before this one
#
#   boot-record.sh boot         from the service, once for each start
#   boot-record.sh tick         from cron, every ten minutes
#   boot-record.sh look         from cron, every minute: saves only when no leg carries
#   boot-record.sh asked WHY    right before a restart somebody asked for
#
# A LOST POWER SUPPLY LEAVES NOTHING, and neither does the reset button. So
# reason=unknown means that nobody asked, the kernel left no crash and the
# hardware watchdog told nothing. It is no proof of a power cut.
#
# THE LAST SIGN TELLS A LOST CONNECTION FROM A LOST SUPPLY. A router that lives on
# without a leg goes on writing, so its last sign is younger than its last answer to
# anybody outside. One that lost its power at that moment has no such sign.
#
# FLASH: 145 small writes a day, each one whole file, onto its disk before the old
# one goes. Do not run the tick more often. The look adds none while a leg carries,
# at most DARK_SAVES for each time none does, and at most DARK_SAVES_A_DAY in a day.

DIR="${ZIPPIE_BOOT_RECORD_DIR:-/etc/zippie/state}"    # flash: stays over a restart
RAM="${ZIPPIE_BOOT_RECORD_RAM:-/tmp}"                 # memory: empty after one
PSTORE="${ZIPPIE_BOOT_RECORD_PSTORE:-/sys/fs/pstore}"
UPTIME="${ZIPPIE_BOOT_RECORD_UPTIME:-/proc/uptime}"
BOOTSTATUS="${ZIPPIE_BOOT_RECORD_BOOTSTATUS:-/sys/class/watchdog/watchdog0/bootstatus}"
CARRYING="${ZIPPIE_BOOT_RECORD_CARRYING:-/etc/zippie/carrying.sh}"

BOOTS="$DIR/boots.log"
LAST="$DIR/last-lines"
ASKED="$DIR/boot-asked"
RECORDED="$RAM/zippie-boot-recorded"
CLOCKED="$RAM/zippie-boot-clocked"
DARK="$RAM/zippie-boot-dark"             # saves since a leg last carried
DARK_DAY="$RAM/zippie-boot-dark-day"     # the day, and the saves in it

CALL="${1:-none}"    # boot, asked, tick or look

LINES_KEPT=80
LINE_WIDTH=300
BOOTS_KEPT=40
CRASH_BYTES=6000
DARK_SAVES=10
DARK_SAVES_A_DAY=100
SETTLED_S=300    # after this long the clock is set and the service has started

umask 077
mkdir -p "$DIR" || exit 1

# Standard input into a file that is whole or the old one, also when the power goes.
# The tick and the look start in the same second, so each call has a name of its own.
# Not the process number: a power cut would leave one more file behind each time.
put() {
  dd of="$1.$CALL" conv=fsync 2>/dev/null && mv "$1.$CALL" "$1"
}

add_line() {
  { tail -n $((BOOTS_KEPT - 1)) "$BOOTS" 2>/dev/null; echo "$1"; } | put "$BOOTS"
}

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

up_s() {
  read -r _up _ < "$UPTIME" || return 1
  echo "${_up%%.*}"
}

keep_last_lines() {
  _mem=$(awk '/^MemAvailable/ {print $2}' /proc/meminfo 2>/dev/null)
  _temp=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null)
  read -r _load _ < /proc/loadavg
  {
    echo "kept=$(now) uptime=$(up_s) mem_available_kb=$_mem temp=$_temp load=$_load"
    logread -l "$LINES_KEPT" | cut -c "1-$LINE_WIDTH"
  } | put "$LAST"
}

record_boot() {
  [ -e "$RECORDED" ] && return 0
  : > "$RECORDED"

  crash=$(ls "$PSTORE" 2>/dev/null)
  status=$(cat "$BOOTSTATUS" 2>/dev/null)
  if [ -e "$ASKED" ]; then
    why="reason=asked ($(head -n 1 "$ASKED"))"
  elif [ -n "$crash" ]; then
    why="reason=kernel (the kernel crashed, its text is in before-boot.1)"
  elif [ "${status:-0}" != 0 ]; then
    why="reason=watchdog (the hardware watchdog reset the router, status $status)"
  else
    why="reason=unknown (nobody asked and nothing was left: the power, the reset button or a hang)"
  fi
  sign=$(head -n 1 "$LAST" 2>/dev/null)
  line="boot $why; last sign: ${sign:-none}"

  if [ -e "$LAST" ] || [ -n "$crash" ]; then
    for n in 2 1; do
      [ -e "$DIR/before-boot.$n" ] && mv "$DIR/before-boot.$n" "$DIR/before-boot.$((n + 1))"
    done
    {
      cat "$LAST" 2>/dev/null
      for name in $crash; do
        echo "-- $name"
        tail -c "$CRASH_BYTES" "$PSTORE/$name"
      done | tail -c $((2 * CRASH_BYTES))
    # The kernel's copy goes only after ours is on flash. Left there, it would be the
    # reason of the next start too.
    } | put "$DIR/before-boot.1" && for name in $crash; do rm -f "$PSTORE/$name"; done
  fi
  rm -f "$LAST"
  add_line "$line"
  rm -f "$ASKED"
  logger -t zippie-boot "$line"
}

# No leg carries, or the agent does not say: keep the lines now. What comes next may
# be the restart, and the last ten-minute save is then too old to tell.
save_while_dark() {
  # Until the start is written down, last-lines still belongs to the run before.
  [ -e "$RECORDED" ] && [ -r "$CARRYING" ] || return 0
  # shellcheck source=/dev/null
  . "$CARRYING"
  if any_leg_carrying; then
    rm -f "$DARK"
    return 0
  fi
  read -r _saves 2>/dev/null < "$DARK" || _saves=0
  read -r _day _today 2>/dev/null < "$DARK_DAY" || _today=0
  [ "$_day" = "$(date -u +%Y-%m-%d)" ] || _today=0
  [ "$_saves" -lt "$DARK_SAVES" ] && [ "$_today" -lt "$DARK_SAVES_A_DAY" ] || return 0
  echo $((_saves + 1)) > "$DARK"
  echo "$(date -u +%Y-%m-%d) $((_today + 1))" > "$DARK_DAY"
  keep_last_lines
}

case "${1:-}" in
  boot)
    record_boot
    ;;
  asked)
    echo "${2:-no reason given}" | put "$ASKED"
    keep_last_lines
    ;;
  tick)
    up=$(up_s) || exit 1
    # cron starts before the service. The lines of the last run must still be there
    # when the service writes them down.
    [ -e "$RECORDED" ] || [ "$up" -ge "$SETTLED_S" ] || exit 0
    # Somebody asked and the restart never came: do not name it for a later one.
    [ -n "$(find "$ASKED" -mmin +5 2>/dev/null)" ] && rm -f "$ASKED"
    # At the start the clock may still be wrong, so the time follows here.
    if [ -e "$RECORDED" ] && [ ! -e "$CLOCKED" ] && [ "$up" -ge "$SETTLED_S" ]; then
      : > "$CLOCKED"
      add_line "that start was at $(date -u -d "@$(($(date +%s) - up))" +%Y-%m-%dT%H:%M:%SZ)"
    fi
    keep_last_lines
    ;;
  look)
    save_while_dark
    ;;
  *)
    echo "usage: boot-record.sh boot|tick|look|asked WHY" >&2
    exit 2
    ;;
esac
