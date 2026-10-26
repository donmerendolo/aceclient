#!/bin/sh
# Which channels of your lists come from which emitter (see contrib/sources.py):
# the lists as acemaster prints them, plus aceclient's log for emitter addresses.
#   contrib/sources.sh [state directory]
set -eu
DIR=${DIR:-/opt/aceclient}
sudo -v  # ask for the password once, not from two commands in the pipe at a time
{ acemaster list -a; sudo journalctl -u aceclient --no-pager -o cat; } \
	| sudo -u aceclient "$DIR/.venv/bin/python" "$DIR/contrib/sources.py" "$@"
