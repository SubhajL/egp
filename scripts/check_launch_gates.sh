#!/usr/bin/env bash
# Strict, fail-closed launch-readiness gate checker.
#
# Thin shell entry point delegating all JSON, Prometheus, PostgreSQL, release
# topology, and GC-C1 verification to scripts/launch_gate_oracles.py.
#
# Profiles:
#   --profile supervised-legacy   (default)
#   --profile full-agent-beta
#
# Exit codes:
#   0  Every mandatory gate in the selected profile returned PASS.
#   1  One or more mandatory gates returned FAIL, UNKNOWN, SKIP, or did not execute.
#   2  Invalid CLI usage or unsupported profile.
#
# Usage:
#   API_URL=https://api.example.com \
#   DATABASE_URL=postgresql://... \
#   EGP_BROWSER_PROFILE_ROOT=/srv/egp/browser-profiles \
#   EGP_DISCOVERY_WORKER_COUNT=1 \
#     scripts/check_launch_gates.sh \
#       --profile supervised-legacy \
#       --expected-release-sha <40-hex-sha> \
#       --runtime-evidence /path/to/runtime-evidence.json \
#       --gc-c1-receipt /path/to/gc-c1-receipt.json \
#       --target-deployment prod-lightsail-bkk \
#       --worker-metrics-url http://127.0.0.1:9100/metrics \
#       --max-concurrent-runs-cap 1
#
# Optional write probe (runs ONLY after every mandatory read-only gate passes):
#   scripts/check_launch_gates.sh ... \
#       --probe-admission --tenant-id <uuid> --bearer-file /run/secrets/probe-bearer

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"

API_URL="${API_URL:-http://localhost:8000}"
PROFILE_ROOT="${EGP_BROWSER_PROFILE_ROOT:-$HOME/.egp/profiles}"
PROFILE_MODE="${EGP_BROWSER_PROFILE_MODE:-}"
WORKER_COUNT_CAP="${EGP_DISCOVERY_WORKER_COUNT:-1}"
CHROME_PID_PATTERN="${CHROME_PID_PATTERN:-(?i)chrom(?:e|ium).*remote-debugging-port}"
EXPECTED_RELEASE_SHA="${EGP_EXPECTED_RELEASE_SHA:-}"

FORWARD_ARGS=()
HAS_EXPECTED_SHA=0
HAS_LIVE_URL=0
HAS_READY_URL=0
HAS_METRICS_URL=0
HAS_PROFILE_MODE=0
HAS_PROFILE_ROOT=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            sed -n '2,33p' "$0"
            exit 0
            ;;
        --bearer|--bearer=*)
            echo "error: --bearer on argv is forbidden (leaks via ps/history); use --bearer-file, EGP_PROBE_BEARER, or --bearer-stdin" >&2
            exit 2
            ;;
        --metrics-token|--metrics-token=*)
            echo "error: --metrics-token on argv is forbidden (leaks via ps/history); use --metrics-token-file or EGP_METRICS_SCRAPE_TOKEN" >&2
            exit 2
            ;;
        --api-url)
            if [[ $# -lt 2 ]]; then
                echo "error: --api-url requires a value" >&2
                exit 2
            fi
            API_URL="$2"
            shift 2
            ;;
        --api-url=*)
            API_URL="${1#--api-url=}"
            shift
            ;;
        --live-url|--live-url=*)
            HAS_LIVE_URL=1
            if [[ "$1" == "--live-url" ]]; then
                if [[ $# -lt 2 ]]; then echo "error: --live-url requires a value" >&2; exit 2; fi
                FORWARD_ARGS+=("$1" "$2")
                shift 2
            else
                FORWARD_ARGS+=("$1")
                shift
            fi
            ;;
        --ready-url|--ready-url=*)
            HAS_READY_URL=1
            if [[ "$1" == "--ready-url" ]]; then
                if [[ $# -lt 2 ]]; then echo "error: --ready-url requires a value" >&2; exit 2; fi
                FORWARD_ARGS+=("$1" "$2")
                shift 2
            else
                FORWARD_ARGS+=("$1")
                shift
            fi
            ;;
        --metrics-url|--metrics-url=*)
            HAS_METRICS_URL=1
            if [[ "$1" == "--metrics-url" ]]; then
                if [[ $# -lt 2 ]]; then echo "error: --metrics-url requires a value" >&2; exit 2; fi
                FORWARD_ARGS+=("$1" "$2")
                shift 2
            else
                FORWARD_ARGS+=("$1")
                shift
            fi
            ;;
        --profile-mode|--profile-mode=*)
            HAS_PROFILE_MODE=1
            if [[ "$1" == "--profile-mode" ]]; then
                if [[ $# -lt 2 ]]; then echo "error: --profile-mode requires a value" >&2; exit 2; fi
                FORWARD_ARGS+=("$1" "$2")
                shift 2
            else
                FORWARD_ARGS+=("$1")
                shift
            fi
            ;;
        --profile-root|--profile-root=*)
            HAS_PROFILE_ROOT=1
            if [[ "$1" == "--profile-root" ]]; then
                if [[ $# -lt 2 ]]; then echo "error: --profile-root requires a value" >&2; exit 2; fi
                FORWARD_ARGS+=("$1" "$2")
                shift 2
            else
                FORWARD_ARGS+=("$1")
                shift
            fi
            ;;
        --expected-release-sha)
            if [[ $# -lt 2 ]]; then
                echo "error: --expected-release-sha requires a value" >&2
                exit 2
            fi
            HAS_EXPECTED_SHA=1
            FORWARD_ARGS+=("$1" "$2")
            shift 2
            ;;
        --expected-release-sha=*)
            HAS_EXPECTED_SHA=1
            FORWARD_ARGS+=("$1")
            shift
            ;;
        --)
            shift
            for rem in "$@"; do
                if [[ "$rem" == "--bearer" || "$rem" == --bearer=* ]]; then
                    echo "error: --bearer on argv is forbidden (leaks via ps/history); use --bearer-file, EGP_PROBE_BEARER, or --bearer-stdin" >&2
                    exit 2
                fi
                if [[ "$rem" == "--metrics-token" || "$rem" == --metrics-token=* ]]; then
                    echo "error: --metrics-token on argv is forbidden (leaks via ps/history); use --metrics-token-file or EGP_METRICS_SCRAPE_TOKEN" >&2
                    exit 2
                fi
                FORWARD_ARGS+=("$rem")
            done
            break
            ;;
        *)
            FORWARD_ARGS+=("$1")
            shift
            ;;
    esac
done

API_URL="${API_URL%/}"
LIVE_URL="$API_URL/live"
READY_URL="$API_URL/ready"
METRICS_URL="$API_URL/metrics"

if [[ -n "${EGP_LAUNCH_GATE_PYTHON:-}" ]]; then
    PYTHON_BIN="$EGP_LAUNCH_GATE_PYTHON"
elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3 || true)"
fi

if [[ -z "$PYTHON_BIN" ]] || [[ ! -x "$PYTHON_BIN" ]]; then
    echo "error: unable to locate executable Python interpreter for launch gate verification" >&2
    exit 1
fi

ORACLE_ARGS=(
    "--api-url" "$API_URL"
    "--worker-count-cap" "$WORKER_COUNT_CAP"
    "--chrome-pid-pattern" "$CHROME_PID_PATTERN"
)

if [[ "$HAS_LIVE_URL" -eq 0 ]]; then
    ORACLE_ARGS+=("--live-url" "$LIVE_URL")
fi
if [[ "$HAS_READY_URL" -eq 0 ]]; then
    ORACLE_ARGS+=("--ready-url" "$READY_URL")
fi
if [[ "$HAS_METRICS_URL" -eq 0 ]]; then
    ORACLE_ARGS+=("--metrics-url" "$METRICS_URL")
fi
if [[ "$HAS_PROFILE_ROOT" -eq 0 ]]; then
    if [[ "$PROFILE_MODE" == "persistent" && -n "${EGP_BROWSER_PERSISTENT_PROFILE_DIR:-}" ]]; then
        ORACLE_ARGS+=("--profile-root" "$EGP_BROWSER_PERSISTENT_PROFILE_DIR")
    else
        ORACLE_ARGS+=("--profile-root" "$PROFILE_ROOT")
    fi
fi
if [[ "$HAS_PROFILE_MODE" -eq 0 && -n "$PROFILE_MODE" ]]; then
    ORACLE_ARGS+=("--profile-mode" "$PROFILE_MODE")
fi
if [[ "$HAS_EXPECTED_SHA" -eq 0 ]] && [[ -n "$EXPECTED_RELEASE_SHA" ]]; then
    ORACLE_ARGS+=("--expected-release-sha" "$EXPECTED_RELEASE_SHA")
fi

if [[ -n "${EGP_PROBE_BEARER:-}" ]]; then
    export LAUNCH_GATE_PROBE_BEARER="$EGP_PROBE_BEARER"
    unset EGP_PROBE_BEARER
fi

exec "$PYTHON_BIN" "$REPO_ROOT/scripts/launch_gate_oracles.py" \
    "${ORACLE_ARGS[@]}" \
    ${FORWARD_ARGS[@]+"${FORWARD_ARGS[@]}"}
