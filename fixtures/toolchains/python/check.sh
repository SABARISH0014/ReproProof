set -eu
python -m pip install --require-hashes --no-cache-dir --disable-pip-version-check --only-binary=:all: --no-deps -r requirements.txt
python -m compileall -q verify_six.py
python verify_six.py
