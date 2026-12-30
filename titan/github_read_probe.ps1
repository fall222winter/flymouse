param([Int64]$Hwnd,[int]$X,[int]$Y,[switch]$SelfTest)
# Read-only. Return no document text, title, account name, address or href.
# The only link identifier returned is a hash used to refuse a repeat.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, WindowsBase
Add-Type -AssemblyName Accessibility
Add-Type -ReferencedAssemblies ([Accessibility.IAccessible].Assembly.Location) -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Accessibility;
public static class FreefallLink {
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [StructLayout(LayoutKind.Sequential)] public struct Pt { public int x,y; }
    [DllImport("oleacc.dll")] static extern int AccessibleObjectFromPoint(Pt pt, [MarshalAs(UnmanagedType.Interface)] out IAccessible acc, [MarshalAs(UnmanagedType.Struct)] out object child);
    public static string[] Urls(int x,int y) {
        IAccessible e; object child; string link=null,doc=null;
        if (AccessibleObjectFromPoint(new Pt{x=x,y=y},out e,out child)!=0) return new string[2];
        for(int i=0;e!=null && i<32;i++) {
            int role=Convert.ToInt32(e.get_accRole(child));
            if(role==30 && link==null) link=e.get_accValue(child); // ROLE_SYSTEM_LINK
            if(role==15) { doc=e.get_accValue(child); break; } // ROLE_SYSTEM_DOCUMENT
            if(Convert.ToInt32(child)!=0) child=0;
            else e=e.accParent as IAccessible;
        }
        return new string[]{link,doc};
    }
}
'@
$ae=[Windows.Automation.AutomationElement]; $walk=[Windows.Automation.TreeWalker]::RawViewWalker
function GithubUri($v) {
    if ($v -notmatch '^https://github\.com(/|$)') { return $null }
    $uri=$null
    if ([Uri]::TryCreate($v,[UriKind]::Absolute,[ref]$uri) -and $uri.IsDefaultPort -and $uri.Host -eq 'github.com' -and !$uri.UserInfo) { return $uri }
    return $null
}
function RepoId($uri) {
    if ($uri -and !$uri.Query -and !$uri.Fragment -and $uri.AbsolutePath -cmatch '^/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}/?$' -and ($uri.AbsolutePath.Split('/')[1] -notin @('settings','orgs','users','organizations','account','marketplace','apps','new','login','logout','sessions','notifications','features','topics','search','site','sponsors','codespaces','security','dashboard','enterprises','about','collections','community','contact','customer-stories','enterprise','events','explore','issues','pulls','readme','resources','solutions','stars','team','trending'))) {
        $sha=[Security.Cryptography.SHA256]::Create(); try { return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($uri.AbsolutePath.TrimEnd('/').ToLowerInvariant())))).Replace('-','') } finally { $sha.Dispose() }
    }
    return $null
}
if ($SelfTest) {
    $demo=RepoId (GithubUri 'https://github.com/example/project'); $reserved=RepoId (GithubUri 'https://github.com/settings/tokens')
    if ($demo -notmatch '^[0-9A-F]{64}$' -or $reserved -or (GithubUri 'https://github.com.evil.test/x')) { exit 2 }
    if (!([Windows.Automation.Automation].GetMethods() | Where-Object Name -eq 'Compare')) { exit 3 }
    if (![FreefallLink].GetMethod('Urls') -or ![Windows.Automation.ValuePattern]::Pattern) { exit 4 }
    'WinPS native API declarations + GitHub URI policy OK (no desktop accessed)'; exit 0
}
[void][FreefallLink]::SetThreadDpiAwarenessContext([IntPtr](-4))
$root=$ae::FromHandle([IntPtr]$Hwnd)
if ($root.Current.ClassName -ne 'Chrome_WidgetWin_1') { exit 1 }
$pid0=$root.Current.ProcessId
if ((Get-Process -Id $pid0).ProcessName -notin @('chrome','msedge')) { exit 1 }
# Only native browser chrome: do not descend into a webpage to find its claimed address.
$q=[Collections.Queue]::new(); $q.Enqueue($root); $seen=0; $origin=$false
while ($q.Count -and $seen -lt 400) {
    $n=$q.Dequeue(); $seen++; $c=$n.Current
    if ($c.ProcessId -ne $pid0 -or $c.ControlType.Id -eq 50030) { continue }
    if ($c.ClassName -eq 'OmniboxViewViews' -and !$c.IsOffscreen -and $c.ControlType.Id -eq 50004) {
        $p=$n.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
        $v=$p.Current.Value
        if ($v -match '^github\.com(/|$)') { $v='https://'+$v }
        $source=GithubUri $v; $origin=$null -ne $source; break
    }
    for ($child=$walk.GetFirstChild($n); $null -ne $child -and $q.Count -lt 400; $child=$walk.GetNextSibling($child)) { $q.Enqueue($child) }
}
if (!$origin) { exit 1 }
$pnt=$ae::FromPoint([Windows.Point]::new($X,$Y)); $doc=$false; $link=$null; $boundary=$false; $hyper=$false
for ($i=0; $null -ne $pnt -and $i -lt 40; $i++) {
    $c=$pnt.Current
    if ([Windows.Automation.Automation]::Compare($pnt,$root)) { $boundary=$true; break }
    if (!$doc -and !$c.IsOffscreen -and $c.IsEnabled) {
        if ($c.ControlType.Id -eq 50005) { $hyper=$true }
        if ($c.ControlType.Id -eq 50030) {
            $urls=[FreefallLink]::Urls($X,$Y)
            $document=GithubUri $urls[1]
            if (!$document -or $document.AbsolutePath -cne $source.AbsolutePath) { exit 1 }
            if ($hyper) { $link=RepoId (GithubUri $urls[0]) }
            $doc=$true
        }
    } elseif ($doc -and $c.ControlType.Id -eq 50030) { exit 1 }
    $pnt=$walk.GetParent($pnt)
}
if (!$boundary) { exit 1 }
@{doc=$doc;link=if($doc){$link}else{$null};page=(RepoId $source)} | ConvertTo-Json -Compress
