# Let OpenDisplay own the panel before starting Inkwell Home.
if [ -d /sys/class/power_supply/bd71827_bat ] && [ -f /opt/opendisplay/autostart ] && [ -x /opt/opendisplay/start ] &&
    /opt/opendisplay/kindle-opendisplay --setting autostart; then
    if /opt/opendisplay/kindle-opendisplay --setting opendisplay; then
        (
            sleep 25
            launcher_retry=2
            while [ -f /opt/opendisplay/autostart ] &&
                /opt/opendisplay/kindle-opendisplay --setting autostart &&
                /opt/opendisplay/kindle-opendisplay --setting opendisplay
            do
                # Each launcher gets its own process group so we can reap a
                # receiver left behind by an abrupt launcher exit.
                if [ -d /run/opendisplay-mode.lock ]
                then
                    sleep 2
                    continue
                fi
                launcher_started=$(date +%s)
                setsid /opt/opendisplay/start --boot-exclusive &
                launcher_pid=$!
                printf '%s\n' "$launcher_pid" >/run/opendisplay.pid
                launcher_status=0
                wait "$launcher_pid" || launcher_status=$?
                rm -f /run/opendisplay.pid
                printf 'OpenDisplay launcher exited with status %s\n' "$launcher_status"
                if /bin/busybox kill -TERM "-$launcher_pid" 2>/dev/null
                then
                    sleep 2
                    /bin/busybox kill -KILL "-$launcher_pid" 2>/dev/null || :
                fi
                # The launcher normally removes this directory itself.
                rmdir /run/opendisplay-mode.lock 2>/dev/null || :
                if [ "$(($(date +%s) - launcher_started))" -ge 60 ]
                then
                    launcher_retry=2
                fi
                sleep "$launcher_retry"
                launcher_retry=$((launcher_retry * 2))
                if [ "$launcher_retry" -gt 30 ]
                then
                    launcher_retry=30
                fi
            done
        ) </dev/null >>/var/log/opendisplay.log 2>&1 &
        supervisor_pid=$!
        (
            sleep 45
            if { kill -0 "$supervisor_pid" 2>/dev/null && [ -d /run/opendisplay-mode.lock ]; } || pidof home >/dev/null; then
                if [ -f "$U/BOOT_OWN.trying" ]; then
                    mv "$U/BOOT_OWN.trying" "$U/BOOT_OWN" && sync
                fi
            fi
        ) &
        wait "$supervisor_pid"
    fi
    if ! /opt/opendisplay/kindle-opendisplay --setting opendisplay; then
        (
            sleep 25
            exec /opt/opendisplay/start
        ) </dev/null >>/var/log/opendisplay.log 2>&1 &
        printf '%s\n' "$!" >/run/opendisplay.pid
    fi
fi

