#!/bin/bash
# Docker runs this inside the ib-gateway container once a minute (the healthcheck in compose.yml).
#
# IBKR sometimes refuses the gateway's saved session at night, and the gateway then waits on an error message for good.
# It shows in one of two ways: the API port (4002 paper, 4001 live) never opens, or it stays open with nothing behind
# it and the gateway has left its note of a refused login, a file it deletes at the next good login.
#
# After 15 minutes without a login this ends the container's main process; Docker starts the container again
# (restart: always) and the gateway logs in anew.  If that does not help, it tries again after one more hour and a last
# time after four more.  Then it stops, because a wrong password must not be sent to IBKR over and over.  A refused
# session is not used again, nor is any from the second restart on.  The count starts again once the gateway is logged
# in 12 hours after the last restart, not at once: a login that works and is soon refused again must not cause restart
# after restart.

WAITS=(15 60 240)                   # minutes without a login before the 1st, 2nd and 3rd restart
STATE=/tmp/gateway-watchdog         # "<time first seen logged out> <restarts so far>"; kept when the container restarts
REFUSED=/home/ibgateway/Jts/loginFailFrequency.txt      # the gateway's note of a refused login

now=$(date +%s)
up=$(ps -o etimes= -p 1)            # seconds since the container started
read -r since restarts 2>/dev/null <"$STATE" || since=$now restarts=0

# a listening socket (state 0A) on port 4001 or 4002; 4003 and 4004 are the container's own forwarders
if [[ ! -e $REFUSED ]] && grep -qE ':0FA[12] [0-9A-F]+:0000 0A ' /proc/net/tcp /proc/net/tcp6; then
    if ((restarts > 0 && up < 12 * 3600)); then echo "$now $restarts" >"$STATE"; else rm -f "$STATE"; fi
    echo "logged in"
    exit 0
fi

echo "$since $restarts" >"$STATE"
closed=$((now - since))
((up < closed)) && closed=$up       # a container that was stopped in between starts its wait again

if ((restarts < ${#WAITS[@]} && closed >= WAITS[restarts] * 60)); then
    echo "$now $((restarts + 1))" >"$STATE" || exit 1       # never restart without counting it
    [[ $restarts -gt 0 || -e $REFUSED ]] && rm -f /home/ibgateway/Jts/*/autorestart
    echo "gateway-watchdog: not logged in for $((closed / 60)) minutes, restarting the gateway" \
         "(restart $((restarts + 1)) of ${#WAITS[@]})" >/proc/1/fd/1
    pkill -KILL -f ibcstart.sh      # the container's main process ends with it
fi
echo "not logged in for $((closed / 60)) minutes, $restarts restarts so far"
exit 1
