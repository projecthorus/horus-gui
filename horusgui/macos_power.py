"""Hold a macOS idle-system-sleep assertion while the decoder is running."""

import ctypes
import logging
import sys


class MacIdleSleepAssertion:
    def __init__(self):
        self._assertion_id = None
        self._iokit = None

    def acquire(self):
        if sys.platform != "darwin" or self._assertion_id is not None:
            return

        try:
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None
            iokit.IOPMAssertionCreateWithName.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)
            ]
            iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int32
            iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
            iokit.IOPMAssertionRelease.restype = ctypes.c_int32
        except (AttributeError, OSError) as exc:
            logging.warning(f"Could not load macOS power management: {exc}")
            return

        utf8 = 0x08000100  # kCFStringEncodingUTF8
        level_on = 255  # kIOPMAssertionLevelOn
        kind = cf.CFStringCreateWithCString(None, b"PreventUserIdleSystemSleep", utf8)
        reason = cf.CFStringCreateWithCString(None, b"Horus GUI is decoding telemetry", utf8)
        try:
            if not kind or not reason:
                logging.warning("Could not allocate the macOS idle sleep assertion strings.")
                return
            assertion_id = ctypes.c_uint32()
            status = iokit.IOPMAssertionCreateWithName(kind, level_on, reason, ctypes.byref(assertion_id))
            if status:
                logging.warning(f"Could not prevent macOS idle sleep (IOKit error {status}).")
                return
            self._assertion_id = assertion_id.value
            self._iokit = iokit
        finally:
            if reason:
                cf.CFRelease(reason)
            if kind:
                cf.CFRelease(kind)

    def release(self):
        if self._assertion_id is None:
            return
        status = self._iokit.IOPMAssertionRelease(self._assertion_id)
        if status:
            logging.warning(f"Could not release the macOS idle sleep assertion (IOKit error {status}).")
            return
        self._assertion_id = None
        self._iokit = None
