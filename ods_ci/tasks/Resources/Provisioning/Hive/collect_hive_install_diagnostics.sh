#!/usr/bin/env bash
# Best-effort collection of Hive installer diagnostics while the provision pod exists.
# Intended to run alongside `oc logs -f`; failures must not change provisioning results.
set -uo pipefail

readonly POLL_INTERVAL="${HIVE_DIAGNOSTICS_POLL_INTERVAL:-10}"
# Keep the full bundle copy below the 150s stop window used by Robot.
readonly BUNDLE_COPY_TIMEOUT="${HIVE_DIAGNOSTICS_BUNDLE_COPY_TIMEOUT:-120}"

log() {
    printf -- '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

run_with_deadline() {
    local deadline="$1"
    shift
    local remaining=$((deadline - SECONDS))
    if (( remaining <= 0 )); then
        return 124
    fi
    timeout --kill-after=5s "${remaining}s" "$@"
}

usage() {
    echo "Usage: $0 <namespace> <label-selector> <output-dir> <cluster-name> <timeout-seconds>" >&2
}

if [[ $# -ne 5 ]]; then
    usage
    exit 64
fi

namespace="$1"
label_selector="$2"
output_dir="$3"
cluster_name="$4"
timeout_seconds="$5"

if ! [[ "${timeout_seconds}" =~ ^[1-9][0-9]*$ ]]; then
    log "ERROR: timeout must be a positive integer, got '${timeout_seconds}'"
    exit 64
fi

if ! [[ "${BUNDLE_COPY_TIMEOUT}" =~ ^[1-9][0-9]*$ ]]; then
    log "ERROR: bundle copy timeout must be a positive integer, got '${BUNDLE_COPY_TIMEOUT}'"
    exit 64
fi

mkdir -p "${output_dir}"
error_log="${output_dir}/${cluster_name}_diagnostics_collector_errors.log"
readonly error_log

pods_output=""
pod=""
bundle=""
bundle_info=""
bundle_signature=""
bundle_key=""
copy_rc=0
shutdown_requested=false
tmp_file=""
tmp_checksum=""
declare -A invalid_bundle_keys=()

cleanup() {
    local temporary
    for temporary in "${tmp_file}" "${tmp_checksum}"; do
        if [[ -n "${temporary}" ]]; then
            rm -f "${temporary}"
        fi
    done
}
trap cleanup EXIT
trap 'shutdown_requested=true' TERM
trap 'exit 130' INT

pod_names() {
    oc get pods \
        --namespace "${namespace}" \
        --selector "${label_selector}" \
        --field-selector=status.phase=Running \
        --output jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' \
        2>>"${error_log}"
}

find_bundle() {
    local selected_pod="$1"
    oc exec \
        --request-timeout=30s \
        --namespace "${namespace}" \
        --container installer \
        "${selected_pod}" \
        -- sh -c 'latest=""; for candidate in /output/log-bundle-*.tar.gz; do
            if [ -f "$candidate" ]; then latest="$candidate"; fi
        done
        if [ -n "$latest" ]; then
            signature="$(stat -c "%s:%Y" -- "$latest" 2>/dev/null)" || exit 1
            printf "%s\t%s\n" "$latest" "$signature"
        fi'
}

copy_remote_file() {
    local selected_pod="$1"
    local remote_path="$2"
    local destination="$3"
    local description="$4"
    local temporary="${destination}.tmp.$$"

    tmp_file="${temporary}"
    if ! oc exec \
        --request-timeout=30s \
        --namespace "${namespace}" \
        --container installer \
        "${selected_pod}" \
        -- sh -c 'cat -- "$1"' _ "${remote_path}" \
        >"${temporary}" 2>>"${error_log}"
    then
        rm -f "${temporary}"
        tmp_file=""
        return 1
    fi
    if [[ ! -s "${temporary}" ]]; then
        rm -f "${temporary}"
        tmp_file=""
        return 1
    fi
    if ! mv -f "${temporary}" "${destination}"; then
        log "ERROR: Failed to preserve ${description} at ${destination}"
        rm -f "${temporary}"
        tmp_file=""
        return 1
    fi
    tmp_file=""
}

preserve_partial_bundle() {
    local temporary="$1"
    local destination="$2"
    local deadline="$3"

    if run_with_deadline "${deadline}" mv -f "${temporary}" "${destination}.partial"; then
        log "Preserved incomplete or invalid bundle candidate at ${destination}.partial"
    else
        log "ERROR: Failed to preserve incomplete or invalid bundle candidate at ${destination}.partial"
        rm -f "${temporary}"
    fi
}

copy_bundle() {
    local selected_pod="$1"
    local remote_bundle="$2"
    local bundle_name
    bundle_name="$(basename "${remote_bundle}")"
    local destination="${output_dir}/${cluster_name}_${bundle_name}"
    local temporary="${destination}.tmp.$$"
    local checksum_destination="${destination}.sha256"
    local checksum_temporary="${checksum_destination}.tmp.$$"
    local checksum_output
    local checksum
    local validation_rc
    local deadline=$((SECONDS + BUNDLE_COPY_TIMEOUT))

    tmp_file="${temporary}"
    tmp_checksum="${checksum_temporary}"
    if ! run_with_deadline "${deadline}" oc exec \
        --request-timeout=2m \
        --namespace "${namespace}" \
        --container installer \
        "${selected_pod}" \
        -- sh -c 'cat -- "$1"' _ "${remote_bundle}" \
        >"${temporary}" 2>>"${error_log}"
    then
        rm -f "${temporary}"
        tmp_file=""
        tmp_checksum=""
        return 1
    fi

    if [[ ! -s "${temporary}" ]]; then
        rm -f "${temporary}"
        tmp_file=""
        tmp_checksum=""
        log "Hive install log bundle is present but empty: ${remote_bundle}"
        return 2
    fi

    validation_rc=0
    run_with_deadline "${deadline}" gzip -t "${temporary}" 2>>"${error_log}" || validation_rc=$?
    if (( validation_rc == 0 )); then
        run_with_deadline "${deadline}" tar -tzf "${temporary}" >/dev/null 2>>"${error_log}" || validation_rc=$?
    fi
    if (( validation_rc != 0 )); then
        preserve_partial_bundle "${temporary}" "${destination}" "${deadline}"
        tmp_file=""
        tmp_checksum=""
        if (( validation_rc == 1 || validation_rc == 2 )); then
            return 2
        fi
        return 1
    fi

    if ! checksum_output="$(run_with_deadline "${deadline}" sha256sum "${temporary}" 2>>"${error_log}")" \
        || [[ -z "${checksum_output}" ]]
    then
        log "ERROR: Failed to calculate checksum for ${bundle_name}"
        preserve_partial_bundle "${temporary}" "${destination}" "${deadline}"
        tmp_file=""
        tmp_checksum=""
        return 1
    fi
    checksum="${checksum_output%% *}"
    if ! printf '%s  %s\n' "${checksum}" "$(basename "${destination}")" >"${checksum_temporary}"; then
        log "ERROR: Failed to write checksum for ${bundle_name}"
        rm -f "${temporary}" "${checksum_temporary}"
        tmp_file=""
        tmp_checksum=""
        return 1
    fi

    if ! run_with_deadline "${deadline}" mv -f "${temporary}" "${destination}"; then
        log "ERROR: Failed to publish Hive install log bundle at ${destination}"
        rm -f "${temporary}" "${checksum_temporary}" "${destination}"
        tmp_file=""
        tmp_checksum=""
        return 1
    fi
    tmp_file=""

    if ! run_with_deadline "${deadline}" mv -f "${checksum_temporary}" "${checksum_destination}"; then
        log "ERROR: Failed to publish checksum at ${checksum_destination}"
        rm -f "${destination}" "${checksum_temporary}" "${checksum_destination}"
        tmp_checksum=""
        return 1
    fi
    tmp_checksum=""

    log "Preserved Hive install log bundle at ${destination}"
    return 0
}

deadline=$((SECONDS + timeout_seconds))
log "Starting Hive diagnostics collector for ${cluster_name} in namespace ${namespace} (timeout ${timeout_seconds}s)"

while (( SECONDS < deadline )); do
    if [[ "${shutdown_requested}" == true ]]; then
        break
    fi

    if ! pods_output="$(pod_names)"; then
        if [[ "${shutdown_requested}" == true ]]; then
            break
        fi
        sleep "${POLL_INTERVAL}"
        continue
    fi

    while IFS= read -r pod; do
        [[ -n "${pod}" ]] || continue

        if copy_remote_file "${pod}" /tmp/openshift-install-console.log \
            "${output_dir}/${cluster_name}_hive_installer_console.log" \
            "Hive installer console log"
        then
            log "Preserved Hive installer console log"
        fi
        if [[ "${shutdown_requested}" == true ]]; then
            break
        fi

        if copy_remote_file "${pod}" /output/.openshift_install.log \
            "${output_dir}/${cluster_name}_openshift_install.log" \
            "openshift-install log"
        then
            log "Preserved openshift-install log"
        fi
        if [[ "${shutdown_requested}" == true ]]; then
            break
        fi

        bundle_info=""
        if bundle_info="$(find_bundle "${pod}")" && [[ -n "${bundle_info}" ]]; then
            if [[ "${shutdown_requested}" == true ]]; then
                break
            fi
            if [[ "${bundle_info}" == *$'\t'* ]]; then
                bundle="${bundle_info%%$'\t'*}"
                bundle_signature="${bundle_info#*$'\t'}"
            else
                bundle="${bundle_info}"
                bundle_signature=""
            fi
            bundle_key="${pod}|${bundle}|${bundle_signature}"
            if [[ -z "${bundle_signature}" || -z "${invalid_bundle_keys[${bundle_key}]:-}" ]]; then
                copy_bundle "${pod}" "${bundle}"
                copy_rc=$?
                if (( copy_rc == 0 )); then
                    if [[ "${shutdown_requested}" == true ]]; then
                        log "Hive diagnostics collector stopped"
                    fi
                    exit 0
                fi
                if (( copy_rc == 2 )) && [[ -n "${bundle_signature}" ]]; then
                    invalid_bundle_keys["${bundle_key}"]=1
                    log "Skipping invalid Hive install log bundle until it changes: ${bundle}"
                fi
            fi
        fi
        if [[ "${shutdown_requested}" == true ]]; then
            break
        fi
    done <<<"${pods_output}"

    if [[ "${shutdown_requested}" != true ]]; then
        sleep "${POLL_INTERVAL}"
    fi
done

if [[ "${shutdown_requested}" == true ]]; then
    log "Hive diagnostics collector stopped"
    exit 0
fi

log "Timed out waiting for a Hive install log bundle; diagnostics may be incomplete"
exit 1
