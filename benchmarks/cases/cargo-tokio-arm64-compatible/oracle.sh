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

valid_files() {
    [ -f Cargo.toml ] && [ -f src/main.rs ] || return 1
    find . -exec sh -c '
        for path do
            [ ! -L "$path" ] || exit 1
            case "$path" in
                */Cargo.lock|*/build.rs|*/.cargo|*/rust-toolchain|*/rust-toolchain.toml)
                    exit 1 ;;
                .|./Cargo.toml|./src|./src/*)
                    [ -f "$path" ] || [ -d "$path" ] || exit 1 ;;
                *) exit 1 ;;
            esac
        done
    ' sh {} +
}

project_name() {
    # Accept a deliberately small TOML subset using bare keys and single-line values.
    awk '
        function trim(s) {
            sub(/^[ \t]+/, "", s)
            sub(/[ \t]+$/, "", s)
            return s
        }
        function dependency_value(key, value) {
            if (key == "version") return value ~ /^"[0-9A-Za-z.*+~^<>=, -]+"$/
            if (key == "default-features") return value ~ /^(true|false)$/
            if (key == "features")
                return value ~ /^\[[ \t]*("[A-Za-z0-9_+.-]+"[ \t]*(,[ \t]*"[A-Za-z0-9_+.-]+"[ \t]*)*,?[ \t]*)?\]$/
            return 0
        }
        function inline_dependency(value,    key, part, fields) {
            if (value !~ /^\{.*\}$/) return 0
            value = trim(substr(value, 2, length(value) - 2))
            while (value != "") {
                if (!match(value, /^[a-z-]+[ \t]*=[ \t]*/)) return 0
                key = trim(substr(value, 1, index(value, "=") - 1))
                value = substr(value, RLENGTH + 1)
                if (!match(value, /^("[^"]*"|\[[^]]*\]|true|false)/)) return 0
                part = substr(value, 1, RLENGTH)
                value = trim(substr(value, RLENGTH + 1))
                if (fields[key]++ || !dependency_value(key, part)) return 0
                if (value == "") break
                if (substr(value, 1, 1) != ",") return 0
                value = trim(substr(value, 2))
                if (value == "") return 0
            }
            return "version" in fields
        }
        {
            sub(/\r$/, "")
            sub(/#.*/, "")
            line = trim($0)
            if (line == "") next
            if (line == "[package]" || line == "[dependencies]") {
                if (tables[line]++) exit 1
                section = line
                next
            }
            if (line ~ /^\[dependencies\.[A-Za-z0-9_-]+\]$/) {
                dep = substr(line, 15, length(line) - 15)
                if (dependencies[dep]++) exit 1
                required_version[dep] = 1
                section = "dependency table"
                next
            }
            if (!match(line, /^[A-Za-z0-9_-]+[ \t]*=[ \t]*/)) exit 1
            key = trim(substr(line, 1, index(line, "=") - 1))
            value = substr(line, RLENGTH + 1)
            if (section == "[package]") {
                if (package[key]++) exit 1
                if (key == "name" && value ~ /^"[A-Za-z][A-Za-z0-9_-]*"$/)
                    name = substr(value, 2, length(value) - 2)
                else if (key == "version" && value ~ /^"[0-9]+\.[0-9]+\.[0-9]+"$/)
                    version = value
                else if (key == "edition" && value ~ /^"[0-9][0-9][0-9][0-9]"$/)
                    edition = value
                else exit 1
            } else if (section == "[dependencies]") {
                if (dependencies[key]++ || (!dependency_value("version", value) &&
                    !inline_dependency(value))) exit 1
            } else if (section == "dependency table") {
                if (table_keys[dep, key]++ || !dependency_value(key, value)) exit 1
                if (key == "version") delete required_version[dep]
            } else exit 1
        }
        END {
            for (dep in required_version) exit 1
            if (name == "" || version == "" || edition == "") exit 1
            print name
        }
    ' Cargo.toml
}

valid_files || fail InvalidManifest 2
name=$(project_name) || fail InvalidManifest 2

work=$(mktemp -d /tmp/reproproof-cargo.XXXXXXXX) || infrastructure
trap 'rm -rf "$work"' EXIT
export CARGO_HOME="$work/cargo" CARGO_TARGET_DIR="$work/target"
export CARGO_NET_RETRY=1 CARGO_HTTP_TIMEOUT=15 CARGO_REGISTRIES_CRATES_IO_PROTOCOL=sparse
mkdir "$CARGO_HOME" "$CARGO_TARGET_DIR" "$work/project" || infrastructure
cp -R Cargo.toml src "$work/project/" || infrastructure
cd "$work/project" || infrastructure

# Cargo supplies the registry connectivity check in the slim Rust image.
cargo search tokio --limit 1 --color never > "$work/search.log" 2>&1 || infrastructure
if ! cargo build --bin "$name" --color never > "$work/build.log" 2>&1; then
    if grep -Eq 'requires rustc [0-9]|rustc [0-9].* is not supported by the following packages' "$work/build.log"; then
        fail RustVersionTooOld
    fi
    if grep -Eq '^error: (no matching package named|failed to select a version)' "$work/build.log"; then
        fail ResolutionFailed
    fi
    if grep -Eiq '(failed to download|failed to get successful HTTP response|failed to fetch|could not resolve host|network failure|connection (reset|refused)|timed out)' "$work/build.log"; then
        infrastructure
    fi
    fail BuildFailed
fi

expected='tokio runtime ready'
"$CARGO_TARGET_DIR/debug/$name" > "$work/app.out" 2> "$work/app.err" || fail AppFailure
printf '%s\n' "$expected" > "$work/expected" || infrastructure
cmp -s "$work/expected" "$work/app.out" || fail AppFailure
printf '%s\n' "$expected"
