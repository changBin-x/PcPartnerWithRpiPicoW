# 电脑桌面伴侣 Windows 打包脚本。
#
# 执行流程：
#   1. 用 companion.tray.create_tray_image 生成多尺寸 app.ico；
#   2. 用 PyInstaller 目录模式（onedir）打包 companion\app.py；
#   3. 若本机存在 Inno Setup 6 的 ISCC.exe，则编译 installer\pc_partner.iss。
#
# 前置条件：
#   * 已安装 requirements-host.txt 与 requirements-build.txt 中的依赖；
#   * 运行 PyInstaller 前先关闭正在运行的旧版程序，避免 dist 目录被占用。
#
# 产物：
#   * dist\PcPartnerDesk\PcPartnerDesk.exe           目录模式程序
#   * dist\installer\PcPartnerDesk-1.0.0-setup.exe    安装包（ISCC 存在时）
#
# 用法（在仓库根目录或任意目录）：
#   pwsh -NoProfile -File companion\build_installer.ps1

$ErrorActionPreference = "Stop"

# 仓库根目录：本脚本位于 companion\，上一级即仓库根。
$Root = Split-Path -Parent $PSScriptRoot
$CompanionDir = Join-Path $Root "companion"
$IconPath = Join-Path $CompanionDir "data\app.ico"
$EntryPoint = Join-Path $CompanionDir "app.py"
$DistDir = Join-Path $Root "dist"
$WorkDir = Join-Path $Root "build\pyinstaller"
$InstallerScript = Join-Path $Root "installer\pc_partner.iss"

# 以仓库根为工作目录，保证 "from companion.tray import ..." 与 PyInstaller
# 的相对资源路径都以仓库根为基准；结束后恢复原目录。
Push-Location $Root
try {
    # ---------------------------------------------------------------
    # 1. 生成安装与 exe 图标（32×32 画布放大到标准 ICO 多尺寸）
    # ---------------------------------------------------------------
    $IconScript = @'
import sys
from companion.tray import create_tray_image

create_tray_image(True).save(
    sys.argv[1],
    format="ICO",
    sizes=[(16, 16), (32, 32), (48, 48), (256, 256)],
)
'@
    $IconScript | & python - $IconPath
    if ($LASTEXITCODE -ne 0) {
        throw "生成图标失败：companion.tray.create_tray_image 执行异常。"
    }
    if (-not (Test-Path -LiteralPath $IconPath)) {
        throw "生成图标失败：未找到 $IconPath。"
    }

    # ---------------------------------------------------------------
    # 2. PyInstaller 目录模式打包
    # ---------------------------------------------------------------
    & python -m PyInstaller --version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "未安装 PyInstaller，请先执行：python -m pip install -r requirements-build.txt"
    }

    # pystray 在运行时按平台动态导入 _win32 后端，静态分析可能漏收，
    # 因此显式声明 hidden-import；其余依赖由 PyInstaller 自带 hook 处理。
    # 资源统一放到 "companion\data" 与 "companion\webui" 相对路径下，
    # 与 companion.city_db.resource_path 的解析规则保持一致。
    & python -m PyInstaller `
        --noconfirm `
        --clean `
        --onedir `
        --noconsole `
        --name "PcPartnerDesk" `
        --icon "$IconPath" `
        --hidden-import "pystray._win32" `
        --add-data "$CompanionDir\data;companion\data" `
        --add-data "$CompanionDir\webui;companion\webui" `
        --distpath "$DistDir" `
        --workpath "$WorkDir" `
        --specpath "$WorkDir" `
        "$EntryPoint"
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller 打包失败（退出码 $LASTEXITCODE）。"
    }
    Write-Host "目录模式程序已生成：$(Join-Path $DistDir 'PcPartnerDesk\PcPartnerDesk.exe')"

    # ---------------------------------------------------------------
    # 3. Inno Setup 编译（未安装时跳过，不影响目录模式产物）
    # ---------------------------------------------------------------
    $IsccPath = $null
    $IsccCommand = Get-Command -Name "ISCC.exe" -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $IsccCommand) {
        $IsccPath = $IsccCommand.Source
    }
    else {
        $ProgramFilesX86 = [Environment]::GetEnvironmentVariable("ProgramFiles(x86)")
        if (-not [string]::IsNullOrWhiteSpace($ProgramFilesX86)) {
            $Candidate = Join-Path $ProgramFilesX86 "Inno Setup 6\ISCC.exe"
            if (Test-Path -LiteralPath $Candidate) {
                $IsccPath = $Candidate
            }
        }
    }

    if ($null -eq $IsccPath) {
        Write-Host "未找到 Inno Setup 6 的 ISCC.exe，已跳过安装包生成。"
        Write-Host "目录模式产物可直接运行：$(Join-Path $DistDir 'PcPartnerDesk\PcPartnerDesk.exe')"
        Write-Host "安装 Inno Setup 6 后重新运行本脚本即可生成安装包。"
        exit 0
    }

    & $IsccPath $InstallerScript
    if ($LASTEXITCODE -ne 0) {
        throw "Inno Setup 编译失败（退出码 $LASTEXITCODE）；若提示找不到 ChineseSimplified.isl，请确认已将简体中文语言包放入 Inno Setup 6 的 Languages 目录。"
    }
    Write-Host "安装包已生成：$(Join-Path $DistDir 'installer')"
}
finally {
    Pop-Location
}
