import errno
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from qt.core import QTimer
from calibre.constants import config_dir
from calibre.gui2.actions import InterfaceAction
from calibre_plugins.calibre_discord_rpc.ipc import DiscordIPC

CLIENT_ID = "1163996659886346270"
FILEPOS_RE = re.compile(r"filepos(\d+)", re.IGNORECASE)


def _log(msg):
    print(f"[Calibre Discord RPC] {msg}", file=sys.stderr, flush=True)


def _parse_timestamp(ts):
    if not isinstance(ts, str) or not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _extract_mobi_filepos(obj, depth=0):
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, dict):
        pos = obj.get("pos")
        if isinstance(pos, str):
            m = FILEPOS_RE.search(pos)
            if m:
                return m.group(1)
        for val in obj.values():
            if isinstance(val, (dict, list)):
                found = _extract_mobi_filepos(val, depth + 1)
                if found:
                    return found
    elif isinstance(obj, list):
        last_reads = [
            item for item in obj
            if isinstance(item, dict) and item.get("type") == "last-read"
        ]
        last_reads.sort(key=lambda item: _parse_timestamp(item.get("timestamp")), reverse=True)
        for item in last_reads + obj:
            found = _extract_mobi_filepos(item, depth + 1)
            if found:
                return found
    return None


class DiscordRPCAction(InterfaceAction):
    name = "Discord RPC"
    action_spec = ("Discord RPC", None, "Toggle Discord Rich Presence", None)

    def genesis(self):
        self.ipc = None
        self.started_at = None
        self.manual_off = False
        self._last_payload = None
        self._connected_model = None
        self._next_connect_at = 0.0

        self.qaction.setCheckable(True)
        self.qaction.setChecked(True)
        self.qaction.triggered.connect(self.toggle_manual)

        self._poll_timer = QTimer(self.gui)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self.tick)
        self._poll_timer.start()

        QTimer.singleShot(500, self.tick)

    def _bind_selection_signal(self):
        view = getattr(self.gui, "library_view", None)
        if view is None:
            return
        model = view.selectionModel()
        if model is not None and model is not self._connected_model:
            if self._connected_model is not None:
                try:
                    self._connected_model.currentChanged.disconnect(self._on_selection_changed)
                except Exception:
                    pass
            model.currentChanged.connect(self._on_selection_changed)
            self._connected_model = model

    def _on_selection_changed(self, _current, _previous):
        if not self.manual_off:
            self.publish_selected_book(force=True)

    def toggle_manual(self):
        if not self.manual_off and self.ipc is not None:
            self.manual_off = True
            self.qaction.setChecked(False)
            self.disconnect_rpc()
            _log("disconnected manually")
        elif not self.manual_off:
            self.manual_off = True
            self.qaction.setChecked(False)
            _log("paused manually")
        else:
            self.manual_off = False
            self.qaction.setChecked(True)
            self._next_connect_at = 0.0
            self._last_payload = None
            _log("resumed manually")
            self.tick()

    def tick(self):
        self._bind_selection_signal()
        if self.manual_off:
            return
        now = time.monotonic()
        if self.ipc is None:
            if now < self._next_connect_at:
                return
            self._try_connect()
        if self.ipc is not None:
            self.publish_selected_book(force=False)

    def _try_connect(self):
        client = DiscordIPC(CLIENT_ID, timeout=5.0)
        try:
            resp = client.connect()
            if not isinstance(resp, dict) or resp.get("evt") != "READY":
                raise RuntimeError(f"Unexpected handshake: {resp}")
            self.ipc = client
            self.started_at = time.time()
            self._last_payload = None
            self._next_connect_at = 0.0
            _log("connected")
        except Exception as exc:
            client.close()
            self.ipc = None
            self._next_connect_at = time.monotonic() + 6.0
            _log(f"connect failed: {exc}")

    def _get_field(self, mi, attr):
        try:
            val = mi.get(attr)
        except Exception:
            return None
        if val is None:
            return None
        text = str(val).strip()
        return text or None

    def _mobi_filepos_for_book(self, book_id, mi):
        annots_dir = Path(config_dir) / "viewer" / "annots"
        if not annots_dir.is_dir():
            return None

        needles = {str(book_id)}
        uuid_val = getattr(mi, "uuid", None)
        if uuid_val:
            needles.add(str(uuid_val).lower())

        try:
            files = sorted(
                annots_dir.rglob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for path in files:
                raw = path.read_text(encoding="utf-8", errors="ignore")
                low = f"{path.parent.name}/{path.name}".lower() + " " + raw[:2048].lower()
                if any(n in low for n in needles):
                    pos = _extract_mobi_filepos(json.loads(raw))
                    if pos:
                        return pos
        except Exception:
            return None
        return None

    def _estimate_mobi_page(self, db, book_id, filepos_str, total_pages):
        try:
            pos = int(filepos_str)
            total = int(total_pages)
            if pos <= 0 or total <= 0:
                return None
            book_path = None
            for fmt in ("MOBI", "AZW3", "AZW"):
                try:
                    book_path = db.new_api.format_abspath(book_id, fmt)
                except Exception:
                    book_path = None
                if book_path:
                    break
            if not book_path:
                return None
            size = Path(book_path).stat().st_size
            if size <= 0:
                return None
            est = max(1, min(total, round((pos / size) * total)))
            return f"~p. {est} / {total}"
        except Exception:
            return None

    def _progress_for_book(self, db, book_id, mi):
        cur_page = self._get_field(mi, "#page")
        total_pages = self._get_field(mi, "#pages") or self._get_field(mi, "pages")
        pct = self._get_field(mi, "#progress") or self._get_field(mi, "#read_progress")

        if cur_page and total_pages:
            return f"p. {cur_page} / {total_pages}"
        if cur_page:
            return f"p. {cur_page}"
        if pct:
            return pct if pct.endswith("%") else f"{pct}%"

        filepos = self._mobi_filepos_for_book(book_id, mi)
        if filepos:
            est = self._estimate_mobi_page(db, book_id, filepos, total_pages)
            if est:
                return est
            return f"loc {filepos}"

        if total_pages:
            return f"{total_pages} pp."
        return None

    def _current_book_presence(self):
        view = getattr(self.gui, "library_view", None)
        db = getattr(self.gui, "current_db", None)
        if view is None or db is None:
            return "Browsing library", None

        sel = view.selectionModel()
        rows = sel.selectedRows() if sel is not None else []
        if not rows:
            return "Browsing library", None

        try:
            book_id = view.model().id(rows[0])
            mi = db.new_api.get_metadata(book_id)
            title = getattr(mi, "title", None) or "a book"
            authors = getattr(mi, "authors", None) or ()
            details = f"Reading {title}"

            parts = []
            if authors:
                parts.append(f"by {', '.join(authors)}")

            progress = self._progress_for_book(db, book_id, mi)
            if progress:
                parts.append(progress)

            state = " · ".join(parts) if parts else None
            return details, state
        except Exception as exc:
            _log(f"metadata fallback: {exc}")
            return "Browsing library", None

    def publish_selected_book(self, force=False):
        if self.ipc is None:
            return

        details, state = self._current_book_presence()
        payload_key = (details, state)
        if not force and payload_key == self._last_payload:
            return

        try:
            resp = self.ipc.set_activity(
                details=details,
                state=state,
                start_timestamp=self.started_at,
                assets=None,
            )
            if isinstance(resp, dict) and resp.get("code"):
                raise RuntimeError(f"SET_ACTIVITY error: {resp}")
            self._last_payload = payload_key
            _log(f"updated: {details!r} | {state!r}")
        except Exception as exc:
            err = getattr(exc, "errno", None)
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)) or err in (errno.EPIPE, errno.ECONNRESET):
                _log("ipc pipe closed; scheduling reconnect")
                self.disconnect_rpc(clear=False)
                self._next_connect_at = time.monotonic() + 2.0
                return
            _log(f"update failed: {exc}")
            self.disconnect_rpc(clear=False)
            self._next_connect_at = time.monotonic() + 6.0

    def disconnect_rpc(self, clear=True):
        try:
            if self.ipc is not None:
                if clear:
                    try:
                        self.ipc.clear_activity()
                    except Exception:
                        pass
                self.ipc.close()
        finally:
            self.ipc = None
            self.started_at = None
            self._last_payload = None

    def shutting_down(self):
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        self.disconnect_rpc(clear=True)