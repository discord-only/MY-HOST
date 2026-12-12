import os
import re
import ast
import io
import json
import uuid
import time
import signal
import zipfile
import sqlite3
import subprocess
import shutil
import threading
import sys
import tempfile
from functools import wraps

from pathlib import Path, PurePosixPath

from flask import (
    Flask, request, jsonify, render_template_string,
    send_file, send_from_directory, abort
)

# =====================================
# MY HOST 설정
# =====================================

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
BOTS = BASE / "bots"
LOGS = DATA / "logs"
WEBSITES = BASE / "websites"
SQLITE_DIR = DATA / "sqlite"
CACHE_DIR = DATA / "cache"

BOT_DB = DATA / "bots.json"
WEB_DB = DATA / "websites.json"

MAX_TEXT_FILE = 512 * 1024
MAX_UPLOAD = 50 * 1024 * 1024
MAX_EXTRACTED = 100 * 1024 * 1024

for folder in (DATA, BOTS, LOGS, WEBSITES, SQLITE_DIR, CACHE_DIR):
    folder.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD

processes = {}
process_lock = threading.RLock()
data_lock = threading.RLock()
sqlite_lock = threading.RLock()


def serialized_sqlite(function):
    """SQLite 조회/수정/백업/복구/삭제가 서로 충돌하지 않도록 직렬화."""
    @wraps(function)
    def wrapper(*args, **kwargs):
        with sqlite_lock:
            return function(*args, **kwargs)
    return wrapper


# =====================================
# 공통 데이터 관리
# =====================================

def load_json(path):
    if not path.exists():
        return []

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except Exception:
        return []


def save_json(path, value):
    """중간 저장 중 앱이 종료되어도 기존 JSON이 깨지지 않도록 원자적으로 저장."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with data_lock:
        try:
            with temp.open("w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def load_bots():
    return load_json(BOT_DB)


def save_bots(items):
    save_json(BOT_DB, items)


def load_websites():
    return load_json(WEB_DB)


def save_websites(items):
    save_json(WEB_DB, items)


def get_bot(bot_id):
    return next(
        (b for b in load_bots() if b.get("id") == bot_id),
        None
    )


def get_website(site_id):
    return next(
        (s for s in load_websites() if s.get("id") == site_id),
        None
    )


def bot_folder(bot_id):
    return BOTS / bot_id


def website_folder(site_id):
    return WEBSITES / site_id


def log_path(bot_id):
    return LOGS / f"{bot_id}.log"


def write_log(bot_id, message):
    with log_path(bot_id).open("a", encoding="utf-8") as f:
        f.write(message + "\n")


# =====================================
# 안전한 경로 검사
# =====================================

def safe_path(root, relative):
    if not isinstance(relative, str):
        raise ValueError("파일 경로가 올바르지 않습니다.")

    relative = relative.strip().replace("\\", "/")

    if not relative:
        raise ValueError("파일 경로가 비어 있습니다.")

    pure = PurePosixPath(relative)

    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError("허용되지 않는 파일 경로입니다.")

    root = root.resolve()
    target = root.joinpath(*pure.parts)

    current = root

    for part in pure.parts:
        current = current / part

        if current.is_symlink():
            raise ValueError("심볼릭 링크는 사용할 수 없습니다.")

    resolved = target.resolve()

    if resolved != root and root not in resolved.parents:
        raise ValueError("허용되지 않는 경로입니다.")

    return target


def safe_bot_file(bot_id, relative):
    if not get_bot(bot_id):
        raise ValueError("봇을 찾을 수 없습니다.")

    return safe_path(bot_folder(bot_id), relative)


# =====================================
# ZIP 압축 해제
# =====================================

def extract_zip(upload, destination):
    total = 0

    with zipfile.ZipFile(upload) as archive:
        for item in archive.infolist():
            name = item.filename.replace("\\", "/")
            parts = PurePosixPath(name).parts

            if (
                name.startswith("/")
                or ".." in parts
                or (len(name) > 1 and name[1] == ":")
            ):
                raise ValueError(
                    "ZIP 내부에 허용되지 않는 경로가 있습니다."
                )

            mode = item.external_attr >> 16

            if mode and (mode & 0o170000) == 0o120000:
                raise ValueError(
                    "ZIP 심볼릭 링크는 허용되지 않습니다."
                )

            total += item.file_size

            if total > MAX_EXTRACTED:
                raise ValueError(
                    "압축 해제 용량은 100MB를 초과할 수 없습니다."
                )

        archive.extractall(destination)


# =====================================
# 봇 파일 관리
# =====================================

def list_bot_files(bot_id):
    if not get_bot(bot_id):
        raise ValueError("봇을 찾을 수 없습니다.")

    root = bot_folder(bot_id)
    result = []

    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)

        dirs[:] = [
            d for d in dirs
            if not (current_path / d).is_symlink()
        ]

        for name in files:
            path = current_path / name

            if path.is_symlink() or not path.is_file():
                continue

            result.append({
                "path": path.relative_to(root).as_posix(),
                "size": path.stat().st_size
            })

            if len(result) >= 500:
                return sorted(result, key=lambda x: x["path"].lower())

    return sorted(result, key=lambda x: x["path"].lower())


def find_entry(folder):
    for filename in ("main.py", "bot.py", "app.py"):
        candidate = folder / filename

        if candidate.is_file():
            return candidate

    py_files = list(folder.rglob("*.py"))

    return py_files[0] if len(py_files) == 1 else None


def inspect_bot(bot_id):
    folder = bot_folder(bot_id)

    if not folder.exists():
        return ["봇 폴더를 찾을 수 없습니다."]

    py_files = []
    for current, dirs, files in os.walk(folder, followlinks=False):
        current_path = Path(current)
        dirs[:] = [d for d in dirs if not (current_path / d).is_symlink()]
        for filename in files:
            candidate = current_path / filename
            if filename.lower().endswith(".py") and not candidate.is_symlink():
                py_files.append(candidate)

    if not py_files:
        return ["Python 파일이 없습니다."]

    errors = []

    for path in py_files:
        try:
            ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path)
            )
        except SyntaxError as e:
            errors.append(
                f"{path.relative_to(folder)}:{e.lineno} - {e.msg}"
            )
        except Exception as e:
            errors.append(f"{path.name} - {e}")

    if find_entry(folder) is None:
        errors.append(
            "실행 파일을 찾을 수 없습니다. "
            "main.py, bot.py, app.py 또는 Python 파일 하나가 필요합니다."
        )

    return errors


# =====================================
# 봇 실행 / 중지 / 자동 복구
# =====================================

def is_running(bot_id):
    with process_lock:
        proc = processes.get(bot_id)
        return proc is not None and proc.poll() is None


def start_bot(bot_id, recovery=False):
    # 시작 요청이 동시에 들어와도 동일 봇이 두 번 실행되지 않도록 잠금.
    with process_lock:
        bot = get_bot(bot_id)
        if not bot:
            return False, "봇을 찾을 수 없습니다."
        if is_running(bot_id):
            return False, "이미 실행 중인 봇입니다."

        errors = inspect_bot(bot_id)
        if errors:
            return False, "\n".join(errors)

        entry = find_entry(bot_folder(bot_id))
        env = os.environ.copy()
        env.update(bot.get("env", {}))

        try:
            if recovery:
                write_log(bot_id, "\n[MY HOST] 자동 복구 실행")
            else:
                log_path(bot_id).write_text("[MY HOST] 봇 실행 시작\n", encoding="utf-8")

            with log_path(bot_id).open("a", encoding="utf-8") as output:
                proc = subprocess.Popen(
                    [sys.executable, "-u", str(entry)],
                    cwd=str(entry.parent),
                    env=env,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True
                )
            processes[bot_id] = proc
            return True, "봇 실행을 시작했습니다."
        except Exception as e:
            try:
                write_log(bot_id, f"[오류] {e}")
            except Exception:
                pass
            return False, str(e)


def stop_bot(bot_id):
    with process_lock:
        proc = processes.get(bot_id)
        if proc is None or proc.poll() is not None:
            processes.pop(bot_id, None)
            return False, "실행 중인 봇이 없습니다."

        try:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)

            processes.pop(bot_id, None)
            write_log(bot_id, "\n[MY HOST] 봇 중지")
            return True, "봇을 중지했습니다."
        except Exception as e:
            return False, str(e)


def restore_bots():
    print("[MY HOST] 저장된 봇 자동 복구 중...")

    for bot in load_bots():
        bot_id = bot.get("id")

        if not bot_id or not bot_folder(bot_id).exists():
            continue

        ok, message = start_bot(bot_id, recovery=True)

        print(
            f"[{'복구 성공' if ok else '복구 실패'}] "
            f"{bot.get('name', bot_id)}: {message}"
        )

    print("[MY HOST] 자동 복구 확인 완료")


# =====================================
# 웹사이트 관리
# =====================================

def list_websites():
    result = []

    for site in load_websites():
        folder = website_folder(site.get("id", ""))

        result.append({
            "id": site.get("id"),
            "name": site.get("name", "이름 없는 사이트"),
            "created": site.get("created"),
            "available": (folder / "index.html").is_file()
        })

    return result


# =====================================
# SQLITE 관리
# =====================================

def valid_db_name(name):
    if not isinstance(name, str):
        return False

    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name))


def db_path(db_id):
    if not isinstance(db_id, str):
        raise ValueError("데이터베이스 ID가 올바르지 않습니다.")

    if not re.fullmatch(r"[a-f0-9]{12}", db_id):
        raise ValueError("잘못된 데이터베이스 ID입니다.")

    path = (SQLITE_DIR / f"{db_id}.db").resolve()

    if path.parent != SQLITE_DIR.resolve():
        raise ValueError("허용되지 않는 데이터베이스 경로입니다.")

    return path


def get_database(db_id):
    databases = load_json(DATA / "sqlite.json")

    item = next(
        (d for d in databases if d.get("id") == db_id),
        None
    )

    if not item:
        raise ValueError("데이터베이스를 찾을 수 없습니다.")

    path = db_path(db_id)

    if not path.is_file():
        raise ValueError("데이터베이스 파일이 없습니다.")

    return item, path


def list_databases():
    databases = load_json(DATA / "sqlite.json")
    result = []

    for item in databases:
        try:
            path = db_path(item.get("id"))

            if not path.is_file():
                continue

            result.append({
                "id": item["id"],
                "name": item.get("name", "SQLite"),
                "created": item.get("created"),
                "size": path.stat().st_size
            })

        except Exception:
            continue

    return result


def sqlite_authorizer(action, arg1, arg2, database, trigger):
    blocked = {
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_PRAGMA
    }

    if action in blocked:
        return sqlite3.SQLITE_DENY

    if action == sqlite3.SQLITE_FUNCTION:
        function_name = (arg2 or arg1 or "").lower()

        if function_name in {
            "load_extension",
            "writefile",
            "readfile"
        }:
            return sqlite3.SQLITE_DENY

    return sqlite3.SQLITE_OK


def connect_database(path):
    connection = sqlite3.connect(
        str(path),
        timeout=20,
        isolation_level="DEFERRED"
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=20000")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.set_authorizer(sqlite_authorizer)
    return connection


# =====================================
# HTML
# =====================================

PAGE = r"""
<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MY HOST</title>

<script src="https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js"></script>

<style>
:root {
  --bg:#1e1d2b;
  --panel:#252438;
  --line:#39384d;
  --text:#eeeeF8;
  --muted:#a5a5b8;
  --blue:#6578c7;
  --green:#25865e;
  --red:#a94c55;
}

* { box-sizing:border-box; }

body {
  margin:0;
  background:var(--bg);
  color:var(--text);
  font-family:Arial,sans-serif;
  font-size:14px;
}

body.drawer-open main,
body.drawer-open header {
  filter:blur(3px);
}

header {
  height:48px;
  background:#191825;
  border-bottom:1px solid #302f42;
  position:relative;
  z-index:2;
}

.header-inner {
  max-width:1050px;
  height:100%;
  margin:auto;
  padding:0 18px;
  display:flex;
  align-items:center;
  justify-content:space-between;
}

.brand {
  color:#9daef0;
  font-size:13px;
  font-weight:bold;
}

.brand span { color:#d9dcf2; }

.header-actions {
  display:flex;
  align-items:center;
  gap:8px;
}

.header-zip {
  background:#35344b;
  border:1px solid #55536e;
  color:#cbd3ff;
  padding:7px 13px;
}

.menu {
  color:#aaaabd;
  font-size:22px;
  cursor:pointer;
  background:none;
  padding:5px;
}

main {
  max-width:950px;
  margin:0 auto;
  padding:28px 18px 60px;
}

.topline {
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:12px;
  margin:5px 0 16px;
}

.greeting {
  font-size:25px;
  font-weight:500;
}

.greeting span { color:#a6b5f3; }

button {
  border:0;
  border-radius:6px;
  padding:9px 13px;
  color:white;
  font-weight:bold;
  cursor:pointer;
  font-size:12px;
}

button:disabled {
  opacity:.5;
  cursor:not-allowed;
}

.add-btn { background:#6578c7; }

.warning {
  border:1px solid #a47a31;
  background:#40372e;
  color:#e7c67c;
  border-radius:6px;
  padding:11px 13px;
  font-size:11px;
  line-height:1.6;
  margin:0 0 27px;
}

.section { margin-top:26px; }

.section-title {
  display:flex;
  align-items:center;
  gap:9px;
  font-size:17px;
  margin:0 0 12px 8px;
}

.dot {
  width:8px;
  height:8px;
  border-radius:50%;
  background:#31b875;
}

.dot.off { background:#aaaabb; }

.count {
  color:#dce0f6;
  background:#354e49;
  border-radius:10px;
  padding:2px 6px;
  font-size:10px;
}

.count.off {
  background:#414052;
  color:#d2d2df;
}

.empty,.site-empty {
  border:1px dashed #414052;
  border-radius:8px;
  padding:25px 10px;
  color:#9696aa;
  text-align:center;
  font-size:11px;
}

.bot-grid,.site-grid,.db-grid {
  display:grid;
  grid-template-columns:repeat(2,minmax(0,1fr));
  gap:15px;
}

.bot-card,.site-card,.db-card {
  min-width:0;
  background:#252438;
  border:1px solid #2c2b40;
  border-radius:8px;
  padding:12px;
}

.bot-head,.site-head,.db-head {
  display:flex;
  justify-content:space-between;
  align-items:center;
  gap:8px;
  min-height:25px;
  margin-bottom:10px;
}

.bot-name,.site-name,.db-name {
  font-size:13px;
  overflow-wrap:anywhere;
}

.bot-actions {
  display:flex;
  flex-wrap:wrap;
  gap:6px;
  align-items:center;
}

.text-action {
  padding:5px 7px;
  font-size:10px;
  background:#39384e;
  color:#d6d6e5;
}

.text-action.delete,.site-delete {
  background:#59363e;
  color:#ffc5ca;
}

.text-action.edit {
  background:#3d456c;
  color:#d5dcff;
}

.text-action.download {
  background:#315545;
  color:#c0f1d7;
}

.status {
  background:#414153;
  color:#b9b9ca;
  text-align:center;
  border-radius:4px;
  padding:7px;
  font-size:11px;
  margin-bottom:8px;
}

.status.online {
  background:#194b3a;
  color:#70dcae;
}

.card-controls {
  display:grid;
  grid-template-columns:1fr auto;
  gap:7px;
}

.start { background:var(--green); width:100%; }
.stop { background:#414153; width:100%; color:#c6c6d4; }

.output-toggle {
  background:#39384e;
  color:#d6d6e5;
  min-width:86px;
}

.output-box {
  display:none;
  margin-top:9px;
  padding:9px;
  background:#171622;
  border:1px solid #414055;
  border-radius:6px;
}

.output-box.show { display:block; }

.output-title {
  font-size:11px;
  color:#bfc8f4;
  margin-bottom:7px;
}

.output-text {
  width:100%;
  min-height:150px;
  max-height:300px;
  resize:vertical;
  background:transparent;
  color:#c8e6ff;
  border:0;
  outline:0;
  font:11px/1.5 monospace;
  white-space:pre;
  overflow:auto;
}

.site-upload {
  border:1px dashed #65617f;
  background:#252438;
  border-radius:9px;
  min-height:170px;
  padding:28px 15px;
  text-align:center;
  display:flex;
  flex-direction:column;
  align-items:center;
  justify-content:center;
  gap:9px;
  cursor:pointer;
}

.site-upload:hover,.site-upload.drag {
  border-color:#8999ed;
  background:#2d2b48;
}

.drop-title {
  font-size:23px;
  font-weight:bold;
  letter-spacing:2px;
  color:#a9b8ff;
}

.drop-sub {
  color:#aaaabd;
  font-size:12px;
}

.upload-progress {
  width:100%;
  max-width:350px;
  height:6px;
  background:#171622;
  border-radius:10px;
  overflow:hidden;
  margin-top:8px;
}

.upload-progress div {
  width:0%;
  height:100%;
  background:#788ce4;
  transition:width .15s;
}

.site-url,.db-info {
  color:#aabaff;
  font-size:11px;
  overflow-wrap:anywhere;
  margin:8px 0;
}

.site-buttons {
  display:flex;
  gap:7px;
  margin-top:10px;
}

.site-buttons button { flex:1; }
.visit,.db-open { background:#315545; color:#c0f1d7; }

.db-create {
  display:flex;
  gap:8px;
  margin-bottom:14px;
}

.db-create input { flex:1; }

.db-buttons {
  display:flex;
  gap:6px;
  flex-wrap:wrap;
  margin-top:10px;
}

.db-buttons button { flex:1; }

.db-delete { background:#59363e; color:#ffc5ca; }
.db-download { background:#3d456c; color:#d5dcff; }

.db-workspace {
  background:#252438;
  border:1px solid #39384d;
  border-radius:8px;
  padding:13px;
  margin-top:16px;
}

.db-workspace h3 {
  font-size:14px;
  margin:0 0 10px;
  color:#b9c5ff;
}

.db-workspace select,
.db-workspace textarea,
.db-workspace input {
  width:100%;
  background:#191825;
  color:white;
  border:1px solid #3e3d53;
  border-radius:6px;
  padding:10px;
  outline:none;
  font-size:12px;
  margin:5px 0;
}

.db-workspace textarea {
  min-height:115px;
  resize:vertical;
  font-family:monospace;
}

.db-table-list {
  display:flex;
  gap:7px;
  flex-wrap:wrap;
  margin:9px 0;
}

.db-table-button {
  background:#3b3a52;
  color:#d5d8f3;
}

.db-result {
  overflow:auto;
  max-width:100%;
  margin-top:10px;
}

.db-result table {
  width:100%;
  border-collapse:collapse;
  font-size:11px;
}

.db-result th,.db-result td {
  border:1px solid #45445b;
  padding:7px;
  text-align:left;
  white-space:pre-wrap;
  overflow-wrap:anywhere;
}

.db-result th {
  background:#34334a;
  color:#cbd2ff;
}

/* ZIP PAGE */

.zip-drop {
  border:1px dashed #65617f;
  background:#252438;
  border-radius:9px;
  min-height:145px;
  padding:25px 15px;
  text-align:center;
  display:flex;
  flex-direction:column;
  justify-content:center;
  align-items:center;
  gap:9px;
  cursor:pointer;
}

.zip-drop:hover {
  border-color:#8999ed;
  background:#2d2b48;
}

.zip-title {
  font-size:23px;
  font-weight:bold;
  letter-spacing:2px;
  color:#a9b8ff;
}

.zip-sub {
  color:#aaaabd;
  font-size:12px;
}

.zip-action {
  display:none;
  width:100%;
  margin-top:12px;
  background:#6578c7;
}

.zip-action.show { display:block; }

.zip-files {
  background:#252438;
  border:1px solid #39384d;
  border-radius:8px;
  padding:12px;
  margin-top:12px;
}

.zip-file-row {
  display:flex;
  justify-content:space-between;
  gap:10px;
  padding:9px 2px;
  border-bottom:1px solid #39384d;
  font-size:11px;
}

.zip-file-row:last-child { border-bottom:0; }

.zip-file-name {
  overflow-wrap:anywhere;
  min-width:0;
}

.zip-file-size {
  color:#a9b8ff;
  white-space:nowrap;
}

.zip-remove {
  background:#59363e;
  color:#ffc5ca;
  padding:4px 8px;
  margin-left:6px;
}

.zip-note {
  font-size:10px;
  color:#9999ad;
  line-height:1.6;
  margin-top:10px;
}

.modal-bg {
  display:none;
  position:fixed;
  inset:0;
  z-index:20;
  background:rgba(0,0,0,.68);
  align-items:center;
  justify-content:center;
  padding:16px;
}

.modal-bg.show { display:flex; }

.modal {
  width:100%;
  max-width:600px;
  max-height:92vh;
  overflow:auto;
  background:#252438;
  border:1px solid #3b3a50;
  border-radius:9px;
}

.modal-head {
  padding:14px 16px;
  border-bottom:1px solid #38374c;
  display:flex;
  justify-content:space-between;
  align-items:center;
}

.modal-body { padding:14px 16px; }

.close {
  background:transparent;
  color:#aaa;
  font-size:19px;
  padding:0 3px;
}

label {
  display:block;
  color:#d0d0df;
  font-size:12px;
  margin:12px 0 6px;
}

input {
  width:100%;
  background:#191825;
  color:white;
  border:1px solid #3e3d53;
  border-radius:6px;
  padding:10px;
  outline:none;
  font-size:12px;
}

.env-row {
  display:grid;
  grid-template-columns:1fr 1fr 30px;
  gap:7px;
  margin-bottom:7px;
}

.env-remove {
  background:transparent;
  color:#aaa;
  padding:3px;
}

.add-env { background:#3b3a52; color:#c9ccef; padding:8px 10px; }

.help {
  color:#9999ad;
  font-size:10px;
  line-height:1.6;
  margin-top:5px;
}

.modal-foot {
  display:flex;
  justify-content:flex-end;
  gap:8px;
  padding:12px 16px;
  border-top:1px solid #38374c;
}

.cancel { background:#454456; }
.save { background:#6578c7; }

.drawer-overlay {
  position:fixed;
  inset:0;
  z-index:30;
  background:rgba(0,0,0,.55);
  opacity:0;
  visibility:hidden;
  transition:.25s;
}

.drawer-overlay.show {
  opacity:1;
  visibility:visible;
}

.drawer {
  position:fixed;
  z-index:31;
  top:0;
  right:0;
  height:100%;
  width:min(280px,78vw);
  background:#222132;
  border-left:1px solid #39384d;
  transform:translateX(100%);
  transition:transform .28s ease;
  padding:25px 18px;
}

.drawer.show { transform:translateX(0); }

.drawer-title {
  color:#9daef0;
  font-size:15px;
  font-weight:bold;
  margin:4px 0 30px;
}

.drawer-item {
  display:block;
  width:100%;
  text-align:left;
  background:transparent;
  color:#aaaabd;
  padding:15px 8px;
  border-radius:0;
  border-bottom:1px solid #38374c;
  font-size:13px;
}

.drawer-item.active {
  color:#e8eaff;
  border-bottom:2px solid #788ce4;
}

.drawer-close {
  position:absolute;
  top:20px;
  right:17px;
  color:#aaa;
  background:transparent;
  font-size:20px;
}

#toast-area {
  position:fixed;
  top:14px;
  right:12px;
  z-index:1000;
  width:min(330px,calc(100vw - 24px));
  display:flex;
  flex-direction:column;
  gap:8px;
  pointer-events:none;
}

.toast {
  position:relative;
  overflow:hidden;
  pointer-events:auto;
  background:#2b2a3d;
  color:#f4f4fb;
  border:1px solid #4a4962;
  border-left:3px solid #7186df;
  border-radius:8px;
  padding:12px 13px;
  box-shadow:0 7px 22px #0007;
  animation:toast-in .38s forwards;
}

.toast.success { border-left-color:#35bd80; }
.toast.error { border-left-color:#e16d75; }
.toast.warning { border-left-color:#e0b354; }

.toast-title { font-size:12px; font-weight:bold; margin-bottom:4px; }
.toast-message { font-size:11px; color:#c6c6d7; line-height:1.5; overflow-wrap:anywhere; }

@keyframes toast-in {
  from { opacity:0; transform:translateX(115%) translateY(12px); }
  to { opacity:1; transform:translateX(0) translateY(0); }
}

 .drawer-bottom { position:absolute; right:18px; bottom:22px; left:18px; }
.drawer-settings { width:100%; text-align:right; color:#c7c6d8; background:transparent; border-top:1px solid #38374c; padding:18px 4px 8px; font-size:14px; }
.resource-card { background:#252438; border:1px solid #39384d; border-radius:12px; padding:16px; }
.resource-value { font-size:28px; font-weight:700; margin:16px 0 9px; color:#e8eaff; }
.resource-track { width:100%; height:8px; border-radius:20px; background:#151421; overflow:hidden; }
.resource-track div { height:100%; width:0%; background:#788ce4; border-radius:20px; transition:width .3s; }
.resource-caption { color:#a5a5b8; font-size:12px; margin-top:7px; }
.resource-log-title { color:#a6b5f3; font-size:12px; margin:18px 0 7px; }
.resource-log { color:#c9c8d8; background:#1b1a28; border:1px solid #39384d; border-radius:8px; padding:10px; font-size:12px; line-height:1.8; white-space:pre-line; overflow-wrap:anywhere; }
.db-delete { width:100%; margin-top:10px; padding:13px; border-radius:9px; border:1px solid #8b4653; background:#482630; color:#ffdce1; font-weight:700; cursor:pointer; }

@media(max-width:560px) {
  main { padding:25px 13px 50px; }
  .greeting { font-size:22px; }
  .bot-grid,.site-grid,.db-grid { gap:9px; }
  .bot-card,.site-card,.db-card { padding:9px; }
  .bot-head,.site-head,.db-head {
    align-items:flex-start;
    flex-direction:column;
  }
  .env-row { grid-template-columns:1fr; }
}

@media(max-width:350px) {
  .bot-grid,.site-grid,.db-grid { grid-template-columns:1fr; }
}
</style>
</head>

<body>

<header>
  <div class="header-inner">
    <div class="brand">MY <span>HOST</span></div>

    <div class="header-actions">
      <button class="header-zip" onclick="switchPage('zip')">ZIP</button>
      <button class="menu" onclick="openDrawer()">☰</button>
    </div>
  </div>
</header>

<main>

<!-- BOT PAGE -->

<div id="botPage">
  <div class="topline">
    <div class="greeting"><span>Hello,</span> ADMIN!</div>
    <button class="add-btn" onclick="openAdd()">＋ 봇 추가</button>
  </div>

  <div class="warning">
    MY HOST 안내: 봇 실행은 이 기기에서 진행됩니다.
    Termux가 종료되면 봇도 중지될 수 있습니다.
  </div>

  <section class="section">
    <div class="section-title">
      <span class="dot"></span> 실행 중인 봇
      <span class="count" id="onlineCount">0</span>
    </div>
    <div id="onlineBots" class="bot-grid"></div>
    <div id="onlineEmpty" class="empty">현재 실행 중인 봇이 없습니다.</div>
  </section>

  <section class="section">
    <div class="section-title">
      <span class="dot off"></span> 중지된 봇
      <span class="count off" id="offlineCount">0</span>
    </div>
    <div id="offlineBots" class="bot-grid"></div>
    <div id="offlineEmpty" class="empty">중지된 봇이 없습니다.</div>
  </section>
</div>


<!-- WEBSITE PAGE -->

<div id="websitePage" style="display:none">
  <div class="topline">
    <div class="greeting"><span>WEB</span> SITE</div>
  </div>

  <div class="warning">
    ZIP 파일 안에 index.html이 있어야 합니다.
    HTML/CSS/JS 정적 웹사이트를 지원합니다.
  </div>

  <section class="section">
    <div class="section-title"><span class="dot"></span> 웹사이트 업로드</div>

    <div class="site-upload" id="dropArea"
         onclick="document.getElementById('siteFile').click()">
      <div class="drop-title" id="dropTitle">DROP</div>
      <div class="drop-sub" id="dropSub">ZIP 파일을 업로드하세요.</div>
      <div class="upload-progress" id="uploadProgress" style="display:none">
        <div id="progressBar"></div>
      </div>
      <div class="drop-sub" id="progressText"></div>
    </div>

    <input type="file" id="siteFile" accept=".zip"
           style="display:none" onchange="uploadWebsite(this.files[0])">
  </section>

  <section class="section">
    <div class="section-title">
      <span class="dot off"></span> 등록된 웹사이트
      <span class="count off" id="siteCount">0</span>
    </div>
    <div id="websiteList" class="site-grid"></div>
    <div id="websiteEmpty" class="site-empty">등록된 웹사이트가 없습니다.</div>
  </section>
</div>


<!-- SQLITE PAGE -->

<div id="sqlitePage" style="display:none">
  <div class="topline">
    <div class="greeting"><span>SQLITE</span> DATABASE</div>
  </div>

  <div class="warning">
    SQLite 데이터베이스는 이 기기의 data/sqlite 폴더에 저장됩니다.
    MY HOST를 재시작해도 파일은 유지됩니다.
  </div>

  <section class="section">
    <div class="section-title"><span class="dot"></span> 데이터베이스 생성</div>

    <div class="db-create">
      <input id="dbName" maxlength="40"
             placeholder="데이터베이스 이름 (예: my_database)">
      <button class="add-btn" onclick="createDatabase()">＋ 생성</button>
    </div>
    <div class="help">
      영문, 숫자, 밑줄(_), 하이픈(-)을 사용할 수 있습니다.
    </div>
  </section>

  <section class="section">
    <div class="section-title">
      <span class="dot off"></span> 내 데이터베이스
      <span class="count off" id="dbCount">0</span>
    </div>

    <div id="databaseList" class="db-grid"></div>
    <div id="databaseEmpty" class="site-empty">
      생성된 데이터베이스가 없습니다.
    </div>
  </section>

  <section class="db-workspace" id="dbWorkspace" style="display:none">
    <h3 id="selectedDbName">데이터베이스</h3>

    <label>테이블 선택</label>
    <select id="tableSelect" onchange="loadTable()">
      <option value="">테이블을 선택하세요.</option>
    </select>

    <div class="db-table-list" id="tableButtons"></div>

    <label>SQL 명령어</label>
    <textarea id="sqlInput"
      placeholder="예시: CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);"></textarea>

    <button class="add-btn" onclick="runSQL()">SQL 실행</button>
    <button class="db-download" onclick="downloadDatabase()">백업 다운로드</button>

    <label>백업 파일 복구 (.db)</label>
    <input type="file" id="dbRestoreFile" accept=".db">
    <button class="db-open" onclick="restoreDatabase()">백업 복구</button>

    <div class="db-result" id="sqlResult"></div>
  </section>
</div>


<!-- SETTINGS PAGE -->
<div id="settingsPage" style="display:none">
  <div class="topline"><div class="greeting"><span>HOST</span> SETTINGS</div></div>
  <div class="warning">아래 수치는 휴대폰 전체가 아니라 MY HOST가 실행되는 호스팅 환경 기준입니다.</div>

  <section class="section resource-card">
    <div class="section-title"><span class="dot"></span> CPU 💻</div>
    <div class="resource-value" id="cpuUsage">측정 중...</div>
    <div class="resource-track"><div id="cpuBar"></div></div>
    <div class="resource-caption">사용중</div>
    <div class="resource-log-title">최근 CPU 로그</div>
    <div class="resource-log" id="cpuLogs">기록을 불러오는 중...</div>
  </section>

  <section class="section resource-card">
    <div class="section-title"><span class="dot"></span> RAM 🖥</div>
    <div class="resource-value" id="ramUsage">측정 중...</div>
    <div class="resource-track"><div id="ramBar"></div></div>
    <div class="resource-caption" id="ramDetail">사용중</div>
    <div class="resource-log-title">최근 RAM 로그</div>
    <div class="resource-log" id="ramLogs">기록을 불러오는 중...</div>
  </section>

  <section class="section resource-card">
    <div class="section-title"><span class="dot"></span> 저장공간 📂</div>
    <div class="resource-value" id="diskUsage">측정 중...</div>
    <div class="resource-track"><div id="diskBar"></div></div>
    <div class="resource-caption" id="diskDetail">사용중</div>
    <div class="resource-log-title">최근 저장공간 로그</div>
    <div class="resource-log" id="diskLogs">기록을 불러오는 중...</div>
    <div class="resource-log-title">가장 큰 저장 파일</div>
    <div class="resource-log" id="largestFile">확인 중...</div>
  </section>

  <section class="section resource-card">
    <div class="section-title">가장 큰 항목</div>
    <div class="resource-log-title">CPU</div>
    <div class="resource-log" id="largestCpu">확인 중...</div>
    <div class="resource-log-title">RAM</div>
    <div class="resource-log" id="largestRam">확인 중...</div>
    <div class="resource-log-title">저장공간</div>
    <div class="resource-log" id="largestStorage">확인 중...</div>
  </section>

  <section class="section resource-card">
    <div class="section-title">MY HOST 정보</div>
    <div class="resource-log" id="hostInfo">정보를 불러오는 중...</div>
    <div class="resource-log-title">캐시 초기화</div>
    <div class="resource-log" id="cacheInfo">캐시 크기 확인 중...</div>
    <button class="db-open" onclick="clearHostCache()">캐시 초기화</button>
    <div class="resource-log-title">데이터 삭제</div>
    <div class="resource-log" id="dataInfo">데이터 크기 확인 중...</div>
    <button class="db-delete" onclick="deleteHostData()">데이터 삭제</button>
  </section>
  <button class="db-open" onclick="refreshHostStats()">새로고침</button>
</div>


<!-- ZIP PAGE -->

<div id="zipPage" style="display:none">

  <div class="topline">
    <div class="greeting"><span>ZIP</span> TOOLS</div>
  </div>

  <section class="section">
    <div class="section-title">
      <span class="dot"></span> ZIP 만들기
    </div>

    <div class="zip-drop" onclick="document.getElementById('zipFilesInput').click()">
      <div class="zip-title">ZIP</div>
      <div class="zip-sub" id="zipCreateText">
        파일을 업로드하세요.
      </div>
    </div>

    <input
      type="file"
      id="zipFilesInput"
      multiple
      style="display:none"
      onchange="addZipFiles(this.files)"
    >

    <div class="zip-files" id="zipSelectedList" style="display:none"></div>

    <button class="zip-action" id="createZipButton" onclick="createZip()">
      만들기
    </button>

    <div class="zip-note">
      카드를 다시 눌러 파일을 추가할 수 있습니다.
      파일을 여러 개 선택해도 됩니다.
    </div>
  </section>


  <section class="section" id="unlockSection">
    <div class="section-title">
      <span class="dot off"></span> ZIP 압축 풀기
    </div>

    <div class="zip-drop" onclick="document.getElementById('unlockFileInput').click()">
      <div class="zip-title">압축 풀기</div>
      <div class="zip-sub" id="unlockText">
        ZIP 파일을 업로드 하세요.
      </div>
    </div>

    <input
      type="file"
      id="unlockFileInput"
      accept=".zip,application/zip"
      style="display:none"
      onchange="loadUnlockZip(this.files[0])"
    >

    <div class="zip-files" id="unlockFileList" style="display:none"></div>

    <button class="zip-action" id="extractZipButton" onclick="extractZipFiles()">
      압축 풀기
    </button>

    <div class="zip-note">
      압축 파일 안의 파일 이름과 크기를 확인한 후 압축을 풀 수 있습니다.
      최대 압축 해제 용량은 100MB입니다.
    </div>
  </section>

</div>

</main>


<div class="drawer-overlay" id="drawerOverlay"
     onclick="closeDrawer()"></div>

<div class="drawer" id="drawer">
  <button class="drawer-close" onclick="closeDrawer()">×</button>
  <div class="drawer-title">MY HOST MENU</div>

  <button class="drawer-item active" id="botMenu"
          onclick="switchPage('bot')">DISCORD BOT</button>

  <button class="drawer-item" id="websiteMenu"
          onclick="switchPage('website')">WEB SITE</button>

  <button class="drawer-item" id="sqliteMenu"
          onclick="switchPage('sqlite')">SQLITE</button>

  <div class="drawer-bottom">
    <button class="drawer-settings" onclick="switchPage('settings')">⚙️ 설정</button>
  </div>
</div>


<div class="modal-bg" id="addModal"
     onclick="modalBackgroundClose(event)">
  <div class="modal">
    <div class="modal-head">
      <strong id="modalTitle">새 봇 추가</strong>
      <button class="close" onclick="closeModal()">×</button>
    </div>

    <div class="modal-body">
      <div id="nameGroup">
        <label>봇 이름</label>
        <input id="botName" maxlength="40" placeholder="봇 이름을 입력하세요">
      </div>

      <label>환경변수</label>
      <div id="envRows"></div>
      <button class="add-env" onclick="addEnv()">＋ 변수 추가</button>

      <div class="help">
        예: DISCORD_TOKEN / 봇 토큰<br>
        봇 코드에서 os.getenv("DISCORD_TOKEN")으로 불러올 수 있습니다.
      </div>

      <div id="uploadGroup">
        <label>봇 파일 (.py 또는 .zip)</label>
        <input id="botFile" type="file" accept=".py,.zip">
      </div>

      <div id="editWarning" class="help"
           style="display:none;color:#e7c67c;margin-top:12px">
        환경변수 변경 내용은 봇을 다시 실행할 때 적용됩니다.
      </div>
    </div>

    <div class="modal-foot">
      <button class="cancel" onclick="closeModal()">취소</button>
      <button class="save" id="submitButton" onclick="submitModal()">봇 업로드</button>
    </div>
  </div>
</div>

<div id="toast-area" aria-live="polite"></div>


<script>
let modalMode = "add";
let editingBotId = null;
let toastQueue = [];
let toastActive = 0;
const MAX_VISIBLE_TOASTS = 4;
const openOutputs = new Set();

let selectedDatabase = null;

let zipSelectedFiles = [];
let unlockZipObject = null;
let unlockZipEntries = [];


function openDrawer() {
  document.getElementById("drawer").classList.add("show");
  document.getElementById("drawerOverlay").classList.add("show");
  document.body.classList.add("drawer-open");
}

function closeDrawer() {
  document.getElementById("drawer").classList.remove("show");
  document.getElementById("drawerOverlay").classList.remove("show");
  document.body.classList.remove("drawer-open");
}




function switchPage(page) {
  closeDrawer();

  const pages = {
    bot:"botPage",
    website:"websitePage",
    sqlite:"sqlitePage",
    settings:"settingsPage",
    zip:"zipPage"
  };

  const menus = {
    bot:"botMenu",
    website:"websiteMenu",
    sqlite:"sqliteMenu"
  };

  for (const key of Object.keys(pages)) {
    document.getElementById(pages[key]).style.display =
      key === page ? "block" : "none";
  }

  for (const key of Object.keys(menus)) {
    document.getElementById(menus[key]).classList.toggle(
      "active", key === page
    );
  }

  if (page === "bot") refreshBots();
  if (page === "website") refreshWebsites();
  if (page === "sqlite") refreshDatabases();
  if (page === "settings") refreshHostStats();
}


function formatResourceBytes(value) {
  if (value === null || value === undefined) return "정보 없음";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = Number(value), i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return n.toFixed(i === 0 ? 0 : 2) + " " + units[i];
}

async function refreshHostStats() {
  try {
    const r = await fetch("/api/host-stats", {cache:"no-store"});
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    const setMetric = (name, value) => {
      document.getElementById(name + "Usage").textContent = value === null ? "정보 없음" : value.toFixed(1) + "% 사용중";
      document.getElementById(name + "Bar").style.width = value === null ? "0%" : Math.max(0, Math.min(100, value)) + "%";
    };
    setMetric("cpu", d.cpu);
    setMetric("ram", d.ram);
    setMetric("disk", d.disk);
    document.getElementById("ramDetail").textContent = formatResourceBytes(d.ram_used) + " / " + formatResourceBytes(d.ram_total);
    document.getElementById("diskDetail").textContent = formatResourceBytes(d.disk_used) + " / " + formatResourceBytes(d.disk_total);
    const renderLogs = key => {
      const rows = (d.logs[key] || []).slice().reverse();
      return rows.length ? rows.map(x => x.time + "  " + x.value.toFixed(1) + "%").join("\n") : "측정 기록이 없습니다.";
    };
    document.getElementById("cpuLogs").textContent = renderLogs("cpu");
    document.getElementById("ramLogs").textContent = renderLogs("ram");
    document.getElementById("diskLogs").textContent = renderLogs("disk");
    document.getElementById("largestFile").textContent = d.largest_storage.name + "\n" + formatResourceBytes(d.largest_storage.size);
    document.getElementById("largestCpu").textContent = d.largest_cpu;
    document.getElementById("largestRam").textContent = d.largest_ram.name + "\n" + formatResourceBytes(d.largest_ram.size);
    document.getElementById("largestStorage").textContent = d.largest_storage.name + "\n" + formatResourceBytes(d.largest_storage.size);
    document.getElementById("hostInfo").textContent =
      "실행중인 세션: " + d.sessions + "\n사용 앱: termux\nCPU 사용량: " + (d.cpu === null ? "정보 없음" : d.cpu.toFixed(1) + "%") +
      "\n총 저장공간: " + formatResourceBytes(d.combined_bytes) +
      "\n(RAM 사용량 + MY HOST 업로드 웹사이트 파일 크기)";
    document.getElementById("cacheInfo").textContent = "캐시크기: " + formatResourceBytes(d.cache_bytes);
    document.getElementById("dataInfo").textContent = "데이터크기: " + formatResourceBytes(d.data_bytes) +
      "\n(봇, 웹사이트, SQLite 및 로그 포함)";
  } catch (e) {
    ["cpuLogs", "ramLogs", "diskLogs"].forEach(id => document.getElementById(id).textContent = "호스팅 정보를 불러오지 못했습니다.");
    notify("호스팅 정보를 불러오지 못했습니다.", "error");
  }
}

async function clearHostCache() {
  if (!confirm("MY HOST 캐시 파일만 초기화할까요? 봇, 웹사이트, SQLite 데이터는 삭제되지 않습니다.")) return;
  try {
    const r = await fetch("/api/host-cache/clear", {method:"POST"});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "초기화 실패");
    notify("캐시를 초기화했습니다.", "success");
    refreshHostStats();
  } catch (e) { notify(e.message, "error"); }
}

async function deleteHostData() {
  const first = confirm("주의: 봇 파일/설정, 업로드한 웹사이트, SQLite 데이터베이스, 로그가 모두 삭제됩니다. 계속할까요?");
  if (!first) return;
  const second = prompt("정말 삭제하려면 DELETE 를 입력하세요.");
  if (second !== "DELETE") { notify("삭제를 취소했습니다.", "info"); return; }
  try {
    const r = await fetch("/api/host-data/delete", {method:"POST"});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "삭제 실패");
    notify("MY HOST 데이터 삭제가 완료되었습니다.", "success");
    refreshHostStats();
  } catch (e) { notify(e.message, "error"); }
}


function notify(message, type="info", title=null) {
  const titles = {
    success:"완료",
    error:"오류",
    warning:"안내",
    info:"알림"
  };

  toastQueue.push({
    message:String(message),
    type,
    title:title || titles[type] || "알림"
  });

  renderToastQueue();
}


function renderToastQueue() {
  const area = document.getElementById("toast-area");

  while (toastActive < MAX_VISIBLE_TOASTS && toastQueue.length) {
    const item = toastQueue.shift();
    const toast = document.createElement("div");
    toast.className = "toast " + item.type;

    const heading = document.createElement("div");
    heading.className = "toast-title";
    heading.textContent = item.title;

    const text = document.createElement("div");
    text.className = "toast-message";
    text.textContent = item.message;

    toast.append(heading, text);
    area.appendChild(toast);
    toastActive++;

    setTimeout(() => {
      toast.remove();
      toastActive = Math.max(0, toastActive - 1);
      renderToastQueue();
    }, 6000);
  }
}


async function api(url, options={}) {
  const response = await fetch(url, options);
  let data;

  try {
    data = await response.json();
  } catch {
    throw new Error("서버 응답을 읽을 수 없습니다.");
  }

  if (!response.ok) {
    throw new Error(data.error || "요청에 실패했습니다.");
  }

  return data;
}


/* =====================================
   ZIP / UNLOCK 기능
===================================== */

function formatBytes(size) {
  if (size < 1024) return size + " B";
  if (size < 1024 * 1024) return (size / 1024).toFixed(1) + " KB";
  if (size < 1024 * 1024 * 1024) {
    return (size / 1024 / 1024).toFixed(2) + " MB";
  }
  return (size / 1024 / 1024 / 1024).toFixed(2) + " GB";
}


function addZipFiles(files) {
  if (!files || !files.length) return;

  for (const file of files) {
    zipSelectedFiles.push(file);
  }

  renderZipSelectedFiles();

  document.getElementById("zipFilesInput").value = "";
}


function renderZipSelectedFiles() {
  const list = document.getElementById("zipSelectedList");
  const text = document.getElementById("zipCreateText");
  const button = document.getElementById("createZipButton");

  list.replaceChildren();

  if (!zipSelectedFiles.length) {
    list.style.display = "none";
    button.classList.remove("show");
    text.textContent = "파일을 업로드하세요.";
    return;
  }

  text.textContent =
    zipSelectedFiles.length + "개 파일이 선택되었습니다.";

  list.style.display = "block";
  button.classList.add("show");

  zipSelectedFiles.forEach((file, index) => {
    const row = document.createElement("div");
    row.className = "zip-file-row";

    const name = document.createElement("span");
    name.className = "zip-file-name";
    name.textContent = (index + 1) + ". " + file.name;

    const size = document.createElement("span");
    size.className = "zip-file-size";
    size.textContent = formatBytes(file.size);

    const remove = document.createElement("button");
    remove.className = "zip-remove";
    remove.textContent = "×";
    remove.onclick = () => {
      zipSelectedFiles.splice(index, 1);
      renderZipSelectedFiles();
    };

    row.append(name, size, remove);
    list.appendChild(row);
  });
}


async function saveBlobToDevice(blob, filename) {
  // 폴더 선택 API를 지원하는 브라우저
  if ("showDirectoryPicker" in window) {
    try {
      const directory = await window.showDirectoryPicker({
        mode:"readwrite"
      });

      const handle = await directory.getFileHandle(filename, {
        create:true
      });

      const writable = await handle.createWritable();
      await writable.write(blob);
      await writable.close();

      notify("선택한 폴더에 저장했습니다.", "success");
      return;
    } catch (error) {
      if (error.name === "AbortError") {
        notify("저장을 취소했습니다.", "warning");
        return;
      }

      console.warn(error);
    }
  }

  // 폴더 선택 미지원 브라우저의 기본 다운로드
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");

  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();

  setTimeout(() => URL.revokeObjectURL(url), 30000);

  notify(
    "ZIP 파일을 다운로드했습니다. 브라우저 다운로드 폴더를 확인하세요.",
    "success"
  );
}


async function createZip() {
  if (!zipSelectedFiles.length) {
    notify("파일을 먼저 선택해 주세요.", "warning");
    return;
  }

  if (!window.JSZip) {
    notify("ZIP 라이브러리를 불러오지 못했습니다. 인터넷 연결을 확인해 주세요.", "error");
    return;
  }

  const button = document.getElementById("createZipButton");
  button.disabled = true;
  button.textContent = "만드는 중...";

  try {
    const zip = new JSZip();

    for (const file of zipSelectedFiles) {
      zip.file(file.name, file);
    }

    const blob = await zip.generateAsync({
      type:"blob",
      compression:"DEFLATE",
      compressionOptions:{level:6}
    });

    const filename = "MY_HOST_" + Date.now() + ".zip";

    await saveBlobToDevice(blob, filename);

  } catch (error) {
    notify("ZIP 생성 실패: " + error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "만들기";
  }
}


async function loadUnlockZip(file) {
  if (!file) return;

  if (!file.name.toLowerCase().endsWith(".zip")) {
    notify("ZIP 파일만 선택할 수 있습니다.", "warning");
    return;
  }

  if (!window.JSZip) {
    notify("ZIP 라이브러리를 불러오지 못했습니다.", "error");
    return;
  }

  try {
    document.getElementById("unlockText").textContent =
      "파일 내용을 확인하는 중...";

    const zip = await JSZip.loadAsync(file, {
      checkCRC32:true
    });

    const entries = [];
    let totalSize = 0;

    zip.forEach((relativePath, entry) => {
      if (entry.dir) return;

      const normalized = relativePath.replace(/\\/g, "/");
      const parts = normalized.split("/");

      if (
        normalized.startsWith("/") ||
        parts.includes("..") ||
        /^[A-Za-z]:/.test(normalized)
      ) {
        throw new Error("안전하지 않은 파일 경로가 포함되어 있습니다.");
      }

      entries.push({
        name:normalized,
        entry
      });
    });

    if (!entries.length) {
      throw new Error("ZIP 파일 안에 파일이 없습니다.");
    }

    unlockZipObject = zip;
    unlockZipEntries = entries;

    renderUnlockFiles();

    document.getElementById("unlockText").textContent =
      entries.length + "개 파일이 있습니다.";

    document.getElementById("extractZipButton").classList.add("show");

  } catch (error) {
    unlockZipObject = null;
    unlockZipEntries = [];

    document.getElementById("unlockText").textContent =
      "ZIP 파일을 업로드 하세요.";

    document.getElementById("unlockFileList").style.display = "none";
    document.getElementById("extractZipButton").classList.remove("show");

    notify("ZIP 읽기 실패: " + error.message, "error");

  } finally {
    document.getElementById("unlockFileInput").value = "";
  }
}


async function renderUnlockFiles() {
  const list = document.getElementById("unlockFileList");
  list.replaceChildren();
  list.style.display = "block";

  for (let i = 0; i < unlockZipEntries.length; i++) {
    const item = unlockZipEntries[i];

    const row = document.createElement("div");
    row.className = "zip-file-row";

    const name = document.createElement("span");
    name.className = "zip-file-name";
    name.textContent = (i + 1) + ". " + item.name;

    const size = document.createElement("span");
    size.className = "zip-file-size";

    const sizeValue = item.entry._data
      ? item.entry._data.uncompressedSize
      : 0;

    size.textContent = formatBytes(sizeValue);

    row.append(name, size);
    list.appendChild(row);
  }
}


async function extractZipFiles() {
  if (!unlockZipObject || !unlockZipEntries.length) {
    notify("ZIP 파일을 먼저 업로드해 주세요.", "warning");
    return;
  }

  const button = document.getElementById("extractZipButton");
  button.disabled = true;
  button.textContent = "압축 해제 중...";

  try {
    let totalSize = 0;

    for (const item of unlockZipEntries) {
      const size = item.entry._data
        ? item.entry._data.uncompressedSize
        : 0;

      totalSize += size;

      if (totalSize > 100 * 1024 * 1024) {
        throw new Error("압축 해제 용량은 100MB를 초과할 수 없습니다.");
      }
    }

    // 저장할 폴더 선택
    let directory = null;

    if ("showDirectoryPicker" in window) {
      try {
        directory = await window.showDirectoryPicker({
          mode:"readwrite"
        });
      } catch (error) {
        if (error.name === "AbortError") {
          notify("압축 해제를 취소했습니다.", "warning");
          return;
        }
      }
    }

    if (directory) {
      for (const item of unlockZipEntries) {
        const parts = item.name.split("/");
        let current = directory;

        for (let i = 0; i < parts.length - 1; i++) {
          current = await current.getDirectoryHandle(parts[i], {
            create:true
          });
        }

        const filename = parts[parts.length - 1];

        if (!filename) continue;

        const fileHandle = await current.getFileHandle(filename, {
          create:true
        });

        const writable = await fileHandle.createWritable();

        const content = await item.entry.async("uint8array");

        await writable.write(content);
        await writable.close();
      }

      notify("선택한 폴더에 압축을 풀었습니다.", "success");

    } else {
      // 폴더 선택 기능을 지원하지 않는 브라우저
      // 개별 파일 다운로드로 대체
      for (const item of unlockZipEntries) {
        const blob = await item.entry.async("blob");
        const url = URL.createObjectURL(blob);

        const link = document.createElement("a");
        link.href = url;
        link.download = item.name.replace(/\//g, "_");

        document.body.appendChild(link);
        link.click();
        link.remove();

        setTimeout(() => URL.revokeObjectURL(url), 30000);
      }

      notify(
        "파일 다운로드를 시작했습니다. 다운로드 폴더를 확인하세요.",
        "success"
      );
    }

  } catch (error) {
    notify("압축 해제 실패: " + error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "압축 풀기";
  }
}


/* =====================================
   봇 모달
===================================== */

function closeModal() {
  document.getElementById("addModal").classList.remove("show");
  editingBotId = null;
}

function modalBackgroundClose(event) {
  if (event.target.id === "addModal") closeModal();
}

function addEnv(key="", value="") {
  const row = document.createElement("div");
  row.className = "env-row";

  const keyInput = document.createElement("input");
  keyInput.placeholder = "이름 (예: DISCORD_TOKEN)";
  keyInput.value = key;

  const valueInput = document.createElement("input");
  valueInput.placeholder = "값";
  valueInput.type = "password";
  valueInput.value = value;

  const remove = document.createElement("button");
  remove.className = "env-remove";
  remove.textContent = "×";
  remove.onclick = () => row.remove();

  row.append(keyInput, valueInput, remove);
  document.getElementById("envRows").appendChild(row);
}

function readEnvRows() {
  const env = {};

  for (const row of document.querySelectorAll(".env-row")) {
    const key = row.children[0].value.trim();
    const value = row.children[1].value;

    if (!key && !value) continue;

    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      throw new Error("환경변수 이름을 확인해 주세요.");
    }

    env[key] = value;
  }

  return env;
}

function openAdd() {
  modalMode = "add";
  editingBotId = null;

  document.getElementById("modalTitle").textContent = "새 봇 추가";
  document.getElementById("submitButton").textContent = "봇 업로드";
  document.getElementById("nameGroup").style.display = "block";
  document.getElementById("uploadGroup").style.display = "block";
  document.getElementById("editWarning").style.display = "none";
  document.getElementById("botName").value = "";
  document.getElementById("botFile").value = "";
  document.getElementById("envRows").replaceChildren();

  addEnv();
  document.getElementById("addModal").classList.add("show");
}

async function openEdit(id, name, running) {
  modalMode = "edit";
  editingBotId = id;

  document.getElementById("modalTitle").textContent =
    name + " - 환경변수 수정";

  document.getElementById("submitButton").textContent = "변경 저장";
  document.getElementById("nameGroup").style.display = "none";
  document.getElementById("uploadGroup").style.display = "none";
  document.getElementById("editWarning").style.display =
    running ? "block" : "none";

  document.getElementById("envRows").replaceChildren();

  try {
    const data = await api(`/api/bot/${id}`);
    const entries = Object.entries(data.env || {});

    if (entries.length) {
      entries.forEach(([k,v]) => addEnv(k,v));
    } else {
      addEnv();
    }

    document.getElementById("addModal").classList.add("show");
  } catch (e) {
    notify(e.message, "error");
  }
}

async function submitModal() {
  const button = document.getElementById("submitButton");
  button.disabled = true;

  try {
    const env = readEnvRows();

    if (modalMode === "edit") {
      if (!confirm("환경변수 변경 내용을 저장할까요?")) return;

      const data = await api(`/api/edit/${editingBotId}`, {
        method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({env})
      });

      closeModal();
      notify(data.message, "success");

    } else {
      const name = document.getElementById("botName").value.trim();
      const file = document.getElementById("botFile").files[0];

      if (!name || !file) {
        notify("봇 이름과 Python 파일을 입력해 주세요.", "warning");
        return;
      }

      const form = new FormData();
      form.append("name", name);
      form.append("file", file);
      form.append("env", JSON.stringify(env));

      const data = await api("/api/add", {
        method:"POST",
        body:form
      });

      closeModal();
      notify(data.message, "success");
    }

    await refreshBots();

  } catch (e) {
    notify(e.message, "error");
  } finally {
    button.disabled = false;
  }
}


/* =====================================
   봇 카드 및 목록
===================================== */

function makeBotCard(bot) {
  const card = document.createElement("div");
  card.className = "bot-card";
  card.dataset.botId = bot.id;

  const head = document.createElement("div");
  head.className = "bot-head";

  const name = document.createElement("div");
  name.className = "bot-name";
  name.textContent = bot.name;

  const actions = document.createElement("div");
  actions.className = "bot-actions";

  const del = document.createElement("button");
  del.className = "text-action delete";
  del.textContent = "삭제";
  del.onclick = () => deleteBot(bot.id, bot.name);

  const edit = document.createElement("button");
  edit.className = "text-action edit";
  edit.textContent = "수정";
  edit.onclick = () => openEdit(bot.id, bot.name, bot.running);

  const download = document.createElement("button");
  download.className = "text-action download";
  download.textContent = "다운로드";
  download.onclick = () => {
    location.href = `/api/download/${bot.id}`;
  };

  actions.append(del, edit, download);
  head.append(name, actions);

  const status = document.createElement("div");
  status.className = "status" + (bot.running ? " online" : "");
  status.textContent = bot.running ? "● 실행 중" : "● 중지됨";

  const controls = document.createElement("div");
  controls.className = "card-controls";

  const action = document.createElement("button");
  action.className = bot.running ? "stop" : "start";
  action.textContent = bot.running ? "중지" : "실행";
  action.onclick = () => botAction(
    bot.id, bot.running ? "stop" : "start"
  );

  const outputButton = document.createElement("button");
  outputButton.className = "output-toggle";
  outputButton.textContent = "OUTPUT";

  const outputBox = document.createElement("div");
  outputBox.className =
    "output-box" + (openOutputs.has(bot.id) ? " show" : "");

  const outputTitle = document.createElement("div");
  outputTitle.className = "output-title";
  outputTitle.textContent = bot.name + " 출력";

  const outputText = document.createElement("textarea");
  outputText.className = "output-text";
  outputText.readOnly = true;
  outputText.value = "출력을 불러오는 중...";

  outputBox.append(outputTitle, outputText);

  outputButton.onclick = () => {
    toggleOutput(bot.id, outputBox, outputText);
  };

  controls.append(action, outputButton);
  card.append(head, status, controls, outputBox);

  if (openOutputs.has(bot.id)) loadOutput(bot.id, outputText);

  return card;
}

function toggleOutput(id, box, area) {
  const willOpen = !box.classList.contains("show");
  box.classList.toggle("show", willOpen);

  if (willOpen) {
    openOutputs.add(id);
    loadOutput(id, area);
  } else {
    openOutputs.delete(id);
  }
}

async function loadOutput(id, area) {
  try {
    const data = await api(`/api/log/${id}`);
    area.value = data.log || "(출력 내용이 없습니다.)";
    area.scrollTop = area.scrollHeight;
  } catch (e) {
    area.value = e.message;
  }
}

async function refreshOpenOutputs() {
  for (const id of openOutputs) {
    const card = document.querySelector(
      `[data-bot-id="${CSS.escape(id)}"]`
    );

    const area = card && card.querySelector(".output-text");

    if (area) await loadOutput(id, area);
  }
}

async function refreshBots() {
  try {
    const data = await api("/api/bots");

    const online = document.getElementById("onlineBots");
    const offline = document.getElementById("offlineBots");

    online.replaceChildren();
    offline.replaceChildren();

    let on = 0;
    let off = 0;

    const validIds = new Set(data.bots.map(b => b.id));

    for (const id of [...openOutputs]) {
      if (!validIds.has(id)) openOutputs.delete(id);
    }

    for (const bot of data.bots) {
      if (bot.running) {
        online.appendChild(makeBotCard(bot));
        on++;
      } else {
        offline.appendChild(makeBotCard(bot));
        off++;
      }
    }

    document.getElementById("onlineCount").textContent = on;
    document.getElementById("offlineCount").textContent = off;
    document.getElementById("onlineEmpty").style.display = on ? "none" : "block";
    document.getElementById("offlineEmpty").style.display = off ? "none" : "block";

  } catch (e) {
    console.error(e);
  }
}

async function botAction(id, action) {
  try {
    const result = await api(`/api/${action}/${id}`, {method:"POST"});
    notify(result.message, "success");
  } catch (e) {
    notify(e.message, "error");
  }

  await refreshBots();
}

async function deleteBot(id, name) {
  if (!confirm(
    `"${name}" 봇과 저장된 파일을 모두 삭제할까요?`
  )) return;

  try {
    const data = await api(`/api/delete/${id}`, {method:"POST"});
    openOutputs.delete(id);
    notify(data.message, "success");
    await refreshBots();
  } catch (e) {
    notify(e.message, "error");
  }
}


/* =====================================
   웹사이트 업로드
===================================== */

const dropArea = document.getElementById("dropArea");

dropArea.addEventListener("dragover", event => {
  event.preventDefault();
  dropArea.classList.add("drag");
});

dropArea.addEventListener("dragleave", () => {
  dropArea.classList.remove("drag");
});

dropArea.addEventListener("drop", event => {
  event.preventDefault();
  dropArea.classList.remove("drag");

  const file = event.dataTransfer.files[0];

  if (file) uploadWebsite(file);
});

function uploadWebsite(file) {
  if (!file) return;

  if (!file.name.toLowerCase().endsWith(".zip")) {
    notify("ZIP 파일만 업로드할 수 있습니다.", "warning");
    return;
  }

  const title = document.getElementById("dropTitle");
  const sub = document.getElementById("dropSub");
  const progress = document.getElementById("uploadProgress");
  const bar = document.getElementById("progressBar");
  const text = document.getElementById("progressText");

  title.textContent = "UPLOAD...";
  sub.textContent = "업로드중....";
  progress.style.display = "block";
  bar.style.width = "0%";
  text.textContent = "0%";

  const form = new FormData();
  form.append("file", file);

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/websites/add");

  xhr.upload.onprogress = event => {
    if (!event.lengthComputable) return;

    const percent = Math.round(event.loaded / event.total * 100);
    bar.style.width = percent + "%";
    text.textContent = percent + "%";
  };

  xhr.onload = () => {
    let data;

    try {
      data = JSON.parse(xhr.responseText);
    } catch {
      resetUpload();
      notify("서버 응답을 읽을 수 없습니다.", "error");
      return;
    }

    if (xhr.status >= 200 && xhr.status < 300) {
      title.textContent = "UPLOAD COMPLETE";
      sub.textContent = "업로드가 완료되었습니다.";
      notify(data.message, "success");
      refreshWebsites();
      setTimeout(resetUpload, 1800);
    } else {
      resetUpload();
      notify(data.error || "업로드에 실패했습니다.", "error");
    }
  };

  xhr.onerror = () => {
    resetUpload();
    notify("서버 연결에 실패했습니다.", "error");
  };

  xhr.send(form);
}

function resetUpload() {
  document.getElementById("dropTitle").textContent = "DROP";
  document.getElementById("dropSub").textContent = "ZIP 파일을 업로드하세요.";
  document.getElementById("uploadProgress").style.display = "none";
  document.getElementById("progressBar").style.width = "0%";
  document.getElementById("progressText").textContent = "";
  document.getElementById("siteFile").value = "";
}


async function refreshWebsites() {
  try {
    const data = await api("/api/websites");
    const list = document.getElementById("websiteList");

    list.replaceChildren();

    document.getElementById("siteCount").textContent =
      data.websites.length;

    document.getElementById("websiteEmpty").style.display =
      data.websites.length ? "none" : "block";

    for (const site of data.websites) {
      const card = document.createElement("div");
      card.className = "site-card";

      const head = document.createElement("div");
      head.className = "site-head";

      const name = document.createElement("div");
      name.className = "site-name";
      name.textContent = site.name;
      head.appendChild(name);

      const status = document.createElement("div");
      status.className = "status" + (site.available ? " online" : "");
      status.textContent = site.available
        ? "● 정상 등록" : "● index.html 없음";

      const url = document.createElement("div");
      url.className = "site-url";
      url.textContent = location.origin + "/site/" + site.id + "/";

      const buttons = document.createElement("div");
      buttons.className = "site-buttons";

      const visit = document.createElement("button");
      visit.className = "visit";
      visit.textContent = "접속";
      visit.disabled = !site.available;
      visit.onclick = () => {
        window.open(`/site/${encodeURIComponent(site.id)}/`, "_blank");
      };

      const del = document.createElement("button");
      del.className = "site-delete";
      del.textContent = "삭제";
      del.onclick = () => deleteWebsite(site.id, site.name);

      buttons.append(visit, del);
      card.append(head, status, url, buttons);
      list.appendChild(card);
    }

  } catch (e) {
    notify(e.message, "error");
  }
}

async function deleteWebsite(id, name) {
  if (!confirm(`"${name}" 웹사이트를 삭제할까요?`)) return;

  try {
    const data = await api(`/api/websites/delete/${id}`, {
      method:"POST"
    });

    notify(data.message, "success");
    refreshWebsites();
  } catch (e) {
    notify(e.message, "error");
  }
}


/* =====================================
   SQLITE 화면 기능
===================================== */

async function refreshDatabases() {
  try {
    const data = await api("/api/sqlite");
    const list = document.getElementById("databaseList");

    list.replaceChildren();

    document.getElementById("dbCount").textContent =
      data.databases.length;

    document.getElementById("databaseEmpty").style.display =
      data.databases.length ? "none" : "block";

    for (const db of data.databases) {
      const card = document.createElement("div");
      card.className = "db-card";

      const head = document.createElement("div");
      head.className = "db-head";

      const name = document.createElement("div");
      name.className = "db-name";
      name.textContent = db.name;

      head.appendChild(name);

      const info = document.createElement("div");
      info.className = "db-info";
      info.textContent = "크기: " + formatBytes(db.size);

      const buttons = document.createElement("div");
      buttons.className = "db-buttons";

      const open = document.createElement("button");
      open.className = "db-open";
      open.textContent = "관리";
      open.onclick = () => selectDatabase(db.id);

      const download = document.createElement("button");
      download.className = "db-download";
      download.textContent = "백업";
      download.onclick = () => {
        location.href = `/api/sqlite/backup/${db.id}`;
      };

      const del = document.createElement("button");
      del.className = "db-delete";
      del.textContent = "삭제";
      del.onclick = () => deleteDatabase(db.id, db.name);

      buttons.append(open, download, del);
      card.append(head, info, buttons);
      list.appendChild(card);
    }

  } catch (e) {
    notify(e.message, "error");
  }
}

async function createDatabase() {
  const input = document.getElementById("dbName");
  const name = input.value.trim();

  if (!name) {
    notify("데이터베이스 이름을 입력해 주세요.", "warning");
    return;
  }

  try {
    const data = await api("/api/sqlite/create", {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({name})
    });

    input.value = "";
    notify(data.message, "success");
    await refreshDatabases();
    selectDatabase(data.id);

  } catch (e) {
    notify(e.message, "error");
  }
}

async function deleteDatabase(id, name) {
  if (!confirm(`"${name}" 데이터베이스를 삭제할까요?`)) return;

  try {
    const data = await api(`/api/sqlite/delete/${id}`, {
      method:"POST"
    });

    if (selectedDatabase === id) {
      selectedDatabase = null;
      document.getElementById("dbWorkspace").style.display = "none";
    }

    notify(data.message, "success");
    refreshDatabases();

  } catch (e) {
    notify(e.message, "error");
  }
}

async function selectDatabase(id) {
  try {
    const data = await api(`/api/sqlite/${id}/tables`);

    selectedDatabase = id;

    document.getElementById("dbWorkspace").style.display = "block";
    document.getElementById("selectedDbName").textContent =
      data.name + " 데이터베이스";

    const select = document.getElementById("tableSelect");
    const buttons = document.getElementById("tableButtons");

    select.replaceChildren();
    buttons.replaceChildren();

    const first = document.createElement("option");
    first.value = "";
    first.textContent = "테이블을 선택하세요.";
    select.appendChild(first);

    for (const table of data.tables) {
      const option = document.createElement("option");
      option.value = table;
      option.textContent = table;
      select.appendChild(option);

      const button = document.createElement("button");
      button.className = "db-table-button";
      button.textContent = table;
      button.onclick = () => {
        select.value = table;
        loadTable();
      };

      buttons.appendChild(button);
    }

    document.getElementById("sqlResult").replaceChildren();

  } catch (e) {
    notify(e.message, "error");
  }
}

async function loadTable() {
  if (!selectedDatabase) return;

  const table = document.getElementById("tableSelect").value;
  if (!table) return;

  try {
    const data = await api(
      `/api/sqlite/${selectedDatabase}/table?name=${encodeURIComponent(table)}`
    );

    renderResult(data.columns, data.rows);

  } catch (e) {
    notify(e.message, "error");
  }
}

function renderResult(columns, rows) {
  const area = document.getElementById("sqlResult");
  area.replaceChildren();

  const table = document.createElement("table");
  const thead = document.createElement("thead");
  const header = document.createElement("tr");

  for (const column of columns) {
    const th = document.createElement("th");
    th.textContent = column;
    header.appendChild(th);
  }

  thead.appendChild(header);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");

  for (const row of rows) {
    const tr = document.createElement("tr");

    for (const column of columns) {
      const td = document.createElement("td");
      const value = row[column];
      td.textContent = value === null ? "NULL" : String(value);
      tr.appendChild(td);
    }

    tbody.appendChild(tr);
  }

  table.appendChild(tbody);
  area.appendChild(table);

  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "help";
    empty.textContent = "조회된 데이터가 없습니다.";
    area.appendChild(empty);
  }
}

async function runSQL() {
  if (!selectedDatabase) {
    notify("데이터베이스를 먼저 선택해 주세요.", "warning");
    return;
  }

  const sql = document.getElementById("sqlInput").value.trim();

  if (!sql) {
    notify("SQL 명령어를 입력해 주세요.", "warning");
    return;
  }

  try {
    const data = await api(`/api/sqlite/${selectedDatabase}/query`, {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({sql})
    });

    const result = document.getElementById("sqlResult");

    if (data.columns) {
      renderResult(data.columns, data.rows || []);
    } else {
      result.textContent = data.message || "실행 완료";
    }

    notify(data.message || "SQL 실행 완료", "success");

    // 테이블 목록만 갱신하고 조회 결과는 유지
    const tables = await api(`/api/sqlite/${selectedDatabase}/tables`);
    const select = document.getElementById("tableSelect");
    const buttons = document.getElementById("tableButtons");

    select.replaceChildren();
    buttons.replaceChildren();

    const first = document.createElement("option");
    first.value = "";
    first.textContent = "테이블을 선택하세요.";
    select.appendChild(first);

    for (const table of tables.tables) {
      const option = document.createElement("option");
      option.value = table;
      option.textContent = table;
      select.appendChild(option);

      const button = document.createElement("button");
      button.className = "db-table-button";
      button.textContent = table;
      button.onclick = () => {
        select.value = table;
        loadTable();
      };

      buttons.appendChild(button);
    }

  } catch (e) {
    notify(e.message, "error");
  }
}

function downloadDatabase() {
  if (!selectedDatabase) return;
  location.href = `/api/sqlite/backup/${selectedDatabase}`;
}

async function restoreDatabase() {
  if (!selectedDatabase) {
    notify("데이터베이스를 먼저 선택해 주세요.", "warning");
    return;
  }

  const file = document.getElementById("dbRestoreFile").files[0];

  if (!file) {
    notify(".db 백업 파일을 선택해 주세요.", "warning");
    return;
  }

  if (!file.name.toLowerCase().endsWith(".db")) {
    notify(".db 파일만 복구할 수 있습니다.", "warning");
    return;
  }

  if (!confirm("현재 데이터베이스를 백업 파일로 교체할까요?")) {
    return;
  }

  const form = new FormData();
  form.append("file", file);

  try {
    const data = await api(`/api/sqlite/restore/${selectedDatabase}`, {
      method:"POST",
      body:form
    });

    notify(data.message, "success");
    document.getElementById("dbRestoreFile").value = "";
    await selectDatabase(selectedDatabase);
    await refreshDatabases();

  } catch (e) {
    notify(e.message, "error");
  }
}


/* =====================================
   초기 실행
===================================== */

refreshBots();

setInterval(() => {
  refreshBots();
  refreshOpenOutputs();
}, 5000);

</script>
</body>
</html>
"""


# =====================================
# 메인 페이지
# =====================================

@app.route("/")
def index():
    return render_template_string(PAGE)


# =====================================
# 봇 API
# =====================================

@app.route("/api/bots")
def api_bots():
    result = []

    for bot in load_bots():
        result.append({
            "id": bot.get("id"),
            "name": bot.get("name", "이름 없는 봇"),
            "running": is_running(bot.get("id"))
        })

    return jsonify(bots=result)


@app.route("/api/bot/<bot_id>")
def api_get_bot(bot_id):
    bot = get_bot(bot_id)

    if not bot:
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    return jsonify(
        id=bot.get("id"),
        name=bot.get("name", "이름 없는 봇"),
        env=bot.get("env", {}),
        running=is_running(bot_id)
    )


@app.route("/api/add", methods=["POST"])
def api_add():
    name = request.form.get("name", "").strip()
    upload = request.files.get("file")

    if not name or not upload:
        return jsonify(error="봇 이름과 파일을 입력해 주세요."), 400

    filename = upload.filename or ""

    if not (
        filename.lower().endswith(".py")
        or filename.lower().endswith(".zip")
    ):
        return jsonify(error=".py 또는 .zip 파일만 업로드할 수 있습니다."), 400

    bot_id = None

    try:
        env = json.loads(request.form.get("env", "{}"))

        if not isinstance(env, dict):
            raise ValueError("환경변수 형식이 올바르지 않습니다.")

        for key, value in env.items():
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
            ):
                raise ValueError("환경변수 이름이 올바르지 않습니다.")

            if not isinstance(value, str):
                raise ValueError("환경변수 값은 문자열이어야 합니다.")
            if len(value) > 4096:
                raise ValueError("환경변수 값은 4,096자 이하만 가능합니다.")
        if len(env) > 100:
            raise ValueError("환경변수는 최대 100개까지 등록할 수 있습니다.")

        bot_id = uuid.uuid4().hex[:12]
        folder = bot_folder(bot_id)
        folder.mkdir(parents=True, exist_ok=False)

        if filename.lower().endswith(".py"):
            safe_name = Path(filename).name
            (folder / safe_name).write_bytes(upload.read())
        else:
            extract_zip(upload, folder)

        if find_entry(folder) is None:
            raise ValueError(
                "실행 파일을 찾을 수 없습니다. "
                "main.py, bot.py, app.py 또는 Python 파일 하나가 필요합니다."
            )

        bots = load_bots()
        bots.append({
            "id": bot_id,
            "name": name[:40],
            "env": env,
            "created": time.time()
        })

        save_bots(bots)

        return jsonify(message="봇을 추가했습니다.", id=bot_id)

    except Exception as e:
        if bot_id:
            shutil.rmtree(bot_folder(bot_id), ignore_errors=True)

        return jsonify(error=str(e)), 400


@app.route("/api/edit/<bot_id>", methods=["POST"])
def api_edit(bot_id):
    bots = load_bots()
    bot = next((b for b in bots if b.get("id") == bot_id), None)

    if not bot:
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    data = request.get_json(silent=True) or {}
    env = data.get("env")

    if not isinstance(env, dict):
        return jsonify(error="환경변수 형식이 올바르지 않습니다."), 400

    for key, value in env.items():
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        ):
            return jsonify(error="환경변수 이름이 올바르지 않습니다."), 400

        if not isinstance(value, str):
            return jsonify(error="환경변수 값은 문자열이어야 합니다."), 400
        if len(value) > 4096:
            return jsonify(error="환경변수 값은 4,096자 이하만 가능합니다."), 400

    if len(env) > 100:
        return jsonify(error="환경변수는 최대 100개까지 등록할 수 있습니다."), 400

    bot["env"] = env
    save_bots(bots)

    if is_running(bot_id):
        return jsonify(
            message="환경변수를 저장했습니다. 재실행 후 적용됩니다."
        )

    return jsonify(message="환경변수를 저장했습니다.")


@app.route("/api/download/<bot_id>")
def api_download(bot_id):
    bot = get_bot(bot_id)
    folder = bot_folder(bot_id)

    if not bot or not folder.is_dir():
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    memory_file = io.BytesIO()

    try:
        with zipfile.ZipFile(
            memory_file, "w", zipfile.ZIP_DEFLATED
        ) as archive:

            for current, dirs, files in os.walk(folder, followlinks=False):
                current_path = Path(current)

                dirs[:] = [
                    d for d in dirs
                    if not (current_path / d).is_symlink()
                ]

                for filename in files:
                    path = current_path / filename

                    if path.is_symlink() or not path.is_file():
                        continue

                    archive.write(
                        path,
                        path.relative_to(folder).as_posix()
                    )

        memory_file.seek(0)

        safe_name = re.sub(
            r"[^A-Za-z0-9가-힣_-]",
            "_",
            bot.get("name", "bot")
        )

        return send_file(
            memory_file,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"{safe_name}_code.zip"
        )

    except Exception as e:
        return jsonify(error=str(e)), 500


@app.route("/api/start/<bot_id>", methods=["POST"])
def api_start(bot_id):
    ok, message = start_bot(bot_id)

    return (
        jsonify(message=message) if ok else jsonify(error=message),
        200 if ok else 400
    )


@app.route("/api/stop/<bot_id>", methods=["POST"])
def api_stop(bot_id):
    ok, message = stop_bot(bot_id)

    return (
        jsonify(message=message) if ok else jsonify(error=message),
        200 if ok else 400
    )


@app.route("/api/log/<bot_id>")
def api_log(bot_id):
    if not get_bot(bot_id):
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    path = log_path(bot_id)

    if not path.exists():
        return jsonify(log="")

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 30000))
            return jsonify(log=f.read())

    except Exception as e:
        return jsonify(error=str(e)), 500


@app.route("/api/preview/<bot_id>")
def api_preview(bot_id):
    if not get_bot(bot_id):
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    return jsonify(errors=inspect_bot(bot_id))


@app.route("/api/files/<bot_id>")
def api_files(bot_id):
    try:
        return jsonify(files=list_bot_files(bot_id))
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/file/<bot_id>")
def api_read_file(bot_id):
    try:
        path = safe_bot_file(bot_id, request.args.get("path", ""))

        if not path.is_file():
            return jsonify(error="파일을 찾을 수 없습니다."), 404

        if path.stat().st_size > MAX_TEXT_FILE:
            return jsonify(error="파일이 너무 큽니다. 최대 512KB입니다."), 400

        raw = path.read_bytes()

        if b"\x00" in raw:
            return jsonify(error="텍스트 파일만 편집할 수 있습니다."), 400

        return jsonify(content=raw.decode("utf-8"))

    except UnicodeDecodeError:
        return jsonify(error="UTF-8 텍스트 파일만 편집할 수 있습니다."), 400

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/file/<bot_id>", methods=["POST"])
def api_save_file(bot_id):
    try:
        if is_running(bot_id):
            raise ValueError("파일을 수정하려면 봇을 먼저 중지해 주세요.")

        data = request.get_json(silent=True) or {}
        path_value = data.get("path")
        content = data.get("content")

        if not isinstance(content, str):
            raise ValueError("파일 내용이 올바르지 않습니다.")

        raw = content.encode("utf-8")

        if len(raw) > MAX_TEXT_FILE:
            raise ValueError("파일은 512KB 이하만 저장할 수 있습니다.")

        if "\x00" in content:
            raise ValueError("텍스트 파일에 사용할 수 없는 문자가 있습니다.")

        path = safe_bot_file(bot_id, path_value)

        if path.exists() and not path.is_file():
            raise ValueError("파일이 아닌 경로입니다.")

        path.parent.mkdir(parents=True, exist_ok=True)
        safe_bot_file(bot_id, path_value).write_bytes(raw)

        return jsonify(message="파일을 저장했습니다.")

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/file/<bot_id>", methods=["DELETE"])
def api_delete_file(bot_id):
    try:
        if is_running(bot_id):
            raise ValueError("파일을 삭제하려면 봇을 먼저 중지해 주세요.")

        data = request.get_json(silent=True) or {}
        path = safe_bot_file(bot_id, data.get("path"))

        if not path.is_file():
            return jsonify(error="파일을 찾을 수 없습니다."), 404

        path.unlink()
        return jsonify(message="파일을 삭제했습니다.")

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/delete/<bot_id>", methods=["POST"])
def api_delete(bot_id):
    if not get_bot(bot_id):
        return jsonify(error="봇을 찾을 수 없습니다."), 404

    if is_running(bot_id):
        ok, message = stop_bot(bot_id)

        if not ok:
            return jsonify(error="봇 중지에 실패했습니다: " + message), 400

    shutil.rmtree(bot_folder(bot_id), ignore_errors=True)

    log_file = log_path(bot_id)

    if log_file.exists():
        log_file.unlink()

    save_bots([b for b in load_bots() if b.get("id") != bot_id])

    return jsonify(message="봇을 삭제했습니다.")


# =====================================
# 웹사이트 API
# =====================================

@app.route("/api/websites")
def api_websites():
    return jsonify(websites=list_websites())


@app.route("/api/websites/add", methods=["POST"])
def api_add_website():
    upload = request.files.get("file")

    if not upload:
        return jsonify(error="ZIP 파일을 선택해 주세요."), 400

    filename = upload.filename or ""

    if not filename.lower().endswith(".zip"):
        return jsonify(error="ZIP 파일만 업로드할 수 있습니다."), 400

    site_id = uuid.uuid4().hex[:12]
    folder = website_folder(site_id)

    try:
        folder.mkdir(parents=True, exist_ok=False)
        extract_zip(upload, folder)

        index_file = folder / "index.html"

        if not index_file.is_file():
            children = list(folder.iterdir())

            if (
                len(children) == 1
                and children[0].is_dir()
                and (children[0] / "index.html").is_file()
            ):
                nested = children[0]

                for item in nested.iterdir():
                    shutil.move(str(item), str(folder / item.name))

                nested.rmdir()

        if not (folder / "index.html").is_file():
            raise ValueError(
                "ZIP 파일 안에 index.html이 필요합니다."
            )

        name = Path(filename).stem[:40] or "Website"
        sites = load_websites()

        sites.append({
            "id": site_id,
            "name": name,
            "created": time.time()
        })

        save_websites(sites)

        return jsonify(
            message="웹사이트 업로드가 완료되었습니다.",
            id=site_id,
            url=f"/site/{site_id}/"
        )

    except Exception as e:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(error=str(e)), 400


@app.route("/api/websites/delete/<site_id>", methods=["POST"])
def api_delete_website(site_id):
    site = get_website(site_id)

    if not site:
        return jsonify(error="웹사이트를 찾을 수 없습니다."), 404

    shutil.rmtree(website_folder(site_id), ignore_errors=True)

    save_websites([
        s for s in load_websites()
        if s.get("id") != site_id
    ])

    return jsonify(message="웹사이트를 삭제했습니다.")


# =====================================
# SQLITE API
# =====================================

@app.route("/api/sqlite")
@serialized_sqlite
def api_sqlite_list():
    return jsonify(databases=list_databases())


@app.route("/api/sqlite/create", methods=["POST"])
@serialized_sqlite
def api_sqlite_create():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()

    if not valid_db_name(name):
        return jsonify(
            error="이름은 영문, 숫자, 밑줄, 하이픈으로 1~40자여야 합니다."
        ), 400

    databases = load_json(DATA / "sqlite.json")

    if any(d.get("name", "").lower() == name.lower() for d in databases):
        return jsonify(error="이미 같은 이름의 데이터베이스가 있습니다."), 400

    db_id = uuid.uuid4().hex[:12]
    path = db_path(db_id)

    try:
        connection = sqlite3.connect(str(path))
        connection.close()

        databases.append({
            "id": db_id,
            "name": name,
            "created": time.time()
        })

        save_json(DATA / "sqlite.json", databases)

        return jsonify(
            message="데이터베이스를 생성했습니다.",
            id=db_id
        )

    except Exception as e:
        path.unlink(missing_ok=True)
        return jsonify(error=str(e)), 400


@app.route("/api/sqlite/delete/<db_id>", methods=["POST"])
@serialized_sqlite
def api_sqlite_delete(db_id):
    try:
        item, path = get_database(db_id)

        path.unlink()

        save_json(
            DATA / "sqlite.json",
            [d for d in load_json(DATA / "sqlite.json")
             if d.get("id") != db_id]
        )

        return jsonify(message="데이터베이스를 삭제했습니다.")

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/sqlite/<db_id>/tables")
@serialized_sqlite
def api_sqlite_tables(db_id):
    try:
        item, path = get_database(db_id)
        connection = connect_database(path)

        rows = connection.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type='table'
              AND name NOT LIKE 'sqlite_%'
            ORDER BY name
        """).fetchall()

        connection.close()

        return jsonify(
            name=item.get("name"),
            tables=[row["name"] for row in rows]
        )

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/sqlite/<db_id>/table")
@serialized_sqlite
def api_sqlite_table(db_id):
    try:
        item, path = get_database(db_id)
        table_name = request.args.get("name", "")

        connection = connect_database(path)

        exists = connection.execute("""
            SELECT name FROM sqlite_master
            WHERE type='table' AND name=? AND name NOT LIKE 'sqlite_%'
        """, (table_name,)).fetchone()

        if not exists:
            connection.close()
            return jsonify(error="테이블을 찾을 수 없습니다."), 404

        escaped = '"' + table_name.replace('"', '""') + '"'

        cursor = connection.execute(
            f"SELECT * FROM {escaped} LIMIT 200"
        )

        columns = [description[0] for description in cursor.description]
        rows = [
            {key: value for key, value in dict(row).items()}
            for row in cursor.fetchall()
        ]

        connection.close()

        return jsonify(columns=columns, rows=rows)

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/sqlite/<db_id>/query", methods=["POST"])
@serialized_sqlite
def api_sqlite_query(db_id):
    connection = None

    try:
        item, path = get_database(db_id)
        data = request.get_json(silent=True) or {}
        sql = data.get("sql")

        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("SQL 명령어를 입력해 주세요.")

        if len(sql) > 20000:
            raise ValueError("SQL 명령어는 20,000자 이하만 가능합니다.")

        connection = connect_database(path)
        cursor = connection.execute(sql)

        if cursor.description:
            columns = [d[0] for d in cursor.description]
            rows = [
                {key: value for key, value in dict(row).items()}
                for row in cursor.fetchmany(500)
            ]

            connection.commit()

            return jsonify(
                message=f"조회 완료: {len(rows)}개 행",
                columns=columns,
                rows=rows
            )

        connection.commit()

        return jsonify(
            message=f"SQL 실행 완료. 변경된 행: {cursor.rowcount}"
        )

    except Exception as e:
        if connection:
            connection.rollback()

        return jsonify(error=str(e)), 400

    finally:
        if connection:
            connection.close()


@app.route("/api/sqlite/backup/<db_id>")
@serialized_sqlite
def api_sqlite_backup(db_id):
    try:
        item, path = get_database(db_id)

        # 실행 중인 DB 파일을 그대로 복사하면 WAL 상태에 따라 백업이 불완전할 수 있음.
        memory = io.BytesIO()
        with sqlite_lock:
            source = sqlite3.connect(str(path), timeout=20)
            target = sqlite3.connect(":memory:")
            try:
                source.backup(target)
                target.commit()
                memory.write(target.serialize())
            finally:
                target.close()
                source.close()
        memory.seek(0)
        return send_file(
            memory,
            mimetype="application/x-sqlite3",
            as_attachment=True,
            download_name=f"{item['name']}.db"
        )

    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/api/sqlite/restore/<db_id>", methods=["POST"])
@serialized_sqlite
def api_sqlite_restore(db_id):
    try:
        item, path = get_database(db_id)
        upload = request.files.get("file")

        if not upload:
            raise ValueError("복구할 .db 파일을 선택해 주세요.")

        if not (upload.filename or "").lower().endswith(".db"):
            raise ValueError(".db 파일만 복구할 수 있습니다.")

        raw = upload.read()

        if len(raw) > MAX_UPLOAD:
            raise ValueError("백업 파일이 너무 큽니다.")

        if not raw.startswith(b"SQLite format 3\x00"):
            raise ValueError("올바른 SQLite 데이터베이스 파일이 아닙니다.")

        temp_path = path.with_suffix(".restore")
        temp_path.write_bytes(raw)

        test = sqlite3.connect(str(temp_path), timeout=20)
        try:
            check = test.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                raise ValueError("데이터베이스 파일 검사에 실패했습니다.")
        finally:
            test.close()

        with sqlite_lock:
            # 교체 전 기존 파일을 임시 백업하고, 교체 실패 시 원상복구.
            previous = path.with_suffix(".previous")
            if path.exists():
                shutil.copy2(path, previous)
            try:
                os.replace(temp_path, path)
                previous.unlink(missing_ok=True)
            except Exception:
                if previous.exists():
                    os.replace(previous, path)
                raise

        return jsonify(message="데이터베이스 복구가 완료되었습니다.")

    except Exception as e:
        try:
            temp_path = db_path(db_id).with_suffix(".restore")
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass

        return jsonify(error=str(e)), 400


# =====================================
# 웹사이트 접속
# =====================================

@app.route("/site/<site_id>/")
def website_index(site_id):
    site = get_website(site_id)

    if not site:
        abort(404)

    folder = website_folder(site_id)

    if not (folder / "index.html").is_file():
        abort(404)

    return send_from_directory(folder, "index.html")


@app.route("/site/<site_id>/<path:filename>")
def website_file(site_id, filename):
    site = get_website(site_id)

    if not site:
        abort(404)

    folder = website_folder(site_id)

    try:
        path = safe_path(folder, filename)

        if not path.is_file():
            abort(404)

        return send_from_directory(
            folder,
            path.relative_to(folder).as_posix()
        )

    except ValueError:
        abort(404)


# =====================================
# 호스팅 환경 리소스 모니터링
# =====================================

_host_stats_history = {"cpu": [], "ram": [], "disk": []}
_previous_process_cpu = None
_previous_process_time = None


def _bytes_in(folder):
    total = 0
    try:
        for root, dirs, files in os.walk(str(folder), followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            for name in files:
                path = Path(root) / name
                try:
                    if not path.is_symlink(): total += path.stat().st_size
                except OSError: pass
    except OSError: pass
    return total


def _largest_file(folder):
    best = {"name": "파일 없음", "size": 0}
    try:
        for root, dirs, files in os.walk(str(folder), followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            for name in files:
                path = Path(root) / name
                try:
                    if path.is_symlink(): continue
                    size = path.stat().st_size
                    if size > best["size"]:
                        best = {"name": str(path.relative_to(folder)), "size": size}
                except OSError: pass
    except OSError: pass
    return best


def _process_cpu_percent():
    global _previous_process_cpu, _previous_process_time
    try:
        with open("/proc/self/stat", "r", encoding="utf-8") as f:
            fields = f.read().split()
        ticks = int(fields[13]) + int(fields[14])
        now = time.monotonic()
        clock_ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        percent = 0.0
        if _previous_process_cpu is not None and _previous_process_time is not None:
            elapsed = max(0.001, now - _previous_process_time)
            percent = ((ticks - _previous_process_cpu) / clock_ticks) / elapsed * 100
        _previous_process_cpu, _previous_process_time = ticks, now
        return round(max(0.0, min(100.0, percent)), 1)
    except Exception:
        return None


def _process_ram():
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return None


def _host_resource_snapshot():
    # CPU/RAM are measured for the MY HOST Flask process, not the whole phone.
    cpu_percent = _process_cpu_percent()
    ram_used = _process_ram()
    ram_total = None
    try:
        for limit_path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
            candidate = Path(limit_path)
            if candidate.exists():
                raw = candidate.read_text(encoding="utf-8").strip()
                if raw != "max":
                    limit = int(raw)
                    if 0 < limit < (1 << 60):
                        ram_total = limit
                        break
    except Exception:
        ram_total = None
    ram_percent = (ram_used / ram_total * 100) if ram_used is not None and ram_total else None
    # Storage is counted only inside MY HOST's uploaded-website directory.
    disk_used = _bytes_in(WEBSITES)
    largest_storage = _largest_file(WEBSITES)
    ram_largest = {"name": "MY HOST Flask 프로세스", "size": ram_used or 0}
    cache_bytes = _bytes_in(CACHE_DIR)
    data_bytes = sum(_bytes_in(x) for x in (BOTS, WEBSITES, SQLITE_DIR, LOGS))
    sessions = 1 + sum(1 for proc in processes.values() if proc and proc.poll() is None)
    # CPU is a percentage, so the combined byte total is RAM + hosted website files.
    combined_bytes = (ram_used or 0) + disk_used
    return {
        "cpu": cpu_percent,
        "ram": round(ram_percent, 1) if ram_percent is not None else None,
        "ram_used": ram_used, "ram_total": ram_total,
        "disk": None,
        "disk_used": disk_used, "disk_total": None,
        "largest_cpu": "MY HOST Flask 프로세스 (CPU 사용률 기준)",
        "largest_ram": ram_largest,
        "largest_storage": largest_storage,
        "cache_bytes": cache_bytes,
        "data_bytes": data_bytes,
        "sessions": sessions,
        "combined_bytes": combined_bytes,
        "timestamp": time.strftime("%H:%M:%S")
    }


@app.route("/api/host-stats")
def host_stats():
    snap = _host_resource_snapshot()
    for key in ("cpu", "ram", "disk"):
        value = snap.get(key)
        if value is not None:
            _host_stats_history[key].append({"time": snap["timestamp"], "value": value})
            _host_stats_history[key] = _host_stats_history[key][-8:]
    snap["logs"] = _host_stats_history
    return jsonify(snap)


@app.route("/api/host-cache/clear", methods=["POST"])
def clear_host_cache():
    try:
        if CACHE_DIR.exists(): shutil.rmtree(CACHE_DIR)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)), 500


@app.route("/api/host-data/delete", methods=["POST"])
def delete_host_data():
    try:
        # Stop hosted bot processes before removing their files.
        for bot_id, proc in list(processes.items()):
            try:
                if proc and proc.poll() is None:
                    proc.terminate()
                    try: proc.wait(timeout=3)
                    except subprocess.TimeoutExpired: proc.kill()
            except Exception: pass
        processes.clear()
        for folder in (BOTS, WEBSITES, SQLITE_DIR, LOGS):
            if folder.exists(): shutil.rmtree(folder)
            folder.mkdir(parents=True, exist_ok=True)
        for file_path in (BOT_DB, WEB_DB):
            try: file_path.unlink(missing_ok=True)
            except Exception: pass
        save_bots([])
        save_websites([])
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)), 500


# =====================================
# 오류 처리
# =====================================

@app.errorhandler(413)
def upload_too_large(error):
    return jsonify(
        error="업로드 파일은 최대 50MB까지 가능합니다."
    ), 413


# =====================================
# 실행
# =====================================

if __name__ == "__main__":
    print("================================")
    print(" MY HOST 시작")
    print(" http://127.0.0.1:5000")
    print("================================")

    restore_bots()

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        use_reloader=False
    )
