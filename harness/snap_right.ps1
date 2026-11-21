param(
    [string]$TitleLike = "*MC Agent*",
    [int]$WaitSeconds = 25
)

# Snap the agent console to the TOP-RIGHT QUARTER.
#
# Console windows report MainWindowHandle = 0 in some launch contexts, so we
# enumerate every top-level window with EnumWindows and match on the title.
Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue

$sig = @'
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public static class WinFind {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int cmd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);

    public static List<IntPtr> FindByTitle(string needle) {
        var hits = new List<IntPtr>();
        EnumWindows(delegate(IntPtr h, IntPtr l) {
            var sb = new StringBuilder(512);
            GetWindowText(h, sb, 512);
            string t = sb.ToString();
            if (t.Length > 0 && t.ToLower().Contains(needle)) hits.Add(h);
            return true;
        }, IntPtr.Zero);
        return hits;
    }
}
'@
try { Add-Type -TypeDefinition $sig -ErrorAction Stop } catch { }

function Find-AgentWindow {
    param([string]$Pattern, [int]$Seconds)
    $needle = ($Pattern -replace '^\*', '' -replace '\*$', '').ToLower()
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $hits = [WinFind]::FindByTitle($needle)
        if ($hits.Count -gt 0) { return $hits[0] }
        Start-Sleep -Milliseconds 400
    }
    return [IntPtr]::Zero
}

$hWnd = Find-AgentWindow -Pattern $TitleLike -Seconds $WaitSeconds
if ($hWnd -eq [IntPtr]::Zero) {
    Write-Host "snap_right: no window matching '$TitleLike'" -ForegroundColor DarkYellow
    exit 1
}

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$w = [int]($wa.Width / 4)
$h = [int]($wa.Height / 2)
$x = $wa.X + $wa.Width - $w
$y = $wa.Y

[WinFind]::ShowWindow($hWnd, 9) | Out-Null      # SW_RESTORE
Start-Sleep -Milliseconds 150
$null = [WinFind]::SetWindowPos($hWnd, [IntPtr]::Zero, $x, $y, $w, $h, 0x0040 -bor 0x0010)
Write-Host ("snap_right: snapped hwnd=$hWnd to top-right quarter ({0}x{1} at {2},{3})" -f $w, $h, $x, $y) -ForegroundColor Green
