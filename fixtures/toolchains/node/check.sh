set -eu
npm install --ignore-scripts --no-audit --no-fund
node --check check.cjs
node check.cjs
