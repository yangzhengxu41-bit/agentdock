"""Public macOS CoreGraphics display-origin arrangement helper.

Places PGO virtual displays strictly to the right of the primary physical display
at y = main.y (typically y = 0), eliminating negative-X / negative-Y bounding-box
offsets that break macOS Screen Sharing (RFB) and multi-display pointer mapping.

Uses ONLY Apple's public CoreGraphics SDK API (`CGMainDisplayID`, `CGDisplayBounds`,
`CGBeginDisplayConfiguration`, `CGConfigureDisplayOrigin`, `CGCompleteDisplayConfiguration`
with `kCGConfigureForSession`). Does not touch resolutions, refresh rates, or private APIs.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Sequence

logger = logging.getLogger(__name__)

_K_CG_CONFIGURE_FOR_SESSION = 0


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


def _load_cg() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.argtypes = []
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGGetOnlineDisplayList.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGDisplayBounds.restype = _CGRect
        cg.CGBeginDisplayConfiguration.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        cg.CGBeginDisplayConfiguration.restype = ctypes.c_int32
        cg.CGConfigureDisplayOrigin.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        cg.CGConfigureDisplayOrigin.restype = ctypes.c_int32
        cg.CGCompleteDisplayConfiguration.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGCompleteDisplayConfiguration.restype = ctypes.c_int32
        cg.CGCancelDisplayConfiguration.argtypes = [ctypes.c_void_p]
        cg.CGCancelDisplayConfiguration.restype = ctypes.c_int32
        return cg
    except Exception as exc:
        logger.debug("CoreGraphics load failed: %s", exc)
        return None


def arrange_displays_right_of_main(ordered_display_ids: Sequence[int]) -> bool:
    """Arrange the given virtual displays horizontally to the right of main at y = main.y.

    Returns True if a display-origin reconfiguration was applied, False if already aligned
    or skipped (non-macOS / offline display IDs in unit tests).
    """
    if not ordered_display_ids:
        return False
    cg = _load_cg()
    if cg is None:
        return False

    main_id = int(cg.CGMainDisplayID())
    main_rect = cg.CGDisplayBounds(main_id)
    if main_rect.size.width <= 0 or main_rect.size.height <= 0:
        return False

    target_set = {int(d) for d in ordered_display_ids}
    cursor_x = int(round(main_rect.origin.x + main_rect.size.width))
    target_y = int(round(main_rect.origin.y))

    # Avoid overlapping any OTHER online displays (e.g. second physical monitor or another PGO instance)
    online_ids = (ctypes.c_uint32 * 32)()
    online_cnt = ctypes.c_uint32(0)
    if int(cg.CGGetOnlineDisplayList(32, online_ids, ctypes.byref(online_cnt))) == 0:
        for i in range(online_cnt.value):
            oid = int(online_ids[i])
            if oid == main_id or oid in target_set:
                continue
            orct = cg.CGDisplayBounds(oid)
            if orct.size.width > 0 and int(round(orct.origin.y)) == target_y:
                right_edge = int(round(orct.origin.x + orct.size.width))
                if right_edge > cursor_x:
                    cursor_x = right_edge

    planned: list[tuple[int, int, int]] = []
    needs_move = False
    for raw_did in ordered_display_ids:
        did = int(raw_did)
        if did == main_id:
            continue
        r = cg.CGDisplayBounds(did)
        w = int(round(r.size.width))
        h = int(round(r.size.height))
        if w <= 0 or h <= 0:
            logger.warning("Display %d not online yet (bounds=%dx%d); skipping", did, w, h)
            continue
        cur_x = int(round(r.origin.x))
        cur_y = int(round(r.origin.y))
        if cur_x != cursor_x or cur_y != target_y:
            needs_move = True
        planned.append((did, cursor_x, target_y))
        cursor_x += w

    if not planned or not needs_move:
        return False

    cfg = ctypes.c_void_p()
    err = int(cg.CGBeginDisplayConfiguration(ctypes.byref(cfg)))
    if err != 0:
        logger.warning("CGBeginDisplayConfiguration failed with error %d", err)
        return False

    try:
        for did, tx, ty in planned:
            e2 = int(cg.CGConfigureDisplayOrigin(cfg, did, tx, ty))
            if e2 != 0:
                logger.warning("CGConfigureDisplayOrigin(did=%d, %d, %d) failed: %d", did, tx, ty, e2)
                cg.CGCancelDisplayConfiguration(cfg)
                return False
        e3 = int(cg.CGCompleteDisplayConfiguration(cfg, _K_CG_CONFIGURE_FOR_SESSION))
        if e3 != 0:
            logger.warning("CGCompleteDisplayConfiguration failed: %d", e3)
            return False
        logger.info(
            "Aligned %d PGO virtual display(s) right of main (y=%d): %s",
            len(planned),
            target_y,
            [(d, x, y) for d, x, y in planned],
        )
        return True
    except Exception as exc:
        logger.warning("Display alignment exception: %s", exc)
        try:
            cg.CGCancelDisplayConfiguration(cfg)
        except Exception:
            pass
        return False


if __name__ == "__main__":
    # Fresh-process entrypoint avoids macOS per-process CoreGraphics RunLoop cache lag
    # when virtual displays are created dynamically in a headless asyncio process.
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )
    ids = [int(a) for a in sys.argv[1:] if a.isdigit()]
    moved = arrange_displays_right_of_main(ids)
    print("MOVED" if moved else "UNCHANGED")

