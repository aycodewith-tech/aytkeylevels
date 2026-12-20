"""Choose local storage, MT5 connection preference, and native WebView by OS."""
import os
from pathlib import Path
import platform
import subprocess
import sys


def state_path():
    override = os.environ.get('AYTRADES_KEYLEVELS_STATE')
    if override:
        return Path(override).expanduser()
    if sys.platform == 'win32':
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        return base / 'AYTRADES KEYLEVELS' / 'state.json'
    return Path.home() / '.aytrades-keylevels' / 'state.json'


def device_info():
    arch = platform.machine() or 'Unknown architecture'
    model = ''
    if sys.platform == 'darwin':
        name = 'macOS'
        version = platform.mac_ver()[0]
        try:
            model = subprocess.check_output(['/usr/sbin/sysctl','-n','hw.model'], text=True, timeout=2).strip()
        except (OSError,subprocess.SubprocessError):
            pass
    elif sys.platform == 'win32':
        name = 'Windows'
        version = platform.release()
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\BIOS') as key:
                model = str(winreg.QueryValueEx(key, 'SystemProductName')[0]).strip()
        except (ImportError, OSError):
            pass
    else:
        name, version = platform.system(), platform.release()
    return {'os':name,'version':version,'architecture':arch,'model':model or 'Model unavailable'}


def connection_order(mode):
    if mode == 'auto':
        return ('local','mcp') if sys.platform == 'win32' else ('mcp',)
    return (mode,)


def webview_gui():
    return {'win32':'edgechromium','darwin':'cocoa'}.get(sys.platform)
