param(
    [Parameter(Mandatory = $true)][string]$PayloadPath,
    [Parameter(Mandatory = $true)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

. (Join-Path $scriptDir 'common.ps1')

function Write-ResultJson {
    param([hashtable]$Obj)
    $json = $Obj | ConvertTo-Json -Depth 12 -Compress
    [System.IO.File]::WriteAllText($OutputPath, $json, [System.Text.UTF8Encoding]::new($false))
}

try {
    $raw = [System.IO.File]::ReadAllText($PayloadPath, [System.Text.Encoding]::UTF8)
    $req = $raw | ConvertFrom-Json
    $action = [string]$req.action

    switch -Wildcard ($action) {
        'status' {
            $res = Invoke-WpsStatus -Req $req
        }
        'convert' {
            $res = Invoke-WpsConvert -Req $req
        }
        'preview_pages' {
            $res = Invoke-WpsPreviewPages -Req $req
        }
        'word_*' {
            . (Join-Path $scriptDir 'word.ps1')
            $res = Invoke-WordAction -Action $action -Req $req
        }
        'excel_*' {
            . (Join-Path $scriptDir 'excel.ps1')
            $res = Invoke-ExcelAction -Action $action -Req $req
        }
        'ppt_*' {
            . (Join-Path $scriptDir 'ppt.ps1')
            $res = Invoke-PptAction -Action $action -Req $req
        }
        default {
            throw "未知操作: $action"
        }
    }

    Write-ResultJson @{ ok = $true; data = $res }
} catch {
    $errMsg = $_.Exception.Message
    if ($_.ScriptStackTrace) {
        $detail = $_.ScriptStackTrace
    } else {
        $detail = ''
    }
    Write-ResultJson @{
        ok = $false
        error = $errMsg
        detail = $detail
    }
}
