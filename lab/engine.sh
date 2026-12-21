#!/bin/bash
# Run the official engine from its extracted folder, with the libraries it was
# built against: setuptools still with pkg_resources, and a pycryptodome from
# before 3.21 (newer ones refuse a subtraction it does when it starts
# broadcasting). Python 3.10 and the packages come from uv; nothing is
# installed system-wide.
#
#   lab/engine.sh ENGINE_DIR [engine options...]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
ENGINE=$(cd "$1" && pwd)
shift
LD_LIBRARY_PATH="$ENGINE/lib" exec uv run -q --no-project --python 3.10 \
	--with-requirements "$ENGINE/requirements.txt" \
	--with "setuptools<70" --with "pycryptodome<3.21" \
	python "$HERE/${BOOT:-boot.py}" "$ENGINE" --disable-sentry \
	--log-stderr --log-stderr-level debug "$@"
