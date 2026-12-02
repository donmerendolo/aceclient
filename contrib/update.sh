#!/bin/sh
# Update the installed service: pull, sync its venv, restart.
#   contrib/update.sh            (as your user, not with sudo: uv lives in your PATH)
# DIR: where it is installed (default /opt/aceclient); CONFIG: its config file
# (default /etc/aceclient/config.toml).
set -eu
DIR=${DIR:-/opt/aceclient}
UV=$(command -v uv) || { echo "uv is not in your PATH" >&2; exit 1; }
sudo -v
# reading root's checkout as your user: git refuses that unless told it's safe
here() { git -c safe.directory="$DIR" -C "$DIR" "$@"; }

# installed from a local clone (yours, not GitHub): bring that one up to date first
origin=$(here remote get-url origin)
if [ -d "$origin/.git" ]; then
	git -C "$origin" pull --ff-only
fi

before=$(here rev-parse HEAD)
sudo git -C "$DIR" pull --ff-only
cd "$DIR"
sudo env UV_PYTHON_INSTALL_DIR="$DIR/.python" UV_PYTHON_PREFERENCE=only-managed \
	"$UV" sync --frozen --no-dev
sudo systemctl restart aceclient
echo "aceclient: $(here log --oneline -1)"

# settings the new version no longer uses, or calls something else: say which,
# and how to fix the file
CONFIG=${CONFIG:-/etc/aceclient/config.toml}
prune="$DIR/.venv/bin/python $DIR/contrib/prune_config.py"
if [ -f "$CONFIG" ] && ! sudo $prune --check "$CONFIG"; then
	echo "to take them out of $CONFIG (with their comments), and rename the others:"
	echo "  sudo $prune $CONFIG"
fi

# the installed copies of these were adapted by hand (interface, LAN, port...):
# never overwritten, only pointed out
changed=$(here diff --name-only "$before" HEAD -- \
	contrib/aceclient.nft contrib/aceclient.service contrib/resolv.conf)
if [ -n "$changed" ]; then
	echo "changed upstream, compare with your installed copies:"
	for f in $changed; do echo "  $DIR/$f"; done
	echo "  (sudo git -C $DIR diff $before HEAD -- contrib/)"
fi
