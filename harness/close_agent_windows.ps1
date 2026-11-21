param(
    [string]$TitleLike = "*MC Agent*"
)

# Close every existing agent console (previous runs accumulate windows).
# Uses EnumWindows because console windows report MainWindowHandle = 0 here.
$sig = @'
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public static class WinClose {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);

    public static Dictionary<uint, string> FindByTitle(string needle) {
        var hits = new Dictionary<uint, string>();
        EnumWindows(delegate(IntPtr h, IntPtr l) {
            var sb = new StringBuilder(512);
            GetWindowText(h, sb, 512);
            string t = sb.ToString().ToLower();
            if (t.Contains(needle)) {
                uint pid;
                GetWindowThreadProcessId(h, out pid);
                hits[pid] = sb.ToString();
            }
            return true;
        }, IntPtr.Zero);
        return hits;
    }
}
'@
try { Add-Type -TypeDefinition $sig -ErrorAction Stop } catch { }

$needle = ($TitleLike -replace '^\*', '' -replace '\*$', '').ToLower()
$found = [WinClose]::FindByTitle($needle)
$self = $PID
if ($found.Count -eq 0) {
    Write-Host "close_agent_windows: nothing to close"
    exit 0
}
foreach ($kv in $found.GetEnumerator()) {
    if ($kv.Key -eq $self) { continue }
    try {
        Stop-Process -Id $kv.Key -Force -ErrorAction Stop
        Write-Host "closed pid $($kv.Key) [$($kv.Value)]"
    } catch {
        Write-Host "could not close pid $($kv.Key): $($_.Exception.Message)" -ForegroundColor DarkYellow
    }
}
