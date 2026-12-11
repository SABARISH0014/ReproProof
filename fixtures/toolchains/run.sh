#!/bin/sh
set -eu
marker_token="$2"

marker() {
    printf '%s %s %s\n' "$marker_token" "$1" "$2"
}

version() {
    tool="$1"
    shift
    if output=$("$@" 2>&1); then
        marker S4_VERSION "$tool=$(printf '%s\n' "$output" | head -n 1)"
    fi
}

marker S4_MACHINE "$(uname -m)"
case "$1" in
    python) version python python --version; version pip python -m pip --version ;;
    node) version node node --version; version npm npm --version ;;
    rust) version rustc rustc --version; version cargo cargo --version ;;
    go) version go go version ;;
    maven) version java java -version; version mvn mvn -B -Dstyle.color=never -version ;;
    cpp)
        version gcc gcc --version
        version python python --version
        version pip python -m pip --version
        ;;
    *) exit 2 ;;
esac

start=$(date +%s%N)
status=0
if [ "$1" = cpp ]; then
    sh /fixture/check.sh --setup || status=$?
    if [ "$status" -eq 0 ]; then
        version cmake /tmp/s4-toolchain/bin/cmake --version
        version conan /tmp/s4-toolchain/bin/conan --version
    fi
fi
if [ "$status" -eq 0 ]; then
    sh /fixture/check.sh || status=$?
fi
end=$(date +%s%N)
marker S4_FIXTURE_NS "$((end - start))"
exit "$status"
