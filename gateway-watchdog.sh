#!/bin/bash
# Docker runs this inside the ib-gateway container once a minute (the healthcheck in compose.yml).
#
# IB Gateway opens its API port (4002 paper, 4001 live) only once it is logged in.  A login can also hang for good:
# IBKR may refuse the saved session, after the nightly restart or when the gateway reconnects later that night, and
# the gateway then sits on an error message.  In the second case its API port stays open, but nothing behind it
# works; the gateway's own note of a refused login tells, a file it deletes at the next good login.  After 15 minutes
# without a login this ends the container's main process; Docker starts the container again (restart: always), and
# the gateway logs in anew.  If that does not help it tries once more after an hour and a last time after four hours.
# A saved session that was refused is not used again, nor is any from the second restart on: the gateway then logs in
# with the password.  Then it stops, because a wrong password must not be sent to IBKR over and over.  A completed
# login starts the count again.

WAITS=(15 60 240)                   # minutes without a login before the 1st, 2nd and 3rd restart
STATE=/tmp/gateway-watchdog         # "<time first seen logged out> <restarts so far>"; kept when the container restarts
REFUSED=/home/ibgateway/Jts/loginFailFrequency.txt

# a listening socket (state 0A) on port 4001 or 4002; 4003 and 4004 are the container's own forwarders
if [[ ! -e $REFUSED ]] && grep -qE ':0FA[12] [0-9A-F]+:0000 0A ' /proc/net/tcp /proc/net/tcp6; then
    rm -f "$STATE"
    echo "logged in"
    exit 0
fi

now=$(date +%s)
read -r since restarts 2>/dev/null <"$STATE" || { since=$now restarts=0; echo "$since $restarts" >"$STATE"; }
closed=$((now - since))
up=$(ps -o etimes= -p 1)            # a container that was stopped in between starts its wait again
((up < closed)) && closed=$up

if ((restarts < ${#WAITS[@]} && closed >= WAITS[restarts] * 60)); then
    echo "$now $((restarts + 1))" >"$STATE" || exit 1       # never restart without counting it
    [[ $restarts -gt 0 || -e $REFUSED ]] && rm -f /home/ibgateway/Jts/*/autorestart
    echo "gateway-watchdog: not logged in for $((closed / 60)) minutes, restarting the gateway" \
         "(restart $((restarts + 1)) of ${#WAITS[@]})" >/proc/1/fd/1
    pkill -KILL -f ibcstart.sh      # the container's main process ends with it
fi
echo "not logged in for $((closed / 60)) minutes, $restarts restarts so far"
exit 1
