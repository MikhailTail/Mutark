# WPS Office / MS Office Windows COM 公共基础设施（PowerShell 5.1 兼容）

$script:ProgIds = @{
    word  = @('kwps.Application', 'Word.Application')
    excel = @('ket.Application', 'Excel.Application')
    ppt   = @('kwpp.Application', 'PowerPoint.Application')
}

function Get-PropValue {
    param($Obj, [string]$Name, $Default = $null)
    if ($null -eq $Obj) { return $Default }
    $prop = $Obj.PSObject.Properties[$Name]
    if ($null -eq $prop -or $null -eq $prop.Value) { return $Default }
    return $prop.Value
}

function Release-ComObj {
    param($Obj)
    if ($null -ne $Obj) {
        try {
            if ([System.Runtime.InteropServices.Marshal]::IsComObject($Obj)) {
                [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($Obj)
            }
        } catch {
            # ignore
        }
    }
}

function Test-ProgIdInstalled {
    param([string]$ProgId)
    try {
        $t = [Type]::GetTypeFromProgID($ProgId, $false)
        return ($null -ne $t)
    } catch {
        return $false
    }
}

function Try-GetActiveCom {
    param([string[]]$Candidates)
    foreach ($pidName in $Candidates) {
        try {
            $app = [System.Runtime.InteropServices.Marshal]::GetActiveObject($pidName)
            if ($null -ne $app) {
                return @{ app = $app; progId = $pidName; attached = $true }
            }
        } catch {
            # not active
        }
    }
    return $null
}

function Acquire-OfficeApp {
    param(
        [ValidateSet('word', 'excel', 'ppt')][string]$Kind,
        [bool]$PreferLive = $true,
        [bool]$Visible = $false
    )
    $candidates = $script:ProgIds[$Kind]

    if ($PreferLive) {
        $live = Try-GetActiveCom -Candidates $candidates
        if ($null -ne $live) {
            return $live
        }
    }

    $lastErr = $null
    foreach ($pidName in $candidates) {
        if (-not (Test-ProgIdInstalled -ProgId $pidName)) { continue }
        try {
            $app = New-Object -ComObject $pidName
            if ($Kind -eq 'word') {
                try { $app.Visible = $Visible } catch {}
                try { $app.DisplayAlerts = 0 } catch {}
            } elseif ($Kind -eq 'excel') {
                try { $app.Visible = $Visible } catch {}
                try { $app.DisplayAlerts = $false } catch {}
                try { $app.ScreenUpdating = $false } catch {}
            } elseif ($Kind -eq 'ppt') {
                try { $app.DisplayAlerts = 1 } catch {} # ppAlertsNone = 1
                if ($Visible) {
                    try { $app.Visible = -1 } catch {}
                }
            }
            return @{ app = $app; progId = $pidName; attached = $false }
        } catch {
            $lastErr = $_.Exception.Message
        }
    }
    throw "未检测到可用的 WPS Office 或 Microsoft Office ($Kind) COM 组件。$lastErr"
}

function Release-OfficeApp {
    param($Handle)
    if ($null -eq $Handle -or $null -eq $Handle.app) { return }
    if (-not $Handle.attached) {
        try { $Handle.app.Quit() } catch {}
    }
    Release-ComObj $Handle.app
}

function Resolve-FullPath {
    param([string]$PathStr)
    if ([string]::IsNullOrWhiteSpace($PathStr)) {
        throw "文件路径不能为空"
    }
    return [System.IO.Path]::GetFullPath($PathStr)
}

function Resolve-EditOutputPath {
    param(
        [string]$SourcePath,
        [string]$OutputPath,
        [bool]$InPlace = $false,
        [string]$ForceExt = ''
    )
    $srcFull = Resolve-FullPath $SourcePath
    if (-not [string]::IsNullOrWhiteSpace($OutputPath)) {
        $outFull = Resolve-FullPath $OutputPath
        $dir = [System.IO.Path]::GetDirectoryName($outFull)
        if ($dir -and -not (Test-Path -LiteralPath $dir)) {
            [void](New-Item -ItemType Directory -Path $dir -Force)
        }
        return $outFull
    }
    if ($InPlace) {
        return $srcFull
    }
    $dir = [System.IO.Path]::GetDirectoryName($srcFull)
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($srcFull)
    $ext = if ($ForceExt) { $ForceExt } else { [System.IO.Path]::GetExtension($srcFull) }
    $candidate = Join-Path $dir ("{0}_edited{1}" -f $stem, $ext)
    $idx = 2
    while (Test-Path -LiteralPath $candidate) {
        $candidate = Join-Path $dir ("{0}_edited_{1}{2}" -f $stem, $idx, $ext)
        $idx++
    }
    return $candidate
}

function Ensure-ParentDir {
    param([string]$FilePath)
    $dir = [System.IO.Path]::GetDirectoryName($FilePath)
    if ($dir -and -not (Test-Path -LiteralPath $dir)) {
        [void](New-Item -ItemType Directory -Path $dir -Force)
    }
}

function Normalize-PathCompare {
    param([string]$P)
    if ([string]::IsNullOrWhiteSpace($P)) { return '' }
    try { return [System.IO.Path]::GetFullPath($P).ToLowerInvariant() } catch { return $P.ToLowerInvariant() }
}

function Find-OpenDocument {
    param($Collection, [string]$TargetPath)
    $normTarget = Normalize-PathCompare $TargetPath
    if (-not $Collection) { return $null }
    try {
        $count = $Collection.Count
        for ($i = 1; $i -le $count; $i++) {
            $item = $Collection.Item($i)
            $full = ''
            try { $full = [string]$item.FullName } catch {}
            if ((Normalize-PathCompare $full) -eq $normTarget) {
                return $item
            }
        }
    } catch {}
    return $null
}

function Render-PdfPagesToPng {
    param(
        [string]$PdfPath,
        [string]$OutDir,
        [int[]]$Pages = @(1, 2, 3),
        [int]$RenderWidth = 1280
    )
    if (-not (Test-Path -LiteralPath $OutDir)) {
        [void](New-Item -ItemType Directory -Path $OutDir -Force)
    }

    # 使用 Windows 10/11 原生 WinRT Windows.Data.Pdf 渲染 PDF 页面为 PNG（零外部依赖）
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
    $null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType = WindowsRuntime]
    $null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
    $null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType = WindowsRuntime]

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    $asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
    })[0]

    function Await-WinRtOp($WinRtTask, $ResultType) {
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }
    function Await-WinRtAction($WinRtTask) {
        $netTask = $asTaskAction.Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
    }

    $storageFile = Await-WinRtOp ([Windows.Storage.StorageFile]::GetFileFromPathAsync($PdfPath)) ([Windows.Storage.StorageFile])
    $pdfDoc = Await-WinRtOp ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($storageFile)) ([Windows.Data.Pdf.PdfDocument])
    $totalPages = [int]$pdfDoc.PageCount

    $validPages = @()
    foreach ($p in $Pages) {
        if ($p -ge 1 -and $p -le $totalPages -and ($validPages -notcontains $p)) {
            $validPages += $p
        }
    }
    if ($validPages.Count -eq 0 -and $totalPages -gt 0) {
        $maxDefault = [Math]::Min(3, $totalPages)
        $validPages = @(1..$maxDefault)
    }

    $exported = @()
    foreach ($pageNum in $validPages) {
        $pdfPage = $pdfDoc.GetPage([uint32]($pageNum - 1))
        $memStream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
        $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
        $opts.DestinationWidth = [uint32]$RenderWidth
        Await-WinRtAction ($pdfPage.RenderToStreamAsync($memStream, $opts))

        $outPng = Join-Path $OutDir ("page_{0:D3}.png" -f $pageNum)
        $size = [int]$memStream.Size
        $reader = New-Object Windows.Storage.Streams.DataReader($memStream.GetInputStreamAt(0))
        $null = Await-WinRtOp ($reader.LoadAsync([uint32]$size)) ([uint32])
        $bytes = New-Object byte[] $size
        $reader.ReadBytes($bytes)
        [System.IO.File]::WriteAllBytes($outPng, $bytes)

        $reader.Dispose()
        $memStream.Dispose()
        $pdfPage.Dispose()

        $exported += @{ page = $pageNum; path = $outPng; bytes = $size }
    }

    return @{
        total_pages = $totalPages
        exported = $exported
    }
}

function Invoke-WpsStatus {
    param($Req)
    $comStatus = @{}
    foreach ($k in @('word', 'excel', 'ppt')) {
        $items = @()
        foreach ($pidName in $script:ProgIds[$k]) {
            $items += @{
                prog_id = $pidName
                installed = (Test-ProgIdInstalled -ProgId $pidName)
            }
        }
        $comStatus[$k] = $items
    }

    $procNames = @('wps', 'et', 'wpp', 'wpsoffice', 'WINWORD', 'EXCEL', 'POWERPNT')
    $running = @()
    foreach ($pn in $procNames) {
        $ps = Get-Process -Name $pn -ErrorAction SilentlyContinue
        foreach ($p in $ps) {
            $running += @{
                name = $p.ProcessName
                pid = $p.Id
                title = $p.MainWindowTitle
            }
        }
    }

    $openDocs = @{
        word = @()
        excel = @()
        ppt = @()
    }

    # 检查实时打开的文档（只读查询，不新建也不关闭进程）
    $liveWord = Try-GetActiveCom -Candidates $script:ProgIds['word']
    if ($null -ne $liveWord) {
        try {
            $docs = $liveWord.app.Documents
            for ($i = 1; $i -le $docs.Count; $i++) {
                $d = $docs.Item($i)
                $openDocs.word += @{
                    name = [string]$d.Name
                    full_name = [string]$d.FullName
                    saved = [bool]$d.Saved
                    prog_id = $liveWord.progId
                }
            }
        } catch {}
        Release-ComObj $liveWord.app
    }

    $liveExcel = Try-GetActiveCom -Candidates $script:ProgIds['excel']
    if ($null -ne $liveExcel) {
        try {
            $wbs = $liveExcel.app.Workbooks
            for ($i = 1; $i -le $wbs.Count; $i++) {
                $wb = $wbs.Item($i)
                $openDocs.excel += @{
                    name = [string]$wb.Name
                    full_name = [string]$wb.FullName
                    saved = [bool]$wb.Saved
                    prog_id = $liveExcel.progId
                }
            }
        } catch {}
        Release-ComObj $liveExcel.app
    }

    $livePpt = Try-GetActiveCom -Candidates $script:ProgIds['ppt']
    if ($null -ne $livePpt) {
        try {
            $pres = $livePpt.app.Presentations
            for ($i = 1; $i -le $pres.Count; $i++) {
                $p = $pres.Item($i)
                $openDocs.ppt += @{
                    name = [string]$p.Name
                    full_name = [string]$p.FullName
                    saved = [bool]$p.Saved
                    prog_id = $livePpt.progId
                }
            }
        } catch {}
        Release-ComObj $livePpt.app
    }

    return @{
        platform = 'win32'
        com_availability = $comStatus
        running_processes = $running
        open_documents = $openDocs
    }
}

function Get-DocKindFromExt {
    param([string]$PathStr)
    $ext = ([System.IO.Path]::GetExtension($PathStr)).ToLowerInvariant()
    switch ($ext) {
        '.docx' { return 'word' }
        '.doc'  { return 'word' }
        '.wps'  { return 'word' }
        '.rtf'  { return 'word' }
        '.xlsx' { return 'excel' }
        '.xls'  { return 'excel' }
        '.et'   { return 'excel' }
        '.csv'  { return 'excel' }
        '.xlsm' { return 'excel' }
        '.pptx' { return 'ppt' }
        '.ppt'  { return 'ppt' }
        '.dps'  { return 'ppt' }
        '.potx' { return 'ppt' }
        default { throw "不支持的文档扩展名: $ext" }
    }
}

function Export-DocumentToPdf {
    param(
        [string]$FilePath,
        [string]$PdfPath
    )
    $fullSrc = Resolve-FullPath $FilePath
    if (-not (Test-Path -LiteralPath $fullSrc)) {
        throw "文件不存在: $fullSrc"
    }
    $fullPdf = Resolve-FullPath $PdfPath
    Ensure-ParentDir $fullPdf
    $kind = Get-DocKindFromExt $fullSrc

    $handle = Acquire-OfficeApp -Kind $kind -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        if ($kind -eq 'word') {
            $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $fullSrc
            if ($null -eq $doc) {
                $doc = $handle.app.Documents.Open($fullSrc, $false, $true)
                $openedByUs = $true
            }
            # wdExportFormatPDF = 17
            $doc.ExportAsFixedFormat($fullPdf, 17)
        } elseif ($kind -eq 'excel') {
            $doc = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $fullSrc
            if ($null -eq $doc) {
                $doc = $handle.app.Workbooks.Open($fullSrc, 0, $true)
                $openedByUs = $true
            }
            # xlTypePDF = 0
            $doc.ExportAsFixedFormat(0, $fullPdf)
        } elseif ($kind -eq 'ppt') {
            $doc = Find-OpenDocument -Collection $handle.app.Presentations -TargetPath $fullSrc
            if ($null -eq $doc) {
                # Open(FileName, ReadOnly, Untitled, WithWindow=0)
                $doc = $handle.app.Presentations.Open($fullSrc, -1, 0, 0)
                $openedByUs = $true
            }
            # ppSaveAsPDF = 32
            $doc.SaveAs($fullPdf, 32)
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) {
            try {
                if ($kind -eq 'word') { $doc.Close(0) }
                elseif ($kind -eq 'excel') { $doc.Close($false) }
                elseif ($kind -eq 'ppt') { $doc.Close() }
            } catch {}
        }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
    return @{ pdf_path = $fullPdf; kind = $kind; prog_id = $handle.progId }
}

function Invoke-WpsConvert {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) {
        throw "文件不存在: $src"
    }
    $targetFormat = ([string]$Req.target_format).ToLowerInvariant().TrimStart('.')
    $kind = Get-DocKindFromExt $src
    $dir = [System.IO.Path]::GetDirectoryName($src)
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($src)

    if ($targetFormat -eq 'pdf') {
        $outPdf = Get-PropValue $Req 'output_path' ''
        if ([string]::IsNullOrWhiteSpace($outPdf)) {
            $outPdf = Join-Path $dir ("{0}.pdf" -f $stem)
        }
        $r = Export-DocumentToPdf -FilePath $src -PdfPath $outPdf
        return @{
            source_path = $src
            output_path = $r.pdf_path
            format = 'pdf'
            prog_id = $r.prog_id
        }
    }

    if ($targetFormat -eq 'png') {
        $outDir = Get-PropValue $Req 'output_dir' ''
        if ([string]::IsNullOrWhiteSpace($outDir)) {
            $outDir = Join-Path $dir ("{0}_pages" -f $stem)
        }
        $pages = @()
        $rawPages = Get-PropValue $Req 'pages' $null
        if ($null -ne $rawPages) {
            foreach ($p in $rawPages) { $pages += [int]$p }
        }
        $width = [int](Get-PropValue $Req 'width' 1280)

        if ($kind -eq 'ppt') {
            # PPT 直接通过 Slide.Export 导出 PNG，清晰度高且无需中转 PDF
            if (-not (Test-Path -LiteralPath $outDir)) {
                [void](New-Item -ItemType Directory -Path $outDir -Force)
            }
            $handle = Acquire-OfficeApp -Kind 'ppt' -PreferLive $true -Visible $false
            $openedByUs = $false
            $pres = $null
            try {
                $pres = Find-OpenDocument -Collection $handle.app.Presentations -TargetPath $src
                if ($null -eq $pres) {
                    $pres = $handle.app.Presentations.Open($src, -1, 0, 0)
                    $openedByUs = $true
                }
                $total = [int]$pres.Slides.Count
                if ($pages.Count -eq 0) {
                    $pages = if ($total -gt 0) { @(1..$total) } else { @() }
                }
                $exported = @()
                foreach ($idx in $pages) {
                    if ($idx -lt 1 -or $idx -gt $total) { continue }
                    $slide = $pres.Slides.Item($idx)
                    $pngPath = Join-Path $outDir ("slide_{0:D3}.png" -f $idx)
                    $slide.Export($pngPath, 'PNG', $width, [int]([Math]::Round($width * 9 / 16)))
                    $bytes = (Get-Item -LiteralPath $pngPath).Length
                    $exported += @{ page = $idx; path = $pngPath; bytes = $bytes }
                }
                return @{
                    source_path = $src
                    output_dir = $outDir
                    format = 'png'
                    total_pages = $total
                    exported = $exported
                    prog_id = $handle.progId
                }
            } finally {
                if ($openedByUs -and $null -ne $pres) { try { $pres.Close() } catch {} }
                Release-ComObj $pres
                Release-OfficeApp $handle
            }
        } else {
            $tmpPdf = Join-Path ([System.IO.Path]::GetTempPath()) ("mutark_wps_{0}.pdf" -f ([Guid]::NewGuid().ToString('N')))
            try {
                $r = Export-DocumentToPdf -FilePath $src -PdfPath $tmpPdf
                $pngRes = Render-PdfPagesToPng -PdfPath $tmpPdf -OutDir $outDir -Pages $pages -RenderWidth $width
                return @{
                    source_path = $src
                    output_dir = $outDir
                    format = 'png'
                    total_pages = $pngRes.total_pages
                    exported = $pngRes.exported
                    prog_id = $r.prog_id
                }
            } finally {
                if (Test-Path -LiteralPath $tmpPdf) { Remove-Item -LiteralPath $tmpPdf -Force -ErrorAction SilentlyContinue }
            }
        }
    }

    # 同类现代格式互转（.wps/.doc -> .docx, .et/.xls -> .xlsx, .dps/.ppt -> .pptx）
    $outPath = Get-PropValue $Req 'output_path' ''
    if ([string]::IsNullOrWhiteSpace($outPath)) {
        $outPath = Join-Path $dir ("{0}.{1}" -f $stem, $targetFormat)
    } else {
        $outPath = Resolve-FullPath $outPath
    }
    Ensure-ParentDir $outPath

    $handle = Acquire-OfficeApp -Kind $kind -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        if ($kind -eq 'word') {
            $fmtCode = switch ($targetFormat) {
                'docx' { 12 } # wdFormatXMLDocument
                'doc'  { 0 }  # wdFormatDocument
                'rtf'  { 6 }
                'txt'  { 7 }
                default { throw "Word 不支持的目标格式: $targetFormat" }
            }
            $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $src
            if ($null -eq $doc) {
                $doc = $handle.app.Documents.Open($src, $false, $true)
                $openedByUs = $true
            }
            $doc.SaveAs2($outPath, $fmtCode)
        } elseif ($kind -eq 'excel') {
            $fmtCode = switch ($targetFormat) {
                'xlsx' { 51 } # xlOpenXMLWorkbook
                'xls'  { 56 } # xlExcel8
                'csv'  { 62 } # xlCSVUTF8
                default { throw "Excel 不支持的目标格式: $targetFormat" }
            }
            $doc = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $src
            if ($null -eq $doc) {
                $doc = $handle.app.Workbooks.Open($src, 0, $true)
                $openedByUs = $true
            }
            $doc.SaveAs($outPath, $fmtCode)
        } elseif ($kind -eq 'ppt') {
            $fmtCode = switch ($targetFormat) {
                'pptx' { 24 } # ppSaveAsOpenXMLPresentation
                'ppt'  { 1 }  # ppSaveAsPresentation
                default { throw "PowerPoint 不支持的目标格式: $targetFormat" }
            }
            $doc = Find-OpenDocument -Collection $handle.app.Presentations -TargetPath $src
            if ($null -eq $doc) {
                $doc = $handle.app.Presentations.Open($src, -1, 0, 0)
                $openedByUs = $true
            }
            $doc.SaveAs($outPath, $fmtCode)
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) {
            try {
                if ($kind -eq 'word') { $doc.Close(0) }
                elseif ($kind -eq 'excel') { $doc.Close($false) }
                elseif ($kind -eq 'ppt') { $doc.Close() }
            } catch {}
        }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }

    return @{
        source_path = $src
        output_path = $outPath
        format = $targetFormat
        prog_id = $handle.progId
    }
}

function Invoke-WpsPreviewPages {
    param($Req)
    $pages = @()
    $rawPages = Get-PropValue $Req 'pages' $null
    if ($null -ne $rawPages) {
        foreach ($p in $rawPages) { $pages += [int]$p }
    } else {
        $start = [int](Get-PropValue $Req 'start_page' 1)
        $end = [int](Get-PropValue $Req 'end_page' ($start + 2))
        if ($end -lt $start) { $end = $start }
        if (($end - $start + 1) -gt 8) { $end = $start + 7 }
        $pages = @($start..$end)
    }
    if ($pages.Count -gt 8) {
        $pages = $pages[0..7]
    }
    $outDir = [string](Get-PropValue $Req 'output_dir' (Join-Path ([System.IO.Path]::GetTempPath()) ("mutark_wps_preview_{0}" -f ([Guid]::NewGuid().ToString('N')))))
    $width = [int](Get-PropValue $Req 'width' 1280)

    $convReq = [PSCustomObject]@{
        file_path = $Req.file_path
        target_format = 'png'
        output_dir = $outDir
        pages = $pages
        width = $width
    }
    return Invoke-WpsConvert -Req $convReq
}
