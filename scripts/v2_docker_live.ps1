# Équivalent Windows (PowerShell) de v2_docker_live.sh. Voir les commentaires
# de ce fichier pour le modèle de confiance. Docker Desktop, conteneurs Linux.
param(
    [Parameter(Mandatory = $true)][ValidatePattern('^[1-9][0-9]{0,9}$')][string]$Issue,
    [ValidateSet('true', 'false')][string]$DryRun = 'true',
    [ValidateSet('true', 'false')][string]$Publish = 'false',
    [string]$EnvFile = '.env'
)
$ErrorActionPreference = 'Continue'

function Stop-Blocked([string]$Reason) {
    Write-Output ('{{"status":"BLOCKED","reason":"{0}","published":false,"provider_called":false}}' -f $Reason)
    exit 1
}
function Get-Setting([string]$Name, [string]$Default) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ($value) { return $value } else { return $Default }
}

$Root = Split-Path -Parent $PSScriptRoot
if (-not [IO.Path]::IsPathRooted($EnvFile)) { $EnvFile = Join-Path $Root $EnvFile }
$Socket = Get-Setting 'V2_DOCKER_SOCKET' '/var/run/docker.sock'
$Image = Get-Setting 'V2_CONTROLLER_IMAGE' 'opencode-v2-live-controller:local'
$Name = Get-Setting 'V2_CONTROLLER_NAME' 'opencode-v2-live-controller'
$Volume = "$Name-work"
if ($Name -notmatch '^[A-Za-z0-9_.-]+$') { Stop-Blocked 'invalid-controller-name' }
if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { Stop-Blocked 'operator-env-file-missing' }
if ($env:DOCKER_HOST -or $env:DOCKER_CONTEXT) { Stop-Blocked 'explicit-remote-docker-context-refused' }
$driver = docker info --format '{{json .DriverStatus}}'
if ($LASTEXITCODE -ne 0) { Stop-Blocked 'local-docker-unavailable' }
if ("$driver" -match 'io\.containerd\.snapshotter') {
    [Console]::Error.WriteLine('Docker Desktop: Settings > General, decocher "Use containerd for pulling and storing images".')
    Stop-Blocked 'docker-containerd-image-store-unsupported'
}
docker container inspect $Name *> $null
if ($LASTEXITCODE -eq 0) { Stop-Blocked 'live-controller-already-exists' }

$registry = Get-Content -Raw (Join-Path $Root 'config/v2-direct/registry-r1221.json') | ConvertFrom-Json
# Un dry-run n'execute aucune image du pipeline : rien a tirer.
$refs = @()
if ($DryRun -eq 'false') { $refs = $registry.PSObject.Properties.Value | Sort-Object -Unique }
foreach ($ref in $refs) {
    docker image inspect $ref *> $null
    if ($LASTEXITCODE -ne 0) {
        docker pull --platform linux/amd64 $ref
        if ($LASTEXITCODE -ne 0) { Stop-Blocked 'pinned-image-pull-failed' }
    }
}
$env:DOCKER_BUILDKIT = '1'
$build = @()
if ($env:V2_CONTROLLER_BASE) { $build += @('--build-arg', "CONTROLLER_BASE=$env:V2_CONTROLLER_BASE") }
if ($env:V2_CONTROLLER_BUILD_NETWORK) { $build += @('--network', $env:V2_CONTROLLER_BUILD_NETWORK) }
docker build --platform linux/amd64 @build -f (Join-Path $Root 'Dockerfile.v2-controller') -t $Image $Root
if ($LASTEXITCODE -ne 0) { Stop-Blocked 'controller-build-failed' }

$created = $false
$status = 1
try {
    docker volume rm $Volume *> $null
    docker volume create $Volume | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-Blocked 'controller-volume-failed' }
    $Work = (docker volume inspect --format '{{.Mountpoint}}' $Volume).Trim()
    $forward = @()
    $pattern = '^(GITLAB_|V2_|V3_|ECC_|ACCEPTANCE_|DESIGN_REVIEW_|MODEL_|STATUS_LABEL_|TASK_RATE_LIMIT_|OPENCODE_|PIPELINE_CGROUP_|PIPELINE_V2_|GIT_AUTHOR_|OPENROUTER_API_KEY$|REPOS$|ALLOWED_AUTHORS$|GIT_DEFAULT_BRANCH$|ISSUE_PROVENANCE_CHECK$|LOCK_STALE_MINUTES$)'
    foreach ($item in (Get-ChildItem Env:)) {
        if ($item.Name -cmatch $pattern -and $item.Name -cnotmatch '^V2_(LOCAL_|CONTROLLER_|DOCKER_SOCKET|BACKEND|CONFIG)') {
            $forward += @('-e', $item.Name)
        }
    }
    $arch = docker info --format '{{.Architecture}}'
    if ($arch -match '^(aarch64|arm64)$' -and $null -eq [Environment]::GetEnvironmentVariable('V2_ALLOW_AMD64_EMULATION') `
            -and -not (Select-String -LiteralPath $EnvFile -Quiet -Pattern '^\s*(export\s+)?V2_ALLOW_AMD64_EMULATION=')) {
        [Console]::Error.WriteLine('Demon arm64 : execution des images linux/amd64 par emulation.')
        $forward += @('-e', 'V2_ALLOW_AMD64_EMULATION=true')
    }
    $memory = Get-Setting 'V2_CONTROLLER_MEMORY' '2g'
    $pids = Get-Setting 'V2_CONTROLLER_PIDS' '512'
    docker create --name $Name --platform linux/amd64 --init --read-only --tmpfs /tmp `
        --cap-drop ALL --security-opt no-new-privileges:true `
        --pids-limit $pids --memory $memory `
        -v "${Socket}:/var/run/docker.sock" -v "${Volume}:${Work}" `
        -e "TMPDIR=$Work" -e "HOME=$Work" `
        -e "V2_LOCAL_ISSUE=$Issue" -e "V2_LOCAL_DRY_RUN=$DryRun" -e "V2_LOCAL_PUBLISH=$Publish" `
        -e "V2_LOCAL_ENV_FILE=$Work/operator.env" -e "V2_LOCAL_REPORT_COPY=$Work/summary.json" `
        @forward $Image | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-Blocked 'controller-create-failed' }
    $created = $true
    # Docker 20.10 refuse "docker cp" vers un conteneur en lecture seule : copie
    # par un conteneur auxiliaire jamais demarre, qui monte le meme volume.
    docker create --name "$Name-config" --platform linux/amd64 --network none `
        -v "${Volume}:/work" --entrypoint /bin/true $Image | Out-Null
    if ($LASTEXITCODE -ne 0) { Stop-Blocked 'controller-config-copy-failed' }
    docker cp $EnvFile "${Name}-config:/work/operator.env"
    $copied = $LASTEXITCODE
    docker rm -v "$Name-config" *> $null
    if ($copied -ne 0) { Stop-Blocked 'controller-config-copy-failed' }
    docker start -a $Name
    $status = $LASTEXITCODE
    $report = Get-Setting 'V2_CONTROLLER_REPORT' (Join-Path $Root "v2-live-report-issue-$Issue.json")
    docker cp "${Name}:$Work/summary.json" $report *> $null
    if ($LASTEXITCODE -eq 0) { Write-Output "Rapport LIVE copie : $report" }
}
finally {
    if ($created) { docker rm -f -v $Name "$Name-config" *> $null }
    docker volume rm $Volume *> $null
}
exit $status
