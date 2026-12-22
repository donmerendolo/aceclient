#!/bin/bash
# The lab: aceclient against the official Ace Stream engine, all on this machine
# (127.0.0.1), with a test stream that is checked byte for byte at the end.
#
#   lab/run.sh [plain|freeze|upload|full|repeat|remux|pex|all]  (default: all)
#
#   plain   the official engine broadcasts; aceclient plays it for 60 s
#   freeze  the same, with the emitter frozen 22 s halfway (SIGSTOP): a stall
#           blamed on the emitter, and the video back without a gap
#   upload  an official client that can only get the stream through aceclient
#           (the tracker hides the emitter from it, and the emitter has room for
#           aceclient only): aceclient's uploading
#   full    the emitter with room for one peer, taken by an official client:
#           aceclient is turned away (CLOSE) with the emitter's peers, and
#           plays through that client
#   repeat  the stream in bursts, re-sending stretches of it as a real emitter
#           does (repeats.json): the repeats skipped, never downloaded, and the
#           video going on without them
#   remux   like repeat, but each repeat is remuxed with shifted PTS/DTS and
#           changed continuity counters (repeats_remux.json): caught by video
#           ES hash, pieces skipped, discontinuity marked, no repeated video
#   pex     an official client the tracker hides the emitter from: it reaches
#           the emitter all the same, told of it by aceclient's PEERS
#
# The engine is downloaded from Ace's site once and checked against its
# SHA-256 (it is not ours to ship in this repository). It runs with a Python
# 3.10 that uv provides; nothing is installed system-wide.
#
# The scenarios run at once, each with its own processes and ports (shifted
# by 100 each); their output comes as each one ends. Environment:
#   LAB_SERIAL=1   one after another instead: when a failure looks like load
#                  (several scenarios time stalls)
#   LAB_DIR        work folder: engine, logs, outputs (default lab/work)
#   LAB_PORT_OFFSET shift all base ports by this (e.g. 2000 when 6878/8090 are busy)
#   ENGINE_URL     where to get the engine
#   ENGINE_SHA256  what it must hash to
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(dirname "$HERE")
WORK=${LAB_DIR:-$HERE/work}
ENGINE_URL=${ENGINE_URL:-https://download.acestream.media/linux/acestream_3.2.11_ubuntu_22.04_x86_64_py3.10.tar.gz}
ENGINE_SHA256=${ENGINE_SHA256:-9b6bbd76a55e5a434641afae3b9cf8e6154ce1cf392152ec3aed5ac265432b2e}
ENGINE=$WORK/engine

# base ports on 127.0.0.1, for the first scenario: each other one adds 100
PORT_OFFSET=${LAB_PORT_OFFSET:-0}
BASE_TS_PORT=$((8090 + PORT_OFFSET))       # the test stream, read by the emitter
BASE_TRACKER_PORT=$((8098 + PORT_OFFSET))
BASE_SRC_PORT=$((7764 + PORT_OFFSET))      # the emitter's peer port
BASE_WWW_PORT=$((8097 + PORT_OFFSET))      # serves the transport file to the official client
BASE_CLI_PORT=$((8621 + PORT_OFFSET))      # the official client's peer port
BASE_CLI_HTTP=$((6878 + PORT_OFFSET))
BASE_CLI_API=$((62062 - PORT_OFFSET))      # subtract so large offsets stay <= 65535

PGROUPS=()  # process groups started, stopped on exit

for tool in uv curl python3 sha256sum tar setsid lsof; do
	command -v "$tool" >/dev/null || { echo "lab: $tool is needed" >&2; exit 2; }
done

say() { echo "lab: $*"; }

# spawn DIR LOG COMMAND...: run it in DIR, in a process group of its own
# (setsid: its pid is the group's), output to LOG
spawn() {
	local dir=$1 log=$2
	shift 2
	setsid bash -c 'cd "$1" && shift && exec "$@"' _ "$dir" "$@" >"$log" 2>&1 &
	PGROUPS+=($!)
}

stop_all() {
	local g
	for g in "${PGROUPS[@]}"; do kill -TERM -- "-$g" 2>/dev/null; done
	sleep 3
	for g in "${PGROUPS[@]}"; do kill -KILL -- "-$g" 2>/dev/null; done
	PGROUPS=()
}
trap stop_all EXIT

fetch_engine() {
	[ -x "$ENGINE/acestreamengine" ] && return
	mkdir -p "$WORK"
	say "downloading the engine: $ENGINE_URL"
	curl -fsSL -o "$WORK/engine.tar.gz.part" "$ENGINE_URL" || exit 2
	local got
	got=$(sha256sum "$WORK/engine.tar.gz.part" | cut -d' ' -f1)
	if [ "$got" != "$ENGINE_SHA256" ]; then
		say "the engine hashes to $got, not $ENGINE_SHA256: not using it" >&2
		rm -f "$WORK/engine.tar.gz.part"
		exit 2
	fi
	rm -rf "$ENGINE.part" && mkdir -p "$ENGINE.part"
	tar -xzf "$WORK/engine.tar.gz.part" -C "$ENGINE.part" && mv "$ENGINE.part" "$ENGINE"
	rm -f "$WORK/engine.tar.gz.part"
}

# the test stream, a tracker and the emitter; RUN: this scenario's folder.
# Arguments: the tracker's extra options
start_emitter() {
	mkdir -p "$RUN/src/state" "$RUN/src/cache" "$RUN/src/pub"
	spawn "$RUN" "$RUN/stream.log" python3 "$HERE/tsgen.py" serve "$TS_PORT" ${PROFILE:+"$PROFILE"}
	spawn "$RUN" "$RUN/tracker.log" python3 "$HERE/tracker.py" "$TRACKER_PORT" \
		"127.0.0.1:$SRC_PORT" "$@"
	spawn "$RUN/src" "$RUN/emitter.log" "$HERE/engine.sh" "$ENGINE" \
		--stream-source-node --name test --title Test --quality SD --category sport \
		--source "http://127.0.0.1:$TS_PORT/stream.ts" \
		--bitrate "$(python3 "$HERE/tsgen.py" bitrate)" \
		--state-dir "$RUN/src/state" --cache-dir "$RUN/src/cache" \
		--publish-dir "$RUN/src/pub" --pid-file-dir "$RUN/src" --port "$SRC_PORT" \
		--skip-internal-tracker -t "http://127.0.0.1:$TRACKER_PORT/announce"
	EMITTER=${PGROUPS[-1]}
	local i
	for i in $(seq 1 60); do
		ACELIVE=$(ls "$RUN"/src/pub/*.acelive 2>/dev/null | head -1)
		[ -n "$ACELIVE" ] && return 0
		sleep 2
	done
	say "the emitter published nothing; see $RUN/emitter.log"
	return 1
}

# aceclient on the published channel for SECS seconds: aceclient SECS OUT [options]
# ANNOUNCE_EVERY=S announces every S seconds instead of aceclient's own pace
aceclient() {
	local secs=$1 out=$2
	shift 2
	(cd "$REPO" && timeout "$secs" uv run -q --frozen python -c "
import sys
from aceclient import connections, main
if '${ANNOUNCE_EVERY:-}':
    connections.ANNOUNCE_EVERY = connections.ANNOUNCE_RETRY = float('${ANNOUNCE_EVERY:-0}')
sys.argv[0] = 'aceclient'
main()" "$@" "$ACELIVE" -o "$out" -v >"$RUN/aceclient.log" 2>&1)
}

# check a TS file against the test stream: at least MIN bytes, none off, no jump
verify() {
	python3 "$HERE/tsgen.py" check "$@"
}

clean_log() {  # nothing went wrong inside aceclient
	if grep -qi "traceback\|scheduler error" "$RUN/aceclient.log"; then
		say "errors in $RUN/aceclient.log"
		return 1
	fi
}

scenario_plain() {
	start_emitter || return 1
	aceclient 60 "$RUN/out.ts"
	verify "$RUN/out.ts" 2000000 && clean_log
}

scenario_freeze() {
	start_emitter || return 1
	aceclient 100 "$RUN/out.ts" &
	local ac=$!
	sleep 25
	say "freezing the emitter for 22 s"
	kill -STOP -- "-$EMITTER"
	sleep 22
	kill -CONT -- "-$EMITTER"
	wait "$ac"
	grep "video back after\|Cause:" "$RUN/aceclient.log" | cut -c1-200
	if ! grep -q "video back after.*Cause: emitter" "$RUN/aceclient.log"; then
		say "no stall blamed on the emitter in $RUN/aceclient.log"
		return 1
	fi
	verify "$RUN/out.ts" 3000000 && clean_log
}

# an official client playing the channel for SECS seconds into
# $RUN/official.ts, in the background (its pid in OFFICIAL): official SECS
official() {
	mkdir -p "$RUN/www" "$RUN/client/state" "$RUN/client/cache"
	cp "$ACELIVE" "$RUN/www/test.acelive"
	spawn "$RUN/www" "$RUN/www.log" python3 -m http.server "$WWW_PORT" --bind 127.0.0.1
	spawn "$RUN/client" "$RUN/client.log" "$HERE/engine.sh" "$ENGINE" \
		--client-console --port "$CLI_PORT" --api-port "$CLI_API" \
		--http-port "$CLI_HTTP" --state-dir "$RUN/client/state" \
		--cache-dir "$RUN/client/cache"
	timeout 90 bash -c "until curl -s -m 2 'http://127.0.0.1:$CLI_HTTP/webui/api/service?method=get_version' >/dev/null; do sleep 1; done" ||
		{ say "the official client didn't start; see $RUN/client.log"; return 1; }
	local answer url
	answer=$(curl -s -m 40 "http://127.0.0.1:$CLI_HTTP/ace/getstream?url=http://127.0.0.1:$WWW_PORT/test.acelive&format=json")
	url=$(python3 -c "import json, sys; print(json.loads(sys.argv[1])['response']['playback_url'])" "$answer") ||
		{ say "no playback URL from the official client: $answer"; return 1; }
	curl -sL -m "$1" "$url" -o "$RUN/official.ts" &
	OFFICIAL=$!
}

scenario_upload() {
	start_emitter --hide-seeds-from "$CLI_PORT" || return 1
	# announce often: it has to find the official client among the peers
	ANNOUNCE_EVERY=5 aceclient 120 /dev/null &
	local ac=$!
	sleep 12
	# aceclient tells the official client of the emitter (PEERS): with room for
	# aceclient only, the emitter turns it away, and it can only get the
	# stream through aceclient
	curl -s -m 5 "http://127.0.0.1:$SRC_PORT/app/update?max_peers=1" | grep -q '"success": true' ||
		{ say "the emitter didn't take max_peers=1"; return 1; }
	official 45 || return 1
	wait "$OFFICIAL" "$ac"
	grep -E "up [0-9]+ KB/s" "$RUN/aceclient.log" | tail -1 | cut -c1-160
	verify "$RUN/official.ts" 2000000 && clean_log
}

scenario_pex() {
	start_emitter --hide-seeds-from "$CLI_PORT" || return 1
	ANNOUNCE_EVERY=5 aceclient 90 /dev/null -v &
	local ac=$!
	sleep 12
	official 40 || return 1
	# connections to the emitter: aceclient's, and the official client's once
	# it learns of the emitter (the tracker never gives it: only our PEERS can)
	local n=0 i
	for i in $(seq 30); do
		n=$(lsof -nP -iTCP -sTCP:ESTABLISHED 2>/dev/null | grep -c -- "->127.0.0.1:$SRC_PORT ")
		[ "$n" -ge 2 ] && break
		sleep 1
	done
	wait "$OFFICIAL" "$ac"
	grep "told .* of .* peers" "$RUN/aceclient.log" | head -2 | cut -c1-160
	say "$n connections to the emitter"
	if [ "$n" -lt 2 ]; then
		say "the official client never reached the emitter: our PEERS didn't take"
		return 1
	fi
	clean_log
}

scenario_repeat() {
	PROFILE=$HERE/repeats.json start_emitter || return 1
	# recorded, to see what was known when each repeat was decided on
	printf '[log]\nrecord = ["all"]\nrecord_dir = "%s"\nrecord_minutes = 5.0\n' "$RUN/rec" >"$RUN/aceclient.toml"
	aceclient 160 "$RUN/out.ts" -c "$RUN/aceclient.toml"
	grep "re-sent\|skipping pieces" "$RUN/aceclient.log" | cut -c1-200
	if grep -q "passed on" "$RUN/aceclient.log" || ! grep -q "skipping pieces" "$RUN/aceclient.log"; then
		say "a repeat went out, or none was skipped: see $RUN/aceclient.log"
		return 1
	fi
	verify "$RUN/out.ts" 3000000 && clean_log
}

scenario_remux() {
	PROFILE=$HERE/repeats_remux.json start_emitter || return 1
	printf '[log]\nrecord = ["all"]\nrecord_dir = "%s"\nrecord_minutes = 5.0\n' "$RUN/rec" >"$RUN/aceclient.toml"
	aceclient 160 "$RUN/out.ts" -c "$RUN/aceclient.toml"
	grep "re-sent\|skipping pieces" "$RUN/aceclient.log" | cut -c1-200
	if grep -q "passed on" "$RUN/aceclient.log" || ! grep -q "skipping pieces" "$RUN/aceclient.log"; then
		say "a remux repeat went out, or none was skipped: see $RUN/aceclient.log"
		return 1
	fi
	verify --remux "$RUN/out.ts" 3000000 && clean_log
}

scenario_full() {
	start_emitter || return 1
	# room for one peer, taken by an official client: aceclient, coming next,
	# gets CLOSE and the emitter's peers, and must play through that client
	curl -s -m 5 "http://127.0.0.1:$SRC_PORT/app/update?max_peers=1" | grep -q '"success": true' ||
		{ say "the emitter didn't take max_peers=1"; return 1; }
	official 100 || return 1
	sleep 15
	aceclient 70 "$RUN/out.ts"
	grep "CLOSE" "$RUN/aceclient.log" | head -2 | cut -c1-200
	if ! grep -q "hung up (CLOSE), full: it passed on its peers" "$RUN/aceclient.log"; then
		say "the full emitter didn't send its peers and CLOSE: see $RUN/aceclient.log"
		return 1
	fi
	verify "$RUN/out.ts" 1500000 && clean_log
}

# run NAME K: scenario NAME with ports shifted by 100 * K
run() {
	RUN=$WORK/$1
	local shift=$((100 * $2))
	TS_PORT=$((BASE_TS_PORT + shift)) TRACKER_PORT=$((BASE_TRACKER_PORT + shift))
	SRC_PORT=$((BASE_SRC_PORT + shift)) WWW_PORT=$((BASE_WWW_PORT + shift))
	CLI_PORT=$((BASE_CLI_PORT + shift)) CLI_HTTP=$((BASE_CLI_HTTP + shift))
	CLI_API=$((BASE_CLI_API + shift))
	rm -rf "$RUN" && mkdir -p "$RUN"
	say "== $1 (logs in $RUN)"
	if "scenario_$1"; then
		say "$1: PASS"
		stop_all
		return 0
	fi
	say "$1: FAIL"
	stop_all
	return 1
}

what=${1:-all}
case "$what" in
plain | freeze | upload | full | repeat | remux | pex) list=("$what") ;;
all) list=(plain freeze upload full repeat remux pex) ;;
*) sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

fetch_engine
failed=0
if [ -n "${LAB_SERIAL:-}" ] || [ ${#list[@]} -eq 1 ]; then
	for k in "${!list[@]}"; do run "${list[$k]}" "$k" || failed=1; done
	exit $failed
fi
say "running ${list[*]} at once (LAB_SERIAL=1: one after another)"
mkdir -p "$WORK"
pids=()
for k in "${!list[@]}"; do
	# a subshell each: its own process groups, stopped when it ends
	(PGROUPS=() && trap stop_all EXIT && run "${list[$k]}" "$k") >"$WORK/${list[$k]}.out" 2>&1 &
	pids+=($!)
done
trap 'kill "${pids[@]}" 2>/dev/null' EXIT
ended=0
reported=()
while [ $ended -lt ${#list[@]} ]; do  # each one's output as it ends
	wait -n "${pids[@]}" 2>/dev/null
	for k in "${!list[@]}"; do
		[ -n "${reported[$k]:-}" ] && continue
		kill -0 "${pids[$k]}" 2>/dev/null && continue
		wait "${pids[$k]}" || failed=1
		cat "$WORK/${list[$k]}.out"
		reported[$k]=1 ended=$((ended + 1))
	done
done
exit $failed
