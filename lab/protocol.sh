#!/bin/bash
# What official engines tell each other in situations aceclient never puts them
# in: the measurements behind docs/protocolo.md. Every message comes from an
# official engine; the engines' own protocol log is what is checked.
#
#   lab/protocol.sh [seek|seek_none|relay|range|versions|hls|hls_old|all]
#
#   seek       a client goes 60 s back and then to live: SEEK, SEEKRESP, CHANGEPOS
#   seek_none  it asks for a time nobody has: an empty SEEKRESP, and live after 5 s
#   relay      only the emitter has that time, and the client isn't connected to
#              it: the answer comes through another client (UNICAST_V2)
#   range      far behind live with its source frozen: the engine's search by
#              piece goes out labelled as a search by time, and gets no answer
#   versions   which form of the notices each engine version is sent
#   hls        two clients of one HLS channel share the downloads
#   hls_old    a segment already out of the playlist: SEEKPOS, SEEKPOSRESP
#
# Needs the engine (lab/run.sh plain downloads it) and, for hls*, ffmpeg. They
# run at once, in about 4 minutes; LAB_SERIAL=1: one after another.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(dirname "$HERE")
WORK=${LAB_DIR:-$HERE/work}
ENGINE=$WORK/engine
export BOOT=boot_debug.py
PGROUPS=()

say() { echo "protocol: $*"; }
spawn() {  # DIR LOG COMMAND...: in a process group of its own
	local dir=$1 log=$2
	shift 2
	setsid bash -c 'cd "$1" && shift && exec "$@"' _ "$dir" "$@" >"$log" 2>&1 &
	PGROUPS+=($!)
}
stop_all() {
	local g
	for g in "${PGROUPS[@]}"; do kill -TERM -- "-$g" 2>/dev/null; done
	[ ${#PGROUPS[@]} -gt 0 ] && sleep 3
	for g in "${PGROUPS[@]}"; do kill -KILL -- "-$g" 2>/dev/null; done
	PGROUPS=()
}
trap stop_all EXIT

# expect LOG REGEX: it is there; refuse LOG REGEX: it is not
expect() { grep -Eq -- "$2" "$1" || { say "missing in $1: $2"; return 1; }; }
refuse() { ! grep -Eq -- "$2" "$1" || { say "unexpected in $1: $2"; return 1; }; }

# ports from $P: test stream, tracker, emitter, web server; client N from +10, +20, +30
emitter() {  # [tracker options]
	mkdir -p "$RUN"/src/{state,cache,pub} "$RUN/www"
	E=$RUN/emitter.log
	spawn "$RUN" "$RUN/stream.log" python3 "$HERE/tsgen.py" serve "$P"
	spawn "$RUN" "$RUN/tracker.log" python3 "$HERE/tracker.py" $((P + 1)) "127.0.0.1:$((P + 2))" "$@"
	spawn "$RUN/src" "$E" "$HERE/engine.sh" "$ENGINE" --stream-source-node \
		--name test --title Test --quality SD --category sport \
		--source "http://127.0.0.1:$P/stream.ts" --bitrate "$(python3 "$HERE/tsgen.py" bitrate)" \
		--state-dir "$RUN/src/state" --cache-dir "$RUN/src/cache" --publish-dir "$RUN/src/pub" \
		--pid-file-dir "$RUN/src" --port $((P + 2)) --skip-internal-tracker \
		-t "http://127.0.0.1:$((P + 1))/announce"
	EMITTER=${PGROUPS[-1]}
	local i
	for i in $(seq 60); do
		ACELIVE=$(ls "$RUN"/src/pub/*.acelive 2>/dev/null | head -1)
		[ -n "$ACELIVE" ] && break
		sleep 2
	done
	[ -n "$ACELIVE" ] || { say "the emitter published nothing; see $E"; return 1; }
	cp "$ACELIVE" "$RUN/www/test.acelive"
	spawn "$RUN/www" "$RUN/www.log" python3 -m http.server $((P + 3)) --bind 127.0.0.1
}
limit() { curl -s -m 5 "http://127.0.0.1:$((P + 2))/app/update?$1" | grep -q '"success": true'; }

client() {  # N: official client N, not playing yet; its log in $RUN/cN.log
	local d=$RUN/c$1
	mkdir -p "$d/state" "$d/cache"
	spawn "$d" "$d.log" "$HERE/engine.sh" "$ENGINE" --client-console --port $((P + 10 + $1)) \
		--api-port $((P + 20 + $1)) --http-port $((P + 30 + $1)) --state-dir "$d/state" --cache-dir "$d/cache"
	timeout 90 bash -c "until curl -s -m 2 'http://127.0.0.1:$((P + 30 + $1))/webui/api/service?method=get_version' >/dev/null; do sleep 1; done" ||
		{ say "client $1 didn't start; see $d.log"; return 1; }
}
answer() {  # N PATH FILE FIELD: client N opens FILE of the web server; a field of its answer
	[ -f "$RUN/c$1.json" ] || curl -s -m 40 "http://127.0.0.1:$((P + 30 + $1))/ace/$2?url=http://127.0.0.1:$((P + 3))/$3&format=json" >"$RUN/c$1.json"
	python3 -c "import json, sys; print(json.load(open(sys.argv[1]))['response'][sys.argv[2]])" "$RUN/c$1.json" "$4"
}
play() {  # N: client N plays until the scenario ends
	local url
	url=$(answer "$1" getstream test.acelive playback_url) || return 1
	spawn "$RUN" /dev/null curl -sL "$url" -o /dev/null
}
seek() {  # N POS: client N goes to that time (-1: live)
	curl -s -m 5 "$(answer "$1" getstream test.acelive command_url)?method=liveseek&pos=$2" | grep -q '"ok"'
}
ago() { echo $(($(date +%s) - $1)); }

# aceclient SECS LOG [CODE]: introducing itself as engine version CODE; the log
# says "GOT <message>" at the first of each kind
aceclient() {
	spawn "$REPO" "$2" timeout "$1" uv run -q --frozen python -c "
import sys
from aceclient import connections, main, peer, swarm, wire
names, seen, handle = wire.MSG_NAMES | wire.UNUSED_NAMES, set(), peer.Peer.on_message
def on_message(self, m):
    if m and m[0] not in seen:
        seen.add(m[0])
        print('GOT', names.get(m[0], m[0]), file=sys.stderr, flush=True)
    return handle(self, m)
peer.Peer.on_message = on_message
if ${3:-0}:  # as 3.0.3 it is cut off for a MYINFO or REQUEST of today's length: none sends them
    send = peer.Peer.send
    peer.Peer.send = lambda self, k, payload=b'': k in (wire.MYINFO, wire.REQUEST) or send(self, k, payload)
connections.ANNOUNCE_EVERY = connections.ANNOUNCE_RETRY = 5.0
swarm.ENGINE_CODE = ${3:-swarm.ENGINE_CODE}
sys.argv[0] = 'aceclient'
main()" "$ACELIVE" -o /dev/null -v
}

scenario_seek() {
	emitter && sleep 75 && client 1 && play 1 || return 1
	aceclient 60 "$RUN/aceclient.log"
	sleep 12
	seek 1 "$(ago 60)" || return 1
	sleep 8
	seek 1 -1 || return 1
	sleep 5
	expect "$E" "on_seek: pos found" && expect "$E" "send_seek_resp: .* first_timestamp=[1-9]" &&
		expect "$RUN/c1.log" "got_seek_response: hook" &&
		expect "$E" "Got CHANGEPOS" || return 1
	[ "$(grep -c "Got CHANGEPOS" "$E")" -eq 2 ] || { say "not one CHANGEPOS per jump"; return 1; }
	# aceclient got the notice too, and passed it on to nobody
	[ "$(grep -c 'got_broadcast: sender=.* msg=1 ' "$E")" -eq 1 ] || { say "the notice reached the emitter twice"; return 1; }
}

scenario_seek_none() {
	emitter && client 1 && play 1 || return 1
	sleep 15
	seek 1 "$(ago 1700)" || return 1
	sleep 10
	expect "$E" "on_seek: no data in range" && expect "$RUN/c1.log" "Got SEEKRESP .* bitfield_length=0 " &&
		expect "$RUN/c1.log" "seek timed out, go to live" && expect "$E" "Got CHANGEPOS" &&
		expect "$E" "make bitfield: start=" # the emitter answers it with what it has there
}

scenario_relay() {
	emitter --hide-seeds-from $((P + 12)) && limit max_peers=1 && sleep 75 && client 1 && play 1 || return 1
	sleep 15
	client 2 && play 2 || return 1
	sleep 15
	seek 2 "$(ago 95)" || return 1
	sleep 8
	expect "$E" "Got BROADCAST_V2 .* ttl=63/64 .* msg=1 " && expect "$E" "got_broadcast:seek: got data in range" &&
		expect "$RUN/c2.log" "Got UNICAST_V2 .* ttl=63/64 .* msg=1 " &&
		expect "$RUN/c2.log" "start_connection: setting up new to peer: addr=127.0.0.1:$((P + 2)) "
}

scenario_range() {
	emitter && sleep 75 && client 1 && play 1 || return 1
	sleep 5
	limit upload_limit=1 && seek 1 "$(ago 75)" || return 1
	sleep 12
	kill -STOP -- "-$EMITTER"
	local i since
	for i in $(seq 50); do
		grep -q "send_range_request: range_start" "$RUN/c1.log" && break
		sleep 2
	done
	since=$(wc -l <"$E")
	kill -CONT -- "-$EMITTER"
	sleep 8
	tail -n +$((since + 1)) "$E" >"$RUN/emitter-after.log"
	expect "$RUN/c1.log" "send_range_request: range_start" &&
		expect "$RUN/emitter-after.log" "got_broadcast: sender=.* msg=1 " &&
		expect "$RUN/emitter-after.log" "Got REQUEST" && # it is back at work
		refuse "$RUN/emitter-after.log" "init_unicast: dest"
}

scenario_versions() {
	emitter || return 1
	local v
	for v in 3000300 3010000 3021100; do aceclient 25 "$RUN/aceclient-$v.log" $v; done
	sleep 30
	expect "$RUN/aceclient-3000300.log" "^GOT HAVE$" && refuse "$RUN/aceclient-3000300.log" "^GOT BROADCAST" &&
		expect "$RUN/aceclient-3010000.log" "^GOT BROADCAST$" && refuse "$RUN/aceclient-3010000.log" "^GOT BROADCAST_V2$" &&
		expect "$RUN/aceclient-3021100.log" "^GOT BROADCAST_V2$" && refuse "$RUN/aceclient-3021100.log" "^GOT BROADCAST$"
}

hls_source() {  # SEGMENT_SECS ffmpeg options...: $RUN/www/live.m3u8
	command -v ffmpeg >/dev/null || { say "ffmpeg is needed"; return 1; }
	local secs=$1
	shift
	mkdir -p "$RUN/www"
	spawn "$RUN/www" "$RUN/ffmpeg.log" ffmpeg -hide_banner -loglevel warning -re \
		-f lavfi -i testsrc=size=640x360:rate=25 -f lavfi -i sine=frequency=440:sample_rate=48000 \
		-c:v libx264 -preset ultrafast -g 50 -b:v 400k -c:a aac -f hls -hls_time "$secs" "$@" live.m3u8
	spawn "$RUN/www" "$RUN/www.log" python3 -m http.server $((P + 3)) --bind 127.0.0.1
}
hls_play() {
	local url
	url=$(answer "$1" manifest.m3u8 live.m3u8 playback_url) || return 1
	spawn "$RUN" "$RUN/play$1.log" python3 "$HERE/hls_player.py" "$url" 300
}

scenario_hls() {
	hls_source 4 -hls_list_size 8 && client 1 && client 2 && hls_play 1 && hls_play 2 || return 1
	sleep 35
	local gets played
	gets=$(grep -c "GET /.*\.ts" "$RUN/www.log")
	played=$(cat "$RUN"/play?.log | grep -c "^segment")
	say "$played segments played, $gets downloaded from the server"
	# one of them may do all the downloads: then only the other one is told
	cat "$RUN"/c?.log > "$RUN/both.log"
	expect "$RUN/c2.log" "Got HLS_METADATA_PIECE_LIST" && expect "$RUN/both.log" "Got HLS_STARTED_DOWNLOAD" &&
		[ "$played" -ge 12 ] && [ "$gets" -lt "$played" ]  # both download what they start at once
}

scenario_hls_old() {
	hls_source 2 -hls_list_size 4 -hls_flags delete_segments && sleep 9 && client 1 && hls_play 1 || return 1
	sleep 26
	client 2 && hls_play 2 || return 1
	sleep 10
	local list segment
	list=$(curl -sL "$(answer 2 manifest.m3u8 live.m3u8 playback_url)")
	segment=$(grep -v '^#' <<<"$list" | head -1 | sed -E 's#/[0-9]+\.ts#/6.ts#')
	# the engine may say no at once and ask the other one meanwhile: again, like a player
	curl -sf -m 10 --retry 5 --retry-delay 1 --retry-all-errors -o "$RUN/old.ts" "$segment" || { say "no old segment"; return 1; }
	expect "$RUN/c1.log" "Got SEEKPOS .*index=6 " && expect "$RUN/c2.log" "Got SEEKPOSRESP .*index=6 " &&
		expect "$RUN/c2.log" "got_unicast: got seekpos resp" && [ -s "$RUN/old.ts" ]
}

run() {  # NAME K
	RUN=$WORK/protocol/$1 P=$((11000 + 100 * $2))
	rm -rf "$RUN" && mkdir -p "$RUN"
	local result=FAIL
	"scenario_$1" && result=PASS
	stop_all
	say "$1: $result (logs in $RUN)"
	[ $result = PASS ]
}

all=(seek seek_none relay range versions hls hls_old)
what=${1:-all}
if [ "$what" = all ]; then list=("${all[@]}")
elif [[ " ${all[*]} " == *" $what "* ]]; then list=("$what")
else sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 2; fi
[ -x "$ENGINE/acestreamengine" ] || { say "no engine in $ENGINE: run lab/run.sh plain first"; exit 2; }

failed=0 pids=()
for k in "${!all[@]}"; do  # each has its own ports, whichever are run
	[[ " ${list[*]} " == *" ${all[$k]} "* ]] || continue
	(PGROUPS=() && trap stop_all EXIT && run "${all[$k]}" "$k") &
	pids+=($!)
	[ -n "${LAB_SERIAL:-}" ] && { wait $! || failed=1; }
done
for p in "${pids[@]}"; do wait "$p" || failed=1; done
exit $failed
