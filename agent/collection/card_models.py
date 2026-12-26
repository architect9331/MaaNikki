"""Page-batched Eureka identity, colour, level and badge inference on CPU."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from time import perf_counter

import cv2
import numpy as np

_MODEL_CACHE_LOCK = Lock()
_MODEL_CACHE: dict[tuple, dict] = {}


def badge_roi(box):
    x, y, w, h = box
    return [x + round(w * 60 / 95), y + round(h * 63 / 101),
            round(w * 34 / 95), round(h * 33 / 101)]


def _model_file_signatures(directory: Path) -> tuple:
    sigs = []
    for kind in ("identity", "badge", "level"):
        for suffix in ("json", "onnx"):
            st = os.stat(directory / f"blessing_{kind}.{suffix}")
            sigs.append((kind, suffix, st.st_ino, st.st_mtime_ns, st.st_size))
    return tuple(sigs)


def _load_cached_bundle(directory: Path) -> dict:
    resolved = directory.resolve()
    cache_key = (str(resolved), _model_file_signatures(resolved))
    with _MODEL_CACHE_LOCK:
        bundle = _MODEL_CACHE.get(cache_key)
        if bundle is not None:
            return bundle
    metadata = {}
    nets = {}
    for kind in ("identity", "badge", "level"):
        metadata[kind] = json.loads((resolved / f"blessing_{kind}.json").read_text(encoding="utf-8"))
        if metadata[kind].get("schema_version") != 1:
            raise ValueError(f"祝福闪光{kind}模型元数据版本无效")
        net = cv2.dnn.readNetFromONNX(np.fromfile(resolved / f"blessing_{kind}.onnx", np.uint8))
        net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        nets[kind] = net
    identity = metadata["identity"]
    entries = identity["entries"]
    groups = [tuple(group) for group in identity["groups"]]
    lookup = {key: i for i, key in enumerate(groups)}
    class_groups = np.array([lookup[(r["name"], r["slot"])] for r in entries])
    original = {(r["name"], r["slot"]): r["color"] for r in identity["original_colours"]}
    actual = {(r["name"], r["slot"], r["color"], r["rarity"]) for r in entries}
    badge = metadata["badge"]
    if badge["classes"] != ["locked", "stack", "single"] or metadata["level"]["classes"] != list(range(11)):
        raise ValueError("祝福闪光等级或角标类别顺序无效")
    centres = np.asarray(badge["centres"], np.float32)
    radii = np.asarray(badge["radii"], np.float32)
    if (centres.shape != (3, 32) or radii.shape != (3,)
            or not np.isfinite(centres).all() or not np.isfinite(radii).all()
            or np.any(radii <= 0)):
        raise ValueError("祝福闪光角标特征范围无效")
    group_indices = [np.flatnonzero(class_groups == i) for i in range(len(groups))]
    eligible_by_slot = {}
    for i, (_, part) in enumerate(groups):
        eligible_by_slot.setdefault(part, []).append(i)
    eligible_by_slot = {part: np.array(idxs) for part, idxs in eligible_by_slot.items()}
    bundle = {
        "metadata": metadata,
        "nets": nets,
        "entries": entries,
        "groups": groups,
        "class_groups": class_groups,
        "original": original,
        "actual": actual,
        "centres": centres,
        "radii": radii,
        "group_indices": group_indices,
        "eligible_by_slot": eligible_by_slot,
        "lock": Lock(),
    }
    with _MODEL_CACHE_LOCK:
        # Evict stale versions for the same directory so memory stays bounded.
        stale = [key for key in _MODEL_CACHE if key[0] == str(resolved) and key != cache_key]
        for key in stale:
            _MODEL_CACHE.pop(key, None)
        _MODEL_CACHE[cache_key] = bundle
    return bundle


class CardModels:
    def __init__(self, directory, catalog):
        bundle = _load_cached_bundle(Path(directory))
        self.metadata = bundle["metadata"]
        self.nets = bundle["nets"]
        self.entries = bundle["entries"]
        self.groups = bundle["groups"]
        self.class_groups = bundle["class_groups"]
        self.original = bundle["original"]
        expected = {(r["name"], slot, color, r["rarity"]) for r in catalog["sets"]
                    for slot in ("头部", "手部", "脚部") for color in r["colors"]}
        actual = bundle["actual"]
        if expected != actual or len(actual) != len(self.entries) or set(self.groups) != set(self.original):
            raise ValueError("祝福闪光模型标签与当前图鉴不一致")
        self.maximum = {int(rarity): costs["max_level"] for rarity, costs in catalog["upgrade_costs"].items()}
        self.centres = bundle["centres"]
        self.radii = bundle["radii"]
        self._group_indices = bundle["group_indices"]
        self._eligible_by_slot = bundle["eligible_by_slot"]
        self._net_lock = bundle["lock"]
        self.last_timing = {}

    @staticmethod
    def cards(frame, boxes):
        cards = []
        for x, y, w, h in boxes:
            if (w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > frame.shape[1] or y + h > frame.shape[0]):
                raise ValueError("祝福闪光模型输入格子不完整")
            patch = frame[y:y + h, x:x + w]
            if patch.dtype != np.uint8 or patch.ndim != 3 or patch.shape[2] != 3:
                raise ValueError("祝福闪光模型需要完整彩色截图")
            cards.append(cv2.resize(patch, (95, 101), interpolation=cv2.INTER_AREA))
        return cards

    @staticmethod
    def blob(patches):
        return np.ascontiguousarray(np.stack(patches)[:, :, :, ::-1].transpose(0, 3, 1, 2), dtype=np.float32) / np.float32(255.0)

    def forward(self, kind, patches, outputs):
        blob = self.blob(patches)
        with self._net_lock:
            self.nets[kind].setInput(blob)
            values = self.nets[kind].forward(outputs)
        if any(not np.isfinite(value).all() or len(value) != len(patches) for value in values):
            raise ValueError(f"祝福闪光{kind}模型输出无效")
        return values

    def _badge_candidate(self, box, scores, vector):
        classes = self.metadata["badge"]["classes"]
        index = int(scores.argmax())
        radius = float(self.radii[index])
        distance = float(np.linalg.norm(vector - self.centres[index]))
        reason = None if distance <= radius else "outside_training_envelope"
        name = classes[index]
        return {"classifier": "cropped_rgb_cnn", "box": list(box), "roi": badge_roi(box),
                "model_version": self.metadata["badge"]["model_version"],
                "predicted": name, "badge_state": name if reason is None else None,
                "scores": {label: float(score) for label, score in zip(classes, scores)},
                "feature_distance": distance, "feature_radius": radius, "reason": reason}

    def badges(self, frame, boxes, *, cards=None):
        if not boxes:
            return []
        cards = self.cards(frame, boxes) if cards is None else cards
        count = len(boxes)
        # Stage 1: run shift=0 for all cards first. Standard 16:9 captures (1280x720)
        # always stop here; ultra-tall captures (1280x5120) only fall back to shifted
        # crops (2, 4) for the minority of cards whose shift=0 falls outside the
        # training envelope, avoiding ~65% redundant badge ONNX inference losslessly.
        primary_patches = [card[63:96, 60:94] for card in cards]
        logits, embeddings = self.forward("badge", primary_patches, ["logits", "embedding"])
        if logits.shape != (count, 3) or embeddings.shape != (count, 32):
            raise ValueError("祝福闪光角标输出尺寸无效")
        results = [self._badge_candidate(box, logits[i], embeddings[i])
                   for i, box in enumerate(boxes)]
        if frame.shape[0] <= 720:
            return results
        fallback_indices = [i for i, item in enumerate(results) if item["reason"] is not None]
        if not fallback_indices:
            return results
        fallback_shifts = (2, 4)
        fb_patches = [cards[i][63 + shift:96 + shift, 60:94]
                      for shift in fallback_shifts for i in fallback_indices]
        fb_logits, fb_embeddings = self.forward("badge", fb_patches, ["logits", "embedding"])
        fb_count = len(fallback_indices)
        if fb_logits.shape != (fb_count * len(fallback_shifts), 3) or fb_embeddings.shape != (fb_count * len(fallback_shifts), 32):
            raise ValueError("祝福闪光角标输出尺寸无效")
        for pos, item_index in enumerate(fallback_indices):
            box = boxes[item_index]
            primary = results[item_index]
            candidates = [
                self._badge_candidate(
                    box,
                    fb_logits[shift_index * fb_count + pos],
                    fb_embeddings[shift_index * fb_count + pos],
                )
                for shift_index in range(len(fallback_shifts))
            ]
            valid = [item for item in candidates if item["reason"] is None]
            if not valid:
                continue
            if len({item["badge_state"] for item in valid}) > 1:
                results[item_index] = {**primary, "badge_state": None, "reason": "shift_class_disagreement"}
                continue
            results[item_index] = min(
                valid,
                key=lambda item: item["feature_distance"] / max(item["feature_radius"], 1e-6),
            )
        return results

    def match_batch(self, frame, boxes, slot):
        if not boxes:
            self.last_timing = {"cards": 0, "seconds": 0.0}
            return []
        eligible = self._eligible_by_slot.get(slot)
        if eligible is None or not len(eligible):
            raise ValueError("祝福闪光模型缺少当前部位")
        started = perf_counter()
        cards = self.cards(frame, boxes)
        patches = [cv2.resize(card[14:80, 7:89], (96, 96), interpolation=cv2.INTER_AREA) for card in cards]
        identities, colours = self.forward("identity", patches, ["identity_logits", "colour_logits"])
        if identities.shape != (len(boxes), len(self.groups)) or colours.shape != (len(boxes), len(self.entries)):
            raise ValueError("祝福闪光种类或颜色输出尺寸无效")
        identity_time = perf_counter() - started
        chosen = []
        originals = []
        for i, (identity, colour) in enumerate(zip(identities, colours)):
            group = int(eligible[identity[eligible].argmax()])
            indices = self._group_indices[group]
            index = int(indices[colour[indices].argmax()])
            candidate = self.entries[index]
            chosen.append((group, index, candidate))
            if candidate["color"] == self.original[self.groups[group]]:
                originals.append(i)
        levels = {}
        level_started = perf_counter()
        if originals:
            # In the 1440x5760 ultra-tall borderless window (captured at 1280x5120),
            # the "等级." prefix renders 2 px narrower than in a 16:9 window, shifting
            # the trailing numeral 2 px left (from x=29..59 to x=27..57).
            level_x = 27 if frame.shape[0] > 720 else 29
            outputs, = self.forward("level", [cards[i][75:96, level_x:level_x + 30] for i in originals], ["level_logits"])
            if outputs.shape != (len(originals), 11):
                raise ValueError("祝福闪光等级输出尺寸无效")
            for i, output in zip(originals, outputs):
                # Three-star Eureka cap at five. Restrict by the catalogue;
                # recolours themselves already establish maximum level.
                levels[i] = int(output[:self.maximum[chosen[i][2]["rarity"]] + 1].argmax())
        level_time = perf_counter() - level_started
        badge_started = perf_counter()
        badges = self.badges(frame, boxes, cards=cards)
        model_versions = {key: value["model_version"] for key, value in self.metadata.items()}
        results = []
        for i, ((group, index, candidate), badge) in enumerate(zip(chosen, badges)):
            maximum = self.maximum[candidate["rarity"]]
            facts = {**candidate, "level": levels.get(i, maximum)}
            ranked = eligible[np.argsort(identities[i, eligible])[::-1]]
            indices = self._group_indices[group]
            colour_ranked = indices[np.argsort(colours[i, indices])[::-1]]
            evidence = {"source": "page_card_models", "level_source": "numeral_model" if i in levels else "recolour_maximum",
                        "identity_logit_gap": float(identities[i, ranked[0]] - identities[i, ranked[1]]) if len(ranked) > 1 else None,
                        "colour_logit_gap": float(colours[i, colour_ranked[0]] - colours[i, colour_ranked[1]]) if len(colour_ranked) > 1 else None,
                        "model_versions": model_versions}
            results.append({"accepted": True, "identity_accepted": True, "color_accepted": True,
                            "candidate": dict(candidate), "model_facts": facts, "model_evidence": evidence,
                            "badge_classification": badge, "template": str(index), "source_format": "model"})
        self.last_timing = {"cards": len(boxes), "level_cards": len(originals),
                            "identity_seconds": round(identity_time, 6), "level_seconds": round(level_time, 6),
                            "badge_seconds": round(perf_counter() - badge_started, 6),
                            "seconds": round(perf_counter() - started, 6)}
        return results
