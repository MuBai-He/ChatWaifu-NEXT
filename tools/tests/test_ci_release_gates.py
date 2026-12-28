import os
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_rust_ci_builds_the_real_tauri_application_on_every_platform() -> None:
    workflow = (ROOT / ".github/workflows/ci-rust.yml").read_text(encoding="utf-8")

    assert "pnpm --filter @chatwaifu/desktop build\n" in workflow
    assert "pnpm --filter @chatwaifu/desktop build:windows-x64" in workflow
    assert "uv sync --all-packages --all-groups --locked" in workflow
    assert "uv build --package chatwaifu-runtime" in workflow
    assert "tools/verify_product_artifacts.py --product desktop" in workflow
    assert "branches: [main]" in workflow
    sample = "crates/windows-appcontainer-host/src/platform/windows/launch.rs"
    config = yaml.load(workflow, Loader=yaml.BaseLoader)
    for trigger in ("push", "pull_request"):
        assert any(fnmatchcase(sample, path) for path in config["on"][trigger]["paths"])
    job = config["jobs"]["windows-host"]
    assert job["runs-on"] == "windows-latest"
    assert "cargo test --locked -p chatwaifu-appcontainer-host" in [
        step.get("run") for step in job["steps"]
    ]
    assert '"apps/desktop/**"' in workflow
    assert '"apps/web/**"' in workflow
    assert '"services/runtime/**"' in workflow


def test_web_ci_builds_frontend_products_without_a_native_host() -> None:
    workflow = (ROOT / ".github/workflows/ci-web.yml").read_text(encoding="utf-8")

    assert "pnpm --filter @chatwaifu/web build:web" in workflow
    assert "tools/verify_product_artifacts.py --product web" in workflow
    assert "pnpm --filter @chatwaifu/web build:desktop" in workflow
    assert "tools/verify_product_artifacts.py --product desktop" in workflow
    assert "@chatwaifu/desktop" not in workflow
    assert "cargo " not in workflow
    assert "branches: [main]" in workflow
    assert '"apps/web/**"' in workflow
    assert '"apps/desktop/**"' not in workflow


def test_browser_ci_owns_a_deterministic_runtime_smoke() -> None:
    workflow = (ROOT / ".github/workflows/ci-e2e-fake.yml").read_text(encoding="utf-8")

    assert 'CHATWAIFU_E2E_RUNTIME: "1"' in workflow
    assert "uv run python tools/run_runtime.py" in workflow
    assert "CHATWAIFU_LLM__PROVIDER=demo" in workflow
    assert "CHATWAIFU_TTS__PROVIDER=fake" in workflow
    assert "Stop deterministic Runtime" in workflow


def test_product_tag_workflows_are_independent_and_not_path_filtered() -> None:
    web = (ROOT / ".github/workflows/release-web.yml").read_text(encoding="utf-8")
    desktop = (ROOT / ".github/workflows/release-desktop.yml").read_text(encoding="utf-8")

    assert '"web-v*"' in web
    assert "verify --product web --tag" in web
    assert "build:web" in web
    assert "gh release create" in web
    assert "paths:" not in web

    assert '"desktop-v*"' in desktop
    assert "workflow_dispatch:" in desktop
    assert "desktop-components:\n    if: github.event_name == 'push'" in desktop
    assert "verify --product desktop --tag" in desktop
    assert "@chatwaifu/desktop build" in desktop
    assert "uv build --package chatwaifu-runtime" in desktop
    assert "gh release create" not in desktop
    assert "Desktop candidate only" in desktop
    assert "paths:" not in desktop


def test_desktop_candidate_builds_a_self_contained_unsigned_windows_x64_installer() -> None:
    workflow = (ROOT / ".github/workflows/release-desktop.yml").read_text(encoding="utf-8")

    assert "runs-on: windows-latest" in workflow
    assert "target: x86_64-pc-windows-msvc" in workflow
    assert "tools/windows/bootstrap_x64.ps1 -RecreateEnvironment" in workflow
    assert 'if ($pythonPlatform -ne "win-amd64")' in workflow
    assert '$rustTargets -notcontains "x86_64-pc-windows-msvc"' in workflow
    assert "tools/windows/build_installer_x64.ps1" in workflow
    assert "Build and smoke frozen Runtime plus unsigned NSIS installer" in workflow
    assert "Install, launch, and uninstall the Windows x64 candidate" in workflow
    assert "tools/windows/smoke_installed_x64.ps1" in workflow
    assert 'Get-ChildItem -Path "dist/windows/installer" -Filter "*-setup.exe"' in workflow
    assert "Get-FileHash -Path $installer.FullName -Algorithm SHA256" in workflow
    assert "Upload unsigned Windows x64 installer" in workflow
    assert "${{ env.WINDOWS_INSTALLER_SHA256 }}" in workflow
    assert "gh release create" not in workflow


def test_windows_installed_product_smoke_covers_layout_lifecycle_and_data() -> None:
    smoke = (ROOT / "tools/windows/smoke_installed_x64.ps1").read_text(encoding="utf-8")

    assert "$StartupTimeoutSeconds = 600" in smoke
    assert "Get-CurrentUserUninstallEntries" in smoke
    assert "ExpectedMachine = 0x8664" in smoke
    assert "runtime-sidecar\\chatwaifu-runtime.exe" in smoke
    assert "bin\\chatwaifu-appcontainer-host.exe" in smoke
    assert "ChatWaifu NEXT Runtime" in smoke
    assert "Start Menu\\Programs\\$ProductName.lnk" in smoke
    assert "SpecialFolder]::DesktopDirectory" in smoke
    assert "Silent uninstall left the Desktop shortcut behind" in smoke
    assert "Get-CurrentUserManufacturerProductMetadata" in smoke
    assert "Silent uninstall left manufacturer product metadata" in smoke
    assert "[Microsoft.Win32.RegistryView]::Registry64" in smoke
    assert "[Microsoft.Win32.RegistryView]::Registry32" in smoke
    assert "-RegistryViews @($RegistryView)" in smoke
    assert "Silent uninstall left a standard uninstall entry" in smoke
    assert "$UnquotedPath = $Path.Trim().Trim('\"')" in smoke
    assert "/v1/runtime/health" in smoke
    assert '$RuntimeSupervisorArgument = "--chatwaifu-runtime-supervisor"' in smoke
    assert "Get-OwnedRuntimeSupervisor" in smoke
    assert "[int]$_.ProcessId -eq [int]$Runtime.ParentProcessId" in smoke
    assert "[int]$_.ParentProcessId -eq $OwnerProcessId" in smoke
    assert "Test-PathEqual $_.ExecutablePath $HostExecutable" in smoke
    assert "[regex]::Escape($RuntimeSupervisorArgument)" in smoke
    assert "SupervisorProcessId = [int]$Supervisor.ProcessId" in smoke
    assert "[int]$Runtime.ParentProcessId -ne $Owner.Id" not in smoke
    assert "Stop-Process -Id $HostProcess.Id -Force" in smoke
    assert "Wait-ForProcessExit -ProcessId $SupervisorProcessId" in smoke
    assert "$HostProcesses.Count -eq 0" in smoke
    assert "Assert-RuntimeStopped" in smoke
    assert 'ArgumentList "/S"' in smoke
    assert "Wait-ForPathRemoval" in smoke
    assert "Silent uninstall removed the preservation marker" in smoke
    assert "test-owned markers were removed after verification" in smoke


@pytest.mark.skipif(os.name != "nt", reason="requires Windows PowerShell")
def test_windows_installed_smoke_distinguishes_supervisor_process_role() -> None:
    smoke_path = ROOT / "tools/windows/smoke_installed_x64.ps1"
    powershell = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    environment = os.environ.copy()
    environment["CHATWAIFU_TEST_INSTALLED_SMOKE"] = str(smoke_path)
    command = r"""
$Source = Get-Content -Raw -LiteralPath $env:CHATWAIFU_TEST_INSTALLED_SMOKE
$Tokens = $null
$Errors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseInput(
    $Source,
    [ref]$Tokens,
    [ref]$Errors
)
foreach ($Name in @(
    "Get-NormalizedPath",
    "Test-PathEqual",
    "Get-OwnedRuntimeSupervisor"
)) {
    $Node = @($Ast.FindAll({
        param($Candidate)
        $Candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $Candidate.Name -eq $Name
    }, $true))[0]
    if ($null -eq $Node) {
        throw "Installed smoke function is missing: $Name"
    }
    Invoke-Expression $Node.Extent.Text
}

$RuntimeSupervisorArgument = "--chatwaifu-runtime-supervisor"
$HostPath = "C:\Users\tester\AppData\Local\ChatWaifu NEXT\chatwaifu-desktop-host.exe"
$Foreground = [PSCustomObject]@{
    ProcessId = 100
    ParentProcessId = 50
    ExecutablePath = $HostPath
    CommandLine = '"C:\Users\tester\AppData\Local\ChatWaifu NEXT\chatwaifu-desktop-host.exe"'
}
$Supervisor = [PSCustomObject]@{
    ProcessId = 200
    ParentProcessId = 100
    ExecutablePath = $HostPath
    CommandLine = (
        '"C:\Users\tester\AppData\Local\ChatWaifu NEXT\chatwaifu-desktop-host.exe" ' +
        '--chatwaifu-runtime-supervisor -- runtime.exe'
    )
}
$RuntimePath = Join-Path (Split-Path $HostPath) "runtime-sidecar\chatwaifu-runtime.exe"
$Runtime = [PSCustomObject]@{
    ProcessId = 300
    ParentProcessId = 200
    ExecutablePath = $RuntimePath
}
$Resolved = Get-OwnedRuntimeSupervisor -Runtime $Runtime `
    -OwnerProcessId $Foreground.ProcessId -HostExecutable $HostPath `
    -InstalledHostProcesses @($Foreground, $Supervisor)
if ($null -eq $Resolved -or $Resolved.ProcessId -ne $Supervisor.ProcessId) {
    throw "The valid Host -> supervisor -> Runtime chain was rejected."
}

$ForegroundImpostor = [PSCustomObject]@{
    ProcessId = 200
    ParentProcessId = 100
    ExecutablePath = $HostPath
    CommandLine = '"C:\Users\tester\AppData\Local\ChatWaifu NEXT\chatwaifu-desktop-host.exe"'
}
$Resolved = Get-OwnedRuntimeSupervisor -Runtime $Runtime `
    -OwnerProcessId $Foreground.ProcessId -HostExecutable $HostPath `
    -InstalledHostProcesses @($Foreground, $ForegroundImpostor)
if ($null -ne $Resolved) {
    throw "A foreground Host without the supervisor role argument was accepted."
}

$UnownedSupervisor = [PSCustomObject]@{
    ProcessId = 200
    ParentProcessId = 999
    ExecutablePath = $HostPath
    CommandLine = $Supervisor.CommandLine
}
$Resolved = Get-OwnedRuntimeSupervisor -Runtime $Runtime `
    -OwnerProcessId $Foreground.ProcessId -HostExecutable $HostPath `
    -InstalledHostProcesses @($Foreground, $UnownedSupervisor)
if ($null -ne $Resolved) {
    throw "A supervisor outside the foreground Host process tree was accepted."
}
"process-role-contract-passed"
"""
    completed = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        check=False,
        capture_output=True,
        env=environment,
        text=True,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "process-role-contract-passed" in completed.stdout


def test_desktop_candidate_rejects_private_character_and_model_overlays() -> None:
    workflow = (ROOT / ".github/workflows/release-desktop.yml").read_text(encoding="utf-8")

    assert "Reject private Live2D and local model overlays" in workflow
    assert '"apps/web/public/vendor/live2d"' in workflow
    assert '".local/live2d"' in workflow
    assert '".local/models"' in workflow
    assert '".local/training"' in workflow
    assert '".local/vendors"' in workflow
    assert "-Live2DSource" not in workflow
