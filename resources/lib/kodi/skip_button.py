"""The on-screen "Skip intro" button.

A small dialog shown over the video without blocking the service loop. OK skips;
any other key dismisses it, so it never holds on to the remote.
"""
from __future__ import annotations
import os
import time

import xbmcgui

XML = "torus-skip.xml"
BUTTON_ID = 100
# .../resources/lib/kodi/skip_button.py -> the addon folder (holds resources/skins)
ADDON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[os.pardir] * 3))

ACTION_SELECT, ACTION_MOUSE_CLICK = 7, 100
# Sent without a key press; must not count as dismissing.
PASSIVE_ACTIONS = {0, 107}  # none, mouse move


class SkipButton(xbmcgui.WindowXMLDialog):
    segment = None
    on_skip = None
    until = 0.0
    dismissed = False

    @classmethod
    def open(cls, segment, label, on_skip, seconds) -> "SkipButton":
        window = cls(XML, ADDON_DIR, "Default", "1080i")
        window.segment, window.on_skip = segment, on_skip
        window.until = time.monotonic() + seconds
        window.setProperty("label", label)
        window.show()
        return window

    def onInit(self):
        self.setFocusId(BUTTON_ID)

    def onClick(self, control_id):
        if control_id == BUTTON_ID and not self.dismissed:
            self.dismissed = True
            self.on_skip(self.segment)

    def onAction(self, action):
        if action.getId() in PASSIVE_ACTIONS | {ACTION_SELECT, ACTION_MOUSE_CLICK}:
            return  # OK / click arrive through onClick
        self.dismissed = True
        self.close()
