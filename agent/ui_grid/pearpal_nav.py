"""Shared Pear-Pal (美鸭梨) menu paging and entrance opening helpers."""
from __future__ import annotations

from typing import Sequence

PEAR_PAL_PREV_PAGE = [55, 345]
PEAR_PAL_NEXT_PAGE = [711, 345]
PEAR_PAL_PAGE_SEQUENCE = (
    PEAR_PAL_PREV_PAGE,
    PEAR_PAL_PREV_PAGE,
    PEAR_PAL_NEXT_PAGE,
    PEAR_PAL_NEXT_PAGE,
)


def page_pear_pal_menu(
    rt,
    entrance_node: str,
    *,
    ready_node: str | None = None,
    arrows: Sequence[Sequence[int]] = PEAR_PAL_PAGE_SEQUENCE,
    pause_seconds: float = 0.45,
    frame=None,
) -> tuple[bool, bool]:
    """Page through Pear-Pal menu looking for ``entrance_node``.

    Returns ``(found_entrance, left_menu_to_ready)``:
    - ``(True, False)``: ``entrance_node`` is visible on the current menu page.
    - ``(False, True)``: menu closed and ``ready_node`` is already visible.
    - ``(False, False)``: entrance not found, stopped, or menu lost unexpectedly.
    """
    current = frame if frame is not None else rt.capture()
    for arrow in arrows:
        if rt.hit(entrance_node, image=current):
            return True, False
        if not rt.action("Click", target=list(arrow)) or not rt.pause(pause_seconds):
            return False, False
        current = rt.capture()
        if not rt.hit("MaaNikki_MenuReady", image=current):
            already_ready = bool(ready_node and rt.hit(ready_node, image=current))
            return False, already_ready
    return bool(rt.hit(entrance_node, image=current)), False


def open_pear_pal_entry(
    rt,
    entrance_node: str,
    ready_node: str,
    *,
    ensure_menu: bool = True,
    use_find_menu_entry: bool = True,
    pause_seconds: float = 0.45,
    arrows: Sequence[Sequence[int]] = PEAR_PAL_PAGE_SEQUENCE,
) -> bool:
    """Open a target page from Pear-Pal, paging across menu sheets if needed."""
    frame = rt.capture()
    if rt.hit(ready_node, image=frame):
        return True
    if use_find_menu_entry and rt.ui.find_menu_entry(node=entrance_node, scroll=True):
        return True
    if ensure_menu:
        if not rt.ui.menu():
            return False
        frame = rt.capture()
    elif not rt.hit("MaaNikki_MenuReady", image=frame):
        return False

    found, already_ready = page_pear_pal_menu(
        rt,
        entrance_node,
        ready_node=ready_node,
        arrows=arrows,
        pause_seconds=pause_seconds,
        frame=frame,
    )
    if already_ready:
        return True
    if not found:
        return False
    return bool(
        rt.ui.enter_page(
            lambda: rt.click_template(entrance_node, verify=False),
            ready_node,
            source="MaaNikki_MenuReady",
        )
    )
