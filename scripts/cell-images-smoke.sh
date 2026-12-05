#!/bin/sh
# Smoke-test a locally built cell image.
# Usage: scripts/cell-images-smoke.sh <image> <dockerfile>
# Does not publish host ports (the model server on :8000 must stay untouched).
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: $0 <image> <dockerfile>" >&2
    exit 64
fi

img=$1
df=$2

if [ ! -f "$df" ]; then
    echo "smoke: dockerfile not found: $df" >&2
    exit 64
fi

ver=$(awk '
    toupper($1) == "FROM" && $2 ~ /^python:[0-9]/ {
        split($2, a, ":")
        split(a[2], b, "-")
        print b[1]
        exit
    }
' "$df")

case "$ver" in
    [0-9]*.[0-9]*) ;;
    *)
        echo "smoke: could not parse python version from $df" >&2
        exit 1
        ;;
esac

maj=${ver%.*}
min=${ver#*.}

echo "smoke: $img expects python ${maj}.${min} from $df"

docker run --rm --entrypoint python "$img" -c \
    "import sys
v = sys.version_info
assert (v.major, v.minor) == ($maj, $min), v
print('python', v.major, v.minor, 'ok')"

# Identify the image by dockerfile path, not the tag name.
case "$df" in
    *stub-model*)
        cid=$(docker run -d --init "$img")
        cleanup() { docker rm -f "$cid" >/dev/null 2>&1 || true; }
        trap cleanup EXIT
        i=0
        until docker exec "$cid" python -c \
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" \
            >/dev/null 2>&1; do
            i=$((i + 1))
            if [ "$i" -ge 20 ]; then
                echo "smoke: stub-model healthz failed after 20s" >&2
                docker logs "$cid" >&2 || true
                exit 1
            fi
            sleep 1
        done
        echo "smoke: stub-model healthz ok"
        ;;
    *worker*)
        docker run --rm --entrypoint python "$img" -c \
            "import sys
sys.path.insert(0, '/opt/factory')
import factory
import openai
import yaml
import strands
print('imports ok', factory.__file__)"
        echo "smoke: worker imports ok"
        ;;
    *)
        echo "smoke: unknown dockerfile $df" >&2
        exit 64
        ;;
esac
