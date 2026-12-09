#!/usr/bin/env bash
# Run locally what CI (.github/workflows/check.yml) runs: py_compile + unittest on python3.10 (when
# installed) and python3, a betterleaks scan of the branch's commits, and actionlint. A missing
# optional tool is reported as skipped. Exit 1 when any check fails.
# Usage: ./check.sh [base]   (base for the secret scan, default origin/main)
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
base="${1:-origin/main}"
failed=()
skipped=()

step() { printf '\n== %s\n' "$1"; }
run() {  # run <name> <cmd...>
  local name="$1"; shift
  step "$name"
  "$@" || failed+=("$name")
}

seen=""
for py in python3.10 python3; do
  if ! command -v "$py" >/dev/null; then
    skipped+=("$py (not installed)")
    continue
  fi
  version="$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  case " $seen " in *" $version "*) continue ;; esac
  seen="$seen $version"
  run "py_compile (Python $version)" "$py" -m py_compile agentkit/*.py
  run "unittest (Python $version)" "$py" -m unittest discover -s tests
done
case " $seen " in *" 3.10 "*) ;; *) skipped+=("tests on Python 3.10 (python3.10 not installed)") ;; esac

if command -v betterleaks >/dev/null; then
  run "betterleaks ($base..HEAD)" betterleaks git --no-banner --redact --log-opts="-m $base..HEAD" .
else
  skipped+=("secret scan (betterleaks not installed)")
fi

if command -v actionlint >/dev/null; then
  run "actionlint" actionlint
else
  skipped+=("actionlint (not installed)")
fi

step "summary"
for s in ${skipped[@]+"${skipped[@]}"}; do echo "skipped: $s"; done
if [ ${#failed[@]} -gt 0 ]; then
  for f in "${failed[@]}"; do echo "FAILED: $f"; done
  exit 1
fi
echo "all checks passed"
