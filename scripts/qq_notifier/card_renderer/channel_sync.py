"""Sync GitHub webhook events to a Tencent QQ Channel via tencent-channel-cli with SQLite threading."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from render_github_card import render_github_card_png

GUILD_ID = os.environ.get("CHANNEL_GUILD_ID", "").strip()
BOARD_MAP = {
    "issue": os.environ.get("CHANNEL_BOARD_ISSUE", "").strip(),
    "pr": os.environ.get("CHANNEL_BOARD_PR", "").strip(),
    "build": os.environ.get("CHANNEL_BOARD_BUILD", "").strip(),
    "discuss": os.environ.get("CHANNEL_BOARD_DISCUSS", "").strip(),
    "default": os.environ.get("CHANNEL_BOARD_DEFAULT", "").strip(),
}
DEFAULT_SHARE_URL = os.environ.get("CHANNEL_SHARE_URL", "").strip()
DB_PATH = Path(os.environ.get("CHANNEL_STATE_DB", "/opt/qq-card-renderer/channel_threads.db"))
CLI_BIN = os.environ.get("CHANNEL_CLI_BIN", "").strip() or (shutil.which("tencent-channel-cli") or "tencent-channel-cli")

_SYNC_LOCK = threading.Lock()
_RETRY_SEMAPHORE = threading.BoundedSemaphore(8)


def _init_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            thread_key TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            feed_id TEXT NOT NULL,
            feed_create_time TEXT NOT NULL,
            share_url TEXT,
            title TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS deliveries (
            delivery_id TEXT PRIMARY KEY,
            result_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def _resolve_channel_id(board: str) -> str:
    return BOARD_MAP.get(board) or BOARD_MAP.get("default") or next((v for v in BOARD_MAP.values() if v), "")


def _parse_cli_json(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    # CLI may print progress lines before JSON; parse the last JSON object block.
    idx = text.find("{")
    while idx != -1:
        try:
            obj = json.loads(text[idx:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = text.find("{", idx + 1)
    return {}


def _run_cli(args: list[str], stdin_payload: dict[str, Any] | None = None, timeout: int = 25) -> tuple[bool, dict[str, Any], str]:
    cmd = [CLI_BIN, *args]
    if "--json" not in cmd:
        cmd.append("--json")
    stdin_bytes = json.dumps(stdin_payload, ensure_ascii=False).encode("utf-8") if stdin_payload is not None else None
    clean_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=clean_env,
        )
    except Exception as exc:
        return False, {}, f"cli_exec_error: {exc}"

    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    parsed = _parse_cli_json(out)
    ok = proc.returncode == 0 and bool(parsed.get("success", proc.returncode == 0))
    if not ok:
        err_msg = str(parsed.get("error") or parsed.get("message") or err or out).strip()[:280]
        return False, parsed, err_msg
    return True, parsed, ""


def _is_rate_limited(parsed: dict[str, Any], err_msg: str) -> bool:
    code = str(parsed.get("retCode") or parsed.get("code") or "")
    return code == "153" or "153" in err_msg or "频率上限" in err_msg


def _extract_feed_result(parsed: dict[str, Any]) -> tuple[str, str, str]:
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    feed_id = str(data.get("feed_id") or data.get("feedId") or data.get("id") or "").strip()
    create_time = str(
        data.get("create_time_raw")
        or data.get("create_time")
        or data.get("createTime")
        or int(time.time())
    ).strip()
    # If create_time is formatted datetime rather than unix seconds, fall back to current unix seconds.
    if not create_time.isdigit():
        create_time = str(int(time.time()))
    share_url = str(data.get("share_url") or data.get("shareUrl") or "").strip()
    return feed_id, create_time, share_url


def _publish_post(
    guild_id: str,
    channel_id: str,
    title: str,
    markdown_content: str,
    image_path: str | None = None,
) -> tuple[bool, dict[str, Any], str]:
    clean_title = (title or "GitHub 动态").replace("\n", " ").strip()[:80]
    body = (markdown_content or "").strip()
    if image_path and "[(0,0)](@img)" not in body:
        body = f"[(0,0)](@img)\n\n{body}" if body else "[(0,0)](@img)"
    payload: dict[str, Any] = {
        "guild_id": guild_id,
        "channel_id": channel_id,
        "title": clean_title,
        "markdown_content": body[:9500],
    }
    if image_path:
        payload["file_paths"] = [{"file_path": image_path}]
    return _run_cli(["feed", "publish-feed"], stdin_payload=payload, timeout=25)


def _post_comment(
    guild_id: str,
    channel_id: str,
    feed_id: str,
    feed_create_time: str,
    content: str,
    image_path: str | None = None,
    link_url: str = "",
    link_label: str = "查看 GitHub 原文",
) -> tuple[bool, dict[str, Any], str]:
    text = (content or "").strip()[:950]
    if link_url and f"]({link_url})" not in text:
        suffix = f"\n[{link_label}]({link_url})"
        text = (text[: max(1, 950 - len(suffix))].rstrip() + suffix).strip()
    payload: dict[str, Any] = {
        "guild_id": guild_id,
        "channel_id": channel_id,
        "feed_id": feed_id,
        "feed_create_time": feed_create_time,
        "comment_type": 1,
        "content": text or "收到新动态",
    }
    if image_path:
        payload["image_path"] = image_path
    return _run_cli(["feed", "do-comment"], stdin_payload=payload, timeout=25)


def _write_temp_png(card_spec: dict[str, Any] | None) -> str | None:
    if not isinstance(card_spec, dict) or not card_spec:
        return None
    png_bytes = render_github_card_png(card_spec)
    fd, path = tempfile.mkstemp(prefix="qq-ch-", suffix=".png")
    try:
        os.write(fd, png_bytes)
    finally:
        os.close(fd)
    return path


def _execute_sync(req: dict[str, Any], allow_retry_queue: bool = True) -> dict[str, Any]:
    if not GUILD_ID:
        return {"ok": False, "error": "channel_not_configured", "shareUrl": DEFAULT_SHARE_URL}

    delivery_id = str(req.get("deliveryId") or "").strip()
    sync = req.get("sync") if isinstance(req.get("sync"), dict) else {}
    card_spec = req.get("cardSpec") if isinstance(req.get("cardSpec"), dict) else None

    mode = str(sync.get("mode") or "post").strip()
    board = str(sync.get("board") or "default").strip()
    thread_key = str(sync.get("threadKey") or "").strip()
    channel_id = _resolve_channel_id(board)
    if not channel_id:
        return {"ok": False, "error": "board_not_configured", "shareUrl": DEFAULT_SHARE_URL}

    with _SYNC_LOCK:
        conn = _init_db()
        try:
            now = int(time.time())
            if delivery_id:
                row = conn.execute("SELECT result_json FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
                if row:
                    try:
                        return json.loads(row["result_json"])
                    except Exception:
                        pass

            # Periodically prune deliveries older than 14 days.
            conn.execute("DELETE FROM deliveries WHERE created_at < ?", (now - 14 * 86400,))

            tmp_img = None
            try:
                tmp_img = _write_temp_png(card_spec)
            except Exception as exc:
                sys.stderr.write(f"[qq-channel-sync] card_render_warn: {exc}\n")
                sys.stderr.flush()

            try:
                existing = (
                    conn.execute("SELECT * FROM threads WHERE thread_key=?", (thread_key,)).fetchone()
                    if thread_key
                    else None
                )

                # If a comment/status update arrives for an Issue/PR created before sync existed, create an anchor post first.
                if mode == "comment" and thread_key and existing is None:
                    parent = sync.get("parentPost") if isinstance(sync.get("parentPost"), dict) else {}
                    p_title = str(parent.get("title") or sync.get("title") or "GitHub 讨论").strip()
                    p_md = str(parent.get("markdown") or sync.get("commentText") or "历史讨论同步归档。").strip()
                    ok_p, parsed_p, err_p = _publish_post(GUILD_ID, channel_id, p_title, p_md, image_path=None)
                    if not ok_p:
                        if allow_retry_queue and _is_rate_limited(parsed_p, err_p):
                            _schedule_delayed_retry(req)
                            return {"ok": True, "queued": True, "shareUrl": DEFAULT_SHARE_URL}
                        return {"ok": False, "error": f"anchor_post_failed: {err_p}", "shareUrl": DEFAULT_SHARE_URL}
                    fid, fct, surl = _extract_feed_result(parsed_p)
                    if fid:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO threads
                            (thread_key, guild_id, channel_id, feed_id, feed_create_time, share_url, title, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (thread_key, GUILD_ID, channel_id, fid, fct, surl, p_title, now, now),
                        )
                        conn.commit()
                        existing = conn.execute("SELECT * FROM threads WHERE thread_key=?", (thread_key,)).fetchone()

                if mode == "comment" or (mode == "post" and existing is not None):
                    if existing is not None:
                        comment_text = str(sync.get("commentText") or sync.get("title") or "收到新更新").strip()
                        link_url = str(sync.get("url") or "").strip()
                        link_label = str(sync.get("linkLabel") or "在 GitHub 查看").strip()
                        ok_c, parsed_c, err_c = _post_comment(
                            existing["guild_id"],
                            existing["channel_id"],
                            existing["feed_id"],
                            existing["feed_create_time"],
                            comment_text,
                            image_path=tmp_img,
                            link_url=link_url,
                            link_label=link_label,
                        )
                        if not ok_c:
                            if allow_retry_queue and _is_rate_limited(parsed_c, err_c):
                                _schedule_delayed_retry(req)
                                return {"ok": True, "queued": True, "shareUrl": existing["share_url"] or DEFAULT_SHARE_URL}
                            return {"ok": False, "error": f"comment_failed: {err_c}", "shareUrl": existing["share_url"] or DEFAULT_SHARE_URL}
                        conn.execute("UPDATE threads SET updated_at=? WHERE thread_key=?", (now, thread_key))
                        result = {
                            "ok": True,
                            "action": "commented",
                            "feedId": existing["feed_id"],
                            "shareUrl": existing["share_url"] or DEFAULT_SHARE_URL,
                        }
                    else:
                        # No threadKey available: fall back to a standalone post.
                        title = str(sync.get("title") or "GitHub 评论").strip()
                        md = str(sync.get("markdown") or sync.get("commentText") or "").strip()
                        ok_s, parsed_s, err_s = _publish_post(GUILD_ID, channel_id, title, md, image_path=tmp_img)
                        if not ok_s:
                            if allow_retry_queue and _is_rate_limited(parsed_s, err_s):
                                _schedule_delayed_retry(req)
                                return {"ok": True, "queued": True, "shareUrl": DEFAULT_SHARE_URL}
                            return {"ok": False, "error": f"post_failed: {err_s}", "shareUrl": DEFAULT_SHARE_URL}
                        fid, _, surl = _extract_feed_result(parsed_s)
                        result = {"ok": True, "action": "posted", "feedId": fid, "shareUrl": surl or DEFAULT_SHARE_URL}
                else:
                    title = str(sync.get("title") or "GitHub 动态").strip()
                    md = str(sync.get("markdown") or "").strip()
                    ok_p, parsed_p, err_p = _publish_post(GUILD_ID, channel_id, title, md, image_path=tmp_img)
                    if not ok_p:
                        if allow_retry_queue and _is_rate_limited(parsed_p, err_p):
                            _schedule_delayed_retry(req)
                            return {"ok": True, "queued": True, "shareUrl": DEFAULT_SHARE_URL}
                        return {"ok": False, "error": f"post_failed: {err_p}", "shareUrl": DEFAULT_SHARE_URL}
                    fid, fct, surl = _extract_feed_result(parsed_p)
                    if thread_key and fid:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO threads
                            (thread_key, guild_id, channel_id, feed_id, feed_create_time, share_url, title, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (thread_key, GUILD_ID, channel_id, fid, fct, surl, title, now, now),
                        )
                    result = {
                        "ok": True,
                        "action": "posted",
                        "feedId": fid,
                        "shareUrl": surl or DEFAULT_SHARE_URL,
                    }

                if delivery_id:
                    conn.execute(
                        "INSERT OR REPLACE INTO deliveries(delivery_id, result_json, created_at) VALUES(?, ?, ?)",
                        (delivery_id, json.dumps(result, ensure_ascii=False), now),
                    )
                conn.commit()
                return result
            finally:
                if tmp_img and os.path.exists(tmp_img):
                    try:
                        os.remove(tmp_img)
                    except OSError:
                        pass
        finally:
            conn.close()


def _schedule_delayed_retry(req: dict[str, Any]) -> None:
    if not _RETRY_SEMAPHORE.acquire(blocking=False):
        sys.stderr.write("[qq-channel-sync] delayed_retry_dropped: retry queue full (max 8)\n")
        sys.stderr.flush()
        return

    def _worker() -> None:
        try:
            time.sleep(72)
            res = _execute_sync(req, allow_retry_queue=False)
            sys.stdout.write(f"[qq-channel-sync] delayed_retry result={json.dumps(res, ensure_ascii=False)}\n")
            sys.stdout.flush()
        finally:
            _RETRY_SEMAPHORE.release()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def handle_channel_sync(req: dict[str, Any]) -> dict[str, Any]:
    return _execute_sync(req, allow_retry_queue=True)
