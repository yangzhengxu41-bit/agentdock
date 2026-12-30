"""Zero-dependency macOS native window & app visibility helpers for PGO.

Uses only Apple's public AppKit (`NSRunningApplication`), CoreFoundation
(`CFRunLoopRunInMode`), and CoreGraphics (`CGMainDisplayID` / `CGDisplayBounds`)
APIs via ARM64-safe `ctypes` function pointer casts. Requires NO Accessibility
or Automation TCC permissions and never activates or steals focus from Display 1.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


_OBJC_RUNTIME: dict[str, Any] | None = None
_OBJC_LOAD_FAILED = False


def _load_objc_runtime() -> dict[str, Any] | None:
    global _OBJC_RUNTIME, _OBJC_LOAD_FAILED
    if _OBJC_RUNTIME is not None:
        return _OBJC_RUNTIME
    if _OBJC_LOAD_FAILED or sys.platform != "darwin":
        return None
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        appkit = ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        appkit.NSApplicationLoad.argtypes = []
        appkit.NSApplicationLoad.restype = ctypes.c_bool
        appkit.NSApplicationLoad()

        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.objc_autoreleasePoolPush.argtypes = []
        objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        objc.objc_autoreleasePoolPop.restype = None

        k_default_mode = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")
        cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]
        cf.CFRunLoopRunInMode.restype = ctypes.c_int32

        msg_addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        msg_cls_pid = ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32
        )(msg_addr)
        msg_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(msg_addr)

        cls_running_app = objc.objc_getClass(b"NSRunningApplication")
        if not cls_running_app:
            _OBJC_LOAD_FAILED = True
            return None

        _OBJC_RUNTIME = {
            "objc": objc,
            "cf": cf,
            "k_default_mode": k_default_mode,
            "cls_running_app": cls_running_app,
            "sel_by_pid": objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"),
            "sel_hide": objc.sel_registerName(b"hide"),
            "sel_unhide": objc.sel_registerName(b"unhide"),
            "sel_is_hidden": objc.sel_registerName(b"isHidden"),
            "msg_cls_pid": msg_cls_pid,
            "msg_bool": msg_bool,
        }
        return _OBJC_RUNTIME
    except Exception as exc:
        logger.debug("macOS AppKit runtime load failed: %s", exc)
        _OBJC_LOAD_FAILED = True
        return None


def _pump_runloop(rt: dict[str, Any], seconds: float) -> None:
    try:
        rt["cf"].CFRunLoopRunInMode(rt["k_default_mode"], float(seconds), False)
    except Exception:
        pass


def is_app_hidden(pid: int) -> bool:
    """Return True if the macOS app for `pid` is currently hidden."""
    if pid <= 0:
        return False
    rt = _load_objc_runtime()
    if rt is None:
        return False
    pool = rt["objc"].objc_autoreleasePoolPush()
    try:
        _pump_runloop(rt, 0.01)
        app = rt["msg_cls_pid"](rt["cls_running_app"], rt["sel_by_pid"], int(pid))
        if not app:
            return False
        return bool(rt["msg_bool"](app, rt["sel_is_hidden"]))
    except Exception as exc:
        logger.debug("is_app_hidden(%s) failed: %s", pid, exc)
        return False
    finally:
        rt["objc"].objc_autoreleasePoolPop(pool)


def hide_app_pid(pid: int) -> bool:
    """Silently hide a macOS app via `NSRunningApplication.hide()` (zero focus steal).

    Note: In headless processes macOS may return `NO` from `-[NSRunningApplication hide]`
    even while dispatching the hide IPC successfully; we pump the CoreFoundation RunLoop
    briefly and verify actual `isHidden == True` state.
    """
    if pid <= 0:
        return False
    rt = _load_objc_runtime()
    if rt is None:
        return False
    pool = rt["objc"].objc_autoreleasePoolPush()
    try:
        _pump_runloop(rt, 0.01)
        app = rt["msg_cls_pid"](rt["cls_running_app"], rt["sel_by_pid"], int(pid))
        if not app:
            return False
        if bool(rt["msg_bool"](app, rt["sel_is_hidden"])):
            return True
        rt["msg_bool"](app, rt["sel_hide"])
        for _ in range(3):
            _pump_runloop(rt, 0.08)
            fresh = rt["msg_cls_pid"](rt["cls_running_app"], rt["sel_by_pid"], int(pid))
            if fresh and bool(rt["msg_bool"](fresh, rt["sel_is_hidden"])):
                return True
        return False
    except Exception as exc:
        logger.debug("hide_app_pid(%s) failed: %s", pid, exc)
        return False
    finally:
        rt["objc"].objc_autoreleasePoolPop(pool)


def unhide_app_pid(pid: int) -> bool:
    """Unhide a hidden macOS app via `NSRunningApplication.unhide()` WITHOUT activating it."""
    if pid <= 0:
        return False
    rt = _load_objc_runtime()
    if rt is None:
        return False
    pool = rt["objc"].objc_autoreleasePoolPush()
    try:
        _pump_runloop(rt, 0.01)
        app = rt["msg_cls_pid"](rt["cls_running_app"], rt["sel_by_pid"], int(pid))
        if not app:
            return False
        if not bool(rt["msg_bool"](app, rt["sel_is_hidden"])):
            return True
        rt["msg_bool"](app, rt["sel_unhide"])
        for _ in range(3):
            _pump_runloop(rt, 0.08)
            fresh = rt["msg_cls_pid"](rt["cls_running_app"], rt["sel_by_pid"], int(pid))
            if fresh and not bool(rt["msg_bool"](fresh, rt["sel_is_hidden"])):
                return True
        return False
    except Exception as exc:
        logger.debug("unhide_app_pid(%s) failed: %s", pid, exc)
        return False
    finally:
        rt["objc"].objc_autoreleasePoolPop(pool)


def get_main_display_bounds() -> tuple[float, float, float, float]:
    """Return `(x, y, width, height)` of the primary macOS display (fallback 1920x1080)."""
    if sys.platform != "darwin":
        return (0.0, 0.0, 1920.0, 1080.0)
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.argtypes = []
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect
        main_id = int(cg.CGMainDisplayID())
        rect = cg.CGDisplayBounds(main_id)
        if rect.size.width > 0 and rect.size.height > 0:
            return (
                float(rect.origin.x),
                float(rect.origin.y),
                float(rect.size.width),
                float(rect.size.height),
            )
    except Exception as exc:
        logger.debug("get_main_display_bounds failed: %s", exc)
    return (0.0, 0.0, 1920.0, 1080.0)
