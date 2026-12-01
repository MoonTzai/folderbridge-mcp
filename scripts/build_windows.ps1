[CmdletBinding()]
param(
    [string]$Python = "python",
    [string]$ReleaseRoot = ""
)

$ErrorActionPreference = "Stop"

# Approved FolderBridge tasks intentionally run with a minimal environment.
# Older packaged runners may omit Windows home-directory variables entirely,
# while PyInstaller/Path.home() still requires USERPROFILE. Recover it from
# the Windows user profile API instead of trusting an inherited path.
if (-not $env:USERPROFILE) {
    $userProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
    if (-not $userProfile) {
        throw "Cannot determine the current Windows user profile directory."
    }
    $env:USERPROFILE = $userProfile
}

$projectRoot = Split-Path -Parent $PSScriptRoot
$workDir = Join-Path $projectRoot ".build\pyinstaller"
$specDir = Join-Path $projectRoot ".build"
$bundledExtensions = @("office", "skill-engine")
$bundledSkillPacks = @("matt-pocock-engineering")
$publicExternalExtensions = @(
    "blender-toolkit",
    "chatgpt-web-llm-adapter",
    "comfyui",
    "download-toolkit",
    "exe-packager-toolkit",
    "ffmpeg-toolkit",
    "ftp-toolkit",
    "godot-ai",
    "git-publisher",
    "gpt-sovits-local",
    "offline-asr-toolkit",
    "pdf-toolkit",
    "remotion-toolkit",
    "storyboard-chatgpt-web",
    "testonline-host",
    "windows-capture-toolkit"
)
$externalReleaseFileAllowlists = @{
    "git-publisher" = @("folderbridge-extension.json", "plugin.py", "README.md")
    # Only these public runtime/installer files are released. Never add local
    # profiles, TLS certificates, workspaces, logs, backups or private notes.
    "exe-packager-toolkit" = @("folderbridge-extension.json", "plugin.py", "README.md", "install.ps1")
    "offline-asr-toolkit" = @("folderbridge-extension.json", "plugin.py", "asr_worker.py", "README.md", "install.ps1")
    "remotion-toolkit" = @("folderbridge-extension.json", "plugin.py", "bridge.cjs", "README.md", "install.ps1")
    "testonline-host" = @("folderbridge-extension.json", "plugin.py", "server.py", "tls_cert.py", "README.md", "install.ps1")
    "chatgpt-web-llm-adapter" = @(
        "folderbridge-extension.json",
        "plugin.py",
        "browser_runtime.py",
        "standalone.py",
        "launch-standalone.ps1",
        "README.md",
        "install.ps1"
    )
    "storyboard-chatgpt-web" = @(
        "folderbridge-extension.json",
        "plugin.py",
        "bridge.cjs",
        "live_judge.py",
        "live_generator.py",
        "live_state.py",
        "README.md",
        "install.ps1",
        "engine\bundle-manifest.json",
        "engine\compiler\storyboard-forge-core.js",
        "engine\runner\compiled-task-adapter.cjs",
        "engine\runner\execution-handoff.cjs",
        "engine\runner\judge-contract.cjs",
        "engine\runner\operation-identity.cjs",
        "engine\runner\reference-binder.cjs",
        "engine\runner\repair-execution.cjs",
        "engine\runner\state-machine.cjs"
    )
    "windows-capture-toolkit" = @(
        "folderbridge-extension.json",
        "plugin.py",
        "README.md",
        "install.ps1"
    )
}
$retiredFileOpsDir = Join-Path $projectRoot "Plugins\extensions\file-ops-toolkit"

# File Ops moved into FolderBridge Core in 0.8.34. A developer checkout can still
# retain an ignored __pycache__ after the tracked plugin source is removed. Clean
# only that exact retired directory, and fail closed if any source/publishable file
# has reappeared instead of silently deleting it.
if (Test-Path -LiteralPath $retiredFileOpsDir -PathType Container) {
    $residualFiles = @(Get-ChildItem -LiteralPath $retiredFileOpsDir -Force -Recurse -File)
    $unexpectedResiduals = @($residualFiles | Where-Object {
        $_.FullName -notmatch '[\\/]__pycache__[\\/]plugin\.cpython-\d+\.pyc$'
    })
    if ($unexpectedResiduals.Count -ne 0) {
        $unexpectedNames = ($unexpectedResiduals | ForEach-Object { $_.FullName }) -join '; '
        throw "Retired File Ops directory contains unexpected files; refusing cleanup: $unexpectedNames"
    }
    Remove-Item -LiteralPath $retiredFileOpsDir -Recurse -Force
    Write-Host "Removed retired File Ops local cache residue: $retiredFileOpsDir"
}

Push-Location $projectRoot
try {
    # Local builds are side-by-side candidates. CI explicitly selects "release"
    # to retain its established publication layout.
    if ([string]::IsNullOrWhiteSpace($ReleaseRoot)) {
        $artifactVersion = & $Python -c "import pathlib,sys,tomllib; print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['version'])" (Join-Path $projectRoot "pyproject.toml")
        if ($LASTEXITCODE -ne 0) { throw "Cannot read the project version for a side-by-side build." }
        $artifactVersion = ([string]$artifactVersion).Trim()
        if ($artifactVersion -notmatch '^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$') {
            throw "Invalid project version for a build directory: $artifactVersion"
        }
        $ReleaseRoot = Join-Path $projectRoot "release\candidates\v$artifactVersion"
    }
    elseif (-not [IO.Path]::IsPathRooted($ReleaseRoot)) {
        $ReleaseRoot = Join-Path $projectRoot $ReleaseRoot
    }
    $releaseRootPath = [IO.Path]::GetFullPath($ReleaseRoot)
    $releaseDir = Join-Path $releaseRootPath "windows-x64"
    $externalReleaseDir = Join-Path $releaseRootPath "external-extensions"
    Write-Host "Artifact root: $releaseRootPath"

    # Reuse the existing release-contract tests in local packaging as well as CI.
    foreach ($pattern in @("test_version.py", "test_i18n.py", "test_repository_hygiene.py")) {
        & $Python -m unittest discover -s tests -p $pattern -v
        if ($LASTEXITCODE -ne 0) { throw "Release contract checks failed: $pattern" }
    }
    Write-Host "Launcher layout, localization and responsiveness regression checks..."
    & $Python -m unittest discover -s tests -p "test_gui_*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Launcher regression tests failed: $LASTEXITCODE" }
    Write-Host "Download Toolkit public HTTPS and Clash Fake-IP targeted tests..."
    & $Python -m unittest discover -s tests -p "test_external_download_toolkit.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Download Toolkit targeted tests failed: $LASTEXITCODE" }
    Write-Host "Git Publisher candidate targeted security and hot-update tests..."
    & $Python -m unittest discover -s tests -p "test_git_publisher*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Git Publisher targeted tests failed: $LASTEXITCODE" }
    & $Python -m unittest discover -s tests -p "test_external_git_publisher_hot_update.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Git Publisher hot-update tests failed: $LASTEXITCODE" }
    & $Python -c "import PyInstaller" 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller is missing. Install packaging/requirements-build.txt in an isolated build environment first."
    }

    $pyInstallerArgs = @(
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--hide-console", "hide-early",
        "--noupx",
        "--name", "FolderBridge",
        "--version-file", (Join-Path $projectRoot "packaging\windows_version_info.txt"),
        "--manifest", (Join-Path $projectRoot "packaging\windows_dpi_manifest.xml")
    )
    foreach ($extensionId in $bundledExtensions) {
        $source = Join-Path $projectRoot "extensions\$extensionId"
        if (-not (Test-Path -LiteralPath $source -PathType Container)) {
            throw "Missing bundled Extension source: $extensionId"
        }
        $pyInstallerArgs += @("--add-data", ($source + ";extensions\" + $extensionId))
    }
    foreach ($packId in $bundledSkillPacks) {
        $source = Join-Path $projectRoot "skill_packs\$packId"
        if (-not (Test-Path -LiteralPath $source -PathType Container)) {
            throw "Missing bundled Skill Pack source: $packId"
        }
        $pyInstallerArgs += @("--add-data", ($source + ";skill_packs\" + $packId))
    }
    # TestOnline's externally installed server.py is loaded dynamically in a
    # FolderBridge-owned child, so PyInstaller cannot discover its stdlib imports.
    # Keep service implementation external; bundle only the Python runtime modules.
    foreach ($module in @("http.server", "socketserver", "mimetypes", "ipaddress", "ssl", "urllib.parse", "html")) {
        $pyInstallerArgs += @("--hidden-import", $module)
    }
    $pyInstallerArgs += @(
        "--hidden-import", "folderbridge_mcp.extension_worker",
        "--distpath", $releaseDir,
        "--workpath", $workDir,
        "--specpath", $specDir,
        (Join-Path $projectRoot "folderbridge_launcher.py")
    )
    & $Python -m PyInstaller @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE."
    }

    $executable = Join-Path $releaseDir "FolderBridge.exe"
    $bundleVerifier = Join-Path $projectRoot "scripts\verify_windows_bundle.py"
    $bundleSmoke = (& $Python $bundleVerifier $executable 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Built executable bundle verification failed: $bundleSmoke"
    }
    $smoke = (& $executable --version 2>&1 | Out-String).Trim()
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $executable).Hash.ToLowerInvariant()
    "$hash *FolderBridge.exe" | Set-Content -LiteralPath (Join-Path $releaseDir "FolderBridge.exe.sha256") -Encoding ascii

    if (Test-Path -LiteralPath $externalReleaseDir) {
        Remove-Item -LiteralPath $externalReleaseDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $externalReleaseDir -Force | Out-Null
    foreach ($extensionId in $publicExternalExtensions) {
        if ($extensionId -eq "debate-judge-adapter") {
            throw "Private Debate Judge adapter must never enter the public Release allowlist."
        }
        $source = Join-Path $projectRoot "Plugins\extensions\$extensionId"
        $manifestPath = Join-Path $source "folderbridge-extension.json"
        if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
            throw "Missing public external Extension manifest: $extensionId"
        }
        $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($manifest.id -ne $extensionId) {
            throw "External Extension manifest id mismatch: expected '$extensionId', got '$($manifest.id)'."
        }
        $version = [string]$manifest.version
        if ($version -notmatch '^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$') {
            throw "External Extension '$extensionId' has an unsupported Release version '$version'."
        }
        $assetName = "FolderBridge-Plugin-$extensionId-v$version.zip"
        $assetPath = Join-Path $externalReleaseDir $assetName
        $releaseAllowlist = $null
        if ($externalReleaseFileAllowlists.ContainsKey($extensionId)) {
            $releaseAllowlist = @($externalReleaseFileAllowlists[$extensionId])
        }
        if ($releaseAllowlist) {
            $releaseStage = Join-Path $projectRoot (".build\external-release-" + $extensionId + "-" + [Guid]::NewGuid().ToString("N"))
            try {
                New-Item -ItemType Directory -Path $releaseStage -Force | Out-Null
                foreach ($name in $releaseAllowlist) {
                    $releaseSource = Join-Path $source $name
                    if (-not (Test-Path -LiteralPath $releaseSource -PathType Leaf)) {
                        throw "Missing explicit Release file for '$extensionId': $name"
                    }
                    $releaseDestination = Join-Path $releaseStage $name
                    $releaseParent = Split-Path -Parent $releaseDestination
                    if ($releaseParent) {
                        New-Item -ItemType Directory -Path $releaseParent -Force | Out-Null
                    }
                    Copy-Item -LiteralPath $releaseSource -Destination $releaseDestination
                }
                Compress-Archive -Path (Join-Path $releaseStage "*") -DestinationPath $assetPath -CompressionLevel Optimal -Force
            }
            finally {
                if (Test-Path -LiteralPath $releaseStage) {
                    Remove-Item -LiteralPath $releaseStage -Recurse -Force
                }
            }
        }
        else {
            Compress-Archive -Path (Join-Path $source "*") -DestinationPath $assetPath -CompressionLevel Optimal -Force
        }
        if ($releaseAllowlist) {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $archive = [IO.Compression.ZipFile]::OpenRead($assetPath)
            try {
                $members = @(
                    $archive.Entries |
                    Where-Object { -not $_.FullName.EndsWith('/') } |
                    ForEach-Object { $_.FullName.Replace('\', '/') } |
                    Sort-Object
                )
                $expectedMembers = @($releaseAllowlist | ForEach-Object { $_.Replace('\', '/') } | Sort-Object)
                $diff = @(Compare-Object -ReferenceObject $expectedMembers -DifferenceObject $members)
                if ($diff.Count -ne 0) {
                    $detail = ($diff | ForEach-Object { "$($_.SideIndicator) $($_.InputObject)" }) -join '; '
                    throw "Explicit Release ZIP member mismatch for '$extensionId': $detail"
                }
            }
            finally {
                $archive.Dispose()
            }
        }
        $assetHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $assetPath).Hash.ToLowerInvariant()
        "$assetHash *$assetName" | Set-Content -LiteralPath ($assetPath + ".sha256") -Encoding ascii
        Write-Host "Packaged external Extension: $assetName"
        Write-Host "SHA-256: $assetHash"
    }

    # Final artifact-level privacy gate (ZIP entries and EXE bytes), not just source review.
    & $Python (Join-Path $projectRoot "scripts\audit_release_public_privacy.py") --release-root $releaseRootPath
    if ($LASTEXITCODE -ne 0) { throw "Public Release artifact privacy check failed: $LASTEXITCODE" }

    Write-Host "Built: $executable"
    Write-Host "Bundle verification: $bundleSmoke"
    Write-Host "Smoke: $smoke"
    Write-Host "SHA-256: $hash"
}
finally {
    Pop-Location
}
