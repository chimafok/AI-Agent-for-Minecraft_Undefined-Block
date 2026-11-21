param(
    [int]$ProcessId = 0,
    [string]$TitleLike = "*MC Agent*",
    [int]$WaitSeconds = 25
)

# Snap the agent console to the RIGHT HALF of the primary screen, the same
# result as dragging the window to the right screen edge (Aero Snap).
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
    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hWnd);
}
'@
try { Add-Type -TypeDefinition $sig -ErrorAction Stop } catch { }

$SWP_SHOWWINDOW = 0x0040
$SWP_NOACTIVATE = 0x0010

function Get-AgentWindow {
    param([int]$ProcId, [string]$Pattern)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        $procs = if ($ProcId -gt 0) {
            Get-Process -Id $ProcId -ErrorAction SilentlyContinue
        } else {
            Get-Process -ErrorAction SilentlyContinue |
                Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle -like $Pattern }
        }
        foreach ($p in $procs) {
            $h = $p.MainWindowHandle
            if ($h -ne [IntPtr]::Zero) { return $h }
        }
        # also scan by title (console windows sometimes report handle late)
        $byTitle = Get-Process -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle -like $Pattern } |
            Select-Object -First 1
        if ($byTitle -and $byTitle.MainWindowHandle -ne [IntPtr]::Zero) {
            return $byTitle.MainWindowHandle
        }
        Start-Sleep -Milliseconds 400
    }
    return [IntPtr]::Zero
}

$hWnd = Get-AgentWindow -ProcId $ProcessId -Pattern $TitleLike
if ($hWnd -eq [IntPtr]::Zero) {
    Write-Host "snap_right: window not found (title like '$TitleLike')" -ForegroundColor DarkYellow
    exit 1
}

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$half = [int]($wa.Width / 2)
$x = $wa.X + $half
$y = $wa.Y
$w = $half
$h = $wa.Height

# restore first (a maximized window ignores SetWindowPos sizing)
[WinSnap]::ShowWindow($hWnd, 9) | Out-Null      # SW_RESTORE
Start-Sleep -Milliseconds 200
$ok = [WinSnap]::SetWindowPos($hWnd, [IntPtr]::Zero, $x, $y, $w, $h,
                              ($SWP_SHOWWINDOW -bor $SWP_NOACTIVATE))
if ($ok) {
    Write-Host "snap_right: window snapped to right half ($w x $h at $x,$y)" -ForegroundColor Green
} else {
    Write-Host "snap_right: SetWindowPos failed" -ForegroundColor DarkYellow
    exit 2
}
