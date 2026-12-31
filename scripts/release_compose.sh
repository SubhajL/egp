#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DRIVER_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
CALLER_PWD="$(pwd -P)"
TARGET_ROOT="$DRIVER_ROOT"

with_pg_tunnel=false
allow_legacy_source_build=false
allow_rehearsal=false
allow_placeholder_web_domains=false
allow_unauthenticated_local_receipt=false

release_manifest_arg=""
promotion_receipt_arg=""
promotion_authority_arg=""
bundle_dir_arg=""
source_root_set=false

resolve_path_from_caller() {
  local raw="$1"
  if [[ "$raw" == /* ]]; then
    printf '%s\n' "$raw"
  else
    printf '%s/%s\n' "$CALLER_PWD" "$raw"
  fi
}

require_value() {
  local flag="$1"
  local argc="$2"
  if [[ "$argc" -lt 2 ]]; then
    echo "$flag requires a value" >&2
    exit 2
  fi
}

# Parse wrapper flags in any order before Docker Compose arguments.
while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --with-pg-tunnel)
      if [[ "$with_pg_tunnel" == true ]]; then
        echo "duplicate --with-pg-tunnel flag" >&2
        exit 2
      fi
      with_pg_tunnel=true
      shift
      ;;
    --allow-legacy-source-build)
      if [[ "$allow_legacy_source_build" == true ]]; then
        echo "duplicate --allow-legacy-source-build flag" >&2
        exit 2
      fi
      allow_legacy_source_build=true
      shift
      ;;
    --allow-rehearsal)
      if [[ "$allow_rehearsal" == true ]]; then
        echo "duplicate --allow-rehearsal flag" >&2
        exit 2
      fi
      allow_rehearsal=true
      shift
      ;;
    --allow-placeholder-web-domains)
      if [[ "$allow_placeholder_web_domains" == true ]]; then
        echo "duplicate --allow-placeholder-web-domains flag" >&2
        exit 2
      fi
      allow_placeholder_web_domains=true
      shift
      ;;
    --allow-unauthenticated-local-receipt)
      if [[ "$allow_unauthenticated_local_receipt" == true ]]; then
        echo "duplicate --allow-unauthenticated-local-receipt flag" >&2
        exit 2
      fi
      allow_unauthenticated_local_receipt=true
      shift
      ;;
    --source-root)
      require_value "--source-root" "$#"
      if [[ "$source_root_set" == true ]]; then
        echo "duplicate --source-root flag" >&2
        exit 2
      fi
      source_root_set=true
      source_root_arg="$2"
      shift 2
      if ! TARGET_ROOT="$(cd -- "$source_root_arg" 2>/dev/null && pwd -P)"; then
        echo "source root is not an absolute, resolved checkout directory" >&2
        exit 1
      fi
      ;;
    --release-manifest)
      require_value "--release-manifest" "$#"
      if [[ -n "$release_manifest_arg" ]]; then
        echo "duplicate --release-manifest flag" >&2
        exit 2
      fi
      release_manifest_arg="$(resolve_path_from_caller "$2")"
      shift 2
      ;;
    --promotion-receipt)
      require_value "--promotion-receipt" "$#"
      if [[ -n "$promotion_receipt_arg" ]]; then
        echo "duplicate --promotion-receipt flag" >&2
        exit 2
      fi
      promotion_receipt_arg="$(resolve_path_from_caller "$2")"
      shift 2
      ;;
    --promotion-authority)
      require_value "--promotion-authority" "$#"
      if [[ -n "$promotion_authority_arg" ]]; then
        echo "duplicate --promotion-authority flag" >&2
        exit 2
      fi
      promotion_authority_arg="$(resolve_path_from_caller "$2")"
      shift 2
      ;;
    --bundle-dir)
      require_value "--bundle-dir" "$#"
      if [[ -n "$bundle_dir_arg" ]]; then
        echo "duplicate --bundle-dir flag" >&2
        exit 2
      fi
      bundle_dir_arg="$(resolve_path_from_caller "$2")"
      shift 2
      ;;
    *)
      break
      ;;
  esac
done

# Reject mutually exclusive modes and enforce fail-closed promoted default (B3).
if [[ "$allow_legacy_source_build" == true ]]; then
  if [[ -n "$release_manifest_arg" || -n "$promotion_receipt_arg" || -n "$promotion_authority_arg" || -n "$bundle_dir_arg" || "$allow_rehearsal" == true || "$allow_placeholder_web_domains" == true || "$allow_unauthenticated_local_receipt" == true ]]; then
    echo "--allow-legacy-source-build cannot be combined with promoted-artifact flags" >&2
    exit 2
  fi
else
  if [[ -z "$release_manifest_arg" || -z "$promotion_receipt_arg" ]]; then
    echo "promoted digest-pinned deployment is required by default: pass --release-manifest, --promotion-receipt, and --promotion-authority (or --allow-legacy-source-build for legacy fallback)" >&2
    exit 2
  fi
  if [[ -z "$promotion_authority_arg" ]]; then
    if [[ "$allow_rehearsal" != true || "$allow_unauthenticated_local_receipt" != true ]]; then
      echo "--promotion-authority is required unless --allow-rehearsal and --allow-unauthenticated-local-receipt are both set" >&2
      exit 2
    fi
  fi
  if [[ "$allow_placeholder_web_domains" == true && "$allow_rehearsal" != true ]]; then
    echo "--allow-placeholder-web-domains is only permitted with --allow-rehearsal" >&2
    exit 2
  fi
  if [[ "$allow_unauthenticated_local_receipt" == true && "$allow_rehearsal" != true ]]; then
    echo "--allow-unauthenticated-local-receipt is only permitted with --allow-rehearsal" >&2
    exit 2
  fi
fi

# Sanitize inherited Compose env vars (B12) while capturing COMPOSE_PROFILES explicitly.
inherited_compose_profiles="${COMPOSE_PROFILES:-}"
unset COMPOSE_FILE COMPOSE_PATH_SEPARATOR COMPOSE_IGNORE_ORPHANS COMPOSE_ENV_FILES

if [[ "$TARGET_ROOT" != /* ]]; then
  echo "source root is not an absolute, resolved checkout directory" >&2
  exit 1
fi

release_sha="$(git -C "$TARGET_ROOT" rev-parse --verify HEAD 2>/dev/null || true)"
if [[ ! "$release_sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "unable to derive exact release revision from tracked source" >&2
  exit 1
fi

if ! git -C "$TARGET_ROOT" diff --quiet --; then
  echo "tracked source is dirty (unstaged changes)" >&2
  exit 1
fi
if ! git -C "$TARGET_ROOT" diff --cached --quiet --; then
  echo "tracked source is dirty (staged changes)" >&2
  exit 1
fi

untracked_runtime_source="$(
  git -C "$TARGET_ROOT" ls-files --others --exclude-standard -- \
    pyproject.toml uv.lock apps/api apps/worker packages
)"
untracked_runtime_executable=""
while IFS= read -r untracked_path; do
  case "$untracked_path" in
    pyproject.toml|uv.lock|*.py|*.pyc|*.pth|*.so|*.pyd)
      untracked_runtime_executable="$untracked_path"
      break
      ;;
  esac
done <<< "$untracked_runtime_source"
if [[ -n "$untracked_runtime_executable" ]]; then
  echo "untracked runtime source detected; refusing release Compose" >&2
  exit 1
fi

ignored_runtime_source="$(
  git -C "$TARGET_ROOT" ls-files --others --ignored --exclude-standard -- \
    pyproject.toml uv.lock apps/api apps/worker packages
)"
ignored_runtime_executable=""
while IFS= read -r ignored_path; do
  case "$ignored_path" in
    pyproject.toml|uv.lock|*.py|*.pyc|*.pth|*.so|*.pyd)
      ignored_runtime_executable="$ignored_path"
      break
      ;;
  esac
done <<< "$ignored_runtime_source"
if [[ -n "$ignored_runtime_executable" ]]; then
  echo "ignored runtime source detected; refusing release Compose" >&2
  exit 1
fi

# Validate Compose arguments and detect overrides, misplaced wrapper flags, env-files, and profiles.
remaining_args=()
compose_pre_args=()
compose_subcommand=""
compose_sub_args=()
caller_env_files=()
single_host_active=false

if [[ ",$inherited_compose_profiles," == *",single-host,"* || ",$inherited_compose_profiles," == *",*,"* ]]; then
  single_host_active=true
fi
profile_flag_single_host=false

while [[ "$#" -gt 0 ]]; do
  arg="$1"
  case "$arg" in
    --with-pg-tunnel|--allow-legacy-source-build|--allow-rehearsal|--allow-placeholder-web-domains|--allow-unauthenticated-local-receipt|--source-root|--source-root=*|--release-manifest|--release-manifest=*|--promotion-receipt|--promotion-receipt=*|--promotion-authority|--promotion-authority=*|--bundle-dir|--bundle-dir=*)
      echo "misplaced release_compose.sh wrapper flag after Compose arguments: $arg" >&2
      exit 2
      ;;
    --project-directory|--project-directory=*)
      echo "project directory override is not permitted" >&2
      exit 2
      ;;
    -f|-f?*|--file|--file=*)
      echo "compose file override is not permitted" >&2
      exit 2
      ;;
  esac

  if [[ -z "$compose_subcommand" ]]; then
    case "$arg" in
      --env-file)
        require_value "--env-file" "$#"
        resolved_env_file="$(resolve_path_from_caller "$2")"
        caller_env_files+=("$resolved_env_file")
        remaining_args+=("--env-file" "$resolved_env_file")
        compose_pre_args+=("--env-file" "$resolved_env_file")
        shift 2
        continue
        ;;
      --env-file=*)
        resolved_env_file="$(resolve_path_from_caller "${arg#--env-file=}")"
        caller_env_files+=("$resolved_env_file")
        remaining_args+=("--env-file=$resolved_env_file")
        compose_pre_args+=("--env-file=$resolved_env_file")
        shift
        continue
        ;;
      --profile)
        require_value "--profile" "$#"
        if [[ ",$2," == *",single-host,"* || ",$2," == *",*,"* ]]; then
          single_host_active=true
          profile_flag_single_host=true
        fi
        remaining_args+=("--profile" "$2")
        compose_pre_args+=("--profile" "$2")
        shift 2
        continue
        ;;
      --profile=*)
        prof_val="${arg#--profile=}"
        if [[ ",$prof_val," == *",single-host,"* || ",$prof_val," == *",*,"* ]]; then
          single_host_active=true
          profile_flag_single_host=true
        fi
        remaining_args+=("$arg")
        compose_pre_args+=("$arg")
        shift
        continue
        ;;
      -p|--project-name|--ansi|--progress)
        require_value "$arg" "$#"
        remaining_args+=("$arg" "$2")
        compose_pre_args+=("$arg" "$2")
        shift 2
        continue
        ;;
      -*)
        remaining_args+=("$arg")
        compose_pre_args+=("$arg")
        shift
        continue
        ;;
      *)
        compose_subcommand="$arg"
        remaining_args+=("$arg")
        shift
        continue
        ;;
    esac
  else
    remaining_args+=("$arg")
    compose_sub_args+=("$arg")
    shift
  fi
done

compose_service_defined() {
  local service_name="$1"
  awk -v service_name="$service_name" '
    /^services:[[:space:]]*(#.*)?$/ { in_services=1; next }
    in_services && /^[^[:space:]]/ { in_services=0 }
    in_services && index($0, "  " service_name ":") == 1 { found=1 }
    END { exit(found ? 0 : 1) }
  ' "$TARGET_ROOT/docker-compose.yml"
}

required_release_services=(
  migrate
  api
  webhook-executor
  crawler-agent-inbox-executor
  discovery-executor
)
if [[ ! -f "$TARGET_ROOT/docker-compose.yml" ]]; then
  echo "incompatible release topology" >&2
  exit 1
fi
for required_service in "${required_release_services[@]}"; do
  if ! compose_service_defined "$required_service"; then
    echo "incompatible release topology" >&2
    exit 1
  fi
done

verify_driver_tracked_clean() {
  local rel_path="$1"
  local label="$2"
  local full_path="$DRIVER_ROOT/$rel_path"
  if [[ -L "$full_path" || ! -f "$full_path" ]] || ! git -C "$DRIVER_ROOT" ls-files --error-unmatch -- "$rel_path" >/dev/null 2>&1; then
    echo "$label is unavailable" >&2
    exit 1
  fi
  if ! git -C "$DRIVER_ROOT" diff --cached --quiet -- "$rel_path"; then
    echo "$label is dirty" >&2
    exit 1
  fi
  if ! git -C "$DRIVER_ROOT" diff --quiet -- "$rel_path"; then
    echo "$label is dirty" >&2
    exit 1
  fi
}

pg_tunnel_overlay="$DRIVER_ROOT/docker-compose.pg-tunnel.yml"
if [[ "$with_pg_tunnel" == true ]]; then
  verify_driver_tracked_clean "docker-compose.pg-tunnel.yml" "trusted PostgreSQL tunnel overlay"
fi

# ---------------------------------------------------------------------------
# Segregated Legacy Source-Build Fallback (--allow-legacy-source-build)
# ---------------------------------------------------------------------------
if [[ "$allow_legacy_source_build" == true ]]; then
  release_overlay="$DRIVER_ROOT/docker-compose.release.yml"
  verify_driver_tracked_clean "docker-compose.release.yml" "trusted release Compose overlay"

  export EGP_RELEASE_SHA="$release_sha"
  cd "$TARGET_ROOT"
  compose_args=(
    --project-directory "$TARGET_ROOT"
    -f "$TARGET_ROOT/docker-compose.yml"
    -f "$release_overlay"
  )
  if [[ "$with_pg_tunnel" == true ]]; then
    compose_args+=(-f "$pg_tunnel_overlay")
  fi
  if [[ "${#remaining_args[@]}" -gt 0 ]]; then
    compose_args+=("${remaining_args[@]}")
  fi
  exec docker compose "${compose_args[@]}"
fi

# ---------------------------------------------------------------------------
# Default Promoted Digest-Pinned Release Path (PR-4C-2)
# ---------------------------------------------------------------------------
verify_driver_tracked_clean "scripts/release_compose.sh" "trusted release Compose driver"
verify_driver_tracked_clean "scripts/__init__.py" "trusted scripts package marker"
verify_driver_tracked_clean "scripts/release_manifest.py" "trusted release manifest verifier"
verify_driver_tracked_clean "scripts/check_migration_manifest.py" "trusted migration manifest verifier"
verify_driver_tracked_clean "docker-compose.promoted.yml" "trusted promoted Compose overlay"

while IFS= read -r -d '' script_artifact; do
  case "$script_artifact" in
    *.py|*.pyc|*.pth|*.so|*.pyd)
      echo "untracked or ignored executable Python file in trusted driver scripts/: $script_artifact" >&2
      exit 1
      ;;
  esac
done < <(
  git -C "$DRIVER_ROOT" ls-files -z --others --exclude-standard -- scripts
  git -C "$DRIVER_ROOT" ls-files -z --others --ignored --exclude-standard -- scripts
)

promoted_overlay="$DRIVER_ROOT/docker-compose.promoted.yml"

# Enforce allowlisted Compose subcommands and reject build / provenance env overrides.
case "$compose_subcommand" in
  config|pull|up|down|stop|restart|ps|logs|run|exec)
    ;;
  "")
    echo "promoted release_compose.sh requires an allowlisted Compose subcommand" >&2
    exit 2
    ;;
  *)
    echo "Compose subcommand '$compose_subcommand' is not permitted in promoted digest-pinned mode" >&2
    exit 2
    ;;
esac

is_protected_env_override() {
  local raw="$1"
  local env_name="${raw%%=*}"
  case "$env_name" in
    EGP_RELEASE_SHA*|EGP_PROMOTED_*|NEXT_PUBLIC_EGP_API_BASE_URL|NEXT_PUBLIC_SITE_URL)
      return 0
      ;;
  esac
  return 1
}

idx=0
seen_service_target=false
options_ended=false
while [[ "$idx" -lt "${#compose_sub_args[@]}" ]]; do
  sub_arg="${compose_sub_args[$idx]}"
  if [[ "$compose_subcommand" == "run" || "$compose_subcommand" == "exec" ]]; then
    if [[ "$seen_service_target" == true ]]; then
      # Arguments after the service name belong to the container command, not Compose.
      break
    fi
    if [[ "$options_ended" == false ]]; then
      case "$sub_arg" in
        --)
          options_ended=true
          idx=$((idx + 1))
          continue
          ;;
        --build|--build=*)
          echo "--build is forbidden in promoted digest-pinned mode" >&2
          exit 2
          ;;
        --env-from-file|--env-from-file=*)
          echo "--env-from-file is forbidden in promoted digest-pinned mode" >&2
          exit 2
          ;;
        -e|--env)
          next_idx=$((idx + 1))
          if [[ "$next_idx" -ge "${#compose_sub_args[@]}" ]]; then
            echo "$sub_arg requires a value" >&2
            exit 2
          fi
          if is_protected_env_override "${compose_sub_args[$next_idx]}"; then
            echo "overriding ${compose_sub_args[$next_idx]} via Compose $sub_arg is forbidden in promoted mode" >&2
            exit 2
          fi
          idx=$((idx + 2))
          continue
          ;;
        --env=*)
          if is_protected_env_override "${sub_arg#--env=}"; then
            echo "overriding release provenance env via Compose --env= is forbidden in promoted mode" >&2
            exit 2
          fi
          idx=$((idx + 1))
          continue
          ;;
        -e=*)
          if is_protected_env_override "${sub_arg#-e=}"; then
            echo "overriding release provenance env via Compose -e= is forbidden in promoted mode" >&2
            exit 2
          fi
          idx=$((idx + 1))
          continue
          ;;
        -e?*)
          if is_protected_env_override "${sub_arg#-e}"; then
            echo "overriding release provenance env via Compose -e is forbidden in promoted mode" >&2
            exit 2
          fi
          idx=$((idx + 1))
          continue
          ;;
        --rm|--no-deps|--service-ports|--use-aliases|--remove-orphans|--quiet-pull|--privileged|-d|--detach|-i|--interactive|-t|--tty|-T|-P|--no-TTY)
          idx=$((idx + 1))
          continue
          ;;
        --cap-add|--cap-drop|-u|--user|-w|--workdir|--entrypoint|--name|-l|--label|-p|--publish|-v|--volume|--index)
          next_idx=$((idx + 1))
          if [[ "$next_idx" -ge "${#compose_sub_args[@]}" ]]; then
            echo "$sub_arg requires a value" >&2
            exit 2
          fi
          idx=$((idx + 2))
          continue
          ;;
        --cap-add=*|--cap-drop=*|-u=*|--user=*|-w=*|--workdir=*|--entrypoint=*|--name=*|-l=*|--label=*|-p=*|--publish=*|-v=*|--volume=*|--index=*)
          idx=$((idx + 1))
          continue
          ;;
        -*)
          if [[ "$sub_arg" =~ ^-[diTtP]+$ ]]; then
            idx=$((idx + 1))
            continue
          fi
          echo "unsupported or ambiguous Compose $compose_subcommand option in promoted mode: $sub_arg" >&2
          exit 2
          ;;
      esac
    fi
    seen_service_target=true
    if [[ "$sub_arg" == "web" ]]; then
      single_host_active=true
    fi
    idx=$((idx + 1))
    continue
  fi

  case "$sub_arg" in
    --build|--build=*)
      echo "--build is forbidden in promoted digest-pinned mode" >&2
      exit 2
      ;;
    --env-from-file|--env-from-file=*)
      echo "--env-from-file is forbidden in promoted digest-pinned mode" >&2
      exit 2
      ;;
    web)
      single_host_active=true
      ;;
  esac
  idx=$((idx + 1))
done

# Select isolated Python interpreter
PYTHON_BIN="${EGP_PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$DRIVER_ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$DRIVER_ROOT/.venv/bin/python"
  else
    PYTHON_BIN="python3"
  fi
fi

# Resolve single-host NEXT_PUBLIC_* runtime URLs if single-host web profile is active (B11).
# Match Docker Compose precedence: non-empty shell env wins over --env-file values.
runtime_web_args=()
if [[ "$single_host_active" == true ]]; then
  file_web_api=""
  file_web_site=""
  if [[ "${#caller_env_files[@]}" -gt 0 ]]; then
    env_web_output="$(
      "$PYTHON_BIN" -I -B -c '
from pathlib import Path
import sys

vals = {}
for p in sys.argv[1:]:
    path = Path(p)
    if not path.is_file():
        continue
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key in {"NEXT_PUBLIC_EGP_API_BASE_URL", "NEXT_PUBLIC_SITE_URL"}:
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {"\"", chr(39)}:
                val = val[1:-1]
            vals[key] = val
for key in ("NEXT_PUBLIC_EGP_API_BASE_URL", "NEXT_PUBLIC_SITE_URL"):
    if key in vals:
        print(f"{key}={vals[key]}")
' "${caller_env_files[@]}"
    )"
    while IFS='=' read -r k v; do
      case "$k" in
        NEXT_PUBLIC_EGP_API_BASE_URL) file_web_api="$v" ;;
        NEXT_PUBLIC_SITE_URL) file_web_site="$v" ;;
      esac
    done <<< "$env_web_output"
  fi
  runtime_web_api="${NEXT_PUBLIC_EGP_API_BASE_URL:-$file_web_api}"
  runtime_web_site="${NEXT_PUBLIC_SITE_URL:-$file_web_site}"
  runtime_web_args+=(
    --runtime-web-api-base-url "$runtime_web_api"
    --runtime-web-site-url "$runtime_web_site"
  )
fi

verify_cmd=(
  "$PYTHON_BIN" -I -B "$DRIVER_ROOT/scripts/release_manifest.py" verify
  --purpose deployment
  --manifest "$release_manifest_arg"
  --promotion-receipt "$promotion_receipt_arg"
  --repo-root "$TARGET_ROOT"
  --expected-git-sha "$release_sha"
  --emit-compose-env
)
if [[ -n "$promotion_authority_arg" ]]; then
  verify_cmd+=(--promotion-authority "$promotion_authority_arg")
fi
if [[ -n "$bundle_dir_arg" ]]; then
  verify_cmd+=(--bundle-dir "$bundle_dir_arg")
fi
if [[ "$allow_rehearsal" == true ]]; then
  verify_cmd+=(--promotion-target rehearsal)
else
  verify_cmd+=(--promotion-target production)
fi
if [[ "$allow_placeholder_web_domains" == true ]]; then
  verify_cmd+=(--allow-placeholder-web-domains)
fi
if [[ "$allow_unauthenticated_local_receipt" == true ]]; then
  verify_cmd+=(--allow-unauthenticated-local-receipt)
fi
if [[ "${#runtime_web_args[@]}" -gt 0 ]]; then
  verify_cmd+=("${runtime_web_args[@]}")
fi

if ! verified_env_output="$("${verify_cmd[@]}")"; then
  echo "promoted release verification failed; refusing Compose invocation" >&2
  exit 1
fi

promoted_git_sha=""
promoted_api_image=""
promoted_worker_image=""
promoted_web_image=""
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  key="${line%%=*}"
  val="${line#*=}"
  if [[ "$key" == "$line" ]]; then
    echo "malformed verifier env line" >&2
    exit 1
  fi
  case "$key" in
    PROMOTED_GIT_SHA)
      if [[ -n "$promoted_git_sha" ]]; then echo "duplicate PROMOTED_GIT_SHA" >&2; exit 1; fi
      promoted_git_sha="$val"
      ;;
    PROMOTED_API_IMAGE)
      if [[ -n "$promoted_api_image" ]]; then echo "duplicate PROMOTED_API_IMAGE" >&2; exit 1; fi
      promoted_api_image="$val"
      ;;
    PROMOTED_WORKER_IMAGE)
      if [[ -n "$promoted_worker_image" ]]; then echo "duplicate PROMOTED_WORKER_IMAGE" >&2; exit 1; fi
      promoted_worker_image="$val"
      ;;
    PROMOTED_WEB_IMAGE)
      if [[ -n "$promoted_web_image" ]]; then echo "duplicate PROMOTED_WEB_IMAGE" >&2; exit 1; fi
      promoted_web_image="$val"
      ;;
    *)
      echo "unexpected verifier env key: $key" >&2
      exit 1
      ;;
  esac
done <<< "$verified_env_output"

if [[ "$promoted_git_sha" != "$release_sha" || -z "$promoted_api_image" || -z "$promoted_worker_image" || -z "$promoted_web_image" ]]; then
  echo "incomplete or mismatched promoted release env from verifier" >&2
  exit 1
fi

export EGP_RELEASE_SHA="$promoted_git_sha"
export EGP_PROMOTED_API_IMAGE="$promoted_api_image"
export EGP_PROMOTED_WORKER_IMAGE="$promoted_worker_image"
export EGP_PROMOTED_WEB_IMAGE="$promoted_web_image"

cd "$TARGET_ROOT"
base_compose_args=(
  --project-directory "$TARGET_ROOT"
  -f "$TARGET_ROOT/docker-compose.yml"
  -f "$promoted_overlay"
)
if [[ "$with_pg_tunnel" == true ]]; then
  base_compose_args+=(-f "$pg_tunnel_overlay")
fi

# Verify rendered Docker Compose config has zero `build` keys, exact promoted @sha256:... images,
# and effective rendered single-host web URL parity (B10, B11).
config_check_args=("${base_compose_args[@]}")
if [[ "${#compose_pre_args[@]}" -gt 0 ]]; then
  config_check_args+=("${compose_pre_args[@]}")
fi
if [[ "$single_host_active" == true && "$profile_flag_single_host" == false ]]; then
  config_check_args+=(--profile single-host)
fi
config_check_args+=(config --format json)

if ! rendered_config_json="$(docker compose "${config_check_args[@]}")"; then
  echo "failed rendering promoted Docker Compose config for verification" >&2
  exit 1
fi

printf '%s' "$rendered_config_json" | "$PYTHON_BIN" -I -B -c '
import json
from pathlib import Path
import sys

driver_root, manifest_path, expected_sha, api_img, worker_img, web_img, single_host_flag = sys.argv[1:8]
sys.path.insert(0, driver_root)
from scripts.release_manifest import load_release_manifest_json, validate_public_web_url

manifest = load_release_manifest_json(Path(manifest_path))
doc = json.load(sys.stdin)
services = doc.get("services")
if not isinstance(services, dict):
    raise SystemExit("rendered compose config missing services map")

for any_svc_name, any_svc in services.items():
    if isinstance(any_svc, dict) and "build" in any_svc and any_svc["build"] is not None:
        raise SystemExit(f"service {any_svc_name!r} retains forbidden build configuration in promoted mode")

expected_map = {
    "migrate": api_img,
    "api": api_img,
    "webhook-executor": api_img,
    "crawler-agent-inbox-executor": api_img,
    "discovery-executor": worker_img,
}
if single_host_flag == "true" or "web" in services:
    expected_map["web"] = web_img

def _env_lookup(env_obj, key):
    if isinstance(env_obj, dict):
        return env_obj.get(key)
    if isinstance(env_obj, list):
        prefix = f"{key}="
        for item in env_obj:
            if str(item).startswith(prefix):
                return str(item).split("=", 1)[1]
    return None

for svc_name, expected_image in expected_map.items():
    if svc_name not in services:
        raise SystemExit(f"rendered compose config missing expected service {svc_name!r}")
    svc = services[svc_name]
    actual_image = svc.get("image")
    if actual_image != expected_image or "@sha256:" not in str(actual_image or ""):
        raise SystemExit(f"service {svc_name!r} image mismatch: {actual_image!r} != {expected_image!r}")
    if svc.get("pull_policy") != "always":
        raise SystemExit(f"service {svc_name!r} pull_policy must be always")
    env = svc.get("environment") or {}
    actual_sha = _env_lookup(env, "EGP_RELEASE_SHA")
    if actual_sha != expected_sha:
        raise SystemExit(f"service {svc_name!r} EGP_RELEASE_SHA mismatch: {actual_sha!r} != {expected_sha!r}")

if "web" in services:
    web_env = services["web"].get("environment") or {}
    expected_web_args = manifest["web_artifact"]["build_args"]
    for url_key in ("NEXT_PUBLIC_EGP_API_BASE_URL", "NEXT_PUBLIC_SITE_URL"):
        rendered_val = _env_lookup(web_env, url_key)
        if not isinstance(rendered_val, str) or not rendered_val:
            raise SystemExit(f"rendered web service missing {url_key}")
        norm_val = validate_public_web_url(rendered_val, field_name=url_key, allow_loopback=False)
        if norm_val != expected_web_args[url_key]:
            raise SystemExit(
                f"rendered web {url_key} ({norm_val}) diverges from promoted manifest ({expected_web_args[url_key]})"
            )
' \
  "$DRIVER_ROOT" \
  "$release_manifest_arg" \
  "$promoted_git_sha" \
  "$promoted_api_image" \
  "$promoted_worker_image" \
  "$promoted_web_image" \
  "$single_host_active"

# Build final execution args, injecting --no-build for `up` (B10).
final_args=("${base_compose_args[@]}")
if [[ "${#compose_pre_args[@]}" -gt 0 ]]; then
  final_args+=("${compose_pre_args[@]}")
fi
final_args+=("$compose_subcommand")
if [[ "$compose_subcommand" == "up" ]]; then
  has_no_build=false
  for sarg in "${compose_sub_args[@]}"; do
    if [[ "$sarg" == "--no-build" ]]; then
      has_no_build=true
      break
    fi
  done
  if [[ "$has_no_build" == false ]]; then
    final_args+=(--no-build)
  fi
fi
if [[ "${#compose_sub_args[@]}" -gt 0 ]]; then
  final_args+=("${compose_sub_args[@]}")
fi

exec docker compose "${final_args[@]}"
