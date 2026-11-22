param(
    [string]$Repo = "nomark0417-del/Alerts_evt",
    [string]$DefaultEmail = "nomark0417@gmail.com"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Set-GitHubSecret {
    param(
        [string]$Name,
        [string]$Value
    )
    $clean = $Value.Trim()
    $psi = [System.Diagnostics.ProcessStartInfo]::new("cmd.exe", "/c gh secret set $Name --repo $Repo")
    $psi.WorkingDirectory = $PSScriptRoot
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $proc = [System.Diagnostics.Process]::Start($psi)
    $proc.StandardInput.Write($clean)
    $proc.StandardInput.Close()
    $out = $proc.StandardOutput.ReadToEnd()
    $err = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    if ($out) { Write-Host $out }
    if ($err) { Write-Host $err }
    if ($proc.ExitCode -ne 0) {
        throw "Failed to upload GitHub secret: $Name"
    }
}

Write-Host "=== Alerts_evt Gmail 동시 발송 시크릿 설정 ===" -ForegroundColor Cyan
Write-Host "사전 준비: Google 계정 2단계 인증 후 https://myaccount.google.com/apppasswords 에서 16자리 앱 비밀번호 발급"
Write-Host ""

$emailInput = (Read-Host "1) GMAIL_ADDRESS 입력 (엔터 시 기본값: $DefaultEmail)").Trim().Trim("'").Trim('"')
if (-not $emailInput) {
    $emailInput = $DefaultEmail
}

$appPassRaw = (Read-Host "2) GMAIL_APP_PASSWORD 16자리 입력 (공백 포함 가능)").Trim().Trim("'").Trim('"')
$appPass = $appPassRaw -replace "\s+", ""

if (-not $emailInput -or -not $appPass) {
    throw "이메일 주소와 앱 비밀번호를 모두 입력해야 합니다."
}

Write-Host "`nGitHub Secrets 업로드 중 ($Repo)..." -ForegroundColor Yellow
Set-GitHubSecret -Name "GMAIL_ADDRESS" -Value $emailInput
Set-GitHubSecret -Name "GMAIL_APP_PASSWORD" -Value $appPass

Write-Host "`n✅ 등록 완료! 다음 아침 리포트(또는 수동 실행)부터 텔레그램과 함께 $emailInput 로도 발송됩니다." -ForegroundColor Green
