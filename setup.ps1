# Universal Multi-Agent Obsidian Memory v2.0 Installer (Windows PowerShell)
param(
    [string]$VaultPath = (Get-Location).Path,
    [string]$MemoryDir = "",
    [string]$Agents = "auto",
    [switch]$NoMcp
)
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ScriptDir\src;$env:PYTHONPATH" } else { "$ScriptDir\src" }

$argsList = @("-m", "obsidian_mem.cli", "--vault", $VaultPath)
if ($MemoryDir) { $argsList += @("--memory-dir", $MemoryDir) }
$argsList += @("install", "--init-vault", "--agents", $Agents)
if ($NoMcp) { $argsList += "--no-mcp" }

python @argsList
