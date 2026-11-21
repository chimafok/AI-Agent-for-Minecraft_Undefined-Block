param(
    [int]$ProcessId = 0,
    [string]$TitleLike = "*MC Agent*",
    [int]$WaitSeconds = 20
)

# Snap the agent console to the TOP-RIGHT QUARTER of the primary screen.
Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue

$sig = @'
using System;
using System.Runtime.InteropServices;
public static class WinSnap {
    [DllImport("user32.dll", SetLastError=true)]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter,
                                           int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
'@
try { Add-Type -TypeDefinition $sig -ErrorAction Stop } catch { }

$SWP_SHOWWINDOW = 0x0040
$SWP_NOACTIVATE = 0x0010

function Get-AgentWindow {
    param([int]$ProcId, [string]$Pattern)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($ProcId -gt 0) {
            $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
            if ($p -and $p.MainWindowHandle -ne [IntPtr]::Zero) {
                return $p.MainWindowHandle
            }
        }
        $byTitle = Get-Process -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle -like $Pattern -and $_.MainWindowHandle -ne [IntPtr]::Zero } |
            Select-Object -First 1
        if ($byTitle) { return $byTitle.MainWindowHandle }
        Start-Sleep -Milliseconds 400
    }
    return [IntPtr]::Zero
}

$hWnd = Get-AgentWindow -ProcId $ProcessId -Pattern $TitleLike
if ($hWnd -eq [IntPtr]::Zero) {
    Write-Host "snap_right: window not found" -ForegroundColor DarkYellow
    exit 1
}

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$w = [int]($wa.Width / 4)
$h = [int]($wa.Height / 2)
$x = $wa.X + $wa.Width - $w
$y = $wa.Y

[WinSnap]::ShowWindow($hWnd, 9) | Out-Null      # SW_RESTORE
Start-Sleep -Milliseconds 150
$ok = [WinSnap]::SetWindowPos($hWnd, [IntPtr]::Zero, $x, $y, $w, $h,
                              ($SWP_SHOWWINDOW -bor $SWP_NOACTIVATE))
if ($ok) {
    Write-Host "snap_right: snapped to top-right quarter ($w x $h at $x,$y)" -ForegroundColor Green
} else {
    Write-Host "snap_right: SetWindowPos failed" -ForegroundColor DarkYellow
    exit 2
}
