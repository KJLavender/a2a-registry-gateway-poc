#!/bin/sh
# Build the docker image a2a-poc-bifrost:<version>: Bifrost with the PoC's plugin (bifrost/plugin) compiled in.
# Needs Docker and git; on Windows run it inside WSL. The Go build runs in a golang container (Bifrost uses
# cgo for SQLite), with the module and build caches kept in docker volumes so rebuilds are quick.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
TAG=${BIFROST_TAG:-transports/v2.9.1}
VERSION=${TAG#transports/}
IMAGE=${POC_BIFROST_IMAGE:-a2a-poc-bifrost:$VERSION}
WORK=${BIFROST_WORK:-$HOME/.cache/a2a-poc-bifrost}  # on WSL keep this off /mnt/c: the build is much faster

mkdir -p "$WORK"
if [ ! -d "$WORK/src/.git" ]; then
  git clone --quiet --depth 1 --branch "$TAG" https://github.com/maximhq/bifrost.git "$WORK/src"
fi
git -C "$WORK/src" checkout --quiet -- .
git -C "$WORK/src" apply "$HERE/register.patch"
rm -rf "$WORK/src/pocauthz" && mkdir -p "$WORK/src/pocauthz"
cp "$HERE/plugin/go.mod" "$HERE/plugin/"*.go "$WORK/src/pocauthz/"
# The web UI is not part of the PoC; the binary embeds a placeholder instead
mkdir -p "$WORK/src/transports/bifrost-http/ui"
echo '<!doctype html><title>Bifrost (A2A PoC build)</title>' > "$WORK/src/transports/bifrost-http/ui/index.html"

mkdir -p "$WORK/out"
docker run --rm -v "$WORK/src:/build" -v "$WORK/out:/out" \
  -v a2a-poc-bifrost-gomod:/go/pkg/mod -v a2a-poc-bifrost-gocache:/root/.cache/go-build \
  -w /build golang:1.27.4-alpine3.24 sh -c '
    set -e
    apk add --no-cache gcc musl-dev sqlite-dev >/dev/null
    rm -f go.work go.work.sum
    go work init ./core ./framework ./transports ./pocauthz
    for p in ./plugins/*/; do [ -f "$p/go.mod" ] && go work use "$p"; done
    (cd pocauthz && go vet ./...)
    cd transports
    CGO_ENABLED=1 go build -trimpath -tags sqlite_static \
      -ldflags "-s -w -extldflags -static -X main.Version='"$VERSION"'-a2a-poc" \
      -o /out/bifrost-http ./bifrost-http'

cp "$HERE/Dockerfile" "$WORK/out/Dockerfile"
docker build --quiet --build-arg "BASE=maximhq/bifrost:$VERSION" -t "$IMAGE" "$WORK/out"
echo "built $IMAGE"
