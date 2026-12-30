#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <web-image>" >&2
  exit 2
fi

web_image="$1"
web_max_bytes="${EGP_WEB_IMAGE_MAX_BYTES:-600000000}"
expected_release_sha="${EGP_EXPECTED_RELEASE_SHA:-}"
expected_api_base_url="${EGP_EXPECTED_WEB_API_BASE_URL:-}"
expected_site_url="${EGP_EXPECTED_WEB_SITE_URL:-}"
ready_timeout_seconds="${EGP_WEB_SMOKE_TIMEOUT_SECONDS:-30}"
script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
repo_root="$(CDPATH= cd -- "$script_dir/.." && pwd)"
python_bin="${EGP_SMOKE_PYTHON_BIN:-python3}"

is_exact_release_sha() {
  value="$1"
  if [ "${#value}" -ne 40 ]; then
    return 1
  fi
  case "$value" in
    *[!0123456789abcdef]*) return 1 ;;
  esac
  return 0
}

is_positive_int() {
  value="$1"
  case "$value" in
    "" | 0* | *[!0123456789]*) return 1 ;;
  esac
  return 0
}

if ! is_exact_release_sha "$expected_release_sha"; then
  echo "EGP_EXPECTED_RELEASE_SHA must be an exact 40-character lowercase Git SHA for web image smoke" >&2
  exit 1
fi

if ! is_positive_int "$web_max_bytes"; then
  echo "EGP_WEB_IMAGE_MAX_BYTES must be a positive integer" >&2
  exit 1
fi

if ! is_positive_int "$ready_timeout_seconds"; then
  echo "EGP_WEB_SMOKE_TIMEOUT_SECONDS must be a positive integer" >&2
  exit 1
fi

configured_user="$(docker image inspect "$web_image" --format '{{.Config.User}}')"
trimmed_user="$(printf '%s' "$configured_user" | tr -d '[:space:]')"
uid_part="${trimmed_user%%:*}"
case "$uid_part" in
  "" | "root")
    echo "$web_image must configure a non-root runtime user (got: ${configured_user:-<empty>})" >&2
    exit 1
    ;;
  [+-]* | [0-9]*)
    unsigned_uid="${uid_part#+}"
    unsigned_uid="${unsigned_uid#-}"
    case "$unsigned_uid" in
      *[!0-9]* | "") ;;
      *)
        stripped_zeros="$(printf '%s' "$unsigned_uid" | sed 's/^0*//')"
        if [ -z "$stripped_zeros" ]; then
          echo "$web_image must configure a non-root runtime user (got: $configured_user)" >&2
          exit 1
        fi
        ;;
    esac
    ;;
esac

revision="$(docker image inspect "$web_image" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')"
if ! is_exact_release_sha "$revision"; then
  echo "$web_image release revision must be an exact 40-character lowercase Git SHA" >&2
  exit 1
fi
if [ "$revision" != "$expected_release_sha" ]; then
  echo "$web_image release revision label mismatch: expected $expected_release_sha, got ${revision:-<missing>}" >&2
  exit 1
fi

env_json="$(docker image inspect "$web_image" --format '{{json .Config.Env}}')"
api_label="$(docker image inspect "$web_image" --format '{{index .Config.Labels "com.egp.web.api_base_url"}}')"
site_label="$(docker image inspect "$web_image" --format '{{index .Config.Labels "com.egp.web.site_url"}}')"
entrypoint_json="$(docker image inspect "$web_image" --format '{{json .Config.Entrypoint}}')"
cmd_json="$(docker image inspect "$web_image" --format '{{json .Config.Cmd}}')"

# Delegate JSON Config.Env boundaries, URL grammar, and ordered Cmd/Entrypoint
# verification to scripts.release_manifest so build, smoke, and manifest enforce
# one shared contract.
printf '%s' "$env_json" | PYTHONPATH="$repo_root${PYTHONPATH:+:$PYTHONPATH}" "$python_bin" -c '
import json
import sys
from scripts.release_manifest import (
    ReleaseManifestError,
    validate_public_web_url,
    validate_web_image_command,
)

image, expected_sha, api_label, site_label, exp_api, exp_site, ep_raw, cmd_raw = sys.argv[1:9]
try:
    env_list = json.loads(sys.stdin.read())
    if not isinstance(env_list, list) or not all(isinstance(item, str) for item in env_list):
        raise ReleaseManifestError("Config.Env must be a JSON array of strings")

    sha_entries = [item for item in env_list if item.split("=", 1)[0] == "EGP_RELEASE_SHA"]
    if sha_entries != [f"EGP_RELEASE_SHA={expected_sha}"]:
        raise ReleaseManifestError(
            f"release revision environment mismatch: expected exact single EGP_RELEASE_SHA={expected_sha}"
        )

    for entry in env_list:
        if "=" not in entry:
            if entry.startswith("NEXT_PUBLIC_"):
                raise ReleaseManifestError(f"malformed bare env entry {entry!r}")
            continue
        key, val = entry.split("=", 1)
        if key.startswith("NEXT_PUBLIC_"):
            validate_public_web_url(val, field_name=key, allow_loopback=False)

    norm_api = validate_public_web_url(api_label, field_name="com.egp.web.api_base_url", allow_loopback=False)
    norm_site = validate_public_web_url(site_label, field_name="com.egp.web.site_url", allow_loopback=False)
    if exp_api:
        norm_exp_api = validate_public_web_url(exp_api, field_name="EGP_EXPECTED_WEB_API_BASE_URL", allow_loopback=False)
        if norm_api != norm_exp_api:
            raise ReleaseManifestError(f"com.egp.web.api_base_url mismatch: expected {norm_exp_api}, got {norm_api}")
    if exp_site:
        norm_exp_site = validate_public_web_url(exp_site, field_name="EGP_EXPECTED_WEB_SITE_URL", allow_loopback=False)
        if norm_site != norm_exp_site:
            raise ReleaseManifestError(f"com.egp.web.site_url mismatch: expected {norm_exp_site}, got {norm_site}")

    ep = json.loads(ep_raw) if ep_raw and ep_raw != "null" else []
    cmd = json.loads(cmd_raw) if cmd_raw and cmd_raw != "null" else []
    validate_web_image_command(ep, cmd)
except (ReleaseManifestError, json.JSONDecodeError) as exc:
    print(f"{image} metadata validation failed: {exc}", file=sys.stderr)
    raise SystemExit(1)
' "$web_image" "$expected_release_sha" "$api_label" "$site_label" "$expected_api_base_url" "$expected_site_url" "$entrypoint_json" "$cmd_json"

web_size="$(docker image inspect "$web_image" --format '{{.Size}}')"
if ! is_positive_int "$web_size"; then
  echo "$web_image reported invalid image size: ${web_size:-<empty>}" >&2
  exit 1
fi
if [ "$web_size" -gt "$web_max_bytes" ]; then
  echo "Web image exceeds ${web_max_bytes}-byte release bound ($web_size)" >&2
  exit 1
fi

container_id=""
cleanup() {
  if [ -n "$container_id" ]; then
    docker rm -f "$container_id" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

container_id="$(docker run -d --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
  -p 127.0.0.1::3000 \
  "$web_image")"

mapped_port_line="$(docker port "$container_id" 3000/tcp | head -n 1)"
host_port="${mapped_port_line##*:}"
if ! is_positive_int "$host_port"; then
  echo "$web_image failed to publish port 3000/tcp (got: ${mapped_port_line:-<empty>})" >&2
  docker logs "$container_id" >&2 || true
  exit 1
fi

elapsed=0
ready=0
while [ "$elapsed" -lt "$ready_timeout_seconds" ]; do
  running="$(docker inspect -f '{{.State.Running}}' "$container_id" 2>/dev/null || echo false)"
  if [ "$running" != "true" ]; then
    echo "$web_image exited prematurely during read-only smoke" >&2
    docker logs "$container_id" >&2 || true
    exit 1
  fi
  status_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:${host_port}/" 2>/dev/null || echo 000)"
  case "$status_code" in
    2[0-9][0-9] | 3[0-9][0-9])
      ready=1
      break
      ;;
  esac
  sleep 1
  elapsed=$((elapsed + 1))
done

if [ "$ready" -ne 1 ]; then
  echo "$web_image did not become HTTP-ready within ${ready_timeout_seconds}s" >&2
  docker logs "$container_id" >&2 || true
  exit 1
fi

docker exec "$container_id" node -e \
  'const major = Number(process.versions.node.split(".")[0]); if (typeof process.getuid === "function" && process.getuid() === 0) process.exit(1); if (major !== 22) process.exit(2);'

echo "web image smoke passed: web=${web_size}B port=${host_port}"
