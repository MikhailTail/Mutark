# WPS 演示 / PowerPoint COM 操作模块

function Hex-ToBgr {
    param([string]$Hex)
    $h = $Hex.TrimStart('#')
    $r = [Convert]::ToInt32($h.Substring(0, 2), 16)
    $g = [Convert]::ToInt32($h.Substring(2, 2), 16)
    $b = [Convert]::ToInt32($h.Substring(4, 2), 16)
    return ($r + ($g * 256) + ($b * 65536))
}

function Get-PptTheme {
    param([string]$ThemeName)
    switch ($ThemeName) {
        'engineering_dark' {
            return @{
                bg = '0F172A'; coverBg = '0B1120'; accent = '38BDF8'; title = 'F8FAFC'; body = 'CBD5E1'; muted = '94A3B8'; card = '1E293B'
            }
        }
        'minimal_light' {
            return @{
                bg = 'FFFFFF'; coverBg = 'F8FAFC'; accent = '111827'; title = '111827'; body = '374151'; muted = '6B7280'; card = 'F3F4F6'
            }
        }
        'warm_editorial' {
            return @{
                bg = 'FAF8F5'; coverBg = '2B2118'; accent = 'C2410C'; title = '1C1917'; body = '44403C'; muted = '78716C'; card = 'F5EFE6'
            }
        }
        default {
            # business_blue
            return @{
                bg = 'FFFFFF'; coverBg = '1E3A5F'; accent = '2563EB'; title = '0F172A'; body = '334155'; muted = '64748B'; card = 'F1F5F9'
            }
        }
    }
}

function Set-SlideBg {
    param($Slide, [string]$Hex)
    try {
        $Slide.FollowMasterBackground = 0 # msoFalse
        $Slide.Background.Fill.Solid()
        $Slide.Background.Fill.ForeColor.RGB = (Hex-ToBgr $Hex)
    } catch {}
}

function Add-TextBox {
    param(
        $Slide,
        [double]$Left, [double]$Top, [double]$Width, [double]$Height,
        [string]$Text,
        [double]$FontSize = 18,
        [string]$ColorHex = '111827',
        [bool]$Bold = $false,
        [string]$FontName = '微软雅黑',
        [int]$Align = 1 # 1=Left, 2=Center
    )
    $tb = $Slide.Shapes.AddTextbox(1, $Left, $Top, $Width, $Height) # msoTextOrientationHorizontal = 1
    $tf = $tb.TextFrame
    $tf.WordWrap = -1
    $tr = $tf.TextRange
    $tr.Text = $Text
    $tr.Font.Name = $FontName
    try { $tr.Font.NameFarEast = $FontName } catch {}
    $tr.Font.Size = $FontSize
    $tr.Font.Bold = $(if ($Bold) { -1 } else { 0 })
    $tr.Font.Color.RGB = (Hex-ToBgr $ColorHex)
    try { $tr.ParagraphFormat.Alignment = $Align } catch {}
    return $tb
}

function Add-RectShape {
    param($Slide, [double]$Left, [double]$Top, [double]$Width, [double]$Height, [string]$FillHex)
    $rect = $Slide.Shapes.AddShape(1, $Left, $Top, $Width, $Height) # msoShapeRectangle = 1
    $rect.Fill.Solid()
    $rect.Fill.ForeColor.RGB = (Hex-ToBgr $FillHex)
    $rect.Line.Visible = 0 # msoFalse
    return $rect
}

function Invoke-PptRead {
    param($Req)
    $filePath = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $filePath)) { throw "文件不存在: $filePath" }

    $handle = Acquire-OfficeApp -Kind 'ppt' -PreferLive $true -Visible $false
    $openedByUs = $false
    $pres = $null
    try {
        $pres = Find-OpenDocument -Collection $handle.app.Presentations -TargetPath $filePath
        if ($null -eq $pres) {
            $pres = $handle.app.Presentations.Open($filePath, -1, 0, 0)
            $openedByUs = $true
        }

        $slidesOut = @()
        $total = [int]$pres.Slides.Count
        for ($i = 1; $i -le $total; $i++) {
            $slide = $pres.Slides.Item($i)
            $titleText = ''
            $texts = @()
            $tables = @()

            for ($si = 1; $si -le $slide.Shapes.Count; $si++) {
                $sh = $slide.Shapes.Item($si)
                if ($sh.HasTextFrame -eq -1 -and $sh.TextFrame.HasText -eq -1) {
                    $t = ([string]$sh.TextFrame.TextRange.Text).Replace("`r", "`n").Trim()
                    if ($t) {
                        if (-not $titleText -and $sh.Type -eq 14) {
                            # Placeholder
                            $titleText = $t
                        } else {
                            $texts += $t
                        }
                    }
                }
                if ($sh.HasTable -eq -1) {
                    $tbl = $sh.Table
                    $rowsData = @()
                    for ($r = 1; $r -le $tbl.Rows.Count; $r++) {
                        $rowArr = @()
                        for ($c = 1; $c -le $tbl.Columns.Count; $c++) {
                            $rowArr += ([string]$tbl.Cell($r, $c).Shape.TextFrame.TextRange.Text).Replace("`r", "`n").Trim()
                        }
                        $rowsData += ,$rowArr
                    }
                    $tables += @{ rows = [int]$tbl.Rows.Count; columns = [int]$tbl.Columns.Count; data = $rowsData }
                }
            }

            if (-not $titleText -and $texts.Count -gt 0) {
                $titleText = $texts[0]
                if ($texts.Count -gt 1) { $texts = $texts[1..($texts.Count - 1)] } else { $texts = @() }
            }

            $notesText = ''
            try {
                if ($slide.HasNotesPage -eq -1) {
                    foreach ($ns in $slide.NotesPage.Shapes) {
                        if ($ns.HasTextFrame -eq -1 -and $ns.TextFrame.HasText -eq -1) {
                            $nt = ([string]$ns.TextFrame.TextRange.Text).Trim()
                            if ($nt -and $nt -ne [string]$i) { $notesText = $nt }
                        }
                    }
                }
            } catch {}

            $slidesOut += @{
                index = $i
                title = $titleText
                texts = $texts
                tables = $tables
                notes = $notesText
            }
        }

        return @{
            file_path = $filePath
            prog_id = $handle.progId
            attached_live = (-not $openedByUs)
            slide_count = $total
            slide_width_pt = [double]$pres.PageSetup.SlideWidth
            slide_height_pt = [double]$pres.PageSetup.SlideHeight
            slides = $slidesOut
        }
    } finally {
        if ($openedByUs -and $null -ne $pres) { try { $pres.Close() } catch {} }
        Release-ComObj $pres
        Release-OfficeApp $handle
    }
}

function Invoke-PptCreate {
    param($Req)
    $outPath = Resolve-FullPath ([string]$Req.output_path)
    Ensure-ParentDir $outPath
    $themeName = [string](Get-PropValue $Req 'theme' 'business_blue')
    $templatePath = [string](Get-PropValue $Req 'template_path' '')
    $slidesReq = Get-PropValue $Req 'slides' @()
    if ($slidesReq.Count -eq 0) { throw "slides 不能为空" }

    $theme = Get-PptTheme $themeName
    $useTemplate = (-not [string]::IsNullOrWhiteSpace($templatePath)) -and (Test-Path -LiteralPath $templatePath)

    $handle = Acquire-OfficeApp -Kind 'ppt' -PreferLive $true -Visible $false
    $pres = $null
    try {
        if ($useTemplate) {
            $pres = $handle.app.Presentations.Open((Resolve-FullPath $templatePath), 0, -1, 0)
        } else {
            try { $pres = $handle.app.Presentations.Add(0) } catch { $pres = $handle.app.Presentations.Add() }
            # 16:9 宽屏 (960 x 540 pt)
            try {
                $pres.PageSetup.SlideWidth = 960
                $pres.PageSetup.SlideHeight = 540
            } catch {}
        }

        $W = [double]$pres.PageSetup.SlideWidth
        $H = [double]$pres.PageSetup.SlideHeight

        $idx = 0
        foreach ($s in $slidesReq) {
            $idx++
            $layout = ([string](Get-PropValue $s 'layout' $(if ($idx -eq 1) { 'cover' } else { 'bullets' }))).ToLowerInvariant()
            $title = [string](Get-PropValue $s 'title' '')
            $subtitle = [string](Get-PropValue $s 'subtitle' '')
            $bullets = Get-PropValue $s 'bullets' $null
            $leftBullets = Get-PropValue $s 'left_bullets' $null
            $rightBullets = Get-PropValue $s 'right_bullets' $null
            $leftTitle = [string](Get-PropValue $s 'left_title' '')
            $rightTitle = [string](Get-PropValue $s 'right_title' '')
            $tableRows = Get-PropValue $s 'table' $null
            $imagePath = [string](Get-PropValue $s 'image_path' '')
            $notes = [string](Get-PropValue $s 'notes' '')

            # ppLayoutBlank = 12
            $slide = $pres.Slides.Add($pres.Slides.Count + 1, 12)

            if ($layout -eq 'cover' -or $layout -eq 'section') {
                if (-not $useTemplate) {
                    Set-SlideBg -Slide $slide -Hex $theme.coverBg
                    Add-RectShape -Slide $slide -Left 0 -Top 0 -Width 18 -Height $H -FillHex $theme.accent | Out-Null
                }
                $titleColor = if ($themeName -eq 'minimal_light') { $theme.title } else { 'FFFFFF' }
                $subColor = if ($themeName -eq 'minimal_light') { $theme.muted } else { 'CBD5E1' }
                if ($title) {
                    Add-TextBox -Slide $slide -Left 72 -Top ($H * 0.30) -Width ($W - 144) -Height 110 -Text $title -FontSize 38 -ColorHex $titleColor -Bold $true | Out-Null
                }
                if ($subtitle) {
                    Add-TextBox -Slide $slide -Left 72 -Top ($H * 0.56) -Width ($W - 144) -Height 70 -Text $subtitle -FontSize 20 -ColorHex $subColor -Bold $false | Out-Null
                }
            } else {
                if (-not $useTemplate) {
                    Set-SlideBg -Slide $slide -Hex $theme.bg
                    Add-RectShape -Slide $slide -Left 0 -Top 0 -Width $W -Height 8 -FillHex $theme.accent | Out-Null
                }
                if ($title) {
                    Add-TextBox -Slide $slide -Left 48 -Top 28 -Width ($W - 96) -Height 56 -Text $title -FontSize 26 -ColorHex $theme.title -Bold $true | Out-Null
                    if (-not $useTemplate) {
                        Add-RectShape -Slide $slide -Left 48 -Top 86 -Width 72 -Height 3 -FillHex $theme.accent | Out-Null
                    }
                }

                if ($layout -eq 'two_column') {
                    $colW = ($W - 120) / 2
                    if (-not $useTemplate) {
                        Add-RectShape -Slide $slide -Left 48 -Top 110 -Width $colW -Height ($H - 165) -FillHex $theme.card | Out-Null
                        Add-RectShape -Slide $slide -Left (72 + $colW) -Top 110 -Width $colW -Height ($H - 165) -FillHex $theme.card | Out-Null
                    }
                    if ($leftTitle) {
                        Add-TextBox -Slide $slide -Left 64 -Top 124 -Width ($colW - 32) -Height 36 -Text $leftTitle -FontSize 18 -ColorHex $theme.accent -Bold $true | Out-Null
                    }
                    if ($rightTitle) {
                        Add-TextBox -Slide $slide -Left (88 + $colW) -Top 124 -Width ($colW - 32) -Height 36 -Text $rightTitle -FontSize 18 -ColorHex $theme.accent -Bold $true | Out-Null
                    }
                    if ($null -ne $leftBullets) {
                        $txtL = ($leftBullets | ForEach-Object { "•  $_" }) -join "`r"
                        Add-TextBox -Slide $slide -Left 64 -Top 168 -Width ($colW - 32) -Height ($H - 235) -Text $txtL -FontSize 15 -ColorHex $theme.body | Out-Null
                    }
                    if ($null -ne $rightBullets) {
                        $txtR = ($rightBullets | ForEach-Object { "•  $_" }) -join "`r"
                        Add-TextBox -Slide $slide -Left (88 + $colW) -Top 168 -Width ($colW - 32) -Height ($H - 235) -Text $txtR -FontSize 15 -ColorHex $theme.body | Out-Null
                    }
                } elseif ($layout -eq 'table' -and $null -ne $tableRows -and $tableRows.Count -gt 0) {
                    $rCnt = $tableRows.Count
                    $cCnt = $tableRows[0].Count
                    $tShape = $slide.Shapes.AddTable($rCnt, $cCnt, 48, 114, $W - 96, [Math]::Min(360, $rCnt * 42))
                    $tbl = $tShape.Table
                    for ($ri = 0; $ri -lt $rCnt; $ri++) {
                        for ($ci = 0; $ci -lt $cCnt; $ci++) {
                            $cell = $tbl.Cell($ri + 1, $ci + 1)
                            $val = if ($ci -lt $tableRows[$ri].Count) { [string]$tableRows[$ri][$ci] } else { '' }
                            $tr = $cell.Shape.TextFrame.TextRange
                            $tr.Text = $val
                            $tr.Font.Name = '微软雅黑'
                            $tr.Font.Size = if ($ri -eq 0) { 14 } else { 13 }
                            $tr.Font.Bold = if ($ri -eq 0) { -1 } else { 0 }
                            if ($ri -eq 0) {
                                $cell.Shape.Fill.Solid()
                                $cell.Shape.Fill.ForeColor.RGB = (Hex-ToBgr $theme.accent)
                                $tr.Font.Color.RGB = (Hex-ToBgr 'FFFFFF')
                            } else {
                                $tr.Font.Color.RGB = (Hex-ToBgr $theme.body)
                            }
                        }
                    }
                } else {
                    # bullets / summary（支持右侧配图）
                    $hasImg = (-not [string]::IsNullOrWhiteSpace($imagePath)) -and (Test-Path -LiteralPath $imagePath)
                    $textW = if ($hasImg) { ($W - 120) * 0.55 } else { $W - 96 }
                    if ($null -ne $bullets -and $bullets.Count -gt 0) {
                        $bodyText = ($bullets | ForEach-Object { "•  $_" }) -join "`r`r"
                        Add-TextBox -Slide $slide -Left 48 -Top 114 -Width $textW -Height ($H - 165) -Text $bodyText -FontSize 17 -ColorHex $theme.body | Out-Null
                    } elseif ($subtitle) {
                        Add-TextBox -Slide $slide -Left 48 -Top 114 -Width $textW -Height ($H - 165) -Text $subtitle -FontSize 17 -ColorHex $theme.body | Out-Null
                    }
                    if ($hasImg) {
                        $imgX = 64 + $textW
                        $imgW = $W - $imgX - 48
                        $slide.Shapes.AddPicture((Resolve-FullPath $imagePath), 0, -1, $imgX, 114, $imgW, -1) | Out-Null
                    }
                }

                # 页码角标
                Add-TextBox -Slide $slide -Left ($W - 84) -Top ($H - 36) -Width 48 -Height 24 -Text ("$idx") -FontSize 11 -ColorHex $theme.muted -Align 2 | Out-Null
            }

            if ($notes) {
                try {
                    $slide.NotesPage.Shapes.Placeholders.Item(2).TextFrame.TextRange.Text = $notes
                } catch {}
            }
        }

        # ppSaveAsOpenXMLPresentation = 24
        $pres.SaveAs($outPath, 24)
        return @{
            saved_path = $outPath
            slide_count = [int]$pres.Slides.Count
            theme = $themeName
            used_template = $useTemplate
            prog_id = $handle.progId
        }
    } finally {
        if ($null -ne $pres) { try { $pres.Close() } catch {} }
        Release-ComObj $pres
        Release-OfficeApp $handle
    }
}

function Invoke-PptEdit {
    param($Req)
    $src = Resolve-FullPath ([string]$Req.file_path)
    if (-not (Test-Path -LiteralPath $src)) { throw "文件不存在: $src" }
    $inPlace = [bool](Get-PropValue $Req 'in_place' $false)
    $outPath = Resolve-EditOutputPath -SourcePath $src -OutputPath ([string](Get-PropValue $Req 'output_path' '')) -InPlace $inPlace
    $slideIndex = [int](Get-PropValue $Req 'slide_index' 0)
    $replacements = Get-PropValue $Req 'replacements' $null
    $setNotes = Get-PropValue $Req 'notes' $null
    $insertImage = [string](Get-PropValue $Req 'image_path' '')
    $deleteSlide = [bool](Get-PropValue $Req 'delete_slide' $false)
    $duplicateSlide = [bool](Get-PropValue $Req 'duplicate_slide' $false)

    $handle = Acquire-OfficeApp -Kind 'ppt' -PreferLive $true -Visible $false
    $openedByUs = $false
    $pres = $null
    try {
        $pres = Find-OpenDocument -Collection $handle.app.Presentations -TargetPath $src
        if ($null -eq $pres) {
            $pres = $handle.app.Presentations.Open($src, 0, 0, 0)
            $openedByUs = $true
        }

        $changedCount = 0

        if ($deleteSlide -and $slideIndex -ge 1 -and $slideIndex -le $pres.Slides.Count) {
            $pres.Slides.Item($slideIndex).Delete()
            $changedCount++
        } elseif ($duplicateSlide -and $slideIndex -ge 1 -and $slideIndex -le $pres.Slides.Count) {
            $pres.Slides.Item($slideIndex).Duplicate() | Out-Null
            $changedCount++
        } else {
            $targetSlides = @()
            if ($slideIndex -ge 1 -and $slideIndex -le $pres.Slides.Count) {
                $targetSlides += $pres.Slides.Item($slideIndex)
            } else {
                for ($i = 1; $i -le $pres.Slides.Count; $i++) { $targetSlides += $pres.Slides.Item($i) }
            }

            if ($null -ne $replacements) {
                foreach ($sl in $targetSlides) {
                    for ($si = 1; $si -le $sl.Shapes.Count; $si++) {
                        $sh = $sl.Shapes.Item($si)
                        if ($sh.HasTextFrame -eq -1 -and $sh.TextFrame.HasText -eq -1) {
                            $tr = $sh.TextFrame.TextRange
                            foreach ($rep in $replacements) {
                                $findStr = [string](Get-PropValue $rep 'find' '')
                                $repStr = [string](Get-PropValue $rep 'replace' '')
                                if ($findStr -and $tr.Text.Contains($findStr)) {
                                    $tr.Replace($findStr, $repStr) | Out-Null
                                    $changedCount++
                                }
                            }
                        }
                    }
                }
            }

            if ($null -ne $setNotes -and $slideIndex -ge 1 -and $slideIndex -le $pres.Slides.Count) {
                $sl = $pres.Slides.Item($slideIndex)
                try {
                    $sl.NotesPage.Shapes.Placeholders.Item(2).TextFrame.TextRange.Text = [string]$setNotes
                    $changedCount++
                } catch {}
            }

            if ($insertImage -and (Test-Path -LiteralPath $insertImage) -and $slideIndex -ge 1 -and $slideIndex -le $pres.Slides.Count) {
                $sl = $pres.Slides.Item($slideIndex)
                $left = [double](Get-PropValue $Req 'image_left' 520)
                $top = [double](Get-PropValue $Req 'image_top' 120)
                $width = [double](Get-PropValue $Req 'image_width' 380)
                $sl.Shapes.AddPicture((Resolve-FullPath $insertImage), 0, -1, $left, $top, $width, -1) | Out-Null
                $changedCount++
            }
        }

        if ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src)) {
            $pres.Save()
        } else {
            $pres.SaveAs($outPath, 24)
        }

        return @{
            source_path = $src
            saved_path = $outPath
            in_place = ((Normalize-PathCompare $outPath) -eq (Normalize-PathCompare $src))
            slide_count = [int]$pres.Slides.Count
            changes_applied = $changedCount
            prog_id = $handle.progId
        }
    } finally {
        if ($openedByUs -and $null -ne $pres) { try { $pres.Close() } catch {} }
        Release-ComObj $pres
        Release-OfficeApp $handle
    }
}

function Invoke-PptAction {
    param([string]$Action, $Req)
    switch ($Action) {
        'ppt_read'   { return Invoke-PptRead -Req $Req }
        'ppt_create' { return Invoke-PptCreate -Req $Req }
        'ppt_edit'   { return Invoke-PptEdit -Req $Req }
        default      { throw "未知 PowerPoint 操作: $Action" }
    }
}
