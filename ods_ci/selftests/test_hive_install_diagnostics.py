"""Selftests for the Hive install diagnostics collector."""

import io
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import jinja2
import pytest
import yaml

COLLECTOR = (
    Path(__file__).parents[1] / "tasks" / "Resources" / "Provisioning" / "Hive" / "collect_hive_install_diagnostics.sh"
)
PROVISION_ROBOT = COLLECTOR.with_name("provision.robot")
AWS_STS_TEMPLATE = COLLECTOR.parent / "AWS/aws-clusterdeployment.yaml"
DOCS = Path(__file__).parents[1] / "docs" / "infrastructure_configuration_variables.md"
BUNDLE_NAME = "log-bundle-20261222120000.tar.gz"


def make_bundle(path: Path) -> None:
    payload = b"bootstrap bootkube journal\n"
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("bootstrap/bootkube-journal.log")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))


@pytest.fixture
def fake_oc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    bin_dir.mkdir()
    state_dir.mkdir()
    oc = bin_dir / "oc"
    oc.write_text(
        """#!/usr/bin/env bash
set -u
state_dir="${FAKE_OC_STATE_DIR:?}"
printf '%s\\n' "$*" >> "${state_dir}/calls.log"
if [[ "$1" == "get" && "$2" == "secret" ]]; then
    for arg in "$@"; do
        if [[ "$arg" == go-template=* && "$arg" == *$'\n'* ]]; then
            echo "Error: go-template contains a literal newline" >&2
            exit 1
        fi
    done
    if [[ -f "${state_dir}/secret_get_forbidden" ]]; then
        echo "Error from server (Forbidden): secrets \"$3\" is forbidden" >&2
        exit 1
    fi
    keys_file="${state_dir}/secrets/$3.keys"
    if [[ ! -f "${keys_file}" ]]; then
        echo "Error from server (NotFound): secrets \"$3\" not found" >&2
        exit 1
    fi
    cat "${keys_file}"
    exit 0
fi
if [[ "$1" == "get" ]]; then
    if [[ -f "${state_dir}/get_fails" ]]; then
        echo 'Unable to connect to the server' >&2
        exit 1
    fi
    printf 'hive-pod-0\\n'
    exit 0
fi
if [[ "$1" == "exec" ]]; then
    if [[ -f "${state_dir}/exec_forbidden" ]]; then
        echo 'Error from server (Forbidden): pods/exec is forbidden' >&2
        exit 1
    fi
    operation=""
    for arg in "$@"; do
        case "$arg" in
            *'for candidate in /output/log-bundle'*)
                operation="find"
                ;;
            *'cat -- "$1"'*)
                operation="cat"
                ;;
        esac
    done
    if [[ "$operation" == "find" ]]; then
        if [[ -f "${state_dir}/slow_bundle_find" ]]; then
            touch "${state_dir}/bundle_find_started"
            sleep 1
        fi
        count=0
        [[ ! -f "${state_dir}/find_count" ]] || count="$(cat "${state_dir}/find_count")"
        count=$((count + 1))
        printf '%s' "$count" > "${state_dir}/find_count"
        threshold=0
        [[ ! -f "${state_dir}/bundle_threshold" ]] || threshold="$(cat "${state_dir}/bundle_threshold")"
        if (( count > threshold )); then
            signature="1:100"
            [[ ! -f "${state_dir}/bundle_signature" ]] || signature="$(cat "${state_dir}/bundle_signature")"
            printf '/output/%s\\t%s\\n' "${FAKE_OC_BUNDLE_NAME}" "${signature}"
        fi
        exit 0
    fi
    if [[ "$operation" == "cat" ]]; then
        for remote_path in "$@"; do :; done
        case "$remote_path" in
            /output/log-bundle-*.tar.gz)
                if [[ -f "${state_dir}/slow_bundle_copy" ]]; then
                    touch "${state_dir}/bundle_copy_started"
                    sleep 1
                fi
                count=0
                [[ ! -f "${state_dir}/bundle_copy_count" ]] || count="$(cat "${state_dir}/bundle_copy_count")"
                count=$((count + 1))
                printf '%s' "$count" > "${state_dir}/bundle_copy_count"
                [[ ! -f "${state_dir}/bundle_source" ]] || cat "${state_dir}/bundle_source"
                ;;
            /tmp/openshift-install-console.log)
                if [[ -f "${state_dir}/dynamic_logs" ]]; then
                    count=0
                    [[ ! -f "${state_dir}/console_count" ]] || count="$(cat "${state_dir}/console_count")"
                    count=$((count + 1))
                    printf '%s' "$count" > "${state_dir}/console_count"
                    printf 'console refresh %s\n' "$count"
                else
                    [[ ! -f "${state_dir}/console_source" ]] || cat "${state_dir}/console_source"
                fi
                ;;
            /output/.openshift_install.log)
                if [[ -f "${state_dir}/dynamic_logs" ]]; then
                    count=0
                    [[ ! -f "${state_dir}/installer_count" ]] || count="$(cat "${state_dir}/installer_count")"
                    count=$((count + 1))
                    printf '%s' "$count" > "${state_dir}/installer_count"
                    printf 'installer refresh %s\n' "$count"
                else
                    [[ ! -f "${state_dir}/installer_source" ]] || cat "${state_dir}/installer_source"
                fi
                ;;
            *)
                exit 1
                ;;
        esac
        exit $?
    fi
fi
exit 2
"""
    )
    oc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_OC_STATE_DIR", str(state_dir))
    monkeypatch.setenv("FAKE_OC_BUNDLE_NAME", BUNDLE_NAME)
    monkeypatch.setenv("HIVE_DIAGNOSTICS_POLL_INTERVAL", "0.01")
    return state_dir


def run_collector(output_dir: Path | str, timeout: int = 5, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            str(COLLECTOR),
            "caas-jenkins",
            "hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision",
            str(output_dir),
            "sts-e2e-test",
            str(timeout),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        cwd=cwd,
    )


def test_collects_valid_bundle_and_auxiliary_logs(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "console_source").write_text("installer console output\n")
    (fake_oc / "installer_source").write_text("openshift-install log\n")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    bundle = output_dir / f"sts-e2e-test_{BUNDLE_NAME}"
    assert bundle.is_file()
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256").is_file()
    assert (output_dir / "sts-e2e-test_hive_installer_console.log").read_text() == "installer console output\n"
    assert (output_dir / "sts-e2e-test_openshift_install.log").read_text() == "openshift-install log\n"
    assert "Preserved Hive install log bundle" in result.stdout
    exec_calls = [line for line in (fake_oc / "calls.log").read_text().splitlines() if line.startswith("exec ")]
    assert exec_calls
    assert all("--container installer" in call for call in exec_calls)
    with tarfile.open(bundle, "r:gz") as archive:
        assert archive.extractfile("bootstrap/bootkube-journal.log").read() == b"bootstrap bootkube journal\n"
    assert not list(output_dir.glob("*.partial"))


def test_waits_for_late_bundle(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "bundle_threshold").write_text("2")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert int((fake_oc / "find_count").read_text()) >= 3
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").is_file()


def test_invalid_bundle_is_kept_as_partial(fake_oc: Path, tmp_path: Path) -> None:
    (fake_oc / "bundle_source").write_bytes(b"not a gzip stream")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir, timeout=1)

    assert result.returncode == 1
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.partial").read_bytes() == b"not a gzip stream"
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").exists()
    assert "incomplete or invalid bundle candidate" in result.stdout
    assert "Timed out waiting" in result.stdout


def test_invalid_bundle_is_copied_once_per_remote_signature(fake_oc: Path, tmp_path: Path) -> None:
    (fake_oc / "bundle_source").write_bytes(b"not a gzip stream")
    (fake_oc / "bundle_signature").write_text("14:100")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir, timeout=1)

    assert result.returncode == 1
    assert (fake_oc / "bundle_copy_count").read_text() == "1"
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.partial").is_file()


def test_invalid_bundle_is_retried_after_remote_signature_changes(fake_oc: Path, tmp_path: Path) -> None:
    (fake_oc / "bundle_source").write_bytes(b"not a gzip stream")
    (fake_oc / "bundle_signature").write_text("14:100")
    output_dir = tmp_path / "artifacts"
    process = subprocess.Popen(
        [
            str(COLLECTOR),
            "caas-jenkins",
            "hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision",
            str(output_dir),
            "sts-e2e-test",
            "10",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    partial = output_dir / f"sts-e2e-test_{BUNDLE_NAME}.partial"
    deadline = time.monotonic() + 5
    while not partial.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert partial.is_file()
    assert (fake_oc / "bundle_copy_count").read_text() == "1"

    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "bundle_signature").write_text("42:200")
    output, _ = process.communicate(timeout=10)

    assert process.returncode == 0, output
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").is_file()
    assert int((fake_oc / "bundle_copy_count").read_text()) >= 2


def test_exec_forbidden_is_best_effort(fake_oc: Path, tmp_path: Path) -> None:
    (fake_oc / "exec_forbidden").touch()
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir, timeout=1)

    assert result.returncode == 1
    assert "Forbidden" in (output_dir / "sts-e2e-test_diagnostics_collector_errors.log").read_text()
    assert not list(output_dir.glob("*.tar.gz"))
    assert not list(output_dir.glob("*.partial"))


def test_process_can_be_terminated(fake_oc: Path, tmp_path: Path) -> None:
    output_dir = tmp_path / "artifacts"
    process = subprocess.Popen(
        [
            str(COLLECTOR),
            "caas-jenkins",
            "hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision",
            str(output_dir),
            "sts-e2e-test",
            "60",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    time.sleep(0.2)

    process.terminate()
    output, _ = process.communicate(timeout=5)

    assert process.returncode == 0
    assert "Starting Hive diagnostics collector" in output
    assert "Hive diagnostics collector stopped" in output
    assert not list(output_dir.glob("*.partial"))


def test_sha256_contains_basename_only(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    sha_file = output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256"
    assert sha_file.is_file()
    content = sha_file.read_text().strip()
    # Must be "<hash>  <basename>" not absolute path
    assert f"  sts-e2e-test_{BUNDLE_NAME}" in content
    assert "/" not in content.split()[-1] or content.split()[-1] == f"sts-e2e-test_{BUNDLE_NAME}"
    # Verify sha256sum -c works from output_dir
    check = subprocess.run(
        ["sha256sum", "-c", str(sha_file)], cwd=str(output_dir), capture_output=True, text=True, check=False
    )
    assert check.returncode == 0, check.stdout + check.stderr


def write_provision_resource(tmp_path: Path) -> Path:
    resource = tmp_path / "ods_ci/tasks/Resources/Provisioning/Hive/provision.robot"
    resource.parent.mkdir(parents=True, exist_ok=True)
    resource.write_text(PROVISION_ROBOT.read_text())
    common = tmp_path / "ods_ci/tests/Resources/Common.robot"
    common.parent.mkdir(parents=True, exist_ok=True)
    common.write_text("*** Settings ***\nLibrary    Process\nLibrary    OperatingSystem\n")
    return resource


def run_robot_tests(
    tmp_path: Path,
    test_cases: str,
    variables: str = "",
    release_image: str = "quay.io/openshift-release-dev/ocp-release:4.20.0-multi",
) -> subprocess.CompletedProcess:
    resource = write_provision_resource(tmp_path)
    suite = tmp_path / "robot/suite.robot"
    suite.parent.mkdir(exist_ok=True)
    suite.write_text(
        f"""*** Settings ***
Resource    {resource}
Library    OperatingSystem

*** Variables ***
${{artifacts_dir}}    {tmp_path / "artifacts"}
${{cluster_name}}    sts-e2e-test
${{hive_namespace}}    caas-jenkins
${{label_selector}}    hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision
${{release_image}}    {release_image}
{variables}
*** Test Cases ***
{test_cases}
"""
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "robot",
            "--outputdir",
            str(tmp_path / "robot-output"),
            str(suite),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def write_sts_secret_keys(state_dir: Path, manifest_keys: str, signing_keys: str) -> None:
    secrets_dir = state_dir / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    (secrets_dir / "sts-e2e-test-manifests.keys").write_text(manifest_keys)
    (secrets_dir / "sts-e2e-test-signing-key.keys").write_text(signing_keys)


def test_auxiliary_logs_are_refreshed_until_bundle_is_found(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "bundle_threshold").write_text("2")
    (fake_oc / "dynamic_logs").touch()
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert int((fake_oc / "console_count").read_text()) >= 3
    assert int((fake_oc / "installer_count").read_text()) >= 3
    assert (output_dir / "sts-e2e-test_hive_installer_console.log").read_text() == "console refresh 3\n"
    assert (output_dir / "sts-e2e-test_openshift_install.log").read_text() == "installer refresh 3\n"


def test_relative_output_dir_creates_verifiable_checksum(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())

    result = run_collector("artifacts", cwd=tmp_path)

    output_dir = tmp_path / "artifacts"
    sha_file = output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256"
    assert result.returncode == 0, result.stdout + result.stderr
    assert sha_file.is_file(), result.stdout + result.stderr
    check = subprocess.run(
        ["sha256sum", "-c", sha_file.name],
        cwd=output_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stdout + check.stderr


def test_checksum_failure_does_not_publish_bundle(
    fake_oc: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    fail_bin = tmp_path / "fail-bin"
    fail_bin.mkdir()
    failing_sha256sum = fail_bin / "sha256sum"
    failing_sha256sum.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *log-bundle* ]]; then\n'
        "    exit 1\n"
        "fi\n"
        'exec /usr/bin/sha256sum "$@"\n'
    )
    failing_sha256sum.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fail_bin}:{os.environ['PATH']}")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 1
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").exists()
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256").exists()
    assert not list(output_dir.glob("*.tmp.*"))
    assert "Preserved Hive install log bundle" not in result.stdout


def test_bundle_move_failure_does_not_report_success(
    fake_oc: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    fail_bin = tmp_path / "fail-bin"
    fail_bin.mkdir()
    failing_mv = fail_bin / "mv"
    failing_mv.write_text(
        "#!/usr/bin/env bash\n" 'if [[ "$*" == *log-bundle* ]]; then\n' "    exit 1\n" "fi\n" 'exec /usr/bin/mv "$@"\n'
    )
    failing_mv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fail_bin}:{os.environ['PATH']}")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 1
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").exists()
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256").exists()
    assert not list(output_dir.glob("*.tmp.*"))
    assert "Preserved Hive install log bundle" not in result.stdout


def test_auxiliary_log_move_failure_is_not_reported_as_success(
    fake_oc: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "console_source").write_text("installer console output\n")
    fail_bin = tmp_path / "fail-bin"
    fail_bin.mkdir()
    failing_mv = fail_bin / "mv"
    failing_mv.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *_hive_installer_console.log* ]]; then\n'
        "    exit 1\n\n"
        "fi\n"
        'exec /usr/bin/mv "$@"\n'
    )
    failing_mv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fail_bin}:{os.environ['PATH']}")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (output_dir / "sts-e2e-test_hive_installer_console.log").exists()
    assert not list(output_dir.glob("*.tmp.*"))
    assert "Preserved Hive installer console log" not in result.stdout
    assert "Failed to preserve Hive installer console log" in result.stdout


def test_term_during_bundle_copy_publishes_validated_bundle(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "slow_bundle_copy").touch()
    output_dir = tmp_path / "artifacts"
    process = subprocess.Popen(
        [
            str(COLLECTOR),
            "caas-jenkins",
            "hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision",
            str(output_dir),
            "sts-e2e-test",
            "60",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 5
    while not (fake_oc / "bundle_copy_started").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (fake_oc / "bundle_copy_started").is_file()

    process.terminate()
    output, _ = process.communicate(timeout=10)

    bundle = output_dir / f"sts-e2e-test_{BUNDLE_NAME}"
    assert process.returncode == 0, output
    assert bundle.is_file()
    assert (output_dir / f"sts-e2e-test_{BUNDLE_NAME}.sha256").is_file()
    assert "Preserved Hive install log bundle" in output
    assert "Hive diagnostics collector stopped" in output
    assert not list(output_dir.glob("*.partial"))


@pytest.mark.parametrize("slow_command", ["gzip", "sha256sum"])
def test_bundle_copy_timeout_cleans_temporary_files(
    fake_oc: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_command: str
) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    slow_bin = tmp_path / "slow-bin"
    slow_bin.mkdir()
    slow_command_path = slow_bin / slow_command
    slow_command_path.write_text(f'#!/usr/bin/env bash\nsleep 2\nexec /usr/bin/{slow_command} "$@"\n')
    slow_command_path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow_bin}:{os.environ['PATH']}")
    monkeypatch.setenv("HIVE_DIAGNOSTICS_BUNDLE_COPY_TIMEOUT", "1")
    output_dir = tmp_path / "artifacts"

    result = run_collector(output_dir, timeout=2)

    assert result.returncode == 1, result.stdout + result.stderr
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").exists()
    assert not list(output_dir.glob("*.tmp.*"))


def test_term_during_bundle_find_does_not_start_bundle_copy(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "slow_bundle_find").touch()
    output_dir = tmp_path / "artifacts"
    process = subprocess.Popen(
        [
            str(COLLECTOR),
            "caas-jenkins",
            "hive.openshift.io/cluster-deployment-name=sts-e2e-test,hive.openshift.io/job-type=provision",
            str(output_dir),
            "sts-e2e-test",
            "60",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 5
    while not (fake_oc / "bundle_find_started").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    process.terminate()
    output, _ = process.communicate(timeout=10)

    assert (fake_oc / "bundle_find_started").is_file(), output
    assert process.returncode == 0, output
    assert not (output_dir / f"sts-e2e-test_{BUNDLE_NAME}").exists()
    assert "Preserved Hive install log bundle" not in output
    assert "Hive diagnostics collector stopped" in output


def test_robot_start_failure_is_best_effort(tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """Start Failure Is Best Effort
    ${collector}=    Start Hive Install Diagnostics Collector    provision    caas-jenkins    not-a-time
    Should Be Equal    ${collector}    ${None}
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_robot_stop_does_not_kill_inflight_bundle_copy(fake_oc: Path, tmp_path: Path) -> None:
    bundle_source = tmp_path / "source.tar.gz"
    make_bundle(bundle_source)
    (fake_oc / "bundle_source").write_bytes(bundle_source.read_bytes())
    (fake_oc / "slow_bundle_copy").touch()
    output_dir = tmp_path / "artifacts"
    bundle = output_dir / f"sts-e2e-test_{BUNDLE_NAME}"

    result = run_robot_tests(
        tmp_path,
        f"""Stop Waits For Inflight Bundle Copy
    Create Directory    ${{artifacts_dir}}
    ${{collector}}=    Start Process
    ...    {COLLECTOR}
    ...    caas-jenkins
    ...    ${{label_selector}}
    ...    ${{artifacts_dir}}
    ...    sts-e2e-test
    ...    60
    ...    stdout=${{artifacts_dir}}/collector.log
    ...    stderr=STDOUT
    Wait Until Keyword Succeeds    5s    0.05s    File Should Exist    {fake_oc / "bundle_copy_started"}
    Stop Hive Install Diagnostics Collector    ${{collector}}
    File Should Exist    {bundle}
    File Should Exist    {bundle}.sha256
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_template_selection_distinguishes_direct_sts_from_cluster_pool(tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """Direct AWS Uses STS Template
    Set Task Variable    ${use_cluster_pool}    ${False}
    Select Provisioner Template    AWS
    Should Be Equal    ${template}    tasks/Resources/Provisioning/Hive/AWS/aws-clusterdeployment.yaml

Pooled AWS Uses Cluster Pool Template
    Set Task Variable    ${use_cluster_pool}    ${True}
    Select Provisioner Template    AWS
    Should Be Equal    ${template}    tasks/Resources/Provisioning/Hive/AWS/aws-cluster.yaml
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_console_log_copy_failure_is_best_effort(tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """Console Log Copy Failure Is Best Effort
    Create Directory    ${artifacts_dir}
    Copy Collector Console Log    ${artifacts_dir}/missing.log    ${artifacts_dir}/install.log
    File Should Not Exist    ${artifacts_dir}/install.log
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_console_log_copy_preserves_existing_file(tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """Console Log Copy Preserves Existing File
    Create Directory    ${artifacts_dir}
    Create File    ${artifacts_dir}/collector.log    console output
    Copy Collector Console Log    ${artifacts_dir}/collector.log    ${artifacts_dir}/install.log
    File Should Exist    ${artifacts_dir}/install.log
    ${content}=    Get File    ${artifacts_dir}/install.log
    Should Be Equal    ${content}    console output
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_aws_sts_template_uses_release_image_and_supported_fallback() -> None:
    template = jinja2.Template(AWS_STS_TEMPLATE.read_text())
    template_data = {
        "base_domain": "example.invalid",
        "hive_claim_ns": "hive",
        "AWS_ACCESS_KEY_ID": "test-access-key",
        "AWS_SECRET_ACCESS_KEY": "test-secret-key",
        "release_image": "registry.example.invalid/ocp:4.20.5-x86_64",
        "openshift_image": "registry.example.invalid/should-not-be-used:4.15.0",
    }

    rendered = template.render(**template_data)
    items = yaml.safe_load(rendered)["items"]
    image_set = next(item for item in items if item["kind"] == "ClusterImageSet")
    install_secret = next(
        item for item in items if item["kind"] == "Secret" and item["metadata"]["name"].endswith("-install-config")
    )
    cluster_deployment = next(item for item in items if item["kind"] == "ClusterDeployment")
    install_config = yaml.safe_load(install_secret["stringData"]["install-config.yaml"])

    assert image_set["spec"]["releaseImage"] == template_data["release_image"]
    assert install_config["credentialsMode"] == "Manual"
    assert cluster_deployment["spec"]["provisioning"]["manifestsSecretRef"]["name"] == "rhodsaws-manifests"
    assert cluster_deployment["spec"]["boundServiceAccountSigningKeySecretRef"]["name"] == "rhodsaws-signing-key"

    fallback_data = {key: value for key, value in template_data.items() if key != "release_image"}
    default_image = next(
        item for item in yaml.safe_load(template.render(**fallback_data))["items"] if item["kind"] == "ClusterImageSet"
    )["spec"]["releaseImage"]
    match = re.search(r":(\d+)\.(\d+)\.", default_image)
    assert match is not None
    assert tuple(int(part) for part in match.groups()) >= (4, 20)


def test_aws_sts_docs_do_not_advertise_pre_420_release_image_default() -> None:
    row = next(line for line in DOCS.read_text().splitlines() if line.startswith("| `release_image`"))

    assert "4.15.25" not in row
    assert "4.20.0-multi" in row
    assert "Template-dependent" in row


def test_aws_sts_preflight_accepts_ccoctl_secret_keys(fake_oc: Path, tmp_path: Path) -> None:
    write_sts_secret_keys(
        fake_oc,
        "cluster-authentication-02-config.yaml\noauth-02-config.yaml\n",
        "bound-service-account-signing-key.key\n",
    )

    result = run_robot_tests(
        tmp_path,
        """AWS STS Prerequisites Are Present
    Validate AWS STS Prerequisites
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    secret_calls = [line for line in (fake_oc / "calls.log").read_text().splitlines() if line.startswith("get secret ")]
    assert len(secret_calls) == 2
    assert all("go-template" in call for call in secret_calls)
    assert all('go-template={{range $k, $v := .data}}{{$k}}{{"\\n"}}{{end}}' in call for call in secret_calls)
    assert all("-o json" not in call for call in secret_calls)


def test_aws_sts_preflight_rejects_release_older_than_420(fake_oc: Path, tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """AWS STS Rejects Unsupported Release
    Run Keyword And Expect Error    *AWS STS requires OpenShift 4.20 or newer*    Validate AWS STS Prerequisites
""",
        release_image="quay.io/openshift-release-dev/ocp-release:4.15.25-multi",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (fake_oc / "calls.log").exists()


def test_aws_sts_preflight_rejects_unparseable_release_image(fake_oc: Path, tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """AWS STS Rejects Unparseable Release
    Run Keyword And Expect Error    *could not parse release_image*    Validate AWS STS Prerequisites
""",
        release_image="registry.example.invalid/ocp-release:latest",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (fake_oc / "calls.log").exists()


def test_aws_sts_preflight_requires_ccoctl_manifest_key(fake_oc: Path, tmp_path: Path) -> None:
    write_sts_secret_keys(
        fake_oc,
        "some-other-key.yaml\n",
        "bound-service-account-signing-key.key\n",
    )

    result = run_robot_tests(
        tmp_path,
        """AWS STS Manifests Key Is Required
    Run Keyword And Expect Error    *cluster-authentication-02-config.yaml*    Validate AWS STS Prerequisites
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_aws_sts_preflight_requires_secrets_to_exist(fake_oc: Path, tmp_path: Path) -> None:
    result = run_robot_tests(
        tmp_path,
        """AWS STS Secrets Are Required
    Run Keyword And Expect Error    *sts-e2e-test-manifests*could not be read*NotFound*    Validate AWS STS Prerequisites
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_aws_sts_preflight_reports_secret_read_errors(fake_oc: Path, tmp_path: Path) -> None:
    (fake_oc / "secret_get_forbidden").touch()

    result = run_robot_tests(
        tmp_path,
        """AWS STS Secret Read Errors Are Reported
    Run Keyword And Expect Error    *could not be read*Forbidden*    Validate AWS STS Prerequisites
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr
