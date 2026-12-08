<#
Rebuild Global Oil local data only through the public HTTP API.

Run a dry run first (the default).  -ResetLocal is intentionally accepted only
with -Apply because it clears local business data before the reproducible load.
The report-generation step follows the import flow and creates internal drafts
only: hidden from the customer and never approved or emailed.
#>
[CmdletBinding()]
param(
    [string[]]$Reportes = @(
        "C:\Users\Usuario\Downloads\REGISTRO OA.xlsx",
        "C:\Users\Usuario\Downloads\REPORTES 2026 CORTO 20 SEPTIMBRE (1).xlsx"
    ),
    [string]$Conocimiento = "C:\Users\Usuario\Downloads\Base_Conocimiento_Aceites_v9 (1).xlsx",
    [string]$Email = "admin@globaloil.local",
    [string]$Password,
    [ValidateSet("all", "mineros")][string]$ClientScope = "all",
    [switch]$Apply,
    [switch]$ResetLocal,
    [switch]$SkipFinalVerification,
    # `web` is the local API container and is published on 8000. Daphne is
    # a separate ASGI service on 8002.
    [string]$BaseUrl = "http://localhost:8000"
)

$ErrorActionPreference = "Stop"
$scriptRoot = Split-Path -Parent $PSCommandPath
$projectRoot = Split-Path -Parent $scriptRoot
$backendRoot = Split-Path -Parent $projectRoot
$artifacts = "outputs\migracion_historica_global_oil"
$linuxArtifacts = $artifacts -replace '\\', '/'
$localReportes = @(
    (Join-Path $scriptRoot "REGISTRO OA.xlsx"),
    (Join-Path $scriptRoot "REPORTES 2026 CORTO 20 SEPTIMBRE.xlsx")
)
$localConocimiento = Join-Path $scriptRoot "Base_Conocimiento_Aceites_v9.xlsx"

# The local company environment has one fixed source set. If the invocation
# omits either input (including a PowerShell null array entry), use these exact
# filenames. Server deployments can still pass two valid explicit paths.
$validRequestedReportes = @($Reportes | Where-Object {
    -not [string]::IsNullOrWhiteSpace($_) -and (Test-Path -LiteralPath $_ -PathType Leaf)
})
$legacyDownloadDefaults = @($Reportes | Where-Object { $_ -like "C:\Users\Usuario\Downloads\*" })
if ($validRequestedReportes.Count -ne 2 -or $legacyDownloadDefaults.Count -gt 0) {
    $Reportes = $localReportes
}
if ([string]::IsNullOrWhiteSpace($Conocimiento) -or -not (Test-Path -LiteralPath $Conocimiento -PathType Leaf)) {
    $Conocimiento = $localConocimiento
}
# Windows can expose a Microsoft Store ``python.exe`` alias that exists but
# cannot execute Python. Prefer the known local Anaconda interpreter when it
# is installed; otherwise use the PATH command.
$pythonExecutable = $null
if (Test-Path -LiteralPath "C:\ProgramData\anaconda3\python.exe") {
    $pythonExecutable = "C:\ProgramData\anaconda3\python.exe"
} else {
    $pythonExecutable = (Get-Command python -ErrorAction SilentlyContinue).Source
}
if (-not $pythonExecutable) {
    throw "No se encontró Python. Instale Python 3 o agregue python al PATH antes de ejecutar la ETL."
}

# PowerShell can preserve a null entry when a caller builds ``@($first,
# $missingSecond)``.  Never forward that as a bare ``--reportes`` argument.
# The historical 2026 workbook lives beside this script in the documented
# location, so complete that one missing input without renaming or copying it.
$Reportes = @($Reportes | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
if ($Reportes.Count -lt 2) {
    # Do not depend on spacing, a hidden extension, or a copy suffix such as
    # ``(1)``. The source workbook is identified by its business name.
    $report2026 = Get-ChildItem -LiteralPath $scriptRoot -File -Force |
        Where-Object {
            $_.Extension -in ".xlsx", ".xlsm", ".xls" -and
            $_.BaseName -match "REPORTES" -and $_.BaseName -match "2026"
        } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1 -ExpandProperty FullName
    if ($report2026) {
        $Reportes += $report2026
    }
}
if ($Reportes.Count -lt 2) {
    $excelesDisponibles = (Get-ChildItem -LiteralPath $scriptRoot -File -Force |
        Where-Object { $_.Extension -in ".xlsx", ".xlsm", ".xls" } |
        Select-Object -ExpandProperty Name) -join "; "
    throw "Faltan reportes Excel. Excel detectados en scripts: $excelesDisponibles"
}
foreach ($report in $Reportes) {
    if (-not (Test-Path -LiteralPath $report -PathType Leaf)) {
        throw "No existe el reporte Excel: $report"
    }
}
if (-not (Test-Path -LiteralPath $Conocimiento -PathType Leaf)) {
    throw "No existe el Excel de conocimiento: $Conocimiento"
}
Write-Output ("Reportes fuente: " + ($Reportes -join " | "))

function Invoke-EtlPython {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & $pythonExecutable @Arguments
    if ($LASTEXITCODE -ne 0) {
        $safeArguments = @($Arguments)
        for ($index = 0; $index -lt $safeArguments.Count - 1; $index++) {
            if ($safeArguments[$index] -eq "--password") { $safeArguments[$index + 1] = "***" }
        }
        throw "Falló: $pythonExecutable $($safeArguments -join ' ')"
    }
}

function Assert-LocalApiAvailable {
    $csrfUrl = ($BaseUrl.TrimEnd("/")) + "/api/users/csrf/"
    try {
        $null = Invoke-WebRequest -Uri $csrfUrl -Method Get -TimeoutSec 10 -ErrorAction Stop
    }
    catch {
        throw "La API local no está disponible en $BaseUrl. Inicie Docker Desktop y los contenedores backend/daphne antes de ejecutar la ETL. Detalle: $($_.Exception.Message)"
    }
}

if ($ResetLocal -and -not $Apply) {
    throw "-ResetLocal exige -Apply. La corrida en seco nunca borra la base local."
}
if ($Apply -and [string]::IsNullOrWhiteSpace($Password)) {
    $securePassword = Read-Host "Contraseña del administrador local" -AsSecureString
    $Password = [System.Net.NetworkCredential]::new("", $securePassword).Password
}
if ($Apply) {
    # Fail before a reset or a costly Excel transformation when Docker/API is
    # stopped. All subsequent writes are performed through this API.
    Assert-LocalApiAvailable
}

Push-Location $projectRoot
try {
    if ($ResetLocal) {
        Push-Location $backendRoot
        try {
            docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T web python manage.py reset_to_security_baseline --yes
            if ($LASTEXITCODE -ne 0) { throw "Falló el reinicio local; la ETL no continuará." }
        } finally { Pop-Location }
    }

    $reportArguments = @()
    foreach ($report in $Reportes) { $reportArguments += @("--reportes", $report) }
    Invoke-EtlPython scripts\etl_historica_global_oil.py @reportArguments --conocimiento $Conocimiento --output $artifacts --replace --client-scope $ClientScope
    Invoke-EtlPython scripts\etl_global_oil_domain.py --artifacts $artifacts
    Invoke-EtlPython scripts\build_technical_configuration_proposal.py --artifacts $artifacts
    Invoke-EtlPython scripts\build_api_result_payloads.py --artifacts $artifacts
    Invoke-EtlPython scripts\build_physical_result_payloads.py --artifacts $artifacts
    Invoke-EtlPython scripts\report_machine_history.py --artifacts $artifacts
    Invoke-EtlPython scripts\audit_com_legacy_rules.py --artifacts $artifacts

    $common = @("--artifacts", $artifacts, "--base-url", $BaseUrl)
    if (-not $Apply) {
        Invoke-EtlPython scripts\load_global_oil_via_api.py @common
        Invoke-EtlPython scripts\load_technical_catalogs_via_api.py @common
        Invoke-EtlPython scripts\load_compound_tests_via_api.py --base-url $BaseUrl
        Invoke-EtlPython scripts\load_physical_tests_via_api.py --base-url $BaseUrl
        Invoke-EtlPython scripts\load_measurement_units_via_api.py --base-url $BaseUrl
        Invoke-EtlPython scripts\configure_iso4406_limits_via_api.py @common
        Invoke-EtlPython scripts\configure_element_limits_via_api.py @common
        Invoke-EtlPython scripts\configure_degradation_limits_via_api.py @common
        Invoke-EtlPython scripts\configure_viscosity_limits_via_api.py @common
    Invoke-EtlPython scripts\configure_viscosity_40c_limits_via_api.py @common
    Invoke-EtlPython scripts\configure_viscosity_index_limits_via_api.py @common
    Invoke-EtlPython scripts\configure_flash_point_limits_via_api.py @common
    Invoke-EtlPython scripts\configure_foam_limits_via_api.py @common
    Invoke-EtlPython scripts\verify_limit_configuration_via_api.py @common
        Invoke-EtlPython scripts\load_historic_samples_via_api.py @common
        Write-Output "DRY RUN: las etapas dependientes (recepción, asignación y resultados) se ejecutan encadenadas únicamente con -Apply; no se genera ningún dato local."
        return
    }

    # The API authentication account must exist before the first API write.
    # This makes a clean database import reproducible, including its initial
    # Global Oil and Mineros accounts, with the same password used by the ETL.
    Push-Location $backendRoot
    try {
        docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T -e "ETL_BOOTSTRAP_PASSWORD=$Password" web python manage.py bootstrap_globaloil_etl_accounts --password-env ETL_BOOTSTRAP_PASSWORD --reset-passwords
        if ($LASTEXITCODE -ne 0) { throw "Falló la creación de las cuentas iniciales de la ETL." }
    } finally { Pop-Location }
    $auth = @("--apply", "--email", $Email, "--password", $Password)
    Invoke-EtlPython scripts\load_global_oil_via_api.py @common @auth
    # A security-only reset preserves identities while company rows are
    # rebuilt. Restore company-admin memberships deterministically as soon as
    # the imported tenant exists again.
    Push-Location $backendRoot
    try {
        docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T web python manage.py restore_company_admin_memberships
        if ($LASTEXITCODE -ne 0) { throw "Falló la restauración de administradores de empresa." }
        # The security reset preserves identities but not their passwords.
        # Every active local account receives the password entered for this
        # ETL, and domain-matched company accounts regain their profile.
        docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T -e "ETL_ACCOUNT_PASSWORD=$Password" web python manage.py synchronize_import_accounts --password-env ETL_ACCOUNT_PASSWORD
        if ($LASTEXITCODE -ne 0) { throw "Falló la sincronización de cuentas locales." }
    } finally { Pop-Location }
    Invoke-EtlPython scripts\load_technical_catalogs_via_api.py @common @auth
    # The source files do not identify a management type. Keep historic
    # batches unassigned, while making the three agreed catalog options
    # available for future operational lots.
    Invoke-EtlPython scripts\ensure_historical_management_types_via_api.py --base-url $BaseUrl --email $Email --password $Password
    Invoke-EtlPython scripts\load_compound_tests_via_api.py --base-url $BaseUrl @auth
    Invoke-EtlPython scripts\load_physical_tests_via_api.py --base-url $BaseUrl @auth
    Invoke-EtlPython scripts\load_measurement_units_via_api.py --base-url $BaseUrl @auth
    Invoke-EtlPython scripts\configure_iso4406_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_element_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_degradation_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_viscosity_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_viscosity_40c_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_viscosity_index_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_flash_point_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\configure_foam_limits_via_api.py @common @auth
    Invoke-EtlPython scripts\verify_limit_configuration_via_api.py @common @auth
    Invoke-EtlPython scripts\load_historic_samples_via_api.py @common @auth
    Invoke-EtlPython scripts\repair_historic_sample_dates_via_api.py @common @auth
    Invoke-EtlPython scripts\advance_compound_workflow_via_api.py @common @auth
    Invoke-EtlPython scripts\submit_compound_results_via_api.py @common @auth --sample-test-map "$artifacts\staging\oa_pruebas_muestra.json"
    Invoke-EtlPython scripts\invalidate_nondetect_compound_results_via_api.py @common @auth
    Invoke-EtlPython scripts\assign_physical_tests_via_api.py @common @auth
    # The bulk Excel endpoint can exceed its HTTP timeout on historical batches.
    # The shard runner stores a checkpoint after every form and is resumable.
    $previousPhysicalPassword = $env:DATAIA_IMPORT_PASSWORD
    try {
        $env:DATAIA_IMPORT_PASSWORD = $Password
        Invoke-EtlPython scripts\run_physical_api_shards.py --password-env DATAIA_IMPORT_PASSWORD --base-url $BaseUrl --email $Email
    }
    finally {
        if ($null -eq $previousPhysicalPassword) {
            Remove-Item Env:DATAIA_IMPORT_PASSWORD -ErrorAction SilentlyContinue
        }
        else {
            $env:DATAIA_IMPORT_PASSWORD = $previousPhysicalPassword
        }
    }
    Invoke-EtlPython scripts\advance_historical_reports_via_api.py @common @auth --resume
    # The OA source is authoritative for its historical analyst.  This runs
    # inside the same Docker database as the API and creates disabled,
    # traceability-only accounts; it is intentionally skipped on dry runs.
    Push-Location $backendRoot
    try {
        docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T -e "HISTORICAL_ACCOUNT_PASSWORD=$Password" web python manage.py restore_historical_responsibles --artifacts "/usr/src/globalIsc/$linuxArtifacts"
        if ($LASTEXITCODE -ne 0) { throw "Falló la restauración de responsables históricos." }
    } finally { Pop-Location }
    if (-not $SkipFinalVerification) {
        Push-Location $backendRoot
        try {
            docker compose -p globaloil-local --env-file .env.local -f docker-compose.prod.yml -f docker-compose.local.yml exec -T web python manage.py verify_global_oil_import --artifacts "/usr/src/globalIsc/$linuxArtifacts"
            if ($LASTEXITCODE -ne 0) { throw "Falló la verificación final de importación." }
        } finally { Pop-Location }
    }
} finally {
    Pop-Location
}
