import errno
import json
import os
import posixpath
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from qt.core import QTimer
from calibre.constants import config_dir
from calibre.gui2.actions import InterfaceAction
from calibre_plugins.calibre_discord_rpc.ipc import DiscordIPC

try:
    from calibre.ebooks.epub.cfi.parse import parser as _create_cfi_parser
except Exception:
    _create_cfi_parser = None

CLIENT_ID = "1163996659886346270"
CFI_CHAR_TAIL_RE = re.compile(r"/(\d+):\d+\)?$")
CFI_ANY_STEP_RE = re.compile(r"/(\d+)(?:\[[^\]]*\])?(?::(\d+))?")
CFI_BODY_RE = re.compile(r"epubcfi\((.+)\)", re.IGNORECASE)
VIEWER_ID_PATH_RE = re.compile(r"[/\\](\d+)[/\\][^/\\]+\.epub(?:\s|$)", re.IGNORECASE)
VIEWER_ANY_BOOK_PATH_RE = re.compile(r"[/\\](\d+)[/\\][^/\\]+\.(?:epub|mobi|azw3?|pdf)(?:\s|$)", re.IGNORECASE)
POS_CACHE_FILENAME = "calibre_discord_rpc_pos.json"
PAGEMAP_CACHE_FILENAME = "calibre_discord_rpc_pagemaps.json"
PAGEMAP_VERSION = 2
MIN_CFI_CALIB_SPAN = 50
SKIP_TEXT_TAGS = {"head", "script", "style"}
CFI_PARSER = None
if _create_cfi_parser is not None:
    try:
        CFI_PARSER = _create_cfi_parser()
    except Exception:
        CFI_PARSER = None


def _log(msg):
    print(f"[Calibre Discord RPC] {msg}", file=sys.stderr, flush=True)


def _parse_timestamp(ts):
    if isinstance(ts, (int, float)):
        return float(ts)
    if not isinstance(ts, str) or not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _local_tag(tag):
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _active_viewer_state():
    """Return (viewer_running, book_ids) for active Calibre E-book viewer processes."""
    ids = set()
    running = False
    try:
        out = subprocess.check_output(["ps", "-ax", "-o", "command="], text=True, timeout=1.5)
        for line in out.splitlines():
            is_viewer_main = (
                "ebook-viewer.app/Contents/MacOS/calibre-parallel" in line
                and "--pipe-worker" not in line
            )
            is_viewer_worker = "viewer_main" in line
            if not (is_viewer_main or is_viewer_worker):
                continue
            running = True
            matched = [int(m.group(1)) for m in VIEWER_ID_PATH_RE.finditer(line)]
            if not matched:
                matched = [int(m.group(1)) for m in VIEWER_ANY_BOOK_PATH_RE.finditer(line)]
            if matched:
                ids.update(matched)
                continue
            tokens = line.split()
            if tokens:
                last = tokens[-1].strip("'\"")
                prev = tokens[-2] if len(tokens) >= 2 else ""
                if last.isdigit() and not prev.startswith("-"):
                    ids.add(int(last))
    except Exception:
        pass
    return running, ids


def _parse_epub_cfi(pos):
    """Parse an EPUB CFI into (spine_step, doc_steps, text_offset).

    Handles both Calibre's viewer format `epubcfi(/{spine_step}/{doc_steps...})`
    and standard EPUB CFI indirection `epubcfi(/6/{spine_step}!/{doc_steps...})`.
    """
    if not isinstance(pos, str) or not pos:
        return None

    if CFI_PARSER is not None:
        try:
            parsed, _start, _end, _err = CFI_PARSER.parse_epubcfi(pos)
            if isinstance(parsed, dict):
                outer_steps = parsed.get("steps") or []
                redirect = parsed.get("redirect")
                if isinstance(redirect, dict) and redirect.get("steps"):
                    doc_raw = redirect.get("steps") or []
                    spine_step = outer_steps[-1]["num"] if outer_steps else None
                elif outer_steps:
                    spine_step = outer_steps[0]["num"]
                    doc_raw = outer_steps[1:]
                else:
                    return None
                doc_steps = [int(s["num"]) for s in doc_raw if isinstance(s, dict) and "num" in s]
                text_offset = None
                if doc_raw and isinstance(doc_raw[-1], dict):
                    raw_off = doc_raw[-1].get("text_offset")
                    if raw_off is not None:
                        text_offset = int(raw_off)
                if spine_step is not None:
                    return int(spine_step), doc_steps, text_offset
        except Exception:
            pass

    m = CFI_BODY_RE.search(pos)
    if not m:
        return None
    body = m.group(1).strip()
    if "!" in body:
        left, right = body.split("!", 1)
        left_steps = [(int(s), off) for s, off in CFI_ANY_STEP_RE.findall(left)]
        right_steps = [(int(s), off) for s, off in CFI_ANY_STEP_RE.findall(right)]
        if not left_steps:
            return None
        spine_step = left_steps[-1][0]
        doc_steps = [s for s, _ in right_steps]
        text_offset = int(right_steps[-1][1]) if right_steps and right_steps[-1][1] else None
        return spine_step, doc_steps, text_offset

    all_steps = [(int(s), off) for s, off in CFI_ANY_STEP_RE.findall(body)]
    if not all_steps:
        return None
    spine_step = all_steps[0][0]
    doc_steps = [s for s, _ in all_steps[1:]]
    text_offset = int(all_steps[-1][1]) if len(all_steps) > 1 and all_steps[-1][1] else None
    return spine_step, doc_steps, text_offset


def _spine_step_to_index(spine_step, spine_len):
    if spine_step is None or spine_len <= 0:
        return None
    if spine_step >= 2 and spine_step % 2 == 0:
        idx = (spine_step // 2) - 1
        if 0 <= idx < spine_len:
            return idx
    if 1 <= spine_step <= spine_len:
        return spine_step - 1
    return None


def _extract_signal_from_pos_str(pos):
    if not isinstance(pos, str) or not pos:
        return None
    parsed = _parse_epub_cfi(pos)
    if parsed is not None:
        spine_step, doc_steps, _text_offset = parsed
        if doc_steps:
            return ("cfi_step", doc_steps[-1])
        return ("cfi_step", spine_step)
    steps = [int(m.group(1)) for m in CFI_ANY_STEP_RE.finditer(pos)]
    if not steps:
        return None
    if len(steps) >= 2 and CFI_CHAR_TAIL_RE.search(pos):
        return ("cfi_step", steps[-2])
    return ("cfi_step", steps[-1])


def _extract_last_read_entry(obj, depth=0):
    """Return (sig, raw_pos, entry_ts, pos_frac) preferring 'last-read' entries."""
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, dict):
        pos = obj.get("pos") or obj.get("cfi")
        sig = _extract_signal_from_pos_str(pos)
        if sig:
            entry_ts = _parse_timestamp(obj.get("timestamp") or obj.get("epoch"))
            pos_frac = _coerce_ratio(obj.get("pos_frac"))
            return sig, pos, entry_ts, pos_frac
        for val in obj.values():
            if isinstance(val, (dict, list)):
                found = _extract_last_read_entry(val, depth + 1)
                if found:
                    return found
    elif isinstance(obj, list):
        last_reads = [
            item for item in obj
            if isinstance(item, dict) and item.get("type") == "last-read"
        ]
        last_reads.sort(key=lambda item: _parse_timestamp(item.get("timestamp") or item.get("epoch")), reverse=True)
        for item in last_reads:
            found = _extract_last_read_entry(item, depth + 1)
            if found:
                return found
    return None


def _collect_annot_signals(obj, out, depth=0):
    if depth > 5 or obj is None:
        return
    if isinstance(obj, dict):
        sig = _extract_signal_from_pos_str(obj.get("pos") or obj.get("cfi"))
        if sig:
            out.append(sig)
        for val in obj.values():
            if isinstance(val, (dict, list)):
                _collect_annot_signals(val, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _collect_annot_signals(item, out, depth + 1)


def _coerce_ratio(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num:
        return None
    if 0.0 <= num <= 1.0:
        return num
    return None


def _resolve_opf_member(opf_dir, href):
    clean = urllib.parse.unquote(href.split("#", 1)[0].split("?", 1)[0]).strip()
    if not clean:
        return None
    base = "" if opf_dir in ("", ".") else opf_dir.strip("/")
    joined = f"{base}/{clean}" if base else clean
    norm = posixpath.normpath(joined).lstrip("/")
    return norm or None


def _find_zip_member(names_set, lower_map, target):
    if not target:
        return None
    if target in names_set:
        return target
    return lower_map.get(target.lower())


def _visible_text_len(data):
    try:
        root = ET.fromstring(data)
    except Exception:
        return max(1, len(re.sub(rb"<[^>]+>", b" ", data).strip()))
    total = 0
    stack = [(root, False)]
    while stack:
        elem, skip = stack.pop()
        elem_skip = skip or (_local_tag(elem.tag) in SKIP_TEXT_TAGS)
        if not elem_skip and elem.text:
            total += len(elem.text)
        for child in elem:
            if not elem_skip and child.tail:
                total += len(child.tail)
            stack.append((child, elem_skip))
    return max(1, total)


def _build_epub_spine_map(epub_path):
    """Build 1-to-1 cumulative character-weight ratios per spine item for EPUB CFIs."""
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            names = zf.namelist()
            names_set = set(names)
            lower_map = {n.lower(): n for n in names}

            container_name = _find_zip_member(names_set, lower_map, "META-INF/container.xml")
            if not container_name:
                return None
            c_root = ET.fromstring(zf.read(container_name))
            opf_path = None
            for elem in c_root.iter():
                if _local_tag(elem.tag) == "rootfile":
                    opf_path = elem.attrib.get("full-path")
                    break
            if not opf_path:
                return None
            opf_member = _find_zip_member(names_set, lower_map, posixpath.normpath(urllib.parse.unquote(opf_path)).lstrip("/"))
            if not opf_member:
                return None
            opf_dir = posixpath.dirname(opf_member)
            opf_root = ET.fromstring(zf.read(opf_member))

            manifest = {}
            spine_ids = []
            for elem in opf_root.iter():
                tag = _local_tag(elem.tag)
                if tag == "item":
                    item_id = elem.attrib.get("id")
                    href = elem.attrib.get("href")
                    if item_id and href:
                        manifest[item_id] = href
                elif tag == "itemref":
                    idref = elem.attrib.get("idref")
                    if idref:
                        spine_ids.append(idref)

            if not spine_ids:
                return None

            weights = []
            members = []
            total_weight = 0
            for idref in spine_ids:
                href = manifest.get(idref)
                member = _resolve_opf_member(opf_dir, href) if href else None
                actual = _find_zip_member(names_set, lower_map, member) if member else None
                members.append(actual)
                if actual:
                    try:
                        data = zf.read(actual)
                        weight = _visible_text_len(data)
                    except Exception:
                        weight = 1
                else:
                    weight = 1
                weights.append(weight)
                total_weight += weight

            if total_weight <= 0:
                return None

            cum = []
            acc = 0
            for w in weights:
                acc += w
                cum.append(acc / total_weight)
            return {"type": "epub_spine", "version": PAGEMAP_VERSION, "cum": cum, "members": members}
    except Exception:
        return None


def _build_pagemap_entry(book_path, fmt, file_size, total_pages):
    if (fmt or "").upper() != "EPUB":
        return None
    spine = _build_epub_spine_map(book_path)
    if spine:
        spine["file_size"] = file_size
        spine["total_pages"] = total_pages
        return spine
    return None


def _resolve_cfi_chapter_fraction(epub_path, member, doc_steps, text_offset):
    """Walk the XHTML spine document according to CFI steps to get [0.0, 1.0] progress."""
    if not member or not doc_steps:
        return None
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            data = zf.read(member)
        root = ET.fromstring(data)
    except Exception:
        return None

    target_node = root
    target_text_slot = None
    for idx, step in enumerate(doc_steps):
        if step <= 0:
            break
        if step % 2 == 0:
            child_idx = (step // 2) - 1
            children = list(target_node)
            if 0 <= child_idx < len(children):
                target_node = children[child_idx]
            else:
                break
        else:
            target_text_slot = (step - 1) // 2
            break

    total_chars = 0
    chars_before = None
    found = False

    def _walk(elem, skip):
        nonlocal total_chars, chars_before, found
        elem_skip = skip or (_local_tag(elem.tag) in SKIP_TEXT_TAGS)
        children = list(elem)
        is_target = elem is target_node

        if is_target and target_text_slot is None:
            chars_before = total_chars
            found = True

        if is_target and target_text_slot == 0:
            t_len = len(elem.text or "") if not elem_skip else 0
            off = min(t_len, max(0, text_offset)) if text_offset is not None else 0
            chars_before = total_chars + off
            found = True

        if not elem_skip and elem.text:
            total_chars += len(elem.text)

        for i, child in enumerate(children):
            _walk(child, elem_skip)
            if is_target and target_text_slot == i + 1:
                t_len = len(child.tail or "") if not elem_skip else 0
                off = min(t_len, max(0, text_offset)) if text_offset is not None else 0
                chars_before = total_chars + off
                found = True
            if not elem_skip and child.tail:
                total_chars += len(child.tail)

    _walk(root, False)
    if not found or chars_before is None or total_chars <= 0:
        return None
    return max(0.0, min(1.0, chars_before / total_chars))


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

        cfg_dir = Path(os.fspath(config_dir))
        self._pos_cache_path = cfg_dir / POS_CACHE_FILENAME
        self._pos_cache = self._load_json_cache(self._pos_cache_path)

        self._pagemap_cache_path = cfg_dir / PAGEMAP_CACHE_FILENAME
        self._pagemap_cache = self._load_json_cache(self._pagemap_cache_path)
        self._pagemap_lock = threading.Lock()
        self._pagemap_inflight = set()
        self._chapter_frac_cache = {}

        self.qaction.setCheckable(True)
        self.qaction.setChecked(True)
        self.qaction.triggered.connect(self.toggle_manual)

        self._poll_timer = QTimer(self.gui)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self.tick)
        self._poll_timer.start()

        QTimer.singleShot(500, self.tick)

    def _load_json_cache(self, path):
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save_json_cache(self, path, data):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

    def _book_cache_key(self, book_id, mi):
        uuid_val = getattr(mi, "uuid", None)
        if uuid_val:
            return f"uuid:{str(uuid_val).strip().lower()}"
        return f"book:{book_id}"

    def _resolve_book_format_path(self, db, book_id):
        try:
            p = db.new_api.format_abspath(book_id, "EPUB")
        except Exception:
            p = None
        if p:
            path = Path(os.fspath(p))
            if path.is_file():
                try:
                    return "EPUB", path, path.stat().st_size
                except OSError:
                    pass
        return None, None, 0

    def _get_total_pages(self, db, book_id, mi):
        raw = self._get_field(mi, "#pages") or self._get_field(mi, "pages")
        if raw:
            try:
                val = int(float(raw))
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        api = getattr(db, "new_api", None)
        if api is not None and hasattr(api, "get_pages"):
            try:
                info = api.get_pages(book_id)
                pages = getattr(info, "pages", None)
                if pages is not None and int(pages) > 0:
                    return int(pages)
            except Exception:
                pass
        return None

    def _db_last_read_position(self, db, book_id):
        """Return (pos_frac, cfi, epoch) from Calibre's last_read_positions table."""
        api = getattr(db, "new_api", None)
        if api is None or not hasattr(api, "get_last_read_positions"):
            return None
        try:
            rows = api.get_last_read_positions(book_id, fmt="EPUB", order_by="epoch", limit=5)
        except Exception:
            return None
        if not rows:
            return None
        best = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            epoch = _parse_timestamp(row.get("epoch"))
            pos_frac = _coerce_ratio(row.get("pos_frac"))
            cfi = row.get("cfi") or None
            if best is None or epoch > best[2]:
                best = (pos_frac, cfi, epoch)
        return best

    def _schedule_pagemap_build(self, cache_key, book_path, fmt, file_size, total_pages):
        with self._pagemap_lock:
            if cache_key in self._pagemap_inflight:
                return
            self._pagemap_inflight.add(cache_key)

        def _worker():
            try:
                entry = _build_pagemap_entry(book_path, fmt, file_size, total_pages)
                if entry:
                    with self._pagemap_lock:
                        maps = self._pagemap_cache.setdefault("maps", {})
                        maps[cache_key] = entry
                        self._save_json_cache(self._pagemap_cache_path, self._pagemap_cache)
                    _log(f"built pagemap ({entry.get('type')} v{entry.get('version')}) for {cache_key}")
            finally:
                with self._pagemap_lock:
                    self._pagemap_inflight.discard(cache_key)

        threading.Thread(target=_worker, daemon=True).start()

    def _pagemap_ratio(self, db, book_id, mi, raw_pos, total_pages):
        fmt, book_path, file_size = self._resolve_book_format_path(db, book_id)
        if not book_path or file_size <= 0:
            return None, None
        cache_key = f"{self._book_cache_key(book_id, mi)}:{fmt}:{file_size}"

        with self._pagemap_lock:
            maps = self._pagemap_cache.setdefault("maps", {})
            entry = maps.get(cache_key)

        if not isinstance(entry, dict) or entry.get("version") != PAGEMAP_VERSION:
            self._schedule_pagemap_build(cache_key, str(book_path), fmt, file_size, total_pages)
            return None, fmt

        cum = entry.get("cum") or []
        members = entry.get("members") or []
        parsed = _parse_epub_cfi(raw_pos)
        if parsed is None or not cum:
            return None, fmt

        spine_step, doc_steps, text_offset = parsed
        spine_idx = _spine_step_to_index(spine_step, len(cum))
        if spine_idx is None:
            return None, fmt

        prev = 0.0 if spine_idx == 0 else float(cum[spine_idx - 1])
        curr = float(cum[spine_idx])

        chapter_key = (cache_key, spine_idx, raw_pos)
        if chapter_key in self._chapter_frac_cache:
            frac = self._chapter_frac_cache[chapter_key]
        else:
            member = members[spine_idx] if spine_idx < len(members) else None
            frac = _resolve_cfi_chapter_fraction(str(book_path), member, doc_steps, text_offset)
            if len(self._chapter_frac_cache) > 256:
                self._chapter_frac_cache.clear()
            self._chapter_frac_cache[chapter_key] = frac

        if frac is not None:
            return prev + (curr - prev) * frac, fmt
        return prev, fmt

    def _calibrate_signal(self, book_id, mi, kind, value, extra_signals=None):
        key = self._book_cache_key(book_id, mi)
        books = self._pos_cache.setdefault("books", {})
        entry = books.get(key)

        candidates = [value]
        if extra_signals:
            for s_kind, s_val in extra_signals:
                if s_kind == kind:
                    candidates.append(s_val)

        c_min = min(candidates)
        c_max = max(candidates)

        if not isinstance(entry, dict) or entry.get("kind") != kind:
            entry = {"kind": kind, "min": c_min, "max": c_max}
            books[key] = entry
            self._save_json_cache(self._pos_cache_path, self._pos_cache)
            return None

        old_min = entry.get("min", c_min)
        old_max = entry.get("max", c_max)
        new_min = min(old_min, c_min)
        new_max = max(old_max, c_max)
        if new_min != old_min or new_max != old_max:
            entry["min"] = new_min
            entry["max"] = new_max
            self._save_json_cache(self._pos_cache_path, self._pos_cache)

        span = new_max - new_min
        if span <= 0:
            return None
        if kind == "cfi_step" and span < MIN_CFI_CALIB_SPAN:
            return None
        return (value - new_min) / span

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

    def _annot_matches_book(self, path, parsed, book_id, uuid_lower):
        if uuid_lower:
            name_low = f"{path.parent.name}/{path.name}".lower()
            if uuid_lower in name_low:
                return True
        if isinstance(parsed, dict):
            calibre_data = parsed.get("calibre_data")
            if isinstance(calibre_data, dict):
                bid = calibre_data.get("book_id")
                if bid is not None and str(bid) == str(book_id):
                    return True
            if uuid_lower:
                raw_uuid = parsed.get("uuid")
                if isinstance(raw_uuid, str) and raw_uuid.strip().lower() == uuid_lower:
                    return True
        if uuid_lower:
            try:
                head = path.read_text(encoding="utf-8", errors="ignore")[:4096].lower()
                if uuid_lower in head:
                    return True
            except OSError:
                pass
        return False

    def _latest_annot_signal(self, book_id, mi):
        annots_dir = Path(os.fspath(config_dir)) / "viewer" / "annots"
        if not annots_dir.is_dir():
            return None

        uuid_val = getattr(mi, "uuid", None)
        uuid_lower = str(uuid_val).strip().lower() if uuid_val else ""

        try:
            files = []
            for path in annots_dir.rglob("*.json"):
                try:
                    st = path.stat()
                except OSError:
                    continue
                files.append((st.st_mtime_ns, path))
            if not files:
                return None
            files.sort(key=lambda item: item[0], reverse=True)

            best = None
            for mtime_ns, path in files:
                try:
                    raw = path.read_text(encoding="utf-8", errors="ignore")
                    parsed = json.loads(raw)
                except Exception:
                    continue
                if not self._annot_matches_book(path, parsed, book_id, uuid_lower):
                    continue
                extracted = _extract_last_read_entry(parsed)
                if not extracted:
                    continue
                sig, raw_pos, entry_ts, pos_frac = extracted
                annot_epoch = entry_ts if entry_ts > 0 else (mtime_ns / 1e9)
                all_sigs = []
                _collect_annot_signals(parsed, all_sigs)
                candidate = (sig, raw_pos, annot_epoch, pos_frac, all_sigs, path.name)
                if best is None or annot_epoch > best[2]:
                    best = candidate
            return best
        except Exception:
            return None

    def _estimate_page_from_ratio(self, ratio, total_pages):
        try:
            total = int(total_pages)
            if total <= 0 or ratio is None:
                return None
            clamped = max(0.0, min(1.0, float(ratio)))
            est = max(1, min(total, round(clamped * total)))
            return f"~p. {est} / {total}"
        except Exception:
            return None

    def _format_ratio_progress(self, ratio, total_pages, exact=False):
        if ratio is None:
            return None
        est = self._estimate_page_from_ratio(ratio, total_pages)
        if est:
            return est
        pct = round(max(0.0, min(1.0, float(ratio))) * 100)
        return f"{pct}%" if exact else f"~{pct}%"

    def _progress_for_book(self, db, book_id, mi):
        cur_page = self._get_field(mi, "#page")
        total_pages = self._get_total_pages(db, book_id, mi)
        pct = self._get_field(mi, "#progress") or self._get_field(mi, "#read_progress")

        if cur_page and total_pages:
            return f"p. {cur_page} / {total_pages}"
        if cur_page:
            return f"p. {cur_page}"
        if pct:
            return pct if pct.endswith("%") else f"{pct}%"

        db_pos = self._db_last_read_position(db, book_id)
        annot = self._latest_annot_signal(book_id, mi)

        if db_pos is not None:
            db_frac, db_cfi, db_epoch = db_pos
            annot_epoch = annot[2] if annot else 0.0
            annot_pos = annot[1] if annot else None
            db_is_current = (annot is None) or (db_epoch + 1.0 >= annot_epoch) or (db_cfi and db_cfi == annot_pos)
            if db_is_current and db_frac is not None:
                if db_frac == 0.0 and db_cfi:
                    cfi_ratio, fmt = self._pagemap_ratio(db, book_id, mi, db_cfi, total_pages)
                    if cfi_ratio is not None and cfi_ratio > 0.05:
                        _log(f"progress src=db_cfi_override fmt={fmt} ratio={cfi_ratio:.4f} cfi={db_cfi!r}")
                        return self._format_ratio_progress(cfi_ratio, total_pages, exact=False)
                _log(f"progress src=db_pos_frac pos_frac={db_frac:.4f} total={total_pages} cfi={db_cfi!r}")
                return self._format_ratio_progress(db_frac, total_pages, exact=True)

        if annot:
            (kind, value), raw_pos, _annot_epoch, annot_frac, all_sigs, fname = annot
            if annot_frac is not None:
                _log(f"progress src=annot_pos_frac annot={fname} pos_frac={annot_frac:.4f} total={total_pages}")
                return self._format_ratio_progress(annot_frac, total_pages, exact=True)

            ratio, fmt = self._pagemap_ratio(db, book_id, mi, raw_pos, total_pages)
            src = "pagemap"
            if ratio is None and kind == "cfi_step" and fmt == "EPUB":
                ratio = self._calibrate_signal(book_id, mi, kind, value, extra_signals=all_sigs)
                src = "calib" if ratio is not None else "none"
            elif ratio is None:
                src = "unmapped_cfi"

            _log(f"annot={fname} fmt={fmt} kind={kind} val={value} src={src} ratio={ratio} pos={raw_pos!r}")

            if src in ("pagemap", "calib") and ratio is not None:
                return self._format_ratio_progress(ratio, total_pages, exact=False)

            if total_pages:
                return f"{total_pages} pp."
            return f"cfi {value}"

        if db_pos is not None and db_pos[1]:
            ratio, fmt = self._pagemap_ratio(db, book_id, mi, db_pos[1], total_pages)
            if ratio is not None:
                _log(f"progress src=db_cfi fmt={fmt} ratio={ratio:.4f} cfi={db_pos[1]!r}")
                return self._format_ratio_progress(ratio, total_pages, exact=False)

        if total_pages:
            return f"{total_pages} pp."
        return None

    def _current_book_presence(self):
        view = getattr(self.gui, "library_view", None)
        db = getattr(self.gui, "current_db", None)
        if view is None or db is None:
            return "Browsing library", None

        viewer_running, open_ids = _active_viewer_state()
        if not viewer_running:
            return "Browsing library", None

        sel = view.selectionModel()
        rows = sel.selectedRows() if sel is not None else []
        selected_id = None
        if rows:
            try:
                selected_id = view.model().id(rows[0])
            except Exception:
                selected_id = None

        if selected_id in open_ids:
            book_id = selected_id
        elif open_ids:
            book_id = next(iter(open_ids))
        elif selected_id is not None:
            book_id = selected_id
        else:
            return "Browsing library", None

        try:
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
            win_err = getattr(exc, "winerror", None)
            if (
                isinstance(exc, (BrokenPipeError, ConnectionResetError))
                or err in (errno.EPIPE, errno.ECONNRESET)
                or win_err in (109, 232, 233)
            ):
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
