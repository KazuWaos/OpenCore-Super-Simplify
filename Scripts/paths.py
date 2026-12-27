import os, sys

def get_app_dir():
    '''Directory for writable app data (Results, SysReport, downloads).
    When frozen by PyInstaller, this is the folder containing the executable.
    Otherwise it is the project root.
    '''
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def get_bundle_dir():
    '''Directory where bundled/read-only resources live.'''
    if getattr(sys, 'frozen', False):
        return getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def get_script_dir():
    '''Directory containing Scripts/ resources (may be bundled).'''
    if getattr(sys, 'frozen', False):
        return os.path.join(get_bundle_dir(), 'Scripts')
    return os.path.dirname(os.path.abspath(__file__))

def get_writable_scripts_dir():
    '''Writable location for downloaded tools (iasl, acpidump, Hardware-Sniffer).'''
    if getattr(sys, 'frozen', False):
        d = os.path.join(get_app_dir(), 'Scripts')
        os.makedirs(d, exist_ok=True)
        return d
    return os.path.dirname(os.path.abspath(__file__))
