"""Minimal utility compatibility for the bundled USBToolBox library.

The GUI drives discovery directly and never invokes the upstream terminal menus.
"""

class Utils:
    def __init__(self, name="USBToolBox"):
        self.name = name

    def head(self, *args, **kwargs):
        return None

    def custom_quit(self):
        return None

class TUIMenu:
    EXIT_MENU = "EXIT_MENU"

class TUIOnlyPrint:
    pass

def header(*args, **kwargs):
    return None

