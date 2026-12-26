"""Read copy counts only inside the normal inventory's white stack badge."""
import re

import cv2
import numpy as np

from file_io import write_json


def stack_badge(frame, box):
    """Separate the broad count tab from artwork, the card rim and lock glyph.

    The tab touches the right edge above the coloured bottom rim. Its width
    grows with the number of digits; do not crop a fixed single-digit area.
    """
    x, y, w, h = box
    left, top = x + w - 51, y + h - 28
    crop = frame[top:y + h - 7, left:x + w - 3]
    low, high = crop.min(axis=2), crop.max(axis=2)
    light = ((low > 215) & (high.astype(np.int16) - low < 40)).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(light, connectivity=8)
    possible = False
    for label in range(1, count):
        bx, by, bw, bh, _ = (int(value) for value in stats[label])
        if bx + bw < crop.shape[1] - 2 or by + bh < crop.shape[0] - 3:
            continue
        if bw < 14 or bh < 9:
            continue
        possible = True
        mask = (labels[by:by + bh, bx:bx + bw] == label).astype(np.uint8)
        if bw < 24 or bh < 12:
            continue
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        hull = cv2.convexHull(np.vstack([contour.reshape(-1, 2) for contour in contours]))
        outline = np.zeros_like(mask)
        cv2.drawContours(outline, [hull], -1, 1, cv2.FILLED)
        # Validate the backing's silhouette, not its remaining white pixels:
        # multi-digit ink reduces the white area without changing the tab.
        # Digits such as 18 can also touch its bottom edge.
        if outline.mean() < .60 or outline[-3:].mean() < .75:
            continue
        # Preserve holes and open notches alike: either can be part of a digit.
        # Only the area outside the confirmed tab outline becomes white.
        patch = crop[by:by + bh, bx:bx + bw].copy()
        patch[outline == 0] = 255
        # Bright artwork can join the tab's component and widen its outline.
        # Trace all non-backing pixels: a dark fragment may reach the left/top
        # only through pale or coloured artwork, which a dark-only mask breaks.
        # Digits do not reach these sides or the right card border (they can
        # touch the bottom edge).
        low, high = patch.min(axis=2), patch.max(axis=2)
        backing = (low > 215) & (high.astype(np.int16) - low < 40)
        _, marks = cv2.connectedComponents((~backing).astype(np.uint8), connectivity=8)
        artwork = np.setdiff1d(np.concatenate((marks[0], marks[:, 0], marks[:, -1])), [0])
        patch[np.isin(marks, artwork)] = 255
        ink = (patch.max(axis=2) < 195) & (outline > 0)
        if np.count_nonzero(ink) < 8:
            continue
        # Include 1px adjacent antialiased stroke edges (such as the left serif
        # of a leading "1") when measuring horizontal ink span, without relaxing
        # the core dark-pixel threshold that rejects faint single-copy noise.
        edge_ink = (
            (cv2.dilate(ink.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0)
            & (patch.max(axis=2) < 225)
            & (outline > 0)
        )
        ink_x = np.where(edge_ink)[1]
        return {"state": "stack", "roi": [left + bx, top + by, bw, bh], "patch": patch,
                "ink_span": [left + bx + int(ink_x.min()), left + bx + int(ink_x.max()) + 1]}
    return {"state": "uncertain" if possible else "single", "roi": [left, top, crop.shape[1], crop.shape[0]]}


def read_count(owner, frame, box, locked, labels, generation, index, *, classification=None):
    """No digit OCR for single copies; ambiguous badges never default to one."""
    owner.check_generation(generation)
    stats = owner.report.setdefault("quantity_reads", {"single": 0, "page_ocr": 0, "local_ocr": 0, "cached": 0})
    # Locking splits one copy out of a stack; locked cards never stack.
    if locked:
        stats["single"] += 1
        return 1, {"source": "locked_single"}
    kind = (classification.get("badge_state") if isinstance(classification, dict)
            and classification.get("box") == list(box) else None)
    # A clicked button is stronger evidence of lock state. Discard the model
    # result if it disagrees with the caller's independently verified state.
    if kind == "locked":
        kind = None
    if kind == "single":
        stats["single"] += 1
        return 1, {"source": "badge_classifier_single", "roi": classification["roi"],
                   "model_version": classification["model_version"]}
    badge = stack_badge(frame, box)
    if kind == "stack" and badge["state"] != "stack":
        # Classification establishes that a count exists. Segmentation is an
        # OCR aid, not a second vote that can silently turn a stack into one.
        x, y, w, h = badge["roi"]
        badge = {"state": "stack", "roi": [x, y, w, h],
                 "patch": frame[y:y + h, x:x + w].copy()}
    if badge["state"] == "single":
        stats["single"] += 1
        return 1, {"source": "no_stack_badge", "roi": badge["roi"]}
    x, y, w, h = badge["roi"]
    reads = []
    values = []
    page_reads = []
    limit = owner.snapshot["scan"].get("reported_capacity") or 10000
    if badge["state"] == "stack":
        # An exact masked-pixel match reuses only a number already recognized
        # during this run. No approximate digit matching or saved counts.
        cache_key = (badge["patch"].shape, badge["patch"].tobytes())
        cached = owner.stack_count_cache.get(cache_key)
        if cached is not None and cached[0] <= limit:
            stats["cached"] += 1
            cached_patch = cached[2] if len(cached) > 2 else None
            proof = {"source": "identical_stack_badge", "roi": badge["roi"], "reference": cached[1]}
            if cached_patch is not None:
                proof["patch"] = cached_patch
            return cached[0], proof

        def remember(value, evidence):
            if len(owner.stack_count_cache) >= 512:
                owner.stack_count_cache.pop(next(iter(owner.stack_count_cache)))
            patch_file = (
                owner.image(f"quantity_{index:05d}_{value}.png", badge["patch"])
                if getattr(owner, "save_all_card_diagnostics", False)
                else None
            )
            owner.stack_count_cache[cache_key] = (value, index, patch_file)
            if patch_file is not None:
                evidence["patch"] = patch_file
            return value, evidence

        ink_span = badge.get("ink_span")
        # Reuse an already detected number only after the stack shape is known.
        for item in labels:
            bx, by, bw, bh = list(item.box)
            text = getattr(item, "text", "").strip()
            if (x - 1 <= bx and bx + bw <= x + w + 1 and y - 2 <= by and by + bh <= y + h + 2
                    and float(getattr(item, "score", 0)) >= .95 and re.fullmatch(r"[1-9][0-9]{0,3}", text)):
                page_reads.append({"text": text, "score": float(item.score), "box": [bx, by, bw, bh]})
                # Full-page text detection can box only the wider trailing digit
                # and leave a thin leading "1" outside or clipped on its border
                # while DBNet's unclip margin still reaches ink_span[0]. Single
                # digits in this badge font span 6-8px, whereas 2+ digits span
                # >=13px; require full span coverage with left margin and reject
                # single-digit page boxes over multi-digit ink spans.
                span_width = (ink_span[1] - ink_span[0]) if ink_span is not None else 0
                if ink_span is None or (
                    bx < ink_span[0]
                    and bx + bw >= ink_span[1]
                    and not (len(text) == 1 and span_width >= 12)
                ):
                    values.append(int(text))
        page_values = set(values)
        local_values = []
        candidates = set(page_values)
        gray = cv2.cvtColor(badge["patch"], cv2.COLOR_BGR2GRAY)
        # The count already contrasts with its white backing. Preserve the
        # antialiasing; stretching its histogram amplifies faint artwork too.
        for scale in (4, 6, 3, 8):
            # Recognition-only OCR on a compact padded crop avoids allocating
            # and marshalling a full 1280x720 white canvas per scale attempt.
            patch = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            patch = cv2.copyMakeBorder(patch, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
            ph, pw = patch.shape
            image = cv2.cvtColor(patch, cv2.COLOR_GRAY2BGR)
            owner.check_generation(generation)
            result = owner.rt.recognize("MaaNikki_Daily_OCR", {
                "roi": [0, 0, pw, ph], "only_rec": True,
                "expected": [r"^[1-9][0-9]{0,3}$"], "threshold": .90}, image=image)
            owner.check_generation(generation)
            stats["local_ocr"] += 1
            item = getattr(result, "best_result", None) if result and result.hit else None
            text = getattr(item, "text", "").strip()
            score = float(getattr(item, "score", 0))
            reads.append({"text": text, "score": score, "scale": scale})
            if score >= .90 and re.fullmatch(r"[1-9][0-9]{0,3}", text):
                value = int(text)
                local_values.append(value)
                candidates.add(value)
                # Page detection can drop a leading digit. Require agreement,
                # never prefer the larger/longer count merely for its suffix.
                if (2 <= value <= limit and len(candidates) == 1
                        and local_values.count(value) + int(value in page_values) >= 2):
                    stats["page_ocr"] += int(value in page_values)
                    return remember(value, {"source": "stack_confirmed_ocr", "roi": badge["roi"],
                                             "page_values": values, "page_reads": page_reads, "reads": reads})
    diagnostic = {"box": list(box), "badge": badge["state"], "roi": badge["roi"],
                  "page_values": values, "page_reads": page_reads, "reads": reads}
    if badge["state"] == "stack":
        diagnostic["patch"] = owner.image(f"quantity_{index:05d}_patch.png", badge["patch"])
    owner.report["quantity_failure"] = diagnostic
    x, y, w, h = box
    owner.image(f"quantity_{index:05d}_unknown.png", frame[y:y + h, x:x + w])
    write_json(owner.folder / f"quantity_{index:05d}_unknown.json", diagnostic, durable=False)
    raise RuntimeError("堆叠标记或数量未能确认，已保存格子截图，未将其按一件计入库存")
