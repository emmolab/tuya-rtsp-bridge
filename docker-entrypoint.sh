#!/bin/sh
set -eu

# Bind mounts hide the ownership set in the image. Prepare only the bridge's
# own directories, then run the application without root privileges.
if [ "$(id -u)" = 0 ]; then
    data_dir="${XDG_DATA_HOME:-/data}/tuya-rtsp-bridge"
    config_dir="${XDG_CONFIG_HOME:-/config}/tuya-rtsp-bridge"
    mkdir -p "$data_dir" "$config_dir"
    chown -R bridge:bridge "$data_dir" "$config_dir"
    exec gosu bridge "$@"
fi

exec "$@"
