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
    pattern='boost-ext-ut/[0-9]+\.[0-9]+\.[0-9]+'
    count=$(grep -Ecx "$pattern" conanfile.txt) && [ "$count" = 1 ] || return 1
    requirement=$(grep -Ex "$pattern" conanfile.txt) || return 1
    # Compare raw bytes, including the final newline, under Git Bash as well.
    printf '%s\n' '[requires]' "$requirement" '' '[generators]' CMakeDeps CMakeToolchain \
        > "$work/allowed-conanfile.txt" || infrastructure
    cmp -s conanfile.txt "$work/allowed-conanfile.txt"
}

[ -f conanfile.txt ] || fail InvalidManifest 2
work=$(mktemp -d /tmp/reproproof-conan-case.XXXXXXXX) || infrastructure
trap cleanup 0
valid_manifest || fail InvalidManifest 2

oracle_dir=$(CDPATH= cd -P "$(dirname "$0")" && pwd) || infrastructure
cp conanfile.txt "$work/conanfile.txt" || infrastructure
cd "$work" || infrastructure
for name in $(env | sed -n -e 's/^\(CONAN_[A-Za-z0-9_]*\)=.*/\1/p' \
    -e 's/^\(PIP_[A-Za-z0-9_]*\)=.*/\1/p'); do
    unset "$name"
done
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PIP_CONFIG_FILE=/dev/null
export PYTHONDONTWRITEBYTECODE=1 CONAN_HOME="$work/conan"

python -m venv "$work/tools" > "$work/setup.log" 2>&1 || infrastructure
"$work/tools/bin/python" -m pip install -q --require-hashes --only-binary=:all: \
    -r "$oracle_dir/requirements-tools.txt" >> "$work/setup.log" 2>&1 || infrastructure

if ! "$work/tools/bin/conan" install . --build=never "--output-folder=$work/out" \
    "-pr:h=$oracle_dir/gnu17.profile" "-pr:b=$oracle_dir/gnu17.profile" \
    > "$work/build.log" 2>&1; then
    if grep -Fq 'There are invalid packages' "$work/build.log" &&
        grep -Eiq 'Invalid:.*(required C\+\+ standard|cppstd)' "$work/build.log"; then
        fail ConanInvalidPackage
    fi
    if grep -Fq 'Missing binary' "$work/build.log"; then
        fail ConanMissingBinary
    fi
    # A client HTTP error other than 429 does not establish a network outage.
    status_prefix='(^[[:space:]]*|ERROR:[[:space:]]*|status( code)?:?[[:space:]]*|HTTP(/[0-9.]+)?:?[[:space:]]*)'
    status_end='([[:space:]:,)]|$)'
    if grep -Eiv "${status_prefix}4([013-9][0-9]|2[0-8])${status_end}" "$work/build.log" |
        grep -Eiq "Temporary failure in name resolution|Name or service not known|Network is unreachable|No route to host|Max retries exceeded|Connection (refused|reset|aborted)|timed out|Unable to connect to remote|ConnectionError|ReadTimeout|SSL|certificate verify failed|${status_prefix}(5[0-9]{2}|429)${status_end}"; then
        infrastructure
    fi
    fail UnclassifiedBuildFailure
fi

[ -f "$work/out/conan_toolchain.cmake" ] || fail AppFailure
for config in "$work/out/"*-config.cmake "$work/out/"*Config.cmake; do
    if [ -f "$config" ]; then
        printf 'conan resolved\n'
        exit 0
    fi
done
fail AppFailure
