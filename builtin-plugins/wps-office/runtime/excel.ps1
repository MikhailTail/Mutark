# WPS 表格 / Excel COM 操作模块

$script:ExcelErrorCodes = @('#REF!', '#NAME?', '#VALUE!', '#DIV/0!', '#N/A', '#NUM!', '#NULL!')

function Get-ExcelSaveFormat {
    param([string]$PathStr)
    $ext = ([System.IO.Path]::GetExtension($PathStr)).ToLowerInvariant()
    switch ($ext) {
        '.xlsx' { return 51 } # xlOpenXMLWorkbook
        '.xlsm' { return 52 } # xlOpenXMLWorkbookMacroEnabled
        '.xls'  { return 56 } # xlExcel8
        '.csv'  { return 62 } # xlCSVUTF8
        default { return 51 }
    }
}

function Set-ExcelCellValue {
    param($Cell, $Val)
    if ($null -eq $Val) {
        $Cell.Value2 = ''
        return
    }
    if ($Val -is [string] -and $Val.StartsWith('=')) {
        $Cell.Formula = $Val
        return
    }
    try {
        if ($Val -is [int] -or $Val -is [long] -or $Val -is [decimal] -or $Val -is [float]) {
            $Cell.Value2 = [double]$Val
        } else {
            $Cell.Value2 = $Val
        }
    } catch {
        $Cell.Formula = [string]$Val
    }
}

function Convert-ExcelRangeToMatrix {
    param($Range, [bool]$ReadFormulas = $false)
    $rows = New-Object 'System.Collections.Generic.List[object]'
    if ($null -eq $Range) { return ,$rows }
    if ($ReadFormulas) { $raw = $Range.Formula } else { $raw = $Range.Value2 }
    if ($null -eq $raw) { return ,$rows }

    if ($raw -is [System.Array] -and $raw.Rank -eq 2) {
        $rLow = $raw.GetLowerBound(0)
        $rHigh = $raw.GetUpperBound(0)
        $cLow = $raw.GetLowerBound(1)
        $cHigh = $raw.GetUpperBound(1)
        for ($r = $rLow; $r -le $rHigh; $r++) {
            $row = New-Object 'System.Collections.Generic.List[object]'
            for ($c = $cLow; $c -le $cHigh; $c++) {
                $v = $raw[$r, $c]
                $row.Add($(if ($null -eq $v) { '' } else { $v }))
            }
            $rows.Add($row.ToArray())
        }
        return ,($rows.ToArray())
    }
    $single = New-Object 'System.Collections.Generic.List[object]'
    $single.Add($raw)
    $rows.Add($single.ToArray())
    return ,($rows.ToArray())
}

function Scan-SheetFormulaErrors {
    param($Sheet, [int]$MaxCells = 5000)
    $errors = @()
    try {
        $used = $Sheet.UsedRange
        $rCount = [int]$used.Rows.Count
        $cCount = [int]$used.Columns.Count
        if (($rCount * $cCount) -gt $MaxCells) {
            # 超大表仅抽查前 100 行
            $rCount = [Math]::Min($rCount, 100)
        }
        $rStart = [int]$used.Row
        $cStart = [int]$used.Column
        for ($r = 0; $r -lt $rCount; $r++) {
            for ($c = 0; $c -lt $cCount; $c++) {
                $cell = $Sheet.Cells.Item($rStart + $r, $cStart + $c)
                $txt = ''
                try { $txt = [string]$cell.Text } catch {}
                if ($script:ExcelErrorCodes -contains $txt) {
                    $errors += @{
                        sheet = [string]$Sheet.Name
                        address = ([string]$cell.Address($false, $false))
                        error = $txt
                        formula = [string]$cell.Formula
                    }
                    if ($errors.Count -ge 50) { return $errors }
                }
            }
        }
    } catch {}
    return $errors
}

function Get-TargetSheet {
    param($Workbook, [string]$SheetName, [bool]$CreateIfMissing = $false)
    if ([string]::IsNullOrWhiteSpace($SheetName)) {
        return $Workbook.Worksheets.Item(1)
    }
    for ($i = 1; $i -le $Workbook.Worksheets.Count; $i++) {
        $s = $Workbook.Worksheets.Item($i)
        if ($s.Name -eq $SheetName) { return $s }
    }
    if ($CreateIfMissing) {
        $newSheet = $Workbook.Worksheets.Add([Type]::Missing, $Workbook.Worksheets.Item($Workbook.Worksheets.Count))
        $newSheet.Name = $SheetName
        return $newSheet
    }
    throw "工作表不存在: $SheetName"
}

function Invoke-ExcelInspect {
    param($Req)
    $filePath = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $filePath)) { throw "文件不存在: $filePath" }
    $sampleRows = [int](Get-PropValue $Req 'sample_rows' 10)
    $checkErrors = [bool](Get-PropValue $Req 'check_errors' $true)

    $handle = Acquire-OfficeApp -Kind 'excel' -PreferLive $true -Visible $false
    $openedByUs = $false
    $wb = $null
    try {
        $wb = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $filePath
        if ($null -eq $wb) {
            $wb = $handle.app.Workbooks.Open($filePath, 0, $true)
            $openedByUs = $true
        }

        $sheetsInfo = @()
        $allErrors = @()
        for ($i = 1; $i -le $wb.Worksheets.Count; $i++) {
            $ws = $wb.Worksheets.Item($i)
            $used = $ws.UsedRange
            $rCount = [int]$used.Rows.Count
            $cCount = [int]$used.Columns.Count
            $addr = [string]$used.Address($false, $false)

            $previewR = [Math]::Min($rCount, [Math]::Max(1, $sampleRows + 1))
            $previewC = [Math]::Min($cCount, 30)
            $topLeft = $ws.Cells.Item($used.Row, $used.Column)
            $botRight = $ws.Cells.Item($used.Row + $previewR - 1, $used.Column + $previewC - 1)
            $previewRng = $ws.Range($topLeft, $botRight)
            $sampleMatrix = Convert-ExcelRangeToMatrix -Range $previewRng -ReadFormulas $false

            $headers = if ($sampleMatrix.Count -gt 0) { $sampleMatrix[0] } else { @() }
            $rows = New-Object 'System.Collections.Generic.List[object]'
            for ($ri = 1; $ri -lt $sampleMatrix.Count; $ri++) {
                $rows.Add($sampleMatrix[$ri])
            }
            $rowsArr = $rows.ToArray()

            if ($checkErrors) {
                $errs = Scan-SheetFormulaErrors -Sheet $ws
                if ($errs.Count -gt 0) { $allErrors += $errs }
            }

            $sheetsInfo += @{
                index = $i
                name = [string]$ws.Name
                used_range = $addr
                rows = $rCount
                columns = $cCount
                headers = $headers
                sample_rows = $rowsArr
            }
        }

        return @{
            file_path = $filePath
            prog_id = $handle.progId
            attached_live = (-not $openedByUs)
            sheet_count = [int]$wb.Worksheets.Count
            sheets = $sheetsInfo
            formula_errors = $allErrors
        }
    } finally {
        if ($openedByUs -and $null -ne $wb) { try { $wb.Close($false) } catch {} }
        Release-ComObj $wb
        Release-OfficeApp $handle
    }
}

function Invoke-ExcelRead {
    param($Req)
    $filePath = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $filePath)) { throw "文件不存在: $filePath" }
    $sheetName = [string](Get-PropValue $Req 'sheet_name' '')
    $rangeAddr = [string](Get-PropValue $Req 'range' '')
    $includeFormulas = [bool](Get-PropValue $Req 'include_formulas' $false)

    $handle = Acquire-OfficeApp -Kind 'excel' -PreferLive $true -Visible $false
    $openedByUs = $false
    $wb = $null
    try {
        $wb = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $filePath
        if ($null -eq $wb) {
            $wb = $handle.app.Workbooks.Open($filePath, 0, $true)
            $openedByUs = $true
        }
        $ws = Get-TargetSheet -Workbook $wb -SheetName $sheetName -CreateIfMissing $false
        if ($rangeAddr) { $rng = $ws.Range($rangeAddr) } else { $rng = $ws.UsedRange }

        # 防止意外读取超大区域撑爆上下文（限制 500 行 x 50 列）
        if ($rng.Rows.Count -gt 500 -or $rng.Columns.Count -gt 50) {
            $rLim = [Math]::Min([int]$rng.Rows.Count, 500)
            $cLim = [Math]::Min([int]$rng.Columns.Count, 50)
            $rng = $ws.Range($ws.Cells.Item($rng.Row, $rng.Column), $ws.Cells.Item($rng.Row + $rLim - 1, $rng.Column + $cLim - 1))
            $truncated = $true
        } else {
            $truncated = $false
        }

        $values = Convert-ExcelRangeToMatrix -Range $rng -ReadFormulas $false
        $result = @{
            file_path = $filePath
            sheet_name = [string]$ws.Name
            range = [string]$rng.Address($false, $false)
            rows = $values.Count
            truncated = $truncated
            values = $values
            prog_id = $handle.progId
        }
        if ($includeFormulas) {
            $result.formulas = Convert-ExcelRangeToMatrix -Range $rng -ReadFormulas $true
        }
        return $result
    } finally {
        if ($openedByUs -and $null -ne $wb) { try { $wb.Close($false) } catch {} }
        Release-ComObj $wb
        Release-OfficeApp $handle
    }
}

function Invoke-ExcelWrite {
    param($Req)
    $srcRaw = [string](Get-PropValue $Req 'file_path' '')
    $outRaw = [string](Get-PropValue $Req 'output_path' '')
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $sheetName = [string](Get-PropValue $Req 'sheet_name' '')
    $startCell = [string](Get-PropValue $Req 'start_cell' 'A1')
    $values = Get-PropValue $Req 'values' $null
    $appendRows = Get-PropValue $Req 'append_rows' $null
    $cellsMap = Get-PropValue $Req 'cells' $null
    $autoFit = [bool](Get-PropValue $Req 'auto_fit' $true)

    $creatingNew = $false
    if ([string]::IsNullOrWhiteSpace($srcRaw) -or (-not (Test-Path -LiteralPath $srcRaw))) {
        $creatingNew = $true
        $outPath = if ($outRaw) { Resolve-FullPath $outRaw } elseif ($srcRaw) { Resolve-FullPath $srcRaw } else { throw "新建工作簿时必须提供 file_path 或 output_path" }
        Ensure-ParentDir $outPath
    } else {
        $src = Resolve-FullPath $srcRaw
        $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath $outRaw -InPlace $inPlace
    }

    $handle = Acquire-OfficeApp -Kind 'excel' -PreferLive $true -Visible $false
    $openedByUs = $false
    $wb = $null
    try {
        if ($creatingNew) {
            $wb = $handle.app.Workbooks.Add()
            $openedByUs = $true
            if ($sheetName) {
                $wb.Worksheets.Item(1).Name = $sheetName
            }
        } else {
            $wb = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $src
            if ($null -eq $wb) {
                $wb = $handle.app.Workbooks.Open($src, 0, $false)
                $openedByUs = $true
            }
        }

        $ws = Get-TargetSheet -Workbook $wb -SheetName $sheetName -CreateIfMissing $true

        # 1. 写入二维矩阵 values
        if ($null -ne $values -and $values.Count -gt 0) {
            $anchor = $ws.Range($startCell)
            $baseR = [int]$anchor.Row
            $baseC = [int]$anchor.Column
            for ($r = 0; $r -lt $values.Count; $r++) {
                $rowArr = $values[$r]
                for ($c = 0; $c -lt $rowArr.Count; $c++) {
                    $cell = $ws.Cells.Item($baseR + $r, $baseC + $c)
                    Set-ExcelCellValue -Cell $cell -Val $rowArr[$c]
                }
            }
        }

        # 2. 追加行 append_rows
        if ($null -ne $appendRows -and $appendRows.Count -gt 0) {
            $used = $ws.UsedRange
            $nextRow = if ($used.Rows.Count -eq 1 -and [string]::IsNullOrEmpty([string]$used.Cells.Item(1, 1).Text)) { 1 } else { [int]$used.Row + [int]$used.Rows.Count }
            for ($r = 0; $r -lt $appendRows.Count; $r++) {
                $rowArr = $appendRows[$r]
                for ($c = 0; $c -lt $rowArr.Count; $c++) {
                    $cell = $ws.Cells.Item($nextRow + $r, 1 + $c)
                    Set-ExcelCellValue -Cell $cell -Val $rowArr[$c]
                }
            }
        }

        # 3. 写入指定单元格（支持公式）
        if ($null -ne $cellsMap) {
            foreach ($prop in $cellsMap.PSObject.Properties) {
                $cell = $ws.Range($prop.Name)
                Set-ExcelCellValue -Cell $cell -Val $prop.Value
            }
        }

        # 触发真实公式重算
        try { $handle.app.CalculateFullRebuild() } catch { try { $handle.app.Calculate() } catch {} }

        if ($autoFit) {
            try { $ws.UsedRange.Columns.AutoFit() | Out-Null } catch {}
        }

        $formulaErrors = Scan-SheetFormulaErrors -Sheet $ws

        if ((-not $creatingNew) -and ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src))) {
            $wb.Save()
        } else {
            $wb.SaveAs($outPath, (Get-ExcelSaveFormat $outPath))
        }

        return @{
            saved_path = $outPath
            created_new = $creatingNew
            sheet_name = [string]$ws.Name
            used_range = [string]$ws.UsedRange.Address($false, $false)
            formula_errors = $formulaErrors
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $wb) { try { $wb.Close($false) } catch {} }
        Release-ComObj $wb
        Release-OfficeApp $handle
    }
}

function Invoke-ExcelFormat {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $sheetName = [string](Get-PropValue $Req 'sheet_name' '')
    $rangeAddr = [string](Get-PropValue $Req 'range' '')
    $headerBg = [string](Get-PropValue $Req 'header_bg_hex' '1F4E79')
    $freezeHeader = [bool](Get-PropValue $Req 'freeze_header' $true)
    $autoFilter = [bool](Get-PropValue $Req 'auto_filter' $true)
    $zebra = [bool](Get-PropValue $Req 'zebra_stripes' $true)
    $numberFormats = Get-PropValue $Req 'number_formats' $null

    $handle = Acquire-OfficeApp -Kind 'excel' -PreferLive $true -Visible $false
    $openedByUs = $false
    $wb = $null
    try {
        $wb = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $src
        if ($null -eq $wb) {
            $wb = $handle.app.Workbooks.Open($src, 0, $false)
            $openedByUs = $true
        }
        $ws = Get-TargetSheet -Workbook $wb -SheetName $sheetName -CreateIfMissing $false
        if ($rangeAddr) { $rng = $ws.Range($rangeAddr) } else { $rng = $ws.UsedRange }

        # 字体与边框（使用 COM 反射避免 PowerShell 5.1 枚举多单元格 Range）
        $rngFont = $rng.GetType().InvokeMember('Font', 'GetProperty', $null, $rng, $null)
        try {
            $rngFont.Name = '微软雅黑'
            $rngFont.Size = 10.5
        } catch {}
        try {
            $rngBorders = $rng.GetType().InvokeMember('Borders', 'GetProperty', $null, $rng, $null)
            $rngBorders.LineStyle = 1 # xlContinuous
            $rngBorders.Color = 0xDCDCDC
        } catch {}

        # 表头（首行）样式
        $rStart = [int]$rng.Row
        $cStart = [int]$rng.Column
        $rTotal = [int]$rng.Rows.Count
        $cTotal = [int]$rng.Columns.Count
        $headerRow = $ws.Range($ws.Cells.Item($rStart, $cStart), $ws.Cells.Item($rStart, $cStart + $cTotal - 1))
        $r = [Convert]::ToInt32($headerBg.Substring(0, 2), 16)
        $g = [Convert]::ToInt32($headerBg.Substring(2, 2), 16)
        $b = [Convert]::ToInt32($headerBg.Substring(4, 2), 16)
        $bgr = $r + ($g * 256) + ($b * 65536)
        $hdrInterior = $headerRow.GetType().InvokeMember('Interior', 'GetProperty', $null, $headerRow, $null)
        $hdrFont = $headerRow.GetType().InvokeMember('Font', 'GetProperty', $null, $headerRow, $null)
        $hdrInterior.Color = $bgr
        $hdrFont.Bold = $true
        $hdrFont.Color = 0xFFFFFF
        try { $ws.Rows.Item($rStart).RowHeight = 26 } catch {}
        try { $headerRow.VerticalAlignment = -4108 } catch {} # xlCenter

        # 斑马纹
        if ($zebra -and $rTotal -gt 2) {
            for ($ri = 1; $ri -lt $rTotal; $ri++) {
                $rowNum = $rStart + $ri
                try { $ws.Rows.Item($rowNum).RowHeight = 21 } catch {}
                if ($ri % 2 -eq 0) {
                    $rowRng = $ws.Range($ws.Cells.Item($rowNum, $cStart), $ws.Cells.Item($rowNum, $cStart + $cTotal - 1))
                    $rowInt = $rowRng.GetType().InvokeMember('Interior', 'GetProperty', $null, $rowRng, $null)
                    $rowInt.Color = 0xFAF6F2
                }
            }
        }

        # 数字格式（如 { "C2:C100": "#,##0.00", "D2:D100": "0.0%" }）
        if ($null -ne $numberFormats) {
            foreach ($prop in $numberFormats.PSObject.Properties) {
                try { $ws.Range($prop.Name).NumberFormat = [string]$prop.Value } catch {}
            }
        }

        # 自动筛选
        if ($autoFilter) {
            try { $rng.AutoFilter() | Out-Null } catch {}
        }

        # 冻结首行
        if ($freezeHeader) {
            try {
                $ws.Activate()
                $handle.app.ActiveWindow.SplitRow = 1
                $handle.app.ActiveWindow.FreezePanes = $true
            } catch {}
        }

        # 自动列宽（稍微多留一点余量防止 ###）
        try {
            $rng.Columns.AutoFit() | Out-Null
            for ($ci = 1; $ci -le $rng.Columns.Count; $ci++) {
                $col = $rng.Columns.Item($ci)
                if ($col.ColumnWidth -lt 60) {
                    $col.ColumnWidth = $col.ColumnWidth + 3
                }
            }
        } catch {}

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $wb.Save()
        } else {
            $wb.SaveAs($outPath, (Get-ExcelSaveFormat $outPath))
        }

        return @{
            source_path = $src
            saved_path = $outPath
            sheet_name = [string]$ws.Name
            formatted_range = [string]$rng.Address($false, $false)
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $wb) { try { $wb.Close($false) } catch {} }
        Release-ComObj $wb
        Release-OfficeApp $handle
    }
}

function Invoke-ExcelChart {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $sheetName = [string](Get-PropValue $Req 'sheet_name' '')
    $dataRange = [string](Get-PropValue $Req 'data_range' '')
    $chartType = ([string](Get-PropValue $Req 'chart_type' 'column')).ToLowerInvariant()
    $title = [string](Get-PropValue $Req 'title' '数据图表')
    $left = [double](Get-PropValue $Req 'left' 380)
    $top = [double](Get-PropValue $Req 'top' 20)
    $width = [double](Get-PropValue $Req 'width' 460)
    $height = [double](Get-PropValue $Req 'height' 280)

    $xlChartType = switch ($chartType) {
        'column'  { 51 } # xlColumnClustered
        'bar'     { 57 } # xlBarClustered
        'line'    { 4 }  # xlLine
        'pie'     { 5 }  # xlPie
        'area'    { 1 }  # xlArea
        'scatter' { -4169 } # xlXYScatter
        default   { 51 }
    }

    $handle = Acquire-OfficeApp -Kind 'excel' -PreferLive $true -Visible $false
    $openedByUs = $false
    $wb = $null
    try {
        $wb = Find-OpenDocument -Collection $handle.app.Workbooks -TargetPath $src
        if ($null -eq $wb) {
            $wb = $handle.app.Workbooks.Open($src, 0, $false)
            $openedByUs = $true
        }
        $ws = Get-TargetSheet -Workbook $wb -SheetName $sheetName -CreateIfMissing $false
        if ($dataRange) { $srcRng = $ws.Range($dataRange) } else { $srcRng = $ws.UsedRange }

        $chartObj = $ws.ChartObjects().Add($left, $top, $width, $height)
        $chart = $chartObj.Chart
        $chart.ChartType = $xlChartType
        $chart.SetSourceData($srcRng)
        if ($title) {
            $chart.HasTitle = $true
            $chart.ChartTitle.Text = $title
        }

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $wb.Save()
        } else {
            $wb.SaveAs($outPath, (Get-ExcelSaveFormat $outPath))
        }

        return @{
            source_path = $src
            saved_path = $outPath
            sheet_name = [string]$ws.Name
            chart_type = $chartType
            data_range = [string]$srcRng.Address($false, $false)
            title = $title
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $wb) { try { $wb.Close($false) } catch {} }
        Release-ComObj $wb
        Release-OfficeApp $handle
    }
}

function Invoke-ExcelAction {
    param([string]$Action, $Req)
    switch ($Action) {
        'excel_inspect' { return Invoke-ExcelInspect -Req $Req }
        'excel_read'    { return Invoke-ExcelRead -Req $Req }
        'excel_write'   { return Invoke-ExcelWrite -Req $Req }
        'excel_format'  { return Invoke-ExcelFormat -Req $Req }
        'excel_chart'   { return Invoke-ExcelChart -Req $Req }
        default         { throw "未知 Excel 操作: $Action" }
    }
}
