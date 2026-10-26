#!/bin/sh
# Update the installed service: pull, sync its venv, restart.
#   contrib/update.sh            (as your user, not with sudo: uv lives in your PATH)
# DIR: where it is installed (default /opt/aceclient).
set -eu
DIR=${DIR:-/opt/aceclient}
UV=$(command -v uv) || { echo "uv is not in your PATH" >&2; exit 1; }
sudo -v

# a private repo is installed from a local clone: bring that one up to date first
origin=$(git -C "$DIR" remote get-url origin)
if [ -d "$origin/.git" ]; then
	git -C "$origin" pull --ff-only
fi

before=$(git -C "$DIR" rev-parse HEAD)
sudo git -C "$DIR" pull --ff-only
cd "$DIR"
sudo env UV_PYTHON_INSTALL_DIR="$DIR/.python" UV_PYTHON_PREFERENCE=only-managed \
	"$UV" sync --frozen --no-dev
sudo systemctl restart aceclient
echo "aceclient: $(git -C "$DIR" log --oneline -1)"

# the installed copies of these were adapted by hand (interface, LAN, port...):
# never overwritten, only pointed out
changed=$(git -C "$DIR" diff --name-only "$before" HEAD -- \
	contrib/aceclient.nft contrib/aceclient.service contrib/resolv.conf)
if [ -n "$changed" ]; then
	echo "changed upstream, compare with your installed copies:"
	for f in $changed; do echo "  $DIR/$f"; done
	echo "  (git -C $DIR diff $before HEAD -- contrib/)"
fi
