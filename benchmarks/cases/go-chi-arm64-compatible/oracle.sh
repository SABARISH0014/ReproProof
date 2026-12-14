#!/bin/sh
set -eu
export LC_ALL=C

fail() {
    printf 'REPROPROOF_FAILURE_CLASS=%s\n' "$1"
    exit "${2:-1}"
}

infrastructure() {
    printf 'INFRASTRUCTURE_ERROR\n'
    exit 75
}

cleanup() {
    chmod -R u+w "$work" 2>/dev/null || true
    rm -rf "$work" 2>/dev/null || true
}

valid_manifest() {
    [ -f go.mod ] && [ -f main.go ] || return 1
    # Git Bash grep can strip carriage returns when reading a file.
    cr=$(printf '\r')
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            *"$cr"*) return 1 ;;
        esac
    done < go.mod
    module='module example\.com/reproproof/chicase'
    language='go 1\.22(\.[0-9]+)?'
    dependency='require github\.com/go-chi/chi/v5 v[0-9]+\.[0-9]+\.[0-9]+'
    if grep -Eqv "^($module|$language|$dependency)?$" go.mod; then
        return 1
    fi
    for directive in "$module" "$language" "$dependency"; do
        count=$(grep -Ec "^$directive$" go.mod) && [ "$count" = 1 ] || return 1
    done
}

valid_manifest || fail InvalidManifest 2

work=$(mktemp -d /tmp/reproproof-go.XXXXXXXX) || infrastructure
trap cleanup 0
export GOTOOLCHAIN=local GOFLAGS="-mod=mod -modcacherw" CGO_ENABLED=0 GOENV=off GOWORK=off
export GOCACHE="$work/cache" GOMODCACHE="$work/modules" GOPATH="$work/gopath"
export GOPROXY=https://proxy.golang.org
unset GOSUMDB GONOSUMDB GONOPROXY GOPRIVATE

mkdir "$GOCACHE" "$GOMODCACHE" "$GOPATH" "$work/project" || infrastructure
cp go.mod main.go "$work/project/" || infrastructure
cd "$work/project" || infrastructure

go version > "$work/version.log" 2>&1 || infrastructure
if ! go build -o "$work/app" . > "$work/build.log" 2>&1; then
    if grep -Eq 'requires go >= [0-9]|requires go [^;]*running go ' "$work/build.log"; then
        fail GoVersionTooOld
    fi
    if grep -Eq 'TLS handshake' "$work/build.log" ||
        grep -Eiq 'dial (tcp|udp)|i/o timeout|x509:|context deadline exceeded|no such host|connection (refused|reset)|proxyconnect|5[0-9][0-9] (Internal Server Error|Bad Gateway|Service Unavailable|Gateway Timeout)|https?://.* (5[0-9][0-9]|429)([[:space:]]|$)|sum(db|\.golang\.org).*(unreachable|unavailable)' "$work/build.log"; then
        infrastructure
    fi
    fail UnclassifiedBuildFailure
fi

expected='chi router ready'
"$work/app" > "$work/app.out" 2> "$work/app.err" || fail AppFailure
printf '%s\n' "$expected" > "$work/expected" || infrastructure
cmp -s "$work/expected" "$work/app.out" || fail AppFailure
printf '%s\n' "$expected"
