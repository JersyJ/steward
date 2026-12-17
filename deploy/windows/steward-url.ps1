<#
.SYNOPSIS
The Windows handler of steward:// links: Open in terminal in the Steward inbox.

.DESCRIPTION
Takes exactly one argument, the link. It accepts only steward://continue?steward=<slug>&item=<item id> and opens a
Windows Terminal tab that runs `steward open` for that steward and item in WSL. Anything else ends the script before
a program starts. The install step in the README fills in the distribution and the steward program.
#>

$Distro = '@DISTRO@'
$Steward = '@STEWARD@'
$Link = '\Asteward://continue/?\?steward=(?<steward>[a-z0-9][a-z0-9-]{0,31})&item=(?<id>[0-9T:-]{16}#[0-9]{1,4})/?\z'
$SafeDistro = '\A[A-Za-z0-9._-]+\z'
$SafePath = '\A/[A-Za-z0-9._/-]+\z'

if ($args.Count -ne 1) { exit 2 }
if ($Distro -cnotmatch $SafeDistro -or $Steward -cnotmatch $SafePath) { exit 2 }
try { $url = [uri]::UnescapeDataString([string]$args[0]) } catch { exit 2 }
if ($url -cnotmatch $Link) { exit 2 }
$stewardId = $Matches['steward']
$id = $Matches['id']

Start-Process -FilePath 'wt.exe' -ArgumentList @(
    '-w', '0', 'new-tab',
    'wsl.exe', '--distribution', $Distro, '--exec', $Steward, 'open', "steward://continue?steward=$stewardId&item=$id"
)
