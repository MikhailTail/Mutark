# WPS 文字 / Word COM 操作模块

function Save-WordDocAs {
    param($Doc, [string]$OutPath, [int]$FormatCode = 12)
    Ensure-ParentDir $OutPath
    try {
        $Doc.SaveAs2($OutPath, $FormatCode)
    } catch {
        $Doc.SaveAs($OutPath, $FormatCode)
    }
}

function Clean-WordText {
    param([string]$Text)
    if ($null -eq $Text) { return '' }
    return $Text.Replace("`r`n", "`n").Replace("`r", "`n").Replace([string][char]7, '').Trim()
}

function Get-WordFormatCode {
    param([string]$PathStr)
    $ext = ([System.IO.Path]::GetExtension($PathStr)).ToLowerInvariant()
    switch ($ext) {
        '.docx' { return 12 }
        '.doc'  { return 0 }
        '.rtf'  { return 6 }
        '.txt'  { return 7 }
        default { return 12 }
    }
}

function Style-WordTable {
    param($Table, [string]$HeaderBgHex = '1F4E79')
    try {
        # 边框设置
        for ($b = -6; $b -le -1; $b++) {
            try {
                $border = $Table.Borders.Item($b)
                $border.LineStyle = 1 # wdLineStyleSingle
                $border.LineWidth = 4 # 0.5pt
                $border.Color = 0xD0D7DE
            } catch {}
        }
        $Table.AllowAutoFit = $true
        try { $Table.AutoFitBehavior(2) } catch {} # wdAutoFitWindow

        # 表头样式（第 1 行）
        if ($Table.Rows.Count -ge 1) {
            $headerRow = $Table.Rows.Item(1)
            try { $headerRow.HeadingFormat = -1 } catch {}
            $r = [Convert]::ToInt32($HeaderBgHex.Substring(0, 2), 16)
            $g = [Convert]::ToInt32($HeaderBgHex.Substring(2, 2), 16)
            $b = [Convert]::ToInt32($HeaderBgHex.Substring(4, 2), 16)
            $bgr = $r + ($g * 256) + ($b * 65536)
            for ($c = 1; $c -le $headerRow.Cells.Count; $c++) {
                $cell = $headerRow.Cells.Item($c)
                try { $cell.Shading.BackgroundPatternColor = $bgr } catch {}
                try {
                    $cell.Range.Font.Bold = -1
                    $cell.Range.Font.Color = 0xFFFFFF
                    $cell.Range.Font.Name = '微软雅黑'
                    $cell.Range.Font.Size = 10.5
                } catch {}
            }
        }
        # 斑马纹数据行
        for ($rowIdx = 2; $rowIdx -le $Table.Rows.Count; $rowIdx++) {
            $row = $Table.Rows.Item($rowIdx)
            $isAlt = ($rowIdx % 2 -eq 1)
            for ($c = 1; $c -le $row.Cells.Count; $c++) {
                $cell = $row.Cells.Item($c)
                if ($isAlt) {
                    try { $cell.Shading.BackgroundPatternColor = 0xFAF6F2 } catch {}
                }
                try {
                    $cell.Range.Font.Name = '微软雅黑'
                    $cell.Range.Font.Size = 10
                    $cell.Range.Font.Color = 0x222222
                } catch {}
            }
        }
    } catch {}
}

function Append-WordTableData {
    param($Doc, $Range, $Rows)
    if ($null -eq $Rows -or $Rows.Count -eq 0) { return }
    $rowCount = $Rows.Count
    $colCount = 0
    foreach ($r in $Rows) {
        if ($r.Count -gt $colCount) { $colCount = $r.Count }
    }
    if ($colCount -eq 0) { return }

    $table = $Doc.Tables.Add($Range, $rowCount, $colCount)
    for ($ri = 0; $ri -lt $rowCount; $ri++) {
        $rowArr = $Rows[$ri]
        for ($ci = 0; $ci -lt $colCount; $ci++) {
            $val = if ($ci -lt $rowArr.Count -and $null -ne $rowArr[$ci]) { [string]$rowArr[$ci] } else { '' }
            $table.Cell($ri + 1, $ci + 1).Range.Text = $val
        }
    }
    Style-WordTable -Table $table
    # 表格后插入空段便于后续追加
    $endRng = $Doc.Content
    $endRng.Collapse(0) # wdCollapseEnd
    $endRng.InsertParagraphAfter()
}

function Invoke-WordRead {
    param($Req)
    $filePath = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $filePath)) { throw "文件不存在: $filePath" }
    $startPara = [int](Get-PropValue $Req 'start_paragraph' 1)
    $maxParas = [int](Get-PropValue $Req 'max_paragraphs' 120)
    $includeTables = [bool](Get-PropValue $Req 'include_tables' $true)
    $includeComments = [bool](Get-PropValue $Req 'include_comments' $true)

    $handle = Acquire-OfficeApp -Kind 'word' -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $filePath
        if ($null -eq $doc) {
            $doc = $handle.app.Documents.Open($filePath, $false, $true)
            $openedByUs = $true
        }

        $totalParas = [int]$doc.Paragraphs.Count
        $tableCount = [int]$doc.Tables.Count
        $pageCount = 0
        try { $pageCount = [int]$doc.ComputeStatistics(2) } catch {} # wdStatisticPages
        $wordCount = 0
        try { $wordCount = [int]$doc.ComputeStatistics(0) } catch {} # wdStatisticWords

        $outline = @()
        $paragraphs = @()
        $endPara = [Math]::Min($totalParas, $startPara + $maxParas - 1)

        for ($i = 1; $i -le $totalParas; $i++) {
            $p = $doc.Paragraphs.Item($i)
            $text = Clean-WordText ([string]$p.Range.Text)
            $styleName = ''
            try { $styleName = [string]$p.Style.NameLocal } catch {}

            if ($text -and ($styleName -match '标题|Heading|Title')) {
                $outline += @{ index = $i; style = $styleName; text = $text }
            }
            if ($i -ge $startPara -and $i -le $endPara -and $text) {
                $paragraphs += @{ index = $i; style = $styleName; text = $text }
            }
        }

        $tables = @()
        if ($includeTables -and $tableCount -gt 0) {
            $maxTables = [Math]::Min($tableCount, 20)
            for ($t = 1; $t -le $maxTables; $t++) {
                $tbl = $doc.Tables.Item($t)
                $rCount = [Math]::Min([int]$tbl.Rows.Count, 80)
                $cCount = [Math]::Min([int]$tbl.Columns.Count, 30)
                $rowsData = @()
                for ($r = 1; $r -le $rCount; $r++) {
                    $rowArr = @()
                    for ($c = 1; $c -le $cCount; $c++) {
                        $cellText = ''
                        try { $cellText = Clean-WordText ([string]$tbl.Cell($r, $c).Range.Text) } catch {}
                        $rowArr += $cellText
                    }
                    $rowsData += ,$rowArr
                }
                $tables += @{
                    index = $t
                    rows = [int]$tbl.Rows.Count
                    columns = [int]$tbl.Columns.Count
                    data = $rowsData
                }
            }
        }

        $comments = @()
        if ($includeComments) {
            try {
                for ($ci = 1; $ci -le $doc.Comments.Count; $ci++) {
                    $cm = $doc.Comments.Item($ci)
                    $comments += @{
                        index = $ci
                        author = [string]$cm.Author
                        scope_text = Clean-WordText ([string]$cm.Scope.Text)
                        comment = Clean-WordText ([string]$cm.Range.Text)
                    }
                }
            } catch {}
        }

        return @{
            file_path = $filePath
            prog_id = $handle.progId
            attached_live = (-not $openedByUs)
            page_count = $pageCount
            word_count = $wordCount
            paragraph_count = $totalParas
            table_count = $tableCount
            outline = $outline
            paragraphs = $paragraphs
            has_more_paragraphs = ($endPara -lt $totalParas)
            tables = $tables
            comments = $comments
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) { try { $doc.Close(0) } catch {} }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
}

function Add-StyledParagraph {
    param(
        $Doc,
        [string]$Text,
        [string]$Kind = 'body', # title | subtitle | h1 | h2 | h3 | body | bullet
        [string]$FontName = '微软雅黑'
    )
    $rng = $Doc.Content
    $rng.Collapse(0) # wdCollapseEnd
    $startPos = $rng.Start
    $display = if ($Kind -eq 'bullet') { "•  $Text" } else { $Text }
    $rng.InsertAfter($display + "`r")
    $pRng = $Doc.Range($startPos, $Doc.Content.End - 1)

    $pRng.Font.Name = $FontName
    switch ($Kind) {
        'title' {
            $pRng.Font.Size = 22
            $pRng.Font.Bold = -1
            $pRng.Font.Color = 0x794E1F # BGR for #1F4E79
            $pRng.ParagraphFormat.Alignment = 1 # wdAlignParagraphCenter
            $pRng.ParagraphFormat.SpaceBefore = 6
            $pRng.ParagraphFormat.SpaceAfter = 10
        }
        'subtitle' {
            $pRng.Font.Size = 12
            $pRng.Font.Bold = 0
            $pRng.Font.Color = 0x666666
            $pRng.ParagraphFormat.Alignment = 1
            $pRng.ParagraphFormat.SpaceAfter = 16
        }
        'h1' {
            $pRng.Font.Size = 15
            $pRng.Font.Bold = -1
            $pRng.Font.Color = 0x794E1F
            $pRng.ParagraphFormat.SpaceBefore = 14
            $pRng.ParagraphFormat.SpaceAfter = 6
            try { $pRng.ParagraphFormat.OutlineLevel = 1 } catch {}
        }
        'h2' {
            $pRng.Font.Size = 13
            $pRng.Font.Bold = -1
            $pRng.Font.Color = 0x553311
            $pRng.ParagraphFormat.SpaceBefore = 10
            $pRng.ParagraphFormat.SpaceAfter = 4
            try { $pRng.ParagraphFormat.OutlineLevel = 2 } catch {}
        }
        'h3' {
            $pRng.Font.Size = 11.5
            $pRng.Font.Bold = -1
            $pRng.Font.Color = 0x333333
            $pRng.ParagraphFormat.SpaceBefore = 8
            $pRng.ParagraphFormat.SpaceAfter = 3
            try { $pRng.ParagraphFormat.OutlineLevel = 3 } catch {}
        }
        'bullet' {
            $pRng.Font.Size = 10.5
            $pRng.Font.Bold = 0
            $pRng.Font.Color = 0x222222
            $pRng.ParagraphFormat.LeftIndent = 18
            $pRng.ParagraphFormat.SpaceAfter = 4
            $pRng.ParagraphFormat.LineSpacingRule = 5 # wdLineSpaceMultiple
            $pRng.ParagraphFormat.LineSpacing = 16
        }
        default {
            $pRng.Font.Size = 10.5
            $pRng.Font.Bold = 0
            $pRng.Font.Color = 0x222222
            $pRng.ParagraphFormat.SpaceAfter = 6
            $pRng.ParagraphFormat.LineSpacingRule = 5
            $pRng.ParagraphFormat.LineSpacing = 17
        }
    }
}

function Invoke-WordCreate {
    param($Req)
    $outPath = Resolve-FullPath ([string]$Req.output_path)
    Ensure-ParentDir $outPath
    $fontName = [string](Get-PropValue $Req 'font_name' '微软雅黑')

    $handle = Acquire-OfficeApp -Kind 'word' -PreferLive $true -Visible $false
    $doc = $null
    try {
        $doc = $handle.app.Documents.Add()
        # 页面边距设为标准商务 2.54cm
        try {
            $doc.PageSetup.TopMargin = 72
            $doc.PageSetup.BottomMargin = 72
            $doc.PageSetup.LeftMargin = 72
            $doc.PageSetup.RightMargin = 72
        } catch {}

        $title = Get-PropValue $Req 'title' ''
        $subtitle = Get-PropValue $Req 'subtitle' ''
        if ($title) { Add-StyledParagraph -Doc $doc -Text $title -Kind 'title' -FontName $fontName }
        if ($subtitle) { Add-StyledParagraph -Doc $doc -Text $subtitle -Kind 'subtitle' -FontName $fontName }

        # 模式 1：结构化 sections
        $sections = Get-PropValue $Req 'sections' $null
        if ($null -ne $sections) {
            foreach ($sec in $sections) {
                $heading = Get-PropValue $sec 'heading' ''
                $level = [int](Get-PropValue $sec 'level' 1)
                if ($heading) {
                    $hKind = switch ($level) { 1 { 'h1' } 2 { 'h2' } default { 'h3' } }
                    Add-StyledParagraph -Doc $doc -Text $heading -Kind $hKind -FontName $fontName
                }
                $paras = Get-PropValue $sec 'paragraphs' $null
                if ($null -ne $paras) {
                    foreach ($p in $paras) {
                        Add-StyledParagraph -Doc $doc -Text ([string]$p) -Kind 'body' -FontName $fontName
                    }
                }
                $bullets = Get-PropValue $sec 'bullets' $null
                if ($null -ne $bullets) {
                    foreach ($b in $bullets) {
                        Add-StyledParagraph -Doc $doc -Text ([string]$b) -Kind 'bullet' -FontName $fontName
                    }
                }
                $tbl = Get-PropValue $sec 'table' $null
                if ($null -ne $tbl -and $tbl.Count -gt 0) {
                    $rng = $doc.Content
                    $rng.Collapse(0)
                    Append-WordTableData -Doc $doc -Range $rng -Rows $tbl
                }
                $imgPath = Get-PropValue $sec 'image_path' ''
                if ($imgPath -and (Test-Path -LiteralPath $imgPath)) {
                    $rng = $doc.Content
                    $rng.Collapse(0)
                    $shape = $doc.InlineShapes.AddPicture((Resolve-FullPath $imgPath), $false, $true, $rng)
                    try {
                        $maxW = $doc.PageSetup.PageWidth - $doc.PageSetup.LeftMargin - $doc.PageSetup.RightMargin
                        if ($shape.Width -gt $maxW) {
                            $ratio = $maxW / $shape.Width
                            $shape.Width = $maxW
                            $shape.Height = $shape.Height * $ratio
                        }
                    } catch {}
                    $rng2 = $doc.Content
                    $rng2.Collapse(0)
                    $rng2.InsertParagraphAfter()
                }
            }
        }

        # 模式 2：Markdown 解析生成
        $md = Get-PropValue $Req 'markdown' ''
        if ($md) {
            $lines = $md.Replace("`r`n", "`n").Split("`n")
            $i = 0
            while ($i -lt $lines.Count) {
                $line = $lines[$i].TrimEnd()
                if ([string]::IsNullOrWhiteSpace($line)) {
                    $i++
                    continue
                }
                # Markdown 表格块
                if ($line.TrimStart().StartsWith('|') -and $line.TrimEnd().EndsWith('|')) {
                    $tblRows = @()
                    while ($i -lt $lines.Count -and $lines[$i].TrimStart().StartsWith('|')) {
                        $rowLine = $lines[$i].Trim()
                        if ($rowLine -notmatch '^\|[\s\-:|]+\|$') {
                            $cells = $rowLine.Trim('|').Split('|') | ForEach-Object { $_.Trim() }
                            $tblRows += ,@($cells)
                        }
                        $i++
                    }
                    if ($tblRows.Count -gt 0) {
                        $rng = $doc.Content
                        $rng.Collapse(0)
                        Append-WordTableData -Doc $doc -Range $rng -Rows $tblRows
                    }
                    continue
                }
                if ($line -match '^#\s+(.+)$') {
                    Add-StyledParagraph -Doc $doc -Text $Matches[1].Trim() -Kind 'h1' -FontName $fontName
                } elseif ($line -match '^##\s+(.+)$') {
                    Add-StyledParagraph -Doc $doc -Text $Matches[1].Trim() -Kind 'h2' -FontName $fontName
                } elseif ($line -match '^###+\s+(.+)$') {
                    Add-StyledParagraph -Doc $doc -Text $Matches[1].Trim() -Kind 'h3' -FontName $fontName
                } elseif ($line -match '^[-*•]\s+(.+)$') {
                    Add-StyledParagraph -Doc $doc -Text ($Matches[1].Trim() -replace '\*\*(.+?)\*\*', '$1') -Kind 'bullet' -FontName $fontName
                } elseif ($line -notmatch '^-{3,}$') {
                    Add-StyledParagraph -Doc $doc -Text ($line -replace '\*\*(.+?)\*\*', '$1') -Kind 'body' -FontName $fontName
                }
                $i++
            }
        }

        # 页脚页码
        $addPageNum = [bool](Get-PropValue $Req 'page_numbers' $true)
        if ($addPageNum) {
            try {
                $footer = $doc.Sections.Item(1).Footers.Item(1) # wdHeaderFooterPrimary
                $footer.PageNumbers.Add(1, $true) | Out-Null # wdAlignPageNumberCenter
            } catch {}
        }

        $fmtCode = Get-WordFormatCode $outPath
        Save-WordDocAs -Doc $doc -OutPath $outPath -FormatCode $fmtCode

        $pages = 0
        try { $pages = [int]$doc.ComputeStatistics(2) } catch {}
        return @{
            saved_path = $outPath
            page_count = $pages
            paragraph_count = [int]$doc.Paragraphs.Count
            table_count = [int]$doc.Tables.Count
            prog_id = $handle.progId
        }
    } finally {
        if ($null -ne $doc) { try { $doc.Close(0) } catch {} }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
}

function Invoke-WordReplace {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $replacements = Get-PropValue $Req 'replacements' @()
    if ($replacements.Count -eq 0) { throw "replacements 不能为空" }

    $handle = Acquire-OfficeApp -Kind 'word' -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $src
        if ($null -eq $doc) {
            $doc = $handle.app.Documents.Open($src, $false, $false)
            $openedByUs = $true
        }
        $summary = @()
        foreach ($item in $replacements) {
            $findText = [string](Get-PropValue $item 'find' '')
            $repText = [string](Get-PropValue $item 'replace' '')
            $matchCase = [bool](Get-PropValue $item 'match_case' $false)
            if (-not $findText) { continue }

            $find = $doc.Content.Find
            $find.ClearFormatting()
            $find.Replacement.ClearFormatting()
            # Execute(FindText, MatchCase, MatchWholeWord, MatchWildcards, MatchSoundsLike, MatchAllWordForms, Forward, Wrap=1, Format=False, ReplaceWith, Replace=2 wdReplaceAll)
            $matched = $find.Execute($findText, $matchCase, $false, $false, $false, $false, $true, 1, $false, $repText, 2)
            $summary += @{ find = $findText; replace = $repText; matched = [bool]$matched }
        }

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $doc.Save()
        } else {
            Save-WordDocAs -Doc $doc -OutPath $outPath -FormatCode (Get-WordFormatCode $outPath)
        }

        return @{
            source_path = $src
            saved_path = $outPath
            in_place = ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src))
            results = $summary
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) { try { $doc.Close(0) } catch {} }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
}

function Invoke-WordInsert {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $position = [string](Get-PropValue $Req 'position' 'end') # end | start | after_text
    $afterText = [string](Get-PropValue $Req 'after_text' '')
    $text = [string](Get-PropValue $Req 'text' '')
    $heading = [string](Get-PropValue $Req 'heading' '')
    $tableRows = Get-PropValue $Req 'table' $null
    $imagePath = [string](Get-PropValue $Req 'image_path' '')

    $handle = Acquire-OfficeApp -Kind 'word' -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $src
        if ($null -eq $doc) {
            $doc = $handle.app.Documents.Open($src, $false, $false)
            $openedByUs = $true
        }

        $targetRange = $doc.Content
        if ($position -eq 'start') {
            $targetRange.Collapse(1) # wdCollapseStart
        } elseif ($position -eq 'after_text' -and $afterText) {
            $f = $targetRange.Find
            $f.ClearFormatting()
            $found = $f.Execute($afterText)
            if (-not $found) { throw "未在文档中找到锚点文本: $afterText" }
            $targetRange.Collapse(0) # wdCollapseEnd
            $targetRange.InsertParagraphAfter()
            $targetRange.Collapse(0)
        } else {
            $targetRange.Collapse(0) # wdCollapseEnd
        }

        if ($heading) {
            $targetRange.InsertAfter($heading + "`r")
            $targetRange.Font.Bold = -1
            $targetRange.Font.Size = 14
            $targetRange.Collapse(0)
        }
        if ($text) {
            $targetRange.InsertAfter($text + "`r")
            $targetRange.Font.Bold = 0
            $targetRange.Font.Size = 10.5
            $targetRange.Collapse(0)
        }
        if ($null -ne $tableRows -and $tableRows.Count -gt 0) {
            Append-WordTableData -Doc $doc -Range $targetRange -Rows $tableRows
        }
        if ($imagePath -and (Test-Path -LiteralPath $imagePath)) {
            $shape = $doc.InlineShapes.AddPicture((Resolve-FullPath $imagePath), $false, $true, $targetRange)
            try {
                $maxW = $doc.PageSetup.PageWidth - $doc.PageSetup.LeftMargin - $doc.PageSetup.RightMargin
                if ($shape.Width -gt $maxW) {
                    $ratio = $maxW / $shape.Width
                    $shape.Width = $maxW
                    $shape.Height = $shape.Height * $ratio
                }
            } catch {}
        }

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $doc.Save()
        } else {
            Save-WordDocAs -Doc $doc -OutPath $outPath -FormatCode (Get-WordFormatCode $outPath)
        }

        return @{
            source_path = $src
            saved_path = $outPath
            in_place = ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src))
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) { try { $doc.Close(0) } catch {} }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
}

function Invoke-WordComment {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $commentsReq = Get-PropValue $Req 'comments' @()
    if ($commentsReq.Count -eq 0) { throw "comments 不能为空" }

    $handle = Acquire-OfficeApp -Kind 'word' -PreferLive $true -Visible $false
    $openedByUs = $false
    $doc = $null
    try {
        $doc = Find-OpenDocument -Collection $handle.app.Documents -TargetPath $src
        if ($null -eq $doc) {
            $doc = $handle.app.Documents.Open($src, $false, $false)
            $openedByUs = $true
        }

        $added = @()
        foreach ($cItem in $commentsReq) {
            $commentText = [string](Get-PropValue $cItem 'comment' '')
            if (-not $commentText) { continue }
            $targetText = [string](Get-PropValue $cItem 'target_text' '')
            $paraIndex = [int](Get-PropValue $cItem 'paragraph_index' 0)

            $rng = $null
            if ($targetText) {
                $searchRng = $doc.Content
                $f = $searchRng.Find
                $f.ClearFormatting()
                if ($f.Execute($targetText)) {
                    $rng = $searchRng
                }
            } elseif ($paraIndex -ge 1 -and $paraIndex -le $doc.Paragraphs.Count) {
                $rng = $doc.Paragraphs.Item($paraIndex).Range
            }

            if ($null -ne $rng) {
                $null = $doc.Comments.Add($rng, $commentText)
                $added += @{ target = $(if ($targetText) { $targetText } else { "paragraph#$paraIndex" }); comment = $commentText; ok = $true }
            } else {
                $added += @{ target = $(if ($targetText) { $targetText } else { "paragraph#$paraIndex" }); comment = $commentText; ok = $false; reason = '未找到目标段落或文本' }
            }
        }

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $doc.Save()
        } else {
            Save-WordDocAs -Doc $doc -OutPath $outPath -FormatCode (Get-WordFormatCode $outPath)
        }

        return @{
            source_path = $src
            saved_path = $outPath
            in_place = ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src))
            added = $added
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $doc) { try { $doc.Close(0) } catch {} }
        Release-ComObj $doc
        Release-OfficeApp $handle
    }
}

function Invoke-WordAction {
    param([string]$Action, $Req)
    switch ($Action) {
        'word_read'    { return Invoke-WordRead -Req $Req }
        'word_create'  { return Invoke-WordCreate -Req $Req }
        'word_replace' { return Invoke-WordReplace -Req $Req }
        'word_insert'  { return Invoke-WordInsert -Req $Req }
        'word_comment' { return Invoke-WordComment -Req $Req }
        default        { throw "未知 Word 操作: $Action" }
    }
}
