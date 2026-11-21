param([string]$Needle = "minecraft")

$sig = @'
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public static class WinList {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);

    public static List<string> All() {
        var hits = new List<string>();
        EnumWindows(delegate(IntPtr h, IntPtr l) {
            if (!IsWindowVisible(h)) return true;
            var sb = new StringBuilder(512);
            GetWindowText(h, sb, 512);
            if (sb.Length > 0) hits.Add(h.ToString() + " | " + sb.ToString());
            return true;
        }, IntPtr.Zero);
        return hits;
    }
}
'@
Add-Type -TypeDefinition $sig -ErrorAction Stop

$all = [WinList]::All()
Write-Host "visible windows: $($all.Count)"
$all | Where-Object { $_ -match $Needle } | ForEach-Object { Write-Host "  $_" }
