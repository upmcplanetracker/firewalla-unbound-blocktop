#!/usr/bin/env bash
# image_test.sh IMAGE: check a finished image under the restrictions compose.yaml documents.
set -euo pipefail
image=$1
tests=$(cd "$(dirname "$0")" && pwd)
run=(docker run --user 1000:1000 --read-only --tmpfs /tmp --cap-drop ALL
  --security-opt no-new-privileges)

echo "== a missing setting stops it with exit code 2"
rc=0
"${run[@]}" --rm "$image" check-config || rc=$?
test "$rc" -eq 2

echo "== user, writable folders, ssh"
"${run[@]}" --rm --entrypoint sh "$image" \
  -c 'id -u && id -g && touch /data/db/w /data/logs/w && ssh -V && getent passwd 1000'

echo "== no zombies, with the app running as it does in production"
"${run[@]}" -d --name blocktop-test -v "$tests:/tests:ro" \
  -e PATH=/tests/fake_ssh:/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
  -e FW_HOST=192.0.2.1 -e FW_SSH_KEY=/tests/fake_ssh/ssh -e FW_KNOWN_HOSTS=/tests/fake_ssh/ssh \
  "$image" >/dev/null
trap 'docker logs --tail 5 blocktop-test; docker rm -f blocktop-test >/dev/null' EXIT
docker exec blocktop-test python /tests/zombie_cycles.py

echo "== stops cleanly when asked to"
docker stop --time 25 blocktop-test >/dev/null
test "$(docker inspect -f '{{.State.ExitCode}}' blocktop-test)" = 0
