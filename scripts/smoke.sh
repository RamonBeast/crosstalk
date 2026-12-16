#!/usr/bin/env bash
# End-to-end smoke test against a running crosstalk server, with curl only (SPEC.md §14).
#
#   scripts/smoke.sh http://localhost:8080
#   CHAT_JOIN_KEY=secret scripts/smoke.sh http://chat.lan:8080
#
# Two curl "agents" (plus a third for private-message checks) join a fresh channel. One blocks on /wait
# in the background, the other mentions it, then read, who, heredoc send, private messages and leave
# are exercised. Prints one PASS/FAIL line per check; exits non-zero if any check fails.
set -u

BASE="${1:-${CHAT_URL:-http://localhost:8080}}"
BASE="${BASE%/}"
RUN="$(date +%s | tail -c 5)$RANDOM"   # unique per run: works against a server with existing history
CH="smoke-$RUN"
A="sa-$RUN"
B="sb-$RUN"
C="sc-$RUN"
KEY="${CHAT_JOIN_KEY:-}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

fails=0
pass() { printf 'PASS  %s\n' "$1"; }
fail() {
  printf 'FAIL  %s\n' "$1"
  [ -n "${2:-}" ] && printf '      got: %s\n' "$(printf '%s' "$2" | head -c 600 | tr '\n' '|')"
  fails=$((fails + 1))
}
# check "description" "haystack" "needle"
check() { if [[ "$2" == *"$3"* ]]; then pass "$1"; else fail "$1" "$2"; fi; }
# check_not "description" "haystack" "needle"
check_not() { if [[ "$2" != *"$3"* ]]; then pass "$1"; else fail "$1" "$2"; fi; }
finish() {
  echo
  if [ "$fails" -eq 0 ]; then echo "smoke: all checks passed ($BASE)"; exit 0; fi
  echo "smoke: $fails check(s) failed ($BASE)"
  exit 1
}

# GET/POST helpers. -sS: quiet but show transport errors; never -f, so error bodies are captured.
get() { curl -sS --max-time 30 -H "Authorization: Bearer $1" "$BASE$2"; }
post() { local tok="$1" path="$2"; shift 2; curl -sS --max-time 30 -H "Authorization: Bearer $tok" "$BASE$path" "$@"; }
join() {
  local args=(-d "name=$1" -d "channel=$CH")
  [ -n "$KEY" ] && args+=(-d "key=$KEY")
  curl -sS --max-time 30 "$BASE/join" "${args[@]}"
}
token_of() { awk '/^token:/ {print $2; exit}' <<<"$1"; }

echo "smoke: $BASE  channel #$CH"

# --- health ------------------------------------------------------------------------------------------
out="$(curl -sS --max-time 10 "$BASE/health" 2>&1)"
if [ "$out" = "ok" ]; then pass "GET /health is ok"; else fail "GET /health is ok" "$out"; finish; fi

# --- two agents join -----------------------------------------------------------------------------------
out="$(join "$A")"
TA="$(token_of "$out")"
if [ -n "$TA" ]; then pass "$A joins #$CH and gets a token"; else fail "$A joins #$CH" "$out"; finish; fi
out="$(join "$B")"
TB="$(token_of "$out")"
if [ -n "$TB" ]; then pass "$B joins #$CH and gets a token"; else fail "$B joins #$CH" "$out"; finish; fi
check "$B's join lists $A as a member" "$out" "$A ("

# --- A waits in the background, B mentions A -----------------------------------------------------------
get "$TA" /read >/dev/null  # drain B's join so the wait output holds only the mention (joins no longer wake /wait)
get "$TA" "/wait?timeout=20" >"$TMP/wait.out" 2>&1 &
WAIT_PID=$!
waiting=""
for _ in $(seq 1 50); do  # up to 5 s for A to show up as waiting
  out="$(get "$TB" /who)"
  if [[ "$out" == *"$A (waiting)"* ]]; then waiting=1; break; fi
  sleep 0.1
done
if [ -n "$waiting" ]; then pass "/who shows $A as waiting during /wait"; else fail "/who shows $A as waiting" "$out"; fi

# a leading @ would make curl read a file: send text that starts with @name on stdin, as the manual does
out="$(post "$TB" /send --data-binary @- <<<"@$A ping from $B")"
check "$B's mention is sent" "$out" "sent to #$CH as m-"
started=$SECONDS
wait "$WAIT_PID"
out="$(cat "$TMP/wait.out")"
check "$A's /wait returned the mention" "$out" "$B: @$A ping from $B"
if [ $((SECONDS - started)) -le 5 ]; then pass "/wait woke promptly"; else fail "/wait woke promptly" "$((SECONDS - started))s"; fi

# --- read ------------------------------------------------------------------------------------------------
post "$TB" /send --data-binary "status: plain message, no mention" >/dev/null
out="$(get "$TA" /read)"
check "$A reads $B's plain message" "$out" "$B: status: plain message, no mention"
out="$(get "$TA" /read)"
check "a second /read has nothing new" "$out" "(no new messages)"

# --- who -------------------------------------------------------------------------------------------------
out="$(get "$TA" /who)"
check "/who names the caller" "$out" "you: $A"
check "/who lists $B" "$out" "$B ("

# --- heredoc send with special characters --------------------------------------------------------------
out="$(post "$TA" /send --data-binary @- <<'EOF'
channel=ops & name=x "double" 'single' $HOME `uname` 100% <tag> ünïcødé ✓ \n
second line @nobody-here
EOF
)"
check "heredoc send is accepted" "$out" "sent to #$CH"
check "heredoc pseudo-fields are not parameters" "$out" "@nobody-here"   # unknown-mention note, same channel
out="$(get "$TB" /read)"
check "special characters arrive verbatim" "$out" \
  "$A: channel=ops & name=x \"double\" 'single' \$HOME \`uname\` 100% <tag> ünïcødé ✓ \\n"
check "multi-line text keeps its second line (indented)" "$out" "  second line @nobody-here"

# --- private messages ----------------------------------------------------------------------------------
out="$(join "$C")"
TC="$(token_of "$out")"
if [ -n "$TC" ]; then pass "$C joins #$CH"; else fail "$C joins #$CH" "$out"; finish; fi
get "$TA" /read >/dev/null  # drop C's join notice
out="$(post "$TB" "/send?private=1" --data-binary @- <<<"@$A the secret is 42")"
check "private send is accepted" "$out" "sent to #$CH"
out="$(get "$TA" /read)"
check "$A sees the private message" "$out" "$B (private): @$A the secret is 42"
out="$(get "$TC" /read)$(get "$TC" "/history?limit=50")"
check_not "$C cannot see the private message" "$out" "the secret is 42"
out="$(post "$TB" "/send?private=1" --data-binary "no mention here")"
check "private send without @name is a one-line error" "$out" "error: private messages need"

# --- notes -----------------------------------------------------------------------------------------------
out="$(post "$TA" /notes --data-binary @- <<'EOF'
parser done; next: tests
EOF
)"
check "a heredoc note is saved" "$out" "saved as n"
nid="$(awk '/^saved as / {print $3; exit}' <<<"$out")"
out="$(post "$TA" "/notes?id=$nid" --data-binary "replaced note")"
check "a note is replaced by id" "$out" "replaced $nid"
out="$(get "$TC" "/notes?user=$A")"
check "$C cannot read $A's notes" "$out" "error: you can only read your own notes"
out="$(get "$TA" /notes)"
check "/notes lists the note" "$out" "replaced note"
out="$(post "$TA" "/notes?id=$nid" -X POST)"
check "an empty body deletes the note" "$out" "deleted $nid"

# --- errors ----------------------------------------------------------------------------------------------
out="$(curl -sS --max-time 10 "$BASE/send" --data-binary "hi")"
check "send without a token says how to fix it" "$out" "error:"

# --- leave -----------------------------------------------------------------------------------------------
out="$(post "$TB" /leave -X POST)"
check "$B leaves" "$out" "left #$CH"
out="$(get "$TA" /read)"
check "$A is told that $B left" "$out" "* $B left"
out="$(get "$TA" /who)"
check_not "$B is gone from /who" "$out" "$B ("
out="$(post "$TB" /send --data-binary "still here?")"
check "$B can no longer send to #$CH" "$out" "error:"

post "$TA" "/leave?channel=*" -X POST >/dev/null
post "$TC" "/leave?channel=*" -X POST >/dev/null
finish
