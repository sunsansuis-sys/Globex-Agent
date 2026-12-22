# Exercise the actual launch functions without running service commands or contacting a port.
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path $PSScriptRoot) 'start-all.ps1'
$tree = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$null, [ref]$null)
$functions = $tree.FindAll({ param($item)
    $item -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $item.Name -in @('Test-LocalHealth','Start-Step')
}, $false)
if ($functions.Count -ne 2) { throw 'Missing launcher functions' }
foreach ($definition in $functions) { . ([scriptblock]::Create($definition.Extent.Text)) }
function Invoke-WebRequest {
    param([string]$Uri, [switch]$UseBasicParsing, $TimeoutSec, $MaximumRedirection, $ErrorAction)
    if ($MaximumRedirection -ne 0) { throw 'Unexpected redirect policy' }
    if ($Uri.EndsWith('/livez')) { return @{StatusCode=200} }
    return @{StatusCode=$script:status; Content=$script:body}
}
$url = 'http://127.0.0.1:8000/readyz'
foreach ($case in @(
    @(200,'{"status":"ready"}',$true),
    @(200,'{"status":"alive"}',$false),
    @(200,'<html>',$false),
    @(302,'{"status":"ready"}',$false),
    @(503,'{"status":"unavailable"}',$false)
)) {
    $script:status,$script:body,$expected = $case
    if ((Test-LocalHealth $url) -ne $expected) { throw "Incorrect decision $script:status $script:body" }
    Write-Output "PASS $script:status $script:body -> $expected"
}
function Start-ServiceWindow { throw 'Attempted duplicate startup' }
function Wait-Service { $script:waited = $true; return $false }
try { Start-Step 'test' 'backend' $url 1; throw 'Unexpected success' }
catch { if (!$script:waited -or !$_.Exception.Message.StartsWith('test ')) { throw } }
Write-Output 'PASS live but unavailable blocks following steps'
