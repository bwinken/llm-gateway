"""The client's side of the auto mode review: the ``PreToolUse`` hook Claude
Code runs, and the scripts that put it into ``~/.claude/settings.json``.

The hook is a command, not ``type: "http"``: Claude Code leaves
``ANTHROPIC_AUTH_TOKEN`` empty in an http hook's headers, which would take a
second copy of the key that goes stale when the key is regenerated. A command
reads the key and the gateway's address from the variables Claude Code already
has, so neither is in the hook, in the script or on a command line.

A command that fails must exit with 1, never 2: 2 is Claude Code's "block this
action". ``sh`` exits with 2 on a syntax error of its own, so ``HOOK_SH`` is
plain POSIX (the hook's shell is ``sh``, not bash).

The scripts touch one thing, the review's own entry under
``hooks.PreToolUse`` (found by ``ROUTE`` in its command): added, or replaced by
the current one; every other hook and setting stays. That is why they are not
``client_patch``'s, whose patches are an admin's text and environment
variables only: nothing here is anybody's input.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from app.core.config import APP_TITLE
from app.services.client_patch import _bat_text
from app.services.tool_review import EVENT, MATCHER, ROUTE

# Longer than the model may take (``tool_review.TIMEOUT_S``), shorter than the hook's own.
_REQUEST_TIMEOUT_S = 25
_HOOK_TIMEOUT_S = 30

HOOK_SH = f"""\
curl -sS -f -m {_REQUEST_TIMEOUT_S} -K /dev/fd/3 --data-binary @- "${{ANTHROPIC_BASE_URL%/}}{ROUTE}" 3<<EOF || exit 1
header = "Authorization: Bearer $ANTHROPIC_AUTH_TOKEN"
header = "Content-Type: application/json"
EOF"""

HOOK_POWERSHELL = (
    "try { $ProgressPreference = 'SilentlyContinue'; "
    "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072; "
    "$in = New-Object IO.MemoryStream; [Console]::OpenStandardInput().CopyTo($in); "
    f"$r = Invoke-WebRequest -UseBasicParsing -Method Post -TimeoutSec {_REQUEST_TIMEOUT_S} "
    f"-Uri ($env:ANTHROPIC_BASE_URL.TrimEnd('/') + '{ROUTE}') "
    "-Headers @{ Authorization = 'Bearer ' + $env:ANTHROPIC_AUTH_TOKEN } "
    "-ContentType 'application/json' -Body $in.ToArray(); "
    "[Console]::Out.Write($r.Content) } "
    "catch { [Console]::Error.WriteLine('Auto mode review: ' + $_.Exception.Message); exit 1 }"
)

FORMATS = ("bat", "sh")


def entry(fmt: str) -> dict[str, Any]:
    """The review's entry of ``hooks.PreToolUse``: ``bat`` for Windows, ``sh``
    for Linux and macOS."""
    if fmt == "bat":
        hook = {"type": "command", "shell": "powershell", "command": HOOK_POWERSHELL, "timeout": _HOOK_TIMEOUT_S}
    elif fmt == "sh":
        hook = {"type": "command", "command": HOOK_SH, "timeout": _HOOK_TIMEOUT_S}
    else:
        raise ValueError(f"Hook format must be one of: {', '.join(FORMATS)}.")
    return {"matcher": MATCHER, "hooks": [hook]}


def snippet(fmt: str) -> str:
    """The same as a person reads it, to put into settings.json by hand."""
    return json.dumps({"hooks": {EVENT: [entry(fmt)]}}, indent=2)


# What a script does, once per runtime, each exactly this: read settings.json
# (a missing or empty file is {}), refuse one whose shape is not Claude Code's,
# save a .bak, take the review's own hook out of hooks.PreToolUse, add the
# current entry at the end, write the file back.
_NODE = r"""(function () {
  const fs = require('fs'), path = require('path'), os = require('os');
  const entry = JSON.parse(Buffer.from('__ENTRY_B64__', 'base64').toString('utf8'));
  const dir = path.join(os.homedir(), '.claude'), file = path.join(dir, 'settings.json');
  const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  let settings = {};
  const there = fs.existsSync(file);
  if (there) {
    const text = fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '');
    if (text.trim()) settings = JSON.parse(text);
    if (!isObj(settings)) throw new Error('settings.json is not a JSON object');
  }
  if (settings.hooks === undefined || settings.hooks === null) settings.hooks = {};
  if (!isObj(settings.hooks)) throw new Error('"hooks" in settings.json is not an object');
  let list = settings.hooks['__EVENT__'];
  if (list === undefined || list === null) list = [];
  if (!Array.isArray(list)) throw new Error('"hooks.__EVENT__" in settings.json is not a list');
  const ours = (h) => isObj(h) && (String(h.command || '') + String(h.url || '')).includes('__ROUTE__');
  const kept = [];
  for (const group of list) {
    if (isObj(group) && Array.isArray(group.hooks) && group.hooks.some(ours)) {
      group.hooks = group.hooks.filter((h) => !ours(h));
      if (!group.hooks.length) continue;
    }
    kept.push(group);
  }
  kept.push(entry);
  settings.hooks['__EVENT__'] = kept;
  if (there) fs.copyFileSync(file, file + '__BAK__');
  else fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(file, JSON.stringify(settings, null, 2) + '\n', 'utf8');
  console.log('   [OK] Updated ' + file);
})();"""

_PYTHON = r"""import base64, json, os, shutil, sys
entry = json.loads(base64.b64decode('__ENTRY_B64__').decode('utf-8'))
folder = os.path.join(os.path.expanduser('~'), '.claude')
path = os.path.join(folder, 'settings.json')
settings = {}
there = os.path.exists(path)
if there:
    with open(path, encoding='utf-8-sig') as f:
        text = f.read()
    if text.strip():
        settings = json.loads(text)
    if not isinstance(settings, dict):
        sys.exit('   [ERR] settings.json is not a JSON object')
if settings.get('hooks') is None:
    settings['hooks'] = {}
if not isinstance(settings['hooks'], dict):
    sys.exit('   [ERR] "hooks" in settings.json is not an object')
groups = settings['hooks'].get('__EVENT__')
if groups is None:
    groups = []
if not isinstance(groups, list):
    sys.exit('   [ERR] "hooks.__EVENT__" in settings.json is not a list')
def ours(h):
    return isinstance(h, dict) and '__ROUTE__' in str(h.get('command') or '') + str(h.get('url') or '')
kept = []
for group in groups:
    if isinstance(group, dict) and isinstance(group.get('hooks'), list) and any(ours(h) for h in group['hooks']):
        group['hooks'] = [h for h in group['hooks'] if not ours(h)]
        if not group['hooks']:
            continue
    kept.append(group)
kept.append(entry)
settings['hooks']['__EVENT__'] = kept
if there:
    shutil.copyfile(path, path + '__BAK__')
else:
    os.makedirs(folder, exist_ok=True)
with open(path, 'w', encoding='utf-8') as f:
    f.write(json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
print('   [OK] Updated ' + path)"""

_SH = r"""#!/bin/sh
# ============================================================
#  __TITLE__
#  Auto mode review for Claude Code
#
#  Adds one hook to ~/.claude/settings.json: in auto mode, Claude Code
#  asks the gateway before it runs a shell command or fetches a page.
#  Nothing else in the file is changed; the previous file is saved next
#  to it as settings.json.bak. Running it again replaces the hook.
#  To undo it, delete the hook that names __ROUTE__.
#
#  Run it with:  sh __FILE__
# ============================================================
echo
echo " __TITLE__ - auto mode review for Claude Code"
echo
RC=0
command -v curl >/dev/null 2>&1 || { echo "   [ERR] The hook needs curl, and it was not found." >&2; RC=1; }
if [ "$RC" -ne 0 ]; then
    :
elif command -v node >/dev/null 2>&1; then
node - <<'GW_HOOK_NODE'
try {
__NODE__
} catch (e) { console.error('   [ERR] ' + e.message); process.exit(1); }
GW_HOOK_NODE
RC=$?
elif command -v python3 >/dev/null 2>&1; then
python3 - <<'GW_HOOK_PYTHON'
__PYTHON__
GW_HOOK_PYTHON
RC=$?
else
    echo "   [ERR] This script needs Node.js or Python 3, and found neither." >&2
    RC=1
fi
echo
if [ "$RC" -eq 0 ]; then
    echo "   Done. Restart Claude Code to use it."
else
    echo "   The hook was not added. Your settings were not changed."
fi
exit $RC
"""

# One file cmd.exe, Node and PowerShell each read their part of, like client_patch's.
_BAT = r"""@echo off
setlocal
REM ============================================================
REM  __TITLE__
REM  Auto mode review for Claude Code
REM
REM  Adds one hook to %USERPROFILE%\.claude\settings.json: in auto mode,
REM  Claude Code asks the gateway before it runs a shell command or
REM  fetches a page. Nothing else in the file is changed; the previous
REM  file is saved next to it as settings.json.bak. Running it again
REM  replaces the hook. To undo it, delete the hook that names
REM  __ROUTE__.
REM ============================================================
echo.
echo  __TITLE__ - auto mode review for Claude Code
echo.
__STEP__
echo.
if "%GW_HOOK_RC%"=="0" echo    Done. Restart Claude Code to use it.
if not "%GW_HOOK_RC%"=="0" echo    The hook was not added. Your settings were not changed.
echo.
pause
exit /b %GW_HOOK_RC%
"""

# The part of a .bat that adds the hook and leaves the result in GW_HOOK_RC.
# The .bat is its own data: cmd jumps over the two runtimes' parts, which are
# read back from the file. It also runs inside the site's installer, where
# delayed expansion is on: no exclamation mark on a line cmd reads.
_BAT_STEP = r"""set "GW_HOOK_SELF=%~f0"
where node >nul 2>&1
if errorlevel 1 goto gw_hook_powershell
node -e "const fs=require('fs');const t=fs.readFileSync(process.env.GW_HOOK_SELF,'utf8');const a=t.indexOf('//GW-NODE-'+'BEGIN'),b=t.indexOf('//GW-NODE-'+'END');try{eval(t.slice(a,b))}catch(e){console.error('   [ERR] '+e.message);process.exit(1)}"
goto gw_hook_done
:gw_hook_powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText($env:GW_HOOK_SELF); $i=$t.IndexOf('#GW-HOOK-BEGIN'+[char]35); $j=$t.IndexOf('#GW-HOOK-END'+[char]35); Invoke-Expression $t.Substring($i,$j-$i)"
:gw_hook_done
set "GW_HOOK_RC=%ERRORLEVEL%"
goto gw_hook_end

//GW-NODE-BEGIN
__NODE__
//GW-NODE-END

#GW-HOOK-BEGIN#
$ErrorActionPreference = 'Stop'
try {
    function GwIsObject($o) { return ($o -is [System.Management.Automation.PSCustomObject]) }
    function GwIsOurs($h) { return ((GwIsObject $h) -and (([string]$h.command + [string]$h.url).Contains('__ROUTE__'))) }
    function GwSet($o, [string]$name, $value) { $o | Add-Member -NotePropertyName $name -NotePropertyValue $value -Force }
    $entry = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__ENTRY_B64__')) | ConvertFrom-Json
    $dir = Join-Path $env:USERPROFILE '.claude'
    $file = Join-Path $dir 'settings.json'
    $settings = New-Object PSObject
    $there = Test-Path -LiteralPath $file
    if ($there) {
        $text = [IO.File]::ReadAllText($file)
        if ($text.Trim()) {
            if (-not $text.Trim().StartsWith('{')) { throw 'settings.json is not a JSON object' }
            $settings = $text | ConvertFrom-Json
        }
    }
    if ($null -eq $settings.hooks) { GwSet $settings 'hooks' (New-Object PSObject) }
    if (-not (GwIsObject $settings.hooks)) { throw '"hooks" in settings.json is not an object' }
    $kept = New-Object System.Collections.ArrayList
    $groups = $settings.hooks.__EVENT__
    if (($null -ne $groups) -and (-not ($groups -is [System.Array]))) { throw '"hooks.__EVENT__" in settings.json is not a list' }
    foreach ($group in @($groups)) {
        if ($null -eq $group) { continue }
        if ((GwIsObject $group) -and ($group.hooks -is [System.Array])) {
            $rest = New-Object System.Collections.ArrayList
            foreach ($h in $group.hooks) { if (-not (GwIsOurs $h)) { [void]$rest.Add($h) } }
            if ($rest.Count -lt $group.hooks.Count) {
                if ($rest.Count -eq 0) { continue }
                GwSet $group 'hooks' $rest.ToArray()
            }
        }
        [void]$kept.Add($group)
    }
    [void]$kept.Add($entry)
    GwSet $settings.hooks '__EVENT__' $kept.ToArray()
    # Windows PowerShell 5.1 may write an array as {"value": [...], "Count": n} without this.
    Remove-TypeData System.Array -ErrorAction SilentlyContinue
    $json = ConvertTo-Json -InputObject $settings -Depth 100
    if ($there) { Copy-Item -LiteralPath $file -Destination ($file + '__BAK__') -Force }
    elseif (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
    [IO.File]::WriteAllText($file, $json + "`r`n", (New-Object System.Text.UTF8Encoding $false))
    Write-Host ('   [OK] Updated ' + $file)
} catch {
    Write-Host ('   [ERR] ' + $_.Exception.Message)
    exit 1
}
#GW-HOOK-END#

:gw_hook_end"""

# In the installer: it has just written settings.json and kept the file from
# before as settings.json.bak, so this step's own copy gets another name.
_INSTALLER_STEP = r"""echo.
echo ^>^> Adding the auto mode review to Claude Code
__STEP__
if not "%GW_HOOK_RC%"=="0" echo    [WARN] The auto mode review was not added. The dashboard has a script that adds it.
"""
INSTALLER_MARK = "REM __AUTO_MODE_REVIEW__"


def _fill(script: str, fmt: str, filename: str = "", bak: str = ".bak") -> str:
    payload = base64.b64encode(json.dumps(entry(fmt)).encode("utf-8")).decode("ascii")
    for mark, text in (
        ("__STEP__", _BAT_STEP), ("__NODE__", _NODE), ("__PYTHON__", _PYTHON), ("__ENTRY_B64__", payload),
        ("__EVENT__", EVENT), ("__ROUTE__", ROUTE), ("__BAK__", bak),
        ("__TITLE__", _bat_text(APP_TITLE)), ("__FILE__", _bat_text(filename)),
    ):
        script = script.replace(mark, text)
    return script


def render(fmt: str, filename: str) -> str:
    """The script that adds the hook, in one of ``FORMATS``."""
    script = _fill(_BAT if fmt == "bat" else _SH, fmt, filename)
    # cmd.exe misreads LF-only files.
    return script.replace("\n", "\r\n") if fmt == "bat" else script


def into_installer(template: str) -> str:
    """The site's Windows installer (``setup/install-claude-code.bat``) with
    the step that adds the hook in place of its ``INSTALLER_MARK`` line. A
    template without that line, one made before there was a review, is
    returned as it is. The caller asks whether the review is on."""
    return template.replace(INSTALLER_MARK, _fill(_INSTALLER_STEP, "bat", bak=".hook.bak").rstrip("\n"), 1)
