set -eu
if [ "${1:-}" = "--setup" ]; then
    if [ ! -f requirements-tools.txt ]; then
        printf '%s\n' 'Generate the S4 C++ hashed requirements file as documented in docs/decisions.md.' >&2
        exit 1
    fi
    python -m venv /tmp/s4-toolchain
    /tmp/s4-toolchain/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-tools.txt
    exit 0
fi
export PATH="/tmp/s4-toolchain/bin:$PATH"
conan profile detect
conan install . --output-folder=build --build=never -s build_type=Release
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_TOOLCHAIN_FILE=conan_toolchain.cmake
cmake --build build --parallel 2
./build/check_fixture
