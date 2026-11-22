param(
    [string]$WorkerUrl = "https://alerts-evt-bot.nomark0417.workers.dev"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$WorkerUrl = $WorkerUrl.TrimEnd("/")

function Set-WorkerSecret {
    param(
        [string]$Name,
        [string]$Value
    )
    $clean = $Value.Trim()
    $psi = [System.Diagnostics.ProcessStartInfo]::new("cmd.exe", "/c npx wrangler secret put $Name")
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
        throw "Failed to upload Wrangler secret: $Name"
    }
}

Push-Location $PSScriptRoot
try {
    Write-Host "=== Alerts_evt Cloudflare Worker 시크릿 & 텔레그램 Webhook 설정 ===" -ForegroundColor Cyan
    Write-Host "대상 Worker URL: $WorkerUrl"
    Write-Host ""

    $telegramToken = (Read-Host "1) TELEGRAM_TOKEN 입력").Trim().Trim("'").Trim('"')
    if ($telegramToken -match "^(?i)bot(.+:.+)$") {
        $telegramToken = $Matches[1]
    }
    $telegramChatId = (Read-Host "2) TELEGRAM_CHAT_ID 입력").Trim().Trim("'").Trim('"')
    $geminiApiKey = (Read-Host "3) GEMINI_API_KEY 입력").Trim().Trim("'").Trim('"')

    if (-not $telegramToken -or -not $telegramChatId -or -not $geminiApiKey) {
        throw "필수 입력값(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY) 중 비어 있는 항목이 있습니다."
    }

    # Generate 32-byte cryptographically random secret for Telegram Webhook header verification
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $webhookSecret = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""

    Write-Host "`n[1/2] Cloudflare Workers 시크릿 업로드 중..." -ForegroundColor Yellow
    Set-WorkerSecret -Name "TELEGRAM_TOKEN" -Value $telegramToken
    Set-WorkerSecret -Name "TELEGRAM_CHAT_ID" -Value $telegramChatId
    Set-WorkerSecret -Name "GEMINI_API_KEY" -Value $geminiApiKey
    Set-WorkerSecret -Name "WEBHOOK_SECRET" -Value $webhookSecret

    Write-Host "`n[2/2] 텔레그램 Webhook 등록 중..." -ForegroundColor Yellow
    $setWebhookBody = @{
        url                  = "$WorkerUrl/webhook"
        secret_token         = $webhookSecret
        allowed_updates      = @("message")
        drop_pending_updates = $true
    } | ConvertTo-Json -Compress

    $setResp = Invoke-RestMethod `
        -Method Post `
        -Uri "https://api.telegram.org/bot$telegramToken/setWebhook" `
        -ContentType "application/json; charset=utf-8" `
        -Body ([System.Text.Encoding]::UTF8.GetBytes($setWebhookBody))

    if (-not $setResp.ok) {
        throw "setWebhook 실패: $($setResp.description)"
    }

    $infoResp = Invoke-RestMethod `
        -Method Get `
        -Uri "https://api.telegram.org/bot$telegramToken/getWebhookInfo"

    Write-Host "`n✅ 설정 완료!" -ForegroundColor Green
    Write-Host "  - 등록된 Webhook URL: $($infoResp.result.url)"
    Write-Host "  - 대기 중 업데이트: $($infoResp.result.pending_update_count)"
    Write-Host "이제 텔레그램 채팅방에서 /도움말, /지표, /리포트 또는 자유 질문을 보내 테스트해 보세요."
}
finally {
    Pop-Location
}
