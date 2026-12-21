# -*- coding: utf-8 -*-
"""
和思易景区批量安装工具 (Web 版)
Python 后端: HTTP 服务 + 真并行 adb 安装 + 实时状态

运行:  python server.py   (或双击 启动.bat)
前端:  http://127.0.0.1:8765/
"""
import os
import io
import sys
import re
import time
import json
import shlex
import shutil
import struct
import zipfile
import urllib.parse
import urllib.request
import hashlib
import subprocess
import tempfile
import threading
import concurrent.futures
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 用 --noconsole 打包时没有标准流，print() 会直接抛异常，这里兜底
class _NullWriter(object):
    def write(self, *a):
        return 0

    def flush(self):
        pass

    def isatty(self):
        return False


if sys.stdout is None:
    sys.stdout = _NullWriter()
if sys.stderr is None:
    sys.stderr = _NullWriter()

# --noconsole 打包后本进程没有控制台，任何控制台子进程（adb / netstat / taskkill）
# 都会自己新建一个黑窗闪一下。前端定时刷新设备会反复调 adb，于是黑框一直闪。
# 统一给所有 subprocess 加 CREATE_NO_WINDOW，一次解决。
if os.name == "nt":
    _CREATE_NO_WINDOW = 0x08000000
    _popen_init = subprocess.Popen.__init__

    def _popen_no_window(self, *args, **kwargs):
        try:
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | _CREATE_NO_WINDOW
        except (TypeError, ValueError):
            pass
        return _popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _popen_no_window

if getattr(sys, "frozen", False):
    # PyInstaller 打包后：exe 所在目录 = 项目根目录（APK 在此）
    _EXE_DIR = os.path.dirname(sys.executable)
    _WEB = os.path.join(_EXE_DIR, "web")
    # 优先用 exe 同级的 web 目录（可写、可更新）；不存在则回退到打包内置
    BASE_DIR = _WEB if os.path.isdir(_WEB) else os.path.join(getattr(sys, "_MEIPASS", _EXE_DIR), "web")
    PROJECT_DIR = _EXE_DIR
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    PROJECT_DIR = os.path.dirname(BASE_DIR)

HOST = "127.0.0.1"
PORT = 8765

# ---------- 版本 / 在线更新 ----------
VERSION_FILE = os.path.join(PROJECT_DIR, "version.json")
UPDATE_REPO = "qq398768650/sygg-adb-tool"
UPDATE_BRANCH = "main"
# 多个下载源，逐个尝试（GitHub 直连在国内常被墙，用镜像兜底）
UPDATE_MIRRORS = [
    "https://ghfast.top/https://raw.githubusercontent.com/%s/%s" % (UPDATE_REPO, UPDATE_BRANCH),
    "https://gh-proxy.com/https://raw.githubusercontent.com/%s/%s" % (UPDATE_REPO, UPDATE_BRANCH),
    "https://cdn.jsdelivr.net/gh/%s@%s" % (UPDATE_REPO, UPDATE_BRANCH),
    "https://raw.githubusercontent.com/%s/%s" % (UPDATE_REPO, UPDATE_BRANCH),
]


def _md5_file(path):
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def read_local_version():
    try:
        with open(VERSION_FILE, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def ver_tuple(v):
    """把 'v0.1.5' / '0.1.5' 这类语义化版本转成可比较的元组 (0,1,5)。
    只认「主.次.修订」；其它（例如旧的时间戳版本号）一律当作 (0,0,0)，
    避免某个镜像缓存了旧版 version.json 时被误判成最高版本。"""
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(v).strip())
    if not m:
        return (0, 0, 0)
    return tuple(int(x) for x in m.groups())


def fetch_remote_version(timeout=20):
    """用 Windows 自带 curl.exe 拉远端 version.json，取所有镜像里版本号最高的一份。

    不能只认第一个能用的镜像：刚发布后 ghfast 等镜像常还缓存着旧清单，
    会表现为「发现新版本 v1.0.1（当前 v1.0.1）」甚至把客户端拉回旧版。
    """
    import tempfile
    tmp = os.path.join(tempfile.gettempdir(), "sygg_adb_version.json")
    curl = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
    if not os.path.isfile(curl):
        curl = "curl.exe"
    last_err = "网络不可用"
    ts = int(time.time())   # 时间戳绕过镜像缓存（刚发布时镜像可能还缓存着旧版）
    best = None
    for base in UPDATE_MIRRORS:
        try:
            os.remove(tmp)
        except OSError:
            pass
        try:
            subprocess.run([curl, "-fsSL", "--connect-timeout", "5", "--max-time", str(timeout),
                            "-o", tmp, base + "/version.json?t=%d" % ts],
                           capture_output=True, timeout=timeout + 10)
        except Exception as e:
            last_err = str(e)
            continue
        if not (os.path.isfile(tmp) and os.path.getsize(tmp) > 0):
            last_err = "镜像无响应"
            continue
        try:
            with open(tmp, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception as e:
            last_err = str(e)
            continue
        if not isinstance(data, dict):
            continue
        if best is None or ver_tuple(data.get("version", "")) > ver_tuple(best.get("version", "")):
            best = data
    if best is not None:
        return best
    raise RuntimeError("无法获取远端版本：%s" % last_err)


# ---------- 在线更新（拉起独立副本跑 updater.py，本进程退出让位） ----------
# 启动时静默查到的远端版本（只用于提示，不会自动更新）
REMOTE_UPDATE = {"checked": False, "at": 0.0, "local": "", "remote": "",
                 "has": False, "notes": ""}

UPDATE_PROGRESS_FILE = os.path.join(PROJECT_DIR, ".update.progress.json")
UPDATE_LOG_FILE = os.path.join(PROJECT_DIR, ".update.log")
UPDATE_STATE = {"running": False, "done": True, "ok": False, "rc": None,
                "deferred": False, "error": "", "started": 0.0}


def _read_update_progress():
    """读取更新器写出的进度 JSON（不存在/写了一半时返回 None）。"""
    try:
        with open(UPDATE_PROGRESS_FILE, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def _read_update_log(limit=6000):
    try:
        with open(UPDATE_LOG_FILE, "r", encoding="utf-8-sig", errors="replace") as f:
            return f.read()[-limit:]
    except Exception:
        return ""


def _pyi_clean_env():
    """剔除 PyInstaller 的 _PYI_* 变量。

    否则 bootloader 会误以为自己是被父进程拉起的子进程而直接退出
    （历史上表现为「重启后没反应」）。
    """
    return {k: v for k, v in os.environ.items()
            if not k.upper().startswith("_PYI") and k.upper() != "_MEIPASS2"}


DETACHED = 0x00000008 | 0x08000000   # DETACHED_PROCESS | CREATE_NO_WINDOW


def _spawn_detached(cmd):
    """完全脱离本进程地启动（本进程退出不会带走它）。"""
    return subprocess.Popen(cmd, cwd=PROJECT_DIR, env=_pyi_clean_env(), close_fds=True,
                            creationflags=DETACHED,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _copy_self_to_temp(tag):
    """把当前 exe 复制到 %TEMP%，返回副本路径；源码模式返回 None。"""
    if not getattr(sys, "frozen", False):
        return None
    dst = os.path.join(tempfile.gettempdir(), "sygg_updater_%s_%d.exe" % (tag, os.getpid()))
    try:
        shutil.copy2(sys.executable, dst)
        return dst
    except OSError:
        return None


def _updater_cmd():
    """构造「用副本跑更新器」的命令行。

    frozen：把自身复制到 %TEMP% 再以 --update 跑，副本不占用项目目录的
    launcher.exe，替换时不会被文件锁拦住；源码模式：直接用当前 python 跑 updater.py。
    """
    if getattr(sys, "frozen", False):
        copy = _copy_self_to_temp("upd")
        if not copy:
            return None
        return [copy, "--update", "--root", PROJECT_DIR, "--wait-pid", str(os.getpid())]
    return [sys.executable, os.path.join(BASE_DIR, "updater.py"), "--root", PROJECT_DIR,
            "--wait-pid", str(os.getpid())]


def _watch_update_ready():
    """盯着更新器：它要替换 launcher.exe 时会写 .update.ready，这时本进程才退出让位。

    不需要替换主程序时（比如只更新了前端文件）本进程留在原地继续服务，
    用户看到进度条走完、刷新页面即可，不会白断一次。
    """
    ready = os.path.join(PROJECT_DIR, ".update.ready")
    deadline = time.time() + 1800
    while time.time() < deadline:
        time.sleep(0.4)
        if os.path.isfile(ready):
            try:
                os.remove(ready)
            except OSError:
                pass
            threading.Timer(0.3, lambda: os._exit(0)).start()
            return
        st = _read_update_progress()
        if st and st.get("phase") in ("done", "uptodate", "error", "offline"):
            ok = st.get("phase") in ("done", "uptodate")
            with LOCK:
                UPDATE_STATE.update({"running": False, "done": True, "ok": ok,
                                     "deferred": False,
                                     "error": "" if ok else (st.get("msg") or "更新失败")})
            return
    with LOCK:
        UPDATE_STATE.update({"running": False, "done": True, "ok": False,
                             "error": "更新超时"})


def auto_check_update(delay=5.0):
    """启动后台自动检查一次更新：只有远端版本更高时才触发自更新。

    以前这一步是 启动.bat 在拉起 launcher 之前做的；现在 bat 只剩启动，
    更新挪进程序自己，用户不点按钮也能拿到新版。
    """
    time.sleep(delay)
    try:
        local = (read_local_version() or {}).get("version") or ""
        remote = fetch_remote_version(timeout=12) or {}
        rv = remote.get("version") or ""
        REMOTE_UPDATE.update({"checked": True, "at": time.time(), "local": local,
                              "remote": rv, "notes": remote.get("notes") or "",
                              "has": bool(rv and ver_tuple(rv) > ver_tuple(local))})
    except Exception:
        pass


def start_self_update():
    """启动自更新进程，本进程随后由调用方退出。返回 (ok, error)。

    和旧实现的区别：更新不再跑在服务进程里。服务进程先退出、把 launcher.exe
    让出来，独立副本才能直接覆盖它，更新完再拉起新版——一次点完就生效。
    """
    with LOCK:
        if UPDATE_STATE["running"]:
            return False, "更新正在进行中"
        UPDATE_STATE.update({"running": True, "done": False, "ok": False, "rc": None,
                             "deferred": False, "error": "", "started": time.time()})
    for p in (UPDATE_PROGRESS_FILE, UPDATE_LOG_FILE):
        try:
            os.remove(p)
        except OSError:
            pass
    cmd = _updater_cmd()
    if not cmd:
        with LOCK:
            UPDATE_STATE.update({"running": False, "done": True, "ok": False,
                                 "error": "无法创建更新器副本"})
        return False, "无法创建更新器副本"
    try:
        _spawn_detached(cmd)
    except Exception as e:
        with LOCK:
            UPDATE_STATE.update({"running": False, "done": True, "ok": False, "error": str(e)})
        return False, str(e)
    threading.Thread(target=_watch_update_ready, daemon=True).start()
    return True, ""

# ---------- APK 包名 / 启动 Activity 解析（纯 Python 解析二进制 AndroidManifest.xml，不依赖 aapt） ----------
def _axml_strings(data, base):
    """解析 AXML 字符串池 chunk，返回字符串列表；失败返回 None。"""
    t, hs, _sz = struct.unpack_from("<HHI", data, base)
    if t != 0x0001:
        return None
    str_count, _style_count, flags, strings_start, _styles_start = \
        struct.unpack_from("<IIIII", data, base + 8)
    utf8 = bool(flags & 0x100)
    offsets = struct.unpack_from("<%dI" % str_count, data, base + hs)
    out = []
    for off in offsets:
        p = base + strings_start + off
        try:
            if utf8:
                n = data[p]
                if n & 0x80:
                    n = ((n & 0x7F) << 8) | data[p + 1]
                    p += 2
                else:
                    p += 1
                m = data[p]                      # 第二个长度 = UTF-8 字节数
                if m & 0x80:
                    m = ((m & 0x7F) << 8) | data[p + 1]
                    p += 2
                else:
                    p += 1
                out.append(data[p:p + m].decode("utf-8", "replace"))
            else:
                n = struct.unpack_from("<H", data, p)[0]
                if n & 0x8000:
                    n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p + 2)[0]
                    p += 4
                else:
                    p += 2
                out.append(data[p:p + n * 2].decode("utf-16-le", "replace"))
        except Exception:
            out.append("")
    return out


def _axml_element(data, pos, strings):
    """解析一个 START_ELEMENT chunk，返回 (元素名, {属性名: 值})。
    注：元素 chunk 的 headerSize 通常为 16（Chunk头 8 + lineNumber 4 + comment 4），
    attributeStart 是相对 attrExt 结构（即 pos + headerSize）的偏移。"""
    _t, hs, _sz = struct.unpack_from("<HHI", data, pos)
    name_idx = struct.unpack_from("<I", data, pos + 20)[0]
    attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + 24)
    name = strings[name_idx] if name_idx < len(strings) else ""
    attrs = {}
    apos = pos + hs + attr_start
    for _ in range(attr_count):
        a_ns, a_name, a_raw = struct.unpack_from("<III", data, apos)
        _v_size, _v_res0, v_type, v_data = struct.unpack_from("<HBBI", data, apos + 12)
        key = strings[a_name] if a_name < len(strings) else ""
        if a_raw != 0xFFFFFFFF and a_raw < len(strings):
            val = strings[a_raw]
        elif v_type == 0x03 and v_data < len(strings):
            val = strings[v_data]
        elif v_type == 0x10:
            val = str(v_data)
        elif v_type == 0x12:
            val = "true" if v_data else "false"
        else:
            val = ""
        attrs[key] = val
        apos += attr_size
    return name, attrs


def _axml_application_label(data):
    """从 AndroidManifest.xml 读 <application android:label>。

    返回 (字面量, 资源id)：label 写成字符串时直接给字面量；写成 @string/app_name 时
    只能拿到资源 id，要再查 resources.arsc（见 _arsc_resolve_string）。
    """
    try:
        strings = None
        pos = 8
        while pos + 8 <= len(data):
            t, hs, sz = struct.unpack_from("<HHI", data, pos)
            if sz <= 0:
                break
            if t == 0x0001:
                strings = _axml_strings(data, pos)
            elif t == 0x0102 and strings:
                name_idx = struct.unpack_from("<I", data, pos + 20)[0]
                name = strings[name_idx] if name_idx < len(strings) else ""
                if name == "application":
                    attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + 24)
                    apos = pos + hs + attr_start
                    for _ in range(attr_count):
                        _a_ns, a_name, a_raw = struct.unpack_from("<III", data, apos)
                        _vs, _vr, v_type, v_data = struct.unpack_from("<HBBI", data, apos + 12)
                        key = strings[a_name] if a_name < len(strings) else ""
                        if key == "label":
                            if a_raw != 0xFFFFFFFF and a_raw < len(strings):
                                s = strings[a_raw]
                                if s:
                                    return s, 0
                            if v_type == 0x03 and v_data < len(strings):
                                s = strings[v_data]
                                if s:
                                    return s, 0
                            if v_type == 0x01:
                                return "", v_data
                        apos += attr_size
                    return "", 0
            pos += sz
    except Exception:
        pass
    return "", 0


def _arsc_resolve_string(arsc, res_id, _depth=0):
    """在 resources.arsc 里按资源 id 取字符串（0x7f0e0001 → "沈阳故宫"）。

    只实现 label 需要的那点：ResTable → package → type chunk → entry → Res_value(STRING)。
    优先默认 config（locale 为空），没有就取第一个命中的语言。
    """
    if not arsc or not res_id or _depth > 3:
        return ""
    try:
        target_pkg = (res_id >> 24) & 0xFF
        target_type = (res_id >> 16) & 0xFF
        target_entry = res_id & 0xFFFF
        # ResTable_header 是 12 字节（type/headerSize/size/packageCount），子 chunk 从 headerSize 开始；
        # 不是 AXML 的 8 字节 —— 用 8 会读到字符串池中间。
        pos = struct.unpack_from("<H", arsc, 2)[0]
        if pos < 12:
            pos = 12
        global_strings = None
        found = ""
        while pos + 8 <= len(arsc):
            t, hs, sz = struct.unpack_from("<HHI", arsc, pos)
            if sz <= 0:
                break
            if t == 0x0001 and global_strings is None:
                global_strings = _axml_strings(arsc, pos)
            elif t == 0x0200:
                pkg_id = struct.unpack_from("<I", arsc, pos + 8)[0]
                if pkg_id == target_pkg:
                    p = pos + hs
                    end = pos + sz
                    while p + 8 <= end:
                        ct, chs, csz = struct.unpack_from("<HHI", arsc, p)
                        if csz <= 0:
                            break
                        if ct == 0x0201 and arsc[p + 8] == target_type:
                            entry_count = struct.unpack_from("<I", arsc, p + 12)[0]
                            entries_start = struct.unpack_from("<I", arsc, p + 16)[0]
                            if target_entry < entry_count:
                                off = struct.unpack_from("<I", arsc, p + chs + target_entry * 4)[0]
                                if off != 0xFFFFFFFF:
                                    ep = p + entries_start + off
                                    esize = struct.unpack_from("<H", arsc, ep)[0]
                                    # Res_value: uint16 size / uint8 res0 / uint8 dataType / uint32 data
                                    # 所以 dataType 在 value 起点 + 3（不是 +2，+2 是 res0）
                                    vtype = arsc[ep + esize + 3]
                                    vdata = struct.unpack_from("<I", arsc, ep + esize + 4)[0]
                                    val = ""
                                    if vtype == 0x03 and global_strings and vdata < len(global_strings):
                                        val = global_strings[vdata]
                                    elif vtype == 0x01:
                                        val = _arsc_resolve_string(arsc, vdata, _depth + 1)
                                    if val:
                                        # 默认语言（config locale 为空）优先，其他语言先记着
                                        cfg_size = struct.unpack_from("<I", arsc, p + 20)[0]
                                        is_default = True
                                        if cfg_size >= 10:
                                            # ResTable_config: size(4) mcc(2) mnc(2) language[2] …
                                            lang = arsc[p + 28:p + 30]
                                            is_default = (lang == b"\x00\x00")
                                        if is_default:
                                            return val
                                        if not found:
                                            found = val
                        p += csz
            pos += sz
        return found
    except Exception:
        return ""


def parse_apk_manifest(apk_path):
    """从 APK 里读出 (包名, 启动 Activity)。失败返回 (None, None)。
    处理 activity / activity-alias，识别带 MAIN + LAUNCHER 的那个。"""
    try:
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("AndroidManifest.xml")
    except Exception:
        return None, None
    if len(data) < 8:
        return None, None
    try:
        strings = None
        pkg = None
        launcher = None
        alias_act = None
        stack = []
        pos = 8
        while pos + 8 <= len(data):
            t, _hs, sz = struct.unpack_from("<HHI", data, pos)
            if sz <= 0:
                break
            if t == 0x0001:
                strings = _axml_strings(data, pos)
            elif t == 0x0102 and strings:
                name, attrs = _axml_element(data, pos, strings)
                node = {"name": name, "attrs": attrs, "main": False,
                        "cat_launcher": False, "has_launcher": False}
                if name == "action" and attrs.get("name") == "android.intent.action.MAIN" and stack:
                    stack[-1]["main"] = True
                elif name == "category" and attrs.get("name") == "android.intent.category.LAUNCHER" and stack:
                    stack[-1]["cat_launcher"] = True
                stack.append(node)
            elif t == 0x0103 and stack:
                node = stack.pop()
                if node["name"] == "intent-filter" and node["main"] and node["cat_launcher"] and stack:
                    stack[-1]["has_launcher"] = True
                elif node["name"] == "manifest":
                    pkg = node["attrs"].get("package") or pkg
                elif node["name"] == "activity" and node["has_launcher"] and not launcher:
                    launcher = node["attrs"].get("name")
                elif node["name"] == "activity-alias" and node["has_launcher"] and not alias_act:
                    alias_act = node["attrs"].get("targetActivity") or node["attrs"].get("name")
            pos += sz
        act = launcher or alias_act
        if act and pkg and act.startswith("."):
            act = pkg + act
        return pkg, act
    except Exception:
        return None, None


def parse_apk_permissions(apk_path):
    """从 APK 的 AndroidManifest.xml 读取声明的权限短名集合（如 READ_PHONE_STATE）。
    用于只授予应用真正声明的权限，避免对未声明权限 pm grant 触发 SecurityException。
    解析失败返回 None（调用方退回逐个尝试）。"""
    try:
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("AndroidManifest.xml")
    except Exception:
        return None
    if len(data) < 8:
        return None
    try:
        strings = None
        perms = set()
        pos = 8
        while pos + 8 <= len(data):
            t, _hs, sz = struct.unpack_from("<HHI", data, pos)
            if sz <= 0:
                break
            if t == 0x0001:
                strings = _axml_strings(data, pos)
            elif t == 0x0102 and strings:
                name, attrs = _axml_element(data, pos, strings)
                if name in ("uses-permission", "uses-permission-sdk-23"):
                    p = attrs.get("name") or ""
                    if p.startswith("android.permission."):
                        perms.add(p[len("android.permission."):])
            pos += sz
        return perms
    except Exception:
        return None


def parse_axml_device_admin(data):
    """从二进制 AndroidManifest（原始 bytes）里找 device-admin 接收器完整类名。

    判据：<receiver android:permission="android.permission.BIND_DEVICE_ADMIN">。
    解析失败返回 None。
    """
    if not data or len(data) < 8:
        return None
    try:
        strings = None
        pkg = None
        recv = None
        pos = 8
        while pos + 8 <= len(data):
            t, _hs, sz = struct.unpack_from("<HHI", data, pos)
            if sz <= 0:
                break
            if t == 0x0001:
                strings = _axml_strings(data, pos)
            elif t == 0x0102 and strings:
                name, attrs = _axml_element(data, pos, strings)
                if name == "manifest":
                    pkg = attrs.get("package") or pkg
                elif name == "receiver" and not recv:
                    if attrs.get("permission") == "android.permission.BIND_DEVICE_ADMIN":
                        recv = attrs.get("name") or None
            pos += sz
        if not recv:
            return None
        if recv.startswith("."):
            recv = (pkg or "") + recv
        elif "." not in recv and pkg:
            recv = pkg + "." + recv
        return recv or None
    except Exception:
        return None


def parse_apk_device_admin(apk_path):
    """从 APK 的 AndroidManifest.xml 里找 device-admin 的接收器完整类名。

    判据：<receiver android:permission="android.permission.BIND_DEVICE_ADMIN">。
    这是 dpm set-device-owner 需要的 ComponentName 后半段（不同景区包名不同，
    所以必须从 APK 里读，不能写死 com.hsy.sygg.ApkDeviceAdmin）。
    解析失败返回 None（调用方退回「包名.ApkDeviceAdmin」）。
    """
    try:
        with zipfile.ZipFile(apk_path) as z:
            data = z.read("AndroidManifest.xml")
    except Exception:
        return None
    return parse_axml_device_admin(data)


# ---------- adb 定位 ----------
def find_adb():
    p = shutil.which("adb")
    if p:
        return p
    cands = [
        os.path.join(PROJECT_DIR, "platform-tools", "adb.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
        os.path.expandvars(r"%USERPROFILE%\AppData\Local\Android\Sdk\platform-tools\adb.exe"),
        r"C:\Android\platform-tools\adb.exe",
        r"C:\Android\Sdk\platform-tools\adb.exe",
        r"D:\Android\Sdk\platform-tools\adb.exe",
        r"C:\Program Files\Android\platform-tools\adb.exe",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return "adb"

ADB = find_adb()


def find_scrcpy():
    """查找 scrcpy.exe：项目内 scrcpy/ 优先（保证分发即用），其次 PATH 与常见安装位置。"""
    cands = [
        os.path.join(PROJECT_DIR, "scrcpy", "scrcpy.exe"),
        os.path.join(PROJECT_DIR, "scrcpy.exe"),
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    p = shutil.which("scrcpy")
    if p:
        return p
    for c in [
        os.path.expandvars(r"%LOCALAPPDATA%\scrcpy\scrcpy.exe"),
        r"C:\scrcpy\scrcpy.exe",
        r"D:\scrcpy\scrcpy.exe",
        r"C:\Program Files\scrcpy\scrcpy.exe",
    ]:
        if os.path.exists(c):
            return c
    return ""


SCRCPY = find_scrcpy()


def launch_scrcpy(serial):
    """为指定设备启动 scrcpy 投屏窗口（独立进程，不阻塞网页）。

    默认带 --render-driver=opengl：
    - 部分机型（实测 RK3566 / Android 11）在 scrcpy 3.x 的 D3D 渲染路径下画面**全绿**，
      换 OpenGL 渲染即正常，所以优先用 opengl；
    - 声音默认转发（scrcpy 3.x 走 Android 11+ 的 playback capture，实测 rk3566 正常）。
      若某机型音频捕获失败，scrcpy 只会报错而画面照常，不影响投屏。
    OpenGL 不可用的老机器上 scrcpy 会立刻退出，此时自动回退到默认参数（D3D）再开一次。
    """
    exe = SCRCPY or find_scrcpy()
    if not exe:
        return False, "未找到 scrcpy.exe（可放到项目根目录 scrcpy\\ 下，或安装到 C:\\scrcpy）"
    try:
        env = dict(os.environ)
        env["ADB"] = ADB          # 复用本工具的 adb，避免两套 adb server 抢 5037 端口
        argv = [exe, "-s", serial, "--window-title", "投屏 - " + serial]

        def spawn(extra):
            return subprocess.Popen(
                argv + extra,
                cwd=os.path.dirname(exe) or None,
                env=env,
                creationflags=0x00000008,   # DETACHED_PROCESS：关掉网页也不影响投屏
            )

        proc = spawn(["--render-driver=opengl"])
        time.sleep(1.5)                     # 给 scrcpy 一点时间：起不来会立刻退出
        if proc.poll() is None:
            return True, ""
        spawn([])                           # OpenGL 不可用 → 回退默认参数
        return True, ""
    except Exception as e:
        return False, str(e)

# ---------- 全局状态 ----------
# status[serial] = {"serial":..., "state": "idle|running|done|error",
#                   "steps": [...], "logs": [...], "result": "OK/FAIL/RUNNING",
#                   "ok":n, "fail":n, "skip":n}
STATUS = {}
LOCK = threading.Lock()

MACMAP_FILE = os.path.join(BASE_DIR, "macmap.json")
MACMAP_LOCK = threading.Lock()   # 保护 macmap.json 读-改-写的原子性，防止并发丢记录

PREFS_FILE = os.path.join(BASE_DIR, "prefs.json")
PREFS_LOCK = threading.Lock()    # 上次填写的 WiFi 等界面配置，跨重启保留


def load_prefs():
    """读取上次保存的界面配置（wifi_ssid / wifi_pass），失败返回 {}。"""
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_prefs(wifi_ssid, wifi_pass):
    """记录本次填写的 WiFi，下次打开页面自动回填（不再还原成默认值）。"""
    with PREFS_LOCK:
        cur = load_prefs()
        cur["wifi_ssid"] = wifi_ssid
        cur["wifi_pass"] = wifi_pass
        try:
            with open(PREFS_FILE, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False

# 持久化对照表: {serial: {"mac":..., "android_id":..., "device_id":...}}，跨重启保留
def load_macmap():
    try:
        with open(MACMAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_macmap():
    """累加式落盘：读回文件 -> 合并 STATUS -> 写回（绝不删除已有的任何记录）"""
    with MACMAP_LOCK:
        merged = dict(load_macmap())
        for s, rec in STATUS.items():
            di = (rec or {}).get("dev_info") or {}
            if not (di.get("mac") or di.get("android_id") or di.get("device_id")):
                continue
            cur = merged.setdefault(s, {})
            if di.get("mac"):
                cur["mac"] = di["mac"]
            if di.get("android_id"):
                cur["android_id"] = di["android_id"]
            if di.get("device_id"):
                cur["device_id"] = di["device_id"]
        try:
            with open(MACMAP_FILE, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def log(serial, line):
    with LOCK:
        st = STATUS.setdefault(serial, {"serial": serial, "state": "running",
                                        "steps": [], "logs": [], "result": "RUNNING",
                                        "ok": 0, "fail": 0, "skip": 0})
        st["logs"].append(line)
        if len(st["logs"]) > 800:
            st["logs"] = st["logs"][-800:]


def step(serial, name, ok):
    with LOCK:
        st = STATUS.setdefault(serial, {"serial": serial, "state": "running",
                                        "steps": [], "logs": [], "result": "RUNNING",
                                        "ok": 0, "fail": 0, "skip": 0})
        tag = "OK" if ok else "FAIL"
        st["steps"].append((name, tag))
        if ok:
            st["ok"] += 1
        else:
            st["fail"] += 1


def skip(serial, name):
    with LOCK:
        st = STATUS.setdefault(serial, {"serial": serial, "state": "running",
                                        "steps": [], "logs": [], "result": "RUNNING",
                                        "ok": 0, "fail": 0, "skip": 0})
        st["steps"].append((name, "SKIP"))
        st["skip"] += 1


def adb_shell(serial, args, timeout=60):
    """执行 adb -s <serial> <args>，返回 (returncode, stdout)。
    以二进制捕获并用 utf-8 容错解码，避免 logcat 等含任意字节的输出触发编码崩溃。
    对关机/断连时常见的 "Broken pipe"、"Connection reset" 等瞬时连接错误：
    自动重试一次，且过滤掉这类脏输出，避免干扰上层判断。"""
    for attempt in range(2):
        try:
            r = subprocess.run([ADB, "-s", serial] + args,
                               capture_output=True, timeout=timeout)
            out = (r.stdout or b"") + (r.stderr or b"")
            rc = r.returncode
            text = out.decode("utf-8", errors="replace")
            # 瞬时连接错误：过滤脏输出并按失败处理，必要时重试
            if any(k in text.lower() for k in ("broken pipe", "connection reset",
                                               "device offline", "closed", "no devices")):
                if attempt == 0:
                    time.sleep(1)
                    continue
                return rc, ""
            return rc, text
        except Exception as e:
            if attempt == 0:
                time.sleep(1)
                continue
            return -1, str(e)
    return -1, ""


# 运行时权限（pm grant 授予）：存储读写 / 媒体读取 / 相机录音定位 / 蓝牙 / 通知 / 电话状态
RUNTIME_PERMS = [
    "READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE",
    "READ_MEDIA_IMAGES", "READ_MEDIA_VIDEO", "READ_MEDIA_AUDIO",
    "CAMERA", "RECORD_AUDIO",
    "ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION", "ACCESS_BACKGROUND_LOCATION",
    "BLUETOOTH_SCAN", "BLUETOOTH_CONNECT",
    "POST_NOTIFICATIONS", "READ_PHONE_STATE",
]

# 特殊权限（appops set 授予）：pm grant 授不了，需 appops。
# Android 11+ 读写 /sdcard 公共目录靠 MANAGE_EXTERNAL_STORAGE（所有文件访问）。
# REQUEST_INSTALL_PACKAGES 即系统设置里的「安装未知应用」：不开的话 App 自己
# 下载/内置的 APK 弹不出安装界面（App 内差分更新、现场自升级都会卡在这一步）。
APPOP_PERMS = [
    "MANAGE_EXTERNAL_STORAGE",
    "SYSTEM_ALERT_WINDOW",
    "POST_NOTIFICATION",
    "REQUEST_INSTALL_PACKAGES",
]


# pm grant 失败时这些关键字表示"应用未声明/非运行时权限"，属于正常跳过而非错误
_PERM_SKIP_MARKERS = (
    "unknown permission", "not declared", "has not requested", "not requested",
    "not a changeable permission", "does not have", "no such permission",
    "is not a runtime permission", "not a runtime permission",
)


def grant_permissions(serial, pkg, declared=None):
    """静默授予权限：pm grant 运行时权限 -> appops 特殊权限 -> 电池优化白名单。

    declared 为 APK 声明的权限短名集合（None 表示未知，退回逐个尝试）；
    只对声明的权限执行 pm grant，避免未声明权限触发 SecurityException。
    返回 (ok, granted, unknown, failed)；仅运行时权限的失败计入 ok（appops 失败只记 WARN）。
    """
    granted, unknown, failed = [], [], []
    perms = RUNTIME_PERMS
    if declared is not None:
        perms = [p for p in RUNTIME_PERMS if p in declared]
    for p in perms:
        perm = f"android.permission.{p}"
        rc, out = adb_shell(serial, ["shell", "pm", "grant", pkg, perm], timeout=30)
        if rc == 0:
            granted.append(p)
            log(serial, f"         [OK] {p}")
        else:
            low = (out or "").lower()
            if any(m in low for m in _PERM_SKIP_MARKERS):
                unknown.append(p)
                log(serial, f"         [SKIP] {p}: 应用未声明/非运行时权限，跳过")
            else:
                failed.append(p)
                log(serial, f"         [FAIL] {p}: {(out or '')[:200].strip()}")
    log(serial, f"       Permissions: 成功 {len(granted)}，跳过 {len(unknown)}，失败 {len(failed)}.")

    # appops 特殊权限（读写 /sdcard 的 MANAGE_EXTERNAL_STORAGE 在此）
    for op in APPOP_PERMS:
        rc, out = adb_shell(serial, ["shell", "appops", "set", pkg, op, "allow"], timeout=30)
        if rc == 0:
            log(serial, f"         [OK] appops {op}")
        else:
            log(serial, f"         [WARN] appops {op}: {(out or '')[:200].strip()}")
    rc, out = adb_shell(serial, ["shell", "appops", "get", pkg, "MANAGE_EXTERNAL_STORAGE"], timeout=30)
    log(serial, f"       MANAGE_EXTERNAL_STORAGE = {(out or '').strip()[:120]}")
    rc, out = adb_shell(serial, ["shell", "appops", "get", pkg, "REQUEST_INSTALL_PACKAGES"], timeout=30)
    log(serial, f"       REQUEST_INSTALL_PACKAGES = {(out or '').strip().replace(chr(10), ' ')[:120]}")

    # 电池优化白名单（避免被系统杀后台）
    rc, out = adb_shell(serial, ["shell", "dumpsys", "deviceidle", "whitelist", f"+{pkg}"], timeout=30)
    log(serial, f"       [{'OK' if rc == 0 else 'WARN'}] 电池优化白名单 {pkg}")
    return (not failed), granted, unknown, failed


# Device Owner 的 admin 组件名兜底（正常应由 parse_apk_device_admin 从 APK 里读）
DEVICE_ADMIN_FALLBACK = "ApkDeviceAdmin"


def device_owner_status(serial):
    """返回当前 Device Owner 的组件串（形如 com.hsy.sygg/com.hsy.sygg.ApkDeviceAdmin）。

    无 owner 返回空串。
    注：Android 11 的 dpm **没有 list-owners** 子命令（那是 API 34+ 才加的，
    实测 RK3566/Android 11 会报 unknown command），所以以 dumpsys device_policy 为准。
    其输出形如（注意 admin= 在下一行）：
        Device Owner: 
          admin=ComponentInfo{com.hsy.sygg/com.hsy.sygg.ApkDeviceAdmin}
    """
    rc, out = adb_shell(serial, ["shell", "dumpsys", "device_policy"], timeout=30)
    text = out or ""
    m = re.search(r"Device Owner:\s*admin=ComponentInfo\{([^}]+)\}", text)
    if m:
        return m.group(1).strip()
    # 新版 Android（API 34+）才认 dpm list-owners，兜底再试一次
    rc2, out2 = adb_shell(serial, ["shell", "dpm", "list-owners"], timeout=30)
    m2 = re.search(r"admin=ComponentInfo\{([^}]+)\}", out2 or "")
    return m2.group(1).strip() if m2 else ""


def adb_manifest_bytes(serial, apk_path, timeout=60):
    """只把设备上 base.apk 里的 AndroidManifest.xml 抽出来（不整包拉回电脑）。

    设备都带 unzip（RK3566 实测 /system/bin/unzip），几百 MB 的包也只要一秒。
    失败返回 b""。
    """
    try:
        r = subprocess.run([ADB, "-s", serial, "exec-out",
                            "unzip", "-p", apk_path, "AndroidManifest.xml"],
                           capture_output=True, timeout=timeout)
        return r.stdout or b""
    except Exception:
        return b""


def adb_zip_bytes(serial, apk_path, entry, timeout=60):
    """从设备上的 APK 里抽单个文件（exec-out unzip -p，不整包拉回电脑）。失败返回 b""。"""
    try:
        r = subprocess.run([ADB, "-s", serial, "exec-out",
                            "unzip", "-p", apk_path, entry],
                           capture_output=True, timeout=timeout)
        return r.stdout or b""
    except Exception:
        return b""


_DEVICE_LABEL_CACHE = {}


def device_app_labels(serial, items):
    """读设备上已安装应用的**显示名**（application label）。

    老板 2026-12-04：「不要显示包名，直接用应用名」。设备上装的包在本地部署目录里
    不一定有对应 APK，所以必须从设备本身读：
      `exec-out unzip -p <base.apk> AndroidManifest.xml` → label 是字面量就直接用，
      是 @string/xxx 就再抽 `resources.arsc` 按资源 id 查。
    每个包 1~2 次 exec-out（只取 manifest 几 KB + arsc 几百 KB），并发 6 路，结果缓存 10 分钟。
    """
    if not items:
        return {}
    now = time.time()
    c = _DEVICE_LABEL_CACHE.get(serial)
    if c and c["map"] and now - c["at"] < 600:
        return c["map"]

    def one(it):
        pkg, apk = it
        if not apk:
            return pkg, ""
        try:
            manifest = adb_zip_bytes(serial, apk, "AndroidManifest.xml", 20)
            label, rid = _axml_application_label(manifest)
            if label:
                return pkg, label
            if rid:
                arsc = adb_zip_bytes(serial, apk, "resources.arsc", 40)
                s = _arsc_resolve_string(arsc, rid)
                if s:
                    return pkg, s
        except Exception:
            pass
        return pkg, ""

    out = {}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for pkg, label in ex.map(one, items):
                if label:
                    out[pkg] = label
    except Exception:
        pass
    _DEVICE_LABEL_CACHE[serial] = {"at": now, "map": out}
    return out


def device_admin_component(serial, pkg, apk=None):
    """找 pkg 的 device-admin 接收器类名。

    优先用本地 APK（并行安装时手上就有），否则从设备上已装包的 base.apk 里读。
    都读不到返回 None，调用方退回「包名.ApkDeviceAdmin」。
    """
    if apk and os.path.isfile(apk):
        comp = parse_apk_device_admin(apk)
        if comp:
            return comp
    rc, out = adb_shell(serial, ["shell", "pm", "path", pkg], timeout=20)
    m = re.search(r"package:(.+?/base\.apk)", out or "")
    if m:
        comp = parse_axml_device_admin(adb_manifest_bytes(serial, m.group(1)))
        if comp:
            return comp
    return None


def set_device_owner_pkg(serial, pkg, apk=None):
    """给「设备上已经装好的包」单独设置 Device Owner（不重装）。

    返回 {ok, admin, owner, error, log[]}。
    与 install_one 里那段不同：这里不要求有 APK 文件，admin 组件从设备的 base.apk 里读。
    """
    logs = []

    def say(msg):
        logs.append(msg)
        log(serial, "       " + msg)

    admin = device_admin_component(serial, pkg, apk)
    if admin:
        say(f"admin 组件：{admin}")
    else:
        admin = f"{pkg}.{DEVICE_ADMIN_FALLBACK}"
        say(f"[WARN] 没能从 APK 里读到 device-admin 接收器，退回默认名：{admin}")

    want = f"{pkg}/{admin}"
    cur = device_owner_status(serial)
    if cur:
        if cur.replace(" ", "") == want.replace(" ", ""):
            say("已经是 Device Owner，无需重设")
            return {"ok": True, "admin": admin, "owner": cur, "error": "", "log": logs}
        return {"ok": False, "admin": admin, "owner": cur, "log": logs,
                "error": f"设备已被 {cur.split('/')[0]} 占用 Device Owner，"
                         f"需先点卡片上的「解锁」按钮解除（会硬重启，约 2 分钟），再设新的"}

    ok = False
    try:
        ok = set_device_owner(serial, pkg, admin)
    except Exception as e:
        say(f"[FAIL] 调用 dpm 异常：{e}")
    owner = device_owner_status(serial)
    if ok:
        say(f"已设为 Device Owner：{owner or want}")
        return {"ok": True, "admin": admin, "owner": owner, "error": "", "log": logs}
    return {"ok": False, "admin": admin, "owner": owner, "log": logs,
            "error": "设置失败，原因见日志（设备已登录账号 / 存在多个用户 / 固件不允许）"}


def set_device_owner(serial, pkg, admin_component=None):
    """把本应用设为 Device Owner —— 这是「APK 差分更新 + 静默安装」能自动跑的前提。

    首次装机（或卸载重装后，Device Owner 会随卸载一起丢失）必须重跑一次。
    调用 dpm set-device-owner <pkg>/<receiver>；已是本应用则直接跳过。
    返回 True=已是或设置成功，False=失败。
    """
    comp = admin_component or f"{pkg}.{DEVICE_ADMIN_FALLBACK}"
    want = f"{pkg}/{comp}"
    cur = device_owner_status(serial)
    if cur:
        if cur.replace(" ", "") == want.replace(" ", ""):
            log(serial, f"       Device Owner 已是 {cur}，跳过设置")
            return True
        log(serial, f"       [FAIL] 设备已被其它应用设为 Device Owner：{cur}")
        log(serial, "       [HINT] 需先在其上取消（dpm remove-active-admin 或恢复出厂），不能再设第二个")
        return False
    rc, out = adb_shell(serial, ["shell", "dpm", "set-device-owner", want], timeout=60)
    txt = (out or "").strip()
    low = txt.lower()
    if "success" in low:
        log(serial, f"       [OK] Device Owner 已设：{want}")
        return True
    # ⚠ 实测（Android 11 / RK3566）：设备已经 finalize 过 provisioning state 时，dpm 会抛
    #   IllegalStateException: Not allowed to change provisioning state unless current
    #   provisioning state is unmanaged, and new state is finalized.
    #   但 Device Owner **实际已经设上了**（dumpsys 可见）⇒ 只看 dpm 输出会误判成失败，必须复检。
    if "illegalstateexception" in low or "provisioning state" in low:
        time.sleep(1)
        if device_owner_status(serial).replace(" ", "") == want.replace(" ", ""):
            log(serial, f"       [OK] Device Owner 已设：{want}")
            log(serial, "       [INFO] dpm 报了 provisioning state 异常，但复检确认已生效（该固件已知现象，不影响使用）")
            return True
    # 常见失败原因翻译成人话，现场不用再去查英文报错
    hints = []
    if "already several users" in low or "multiple users" in low:
        hints.append("设备存在多个用户，需先在「设置→用户」删除多余用户")
    if "already some accounts" in low or "accounts on the device" in low:
        hints.append("设备已登录账号（Google/厂商账号），需先移除所有账号")
    if "not allowed" in low and not hints:
        hints.append("系统拒绝：设备可能已有账户/多用户，或该固件不允许设置 Device Owner")
    if "unknown admin" in low or "does not exist" in low or "unable to find" in low:
        hints.append(f"APK 内找不到 device-admin 组件 {comp}（检查 ApkDeviceAdmin 是否被打进包）")
    log(serial, f"       [FAIL] Device Owner 设置失败：{txt[:400]}")
    for h in hints:
        log(serial, f"       [HINT] {h}")
    return False


# ---- Device Owner / Device Admin 的物理落点（Android 11 实测） ----
# DO 身份在 device_owner_2.xml，admin 列表在 device_policies.xml —— 两个都要清才卸得掉。
DP_FILE = "/data/system/device_policies.xml"
DO_FILE = "/data/system/device_owner_2.xml"
DP_BAK = "/data/local/tmp/device_policies.xml.bak"
DO_BAK = "/data/local/tmp/device_owner_2.xml.bak"


def wait_device_boot(serial, timeout=200):
    """等设备重启回来并完成开机（sys.boot_completed=1）。

    硬重启后 adb 会先断开几秒，必须先等它重新连上再查 boot_completed，
    否则查到的是重启前的旧值，会误判"已经回来了"。"""
    deadline = time.time() + timeout
    time.sleep(5)                       # 给系统时间真正断开
    while time.time() < deadline:       # 等重新连上
        rc, out = adb_shell(serial, ["get-state"], timeout=10)
        if "device" in (out or ""):
            break
        time.sleep(2)
    time.sleep(3)
    while time.time() < deadline:       # 等开机真正完成
        rc, out = adb_shell(serial, ["shell", "getprop", "sys.boot_completed"], timeout=15)
        if (out or "").strip() == "1":
            return True
        time.sleep(4)
    return False


def clear_device_owner(serial):
    """彻底解除本机 Device Owner + Device Admin，让 App 能正常卸载 / 换景区包。

    ⚠ Android 11（RK3566 真机实测）五条缺一不可：
    1) `dpm remove-active-admin` 这条路是死的：`SecurityException: Attempt to remove
       non-test admin` —— Android 11 起只允许用 adb 移除 manifest 里声明
       `android:testOnly="true"` 的 admin，正式包不会有这个标记。
    2) Device Owner 身份**不在** device_policies.xml，而在 /data/system/device_owner_2.xml。
       只改 device_policies.xml，DO 纹丝不动。
    3) 只删 device_owner_2.xml 也不够：admin 身份同样拦卸载，
       报 `Failure [DELETE_FAILED_DEVICE_POLICY_MANAGER]`。⇒ 两个文件都要清。
    4) `adb reboot` 是正常重启，system_server 关闭时会把内存状态写回文件、把改动覆盖掉；
       本机 `reboot -f` 还不支持（`usage: reboot [-p]`）。只能 `sync` 后
       `echo b > /proc/sysrq-trigger` 硬重启。
    5) device_policies.xml **只删 <admin> 节点**，保留 provisioning-state / setup-complete
       原值 —— 动这两个会破坏后续 dpm set-device-owner（报 IllegalStateException）。

    全程需要 root（adb root，只有 userdebug/eng 固件支持）。
    返回 True = 已解除并复检通过。
    """
    log(serial, "[解除DO] 检查 root 权限…")
    rc, out = adb_shell(serial, ["shell", "id"], timeout=20)
    if "uid=0" not in (out or ""):
        adb_shell(serial, ["root"], timeout=30)
        time.sleep(3)
        rc, out = adb_shell(serial, ["shell", "id"], timeout=20)
    if "uid=0" not in (out or ""):
        log(serial, "       [FAIL] 当前不是 root，无法解除 Device Owner")
        log(serial, "       [HINT] 该机型需 userdebug/eng 固件才能 `adb root`；量产固件只能用「恢复出厂设置」")
        return False
    log(serial, "       [OK] root 已就绪")

    log(serial, "[解除DO] 备份策略文件…")
    adb_shell(serial, ["shell", f"cp {DP_FILE} {DP_BAK}"], timeout=20)
    adb_shell(serial, ["shell", f"cp {DO_FILE} {DO_BAK}"], timeout=20)
    log(serial, f"       已备份到 {DP_BAK} / {DO_BAK}")

    log(serial, "[解除DO] 移除 Device Admin 记录…")
    rc, dp_text = adb_shell(serial, ["shell", f"cat {DP_FILE}"], timeout=20)
    dp_text = dp_text or ""
    # 只删 <admin>…</admin> 块（含自闭合形式），根节点属性原样保留
    new_dp = re.sub(r"<admin\b[^>]*>.*?</admin>\s*", "", dp_text, flags=re.S)
    new_dp = re.sub(r"<admin\b[^>]*/>\s*", "", new_dp)
    if "<admin" not in dp_text:
        log(serial, "       device_policies.xml 里没有 admin 节点，跳过")
    else:
        local_tmp = os.path.join(PROJECT_DIR, ".dp_new.xml")
        try:
            with open(local_tmp, "w", encoding="utf-8") as f:
                f.write(new_dp)
            adb_shell(serial, ["push", local_tmp, "/data/local/tmp/dp_new.xml"], timeout=30)
            # 写到已存在的文件（不是 mv 覆盖），SELinux 标签与属主才保得住
            adb_shell(serial, ["shell", f"cat /data/local/tmp/dp_new.xml > {DP_FILE} && sync"], timeout=30)
            log(serial, "       [OK] 已移除 Device Admin 记录")
        finally:
            try:
                os.remove(local_tmp)
            except Exception:
                pass

    log(serial, "[解除DO] 移除 Device Owner 记录…")
    adb_shell(serial, ["shell", f"rm -f {DO_FILE}; sync"], timeout=20)
    log(serial, "       [OK] 已移除")

    log(serial, "[解除DO] 硬重启（正常重启会把内存状态写回、改动被覆盖）…")
    adb_shell(serial, ["shell", "echo b > /proc/sysrq-trigger"], timeout=20)
    if not wait_device_boot(serial, timeout=220):
        log(serial, "       [FAIL] 等待开机超时，请手动确认设备状态后再试")
        return False
    log(serial, "       [OK] 设备已重启完成")

    log(serial, "[解除DO] 复检…")
    owner = device_owner_status(serial)
    rc, out2 = adb_shell(serial, ["shell", "dumpsys", "device_policy"], timeout=30)
    admin_lines = re.findall(r"^\s{4}(\S+/\S+):\s*$", out2 or "", flags=re.M)
    if owner:
        log(serial, f"       [FAIL] 解除后仍存在 Device Owner：{owner}")
        return False
    if admin_lines:
        log(serial, f"       [FAIL] 解除后仍有 Device Admin：{', '.join(admin_lines)}")
        return False
    log(serial, "       [OK] Device Owner / Device Admin 均已清空，现在可以正常卸载或换包")
    log(serial, "       [INFO] 备份仍在 /data/local/tmp/*.bak，需要时可用 cat 覆盖回去")
    return True


FSA_IN_APK = "assets/aikit/fsa/"
# 设备端只接受 .txt：混入其他格式会导致 App 读取异常，导入/解包/推送三处都要过滤
FSA_EXT = ".txt"
# 本地 fsa 属于哪个 APK 的记录（防止把上一个 APK 遗留的 fsa 误当成当前 APK 的）
FSA_META = os.path.join(PROJECT_DIR, ".fsa_meta.json")


def is_fsa_file(name):
    """.txt 才是有效 fsa 数据；.meta 是本地标记文件，单独忽略。"""
    return (name or "").lower().endswith(FSA_EXT)


def fsa_bad_files(fsa_dir):
    """列出目录里的非 .txt 文件（相对路径），用于拦截/告警。"""
    bad = []
    for root, _dirs, fns in os.walk(fsa_dir):
        for fn in fns:
            if fn.lower().endswith(".meta"):
                continue
            if not is_fsa_file(fn):
                bad.append(os.path.relpath(os.path.join(root, fn), fsa_dir).replace("\\", "/"))
    return bad


def read_fsa_meta():
    try:
        with open(FSA_META, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_fsa_meta(apk_name):
    try:
        with open(FSA_META, "w", encoding="utf-8") as f:
            json.dump({"apk": os.path.basename(apk_name or ""), "ts": time.time()},
                      f, ensure_ascii=False)
    except Exception:
        pass



def fsa_in_apk_report(apk_path):
    """扫描 APK 内置 fsa：返回 (有效 txt 数, 非 txt 文件名列表)；读不到返回 (None, [])。"""
    try:
        with zipfile.ZipFile(apk_path) as z:
            names = [n for n in z.namelist()
                     if n.startswith(FSA_IN_APK) and not n.endswith("/")]
        txt = [n for n in names if is_fsa_file(n)]
        bad = [n[len(FSA_IN_APK):] for n in names if not is_fsa_file(n)]
        return len(txt), bad
    except Exception:
        return None, []


def extract_fsa_from_apk(apk_path):
    """把 APK 内的 assets/aikit/fsa/ 解包到临时目录，返回解包后的 fsa 目录；没有则 None。
    只解 .txt：其他格式设备读不了，解出来也只会把设备目录弄脏。"""
    try:
        with zipfile.ZipFile(apk_path) as z:
            names = [n for n in z.namelist()
                     if n.startswith(FSA_IN_APK) and not n.endswith("/")]
            bad = [n[len(FSA_IN_APK):] for n in names if not is_fsa_file(n)]
            if bad:
                print("[fsa] APK 内置 fsa 含 %d 个非 txt 文件，已跳过：%s"
                      % (len(bad), ", ".join(bad[:5])))
            names = [n for n in names if is_fsa_file(n)]
            if not names:
                return None
            tag = os.path.splitext(os.path.basename(apk_path))[0]
            dest_root = os.path.join(PROJECT_DIR, ".fsa_from_apk", tag)
            fsa_dir = os.path.join(dest_root, "fsa")
            shutil.rmtree(dest_root, ignore_errors=True)   # 清掉上次解包，避免旧文件残留
            os.makedirs(fsa_dir, exist_ok=True)
            for n in names:
                rel = n[len(FSA_IN_APK):]
                dest = os.path.join(fsa_dir, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with z.open(n) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            return fsa_dir
    except Exception as e:
        print("[fsa] 解包 APK 失败：%s" % e)
        return None


def push_fsa_dir(serial, fsa_src, log, step, pkg=None):
    """先拍平、清空设备上的 fsa 目录（防污染/残留），再注入，最后校验文件数。
    - 设备端引擎只扫 fsa/ 这一层：源目录的子目录一律拍平，否则推上去"文件数对但一个都读不到"；
    - 只认 .txt（.meta 等其它格式忽略）；
    - 清空前先 force-stop 目标应用：删掉正在使用的 slot 会让 ASR 报 15114 并崩掉应用。"""
    dev_targets = ["/sdcard/aikit/esr/fsa", "/sdcard/aikit/fsa"]
    tmp_root = None
    try:
        # ---- 0) 拍平成一层 ----
        tmp_root = tempfile.mkdtemp(prefix="fsa_flat_")
        flat = os.path.join(tmp_root, "fsa")
        os.makedirs(flat, exist_ok=True)
        txt_n = 0
        subs, skipped, conflict = [], [], []
        for root, _dirs, fns in os.walk(fsa_src):
            rel_root = os.path.relpath(root, fsa_src)
            tag = "" if rel_root == "." else rel_root.replace("\\", "/")
            if tag:
                subs.append(tag)
            for fn in sorted(fns):
                rel = (tag + "/" + fn) if tag else fn
                if not is_fsa_file(fn):
                    skipped.append(rel)
                    continue
                dst_p = os.path.join(flat, fn)
                if os.path.exists(dst_p):
                    conflict.append(rel)
                    continue
                shutil.copy2(os.path.join(root, fn), dst_p)
                txt_n += 1
        if subs:
            log(serial, f"       [fsa] 源目录含 {len(subs)} 个子目录（{', '.join(subs[:4])}），"
                        f"设备端引擎只扫 fsa/ 一层 —— 已拍平")
        if conflict:
            log(serial, f"       [fsa] 拍平后同名冲突：{', '.join(conflict[:5])} —— APK 内仍是"
                        f"按语言分目录的旧结构，无法判断该留哪份，请用新流程重新打包")
            step(serial, "fsapush", False)
            return False
        if skipped:
            log(serial, f"       [fsa] 已忽略 {len(skipped)} 个非 .txt 文件：{', '.join(skipped[:5])}")
        if not txt_n:
            log(serial, "       [fsa] 源目录里没有 .txt 文件，跳过注入")
            step(serial, "fsapush", False)
            return False
        fsa_src = flat
        # ---- 1) 清空设备目录前先停应用：删掉正在使用的 slot 会让引擎报 15114 崩应用 ----
        if pkg:
            adb_shell(serial, ["shell", "am", "force-stop", pkg], timeout=30)
        for d in dev_targets:
            rc, out = adb_shell(serial, ["shell", "ls", "-A", d], timeout=30)
            n = 0
            if rc == 0:
                n = len([x for x in (out or "").splitlines() if x.strip()])
            if n:
                log(serial, f"       [fsa] 设备目录 {d} 现有 {n} 项（旧数据/污染），清空")
            adb_shell(serial, ["shell", "rm", "-rf", d], timeout=30)
        # ---- 2) 注入 ----
        adb_shell(serial, ["shell", "mkdir", "-p", "/sdcard/aikit/esr"], timeout=30)
        rc, out = adb_shell(serial, ["push", fsa_src, "/sdcard/aikit/esr/"], timeout=300)
        if rc != 0:
            log(serial, f"       fsa push failed: {(out or '')[:300]}")
            step(serial, "fsapush", False)
            return False
        # ---- 3) 校验：文件数一致，且同前缀（cn_fsa_/en_fsa_）一组不超过 16 个解码网络 ----
        local_n = txt_n
        rc, out = adb_shell(serial, ["shell", "find", "/sdcard/aikit/esr/fsa", "-type", "f"], timeout=60)
        dev_files = [x.strip() for x in (out or "").splitlines() if x.strip()] if rc == 0 else []
        dev_n = len(dev_files) if rc == 0 else -1
        if dev_n >= 0 and dev_n != local_n:
            log(serial, f"       [fsa] 校验不一致：设备 {dev_n} 个文件 / 源 {local_n} 个，可能未清干净")
            step(serial, "fsapush", False)
            return False
        groups = {}
        for full in dev_files:
            base = os.path.basename(full)
            key = (base.split("_fsa_")[0] + "_fsa") if "_fsa_" in base else "(other)"
            groups[key] = groups.get(key, 0) + 1
        over = {k: v for k, v in groups.items() if v > 16}
        if over:
            log(serial, f"       [fsa] 单组超过 16 个解码网络：{over} —— 引擎会启动失败 10015，"
                        f"请精简该语言词表")
            step(serial, "fsapush", False)
            return False
        _g = ", ".join("%s=%d" % kv for kv in sorted(groups.items()))
        log(serial, f"       fsa pushed to /sdcard/aikit/esr/fsa.  {local_n} files (verified"
                    f"{', ' + _g if _g else ''})")
        step(serial, "fsapush", True)
        return True
    except Exception as e:
        log(serial, f"       fsa push error: {e}")
        step(serial, "fsapush", False)
        return False
    finally:
        if tmp_root:
            shutil.rmtree(tmp_root, ignore_errors=True)


def helper_installed(serial):
    """设备上是否已经装了「安装包更新」助手。"""
    try:
        rc, out = adb_shell(serial, ["shell", "pm", "list", "packages", HELPER_PKG], timeout=30)
        return rc == 0 and HELPER_PKG in (out or "")
    except Exception:
        return False


def ensure_helper(serial):
    """并行装机时顺带确保「安装包更新」助手在设备上；已装过就跳过。

    只做两件事：装 APK（-r -g 覆盖到当前版本）+ 放开「安装未知应用」。
    **不动 Device Owner**——现场 DO 归业务 App，抢过来会影响它静默安装。
    返回 (ok, 说明文字)。
    """
    if helper_installed(serial):
        return True, "已安装，跳过"
    apk = helper_apk_path()
    if not apk or not os.path.isfile(apk):
        return False, "跳过（找不到 devupdate-app/DevUpdate.apk）"
    try:
        rc, out = adb_shell(serial, ["install", "-r", "-g", apk], timeout=300)
        text = (out or "").strip()
        if rc != 0 or "success" not in text.lower():
            return False, "安装失败：" + (text.splitlines()[-1] if text else "未知原因")
        adb_shell(serial, ["shell", "appops", "set", HELPER_PKG,
                           "REQUEST_INSTALL_PACKAGES", "allow"], timeout=30)
        return True, "已安装"
    except Exception as e:
        return False, "安装异常：" + str(e)


def install_one(serial, apk, pkg, act, wifi_ssid, wifi_pass):
    # 流程严格对齐 install.bat（已验证能跑通）：
    # install -> root -> 按需开WiFi/蓝牙 -> 连WiFi -> grant(静默) ->
    # launch(清notLaunched) -> set-home(等12s持久化) -> reboot(不等回线)
    base = "           "
    # ---- 自动识别 APK 包名 / 启动 Activity（识别成功则以 APK 为准） ----
    try:
        det_pkg, det_act = parse_apk_manifest(apk)
    except Exception:
        det_pkg, det_act = None, None
    declared_perms = parse_apk_permissions(apk)
    pkg_diff = bool(det_pkg and det_pkg != pkg)
    if det_pkg:
        pkg = det_pkg
    if det_act:
        act = det_act
    log(serial, "=" * 50)
    log(serial, f" Device {serial}  started {time.strftime('%Y-%m-%d %H:%M:%S')}")
    log(serial, f" APK     : {os.path.basename(apk)}")
    log(serial, f" Package : {pkg} / {act}")
    if pkg_diff:
        log(serial, "       [Auto] 包名以 APK 内识别结果为准（已忽略输入值）")
    log(serial, f" WiFi    : {wifi_ssid}")
    log(serial, "=" * 50)

    # 先把「安装包更新」助手放到设备上（已装过就跳过），
    # 万一业务 App 装坏/打不开，现场还能用它连 WiFi、拉新包。
    try:
        h_ok, h_msg = ensure_helper(serial)
        log(serial, f" 更新助手: {h_msg}")
    except Exception as e:
        log(serial, f" 更新助手: 跳过（{e}）")

    # 采集该设备 MAC / ANDROID_ID（设备此刻在线），存到状态记录，即使之后离线也保留
    try:
        info = collect_device_info(serial)
        with LOCK:
            st = STATUS.setdefault(serial, {"serial": serial, "state": "running",
                                            "steps": [], "logs": [], "result": "RUNNING",
                                            "ok": 0, "fail": 0, "skip": 0})
            st["dev_info"] = info
        if info.get("mac"):
            log(serial, f" MAC : {info['mac']}")
            log(serial, f" ANDROID_ID : {info['android_id']}")
        save_macmap()  # 落盘，跨重启保留
    except Exception:
        pass

    try:
        # ---- [0] uninstall old package (query by current APK's package name) ----
        log(serial, f"  [0/6] Checking old package: {pkg} ...")
        rc, out = adb_shell(serial, ["shell", "pm", "path", pkg], timeout=30)
        if rc == 0 and (out or "").strip().startswith("package:"):
            log(serial, f"       Old package found - uninstalling {pkg} ...")
            rc2, out2 = adb_shell(serial, ["uninstall", pkg], timeout=120)
            if rc2 == 0 and "Success" in (out2 or ""):
                log(serial, f"       Old package uninstalled.  {base}")
                step(serial, "uninstall_old", True)
            else:
                _o2 = (out2 or "")
                if "DEVICE_POLICY_MANAGER" in _o2.upper() or "device policy manager" in _o2.lower():
                    # 旧包是 Device Owner 时系统会拒绝卸载；覆盖安装（-r）会保留该身份，
                    # 后面的「设置 Device Owner」步骤会检测到已是本应用并跳过 —— 属于正常路径。
                    log(serial, "       Old package is Device Owner - system refuses uninstall, "
                                "falling back to overwrite install (owner identity is kept).")
                    step(serial, "uninstall_old", True)
                else:
                    log(serial, f"       Uninstall failed: {_o2[:300]}")
                    step(serial, "uninstall_old", False)
        else:
            log(serial, "       No old package on device. Skip uninstall.")
            skip(serial, "uninstall_old")

        # ---- [1] install ----
        log(serial, "  [1/5] Installing APK...")
        rc, out = adb_shell(serial, ["install", "-r", "-g", apk], timeout=600)
        if rc != 0:
            log(serial, "       -g 安装失败，改用普通模式重试...")
            rc, out = adb_shell(serial, ["install", "-r", apk], timeout=600)
        if rc == 0:
            log(serial, f"       Install succeeded.  {base}")
            step(serial, "install", True)
        else:
            log(serial, "       Install failed.")
            log(serial, out[:2000])
            step(serial, "install", False)
            finish(serial)
            return

        # ---- [1.5] push fsa 数据文件夹到 /sdcard/aikit/esr/fsa ----
        # 优先用 APK 内置的 assets/aikit/fsa；没有再用本地 fsa（手动上传）；都没有则提示手动上传
        log(serial, "       Pushing fsa folder...")
        _apk_txt, _apk_bad = fsa_in_apk_report(apk)
        if _apk_bad:
            log(serial, f"       [WARN] APK 内置 fsa 含 {len(_apk_bad)} 个非 txt 文件，已忽略（设备只接受 txt）："
                        f"{', '.join(_apk_bad[:5])}")
        fsa_src = extract_fsa_from_apk(apk)
        fsa_from = "APK 内置 assets/aikit/fsa"
        if not fsa_src:
            local_fsa = os.path.join(PROJECT_DIR, "fsa")
            meta = read_fsa_meta()
            if os.path.isdir(local_fsa) and meta.get("apk") == os.path.basename(apk):
                fsa_src = local_fsa
                fsa_from = "本地 fsa（本次为该 APK 手动上传）"
        if fsa_src:
            log(serial, f"       fsa 来源：{fsa_from}")
            push_fsa_dir(serial, fsa_src, log, step, pkg=pkg)
        else:
            log(serial, "       [WARN] APK 内未找到 assets/aikit/fsa。")
            _meta = read_fsa_meta()
            if os.path.isdir(os.path.join(PROJECT_DIR, "fsa")) and _meta.get("apk"):
                log(serial, f"       [WARN] 本地 fsa 属于「{_meta['apk']}」，不是当前 APK 的，已忽略（可能是上个 APK 遗留）。")
            log(serial, "       [WARN] 请在页面「② fsa 数据包」为当前 APK 手动上传后再装，本次跳过 fsa 推送。")
            skip(serial, "fsapush")

        # ---- [2] root ----
        log(serial, "  [2/6] Getting root...")
        adb_shell(serial, ["root"], timeout=30)
        adb_shell(serial, ["wait-for-device"], timeout=60)
        time.sleep(2)
        log(serial, f"       Root done.  {base}")
        step(serial, "root", True)

        # ---- enable Wi-Fi / Bluetooth only if they are OFF ----
        log(serial, "       Checking Wi-Fi / Bluetooth state...")

        # Wi-Fi
        rc, out = adb_shell(serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=30)
        if out.strip() != "1":
            log(serial, "       Wi-Fi is off - enabling...")
            adb_shell(serial, ["shell", "svc", "wifi", "enable"], timeout=30)
            step(serial, "wifi_enable", True)
        else:
            log(serial, "       Wi-Fi already on.")
            step(serial, "wifi_enable", True)

        # Bluetooth（真实验证：enable 后轮询 bluetooth_on）
        rc, out = adb_shell(serial, ["shell", "settings", "get", "global", "bluetooth_on"], timeout=30)
        if out.strip() != "1":
            log(serial, "       Bluetooth is off - enabling...")
            adb_shell(serial, ["shell", "svc", "bluetooth", "enable"], timeout=30)
            bt_ok = False
            for attempt in range(1, 5):
                time.sleep(2)
                rc, out = adb_shell(serial, ["shell", "settings", "get", "global", "bluetooth_on"], timeout=30)
                if out.strip() == "1":
                    bt_ok = True
                    log(serial, f"       Bluetooth enabled (attempt {attempt}).")
                    break
                log(serial, f"       attempt {attempt}: bluetooth still off...")
            if bt_ok:
                step(serial, "bluetooth_enable", True)
            else:
                log(serial, "       [WARN] Failed to enable Bluetooth.")
                step(serial, "bluetooth_enable", False)
        else:
            log(serial, "       Bluetooth already on.")
            step(serial, "bluetooth_enable", True)

        # ---- connect to configured Wi-Fi (skip when SSID empty) ----
        if wifi_ssid:
            log(serial, f"       Connecting Wi-Fi: {wifi_ssid}...")
            if wifi_pass:
                adb_shell(serial, ["shell", "cmd", "wifi", "connect-network",
                                   wifi_ssid, "wpa2", wifi_pass], timeout=60)
            else:
                adb_shell(serial, ["shell", "cmd", "wifi", "connect-network",
                                   wifi_ssid, "open"], timeout=60)
            # 真实验证：轮询 cmd wifi status，确认连接到目标 SSID
            log(serial, "       Waiting for Wi-Fi association...")
            connected = False
            for attempt in range(1, 6):
                time.sleep(3)
                rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "status"], timeout=30)
                text = out or ""
                if "wifi is connected" in text.lower() and wifi_ssid.lower() in text.lower():
                    connected = True
                    log(serial, f"       WiFi connected: {wifi_ssid} (attempt {attempt}).")
                    break
                log(serial, f"       attempt {attempt}: not connected yet...")
            if connected:
                step(serial, "wifi_connect", True)
            else:
                log(serial, f"       [WARN] WiFi NOT connected to {wifi_ssid}.")
                log(serial, (out or "")[:800])
                step(serial, "wifi_connect", False)
        else:
            log(serial, "       No Wi-Fi configured - skipping connection.")
            skip(serial, "wifi_connect")

        # ---- fallback: always save HSY_VR hotspot, regardless of selected SSID ----
        fallback_ssid = "HSY_VR"
        fallback_pass = "123456789"
        if wifi_ssid and wifi_ssid.strip().lower() != fallback_ssid.lower():
            log(serial, f"       [Fallback] Saving hotspot {fallback_ssid} as backup...")
            adb_shell(serial, ["shell", "cmd", "wifi", "connect-network",
                               fallback_ssid, "wpa2", fallback_pass], timeout=60)
            # 校验兜底热点是否连上（当前选的热点在场时，兜底只保存不抢占连接）
            rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "status"], timeout=30)
            text = (out or "").lower()
            if "wifi is connected" in text and fallback_ssid.lower() in text:
                log(serial, f"       [Fallback] connected to {fallback_ssid}.")
            else:
                log(serial, f"       [Fallback] {fallback_ssid} saved (not currently in range).")
            step(serial, "wifi_fallback", True)
        else:
            # 当前选的就是 HSY_VR，或未配 WiFi——前者已写、后者跳过
            skip(serial, "wifi_fallback")

        # ---- grant FIRST (before app launch, no permission popup) ----
        log(serial, "       Granting permissions...")
        result_ok, _g, _u, _f = grant_permissions(serial, pkg, declared_perms)
        step(serial, "grant", result_ok)

        # 让设备长期保留本地授权通道（设备上的「安装包更新」一键授权要用）
        okp, msgp = ensure_local_adb_port(serial)
        log(serial, ("       " if okp else "       [WARN] ") + "本地授权端口: " + msgp)

        # ---- Device Owner（APK 自动更新 + 静默安装的前提）----
        # 卸载重装会丢这个身份，所以每次装机都重设一次；
        # 若不是 Device Owner，App 内 PermissionSelfHeal 会直接跳过（它靠 DPMS 补权限）。
        log(serial, "       Setting Device Owner (required by silent APK update)...")
        admin_comp = parse_apk_device_admin(apk) or f"{pkg}.{DEVICE_ADMIN_FALLBACK}"
        log(serial, f"       Admin component: {admin_comp}")
        step(serial, "device_owner", set_device_owner(serial, pkg, admin_comp))

        # ---- launch first (clears notLaunched; needed before set-home persists) ----
        log(serial, "       Launching app (first run, may take a while)...")
        adb_shell(serial, ["shell", "am", "start", "-n", f"{pkg}/{act}"], timeout=30)
        time.sleep(8)
        step(serial, "launch", True)

        # ---- capture Unity SystemInfo.deviceUniqueIdentifier (logcat heartbeat deviceId) ----
        log(serial, "       Capturing Unity deviceId (logcat heartbeat)...")
        device_id = collect_device_id(serial, pkg, act, wait=25)
        if device_id:
            log(serial, f"       deviceUniqueIdentifier = {device_id}")
            with LOCK:
                st = STATUS[serial]
                st.setdefault("dev_info", {})["device_id"] = device_id
            save_macmap()
        else:
            log(serial, "       [WARN] 未捕获到 Unity deviceId（应用可能未打印 heartbeat）")

        # ---- set home (only persists after app has been launched) ----
        log(serial, "  [3/6] Setting as default home...")
        rc, out = adb_shell(serial, ["shell", "pm", "set-home-activity",
                                     f"{pkg}/{act}"], timeout=30)
        ok = "success" in out.lower() or rc == 0
        log(serial, "       Waiting for preference to flush to disk...")
        time.sleep(12)
        log(serial, f"       Home role set and persisted.  {base}")
        step(serial, "home", ok)

        # ---- reboot (issue, do NOT wait) ----
        log(serial, "  [4/6] Rebooting...")
        try:
            subprocess.run([ADB, "-s", serial, "reboot"],
                           capture_output=True, timeout=15)
        except Exception as e:
            log(serial, f"       [WARN] reboot cmd error: {e}")
        log(serial, "       Reboot issued (done; not waiting for device return).")
        step(serial, "reboot", True)

        # ---- summary ----
        with LOCK:
            st = STATUS[serial]
            okc, failc, skipc = st["ok"], st["fail"], st["skip"]
        log(serial, "=" * 50)
        log(serial, f"  SUMMARY  OK={okc}  FAIL={failc}  SKIP={skipc}")
        log(serial, "=" * 50)
        log(serial, f"RESULT={'OK' if failc == 0 else 'FAIL'}")
        finish(serial)
    except Exception as e:
        log(serial, f"[ERROR] {e}")
        finish(serial)


HELPER_PKG = "com.hsy.devupdate"          # 设备端「安装包更新」助手
HELPER_APK = "devupdate-app/DevUpdate.apk"


def helper_apk_path():
    """设备端更新助手 APK 的位置：项目根 devupdate-app/DevUpdate.apk。"""
    p = os.path.join(PROJECT_DIR, "devupdate-app", "DevUpdate.apk")
    return p if os.path.isfile(p) else ""


def _install_helper_one(serial):
    """把「安装包更新」助手装到设备（覆盖安装到最新版），并放开「安装未知应用」。

    不推送任何业务数据、不重启、不动 fsa——装完就能用遥控器连 WiFi、拉新包。
    """
    apk = helper_apk_path()
    logs = []
    if not apk:
        return {"ok": False, "error": "找不到 devupdate-app/DevUpdate.apk（压缩包里少了这个文件？）",
                "log": logs}
    if not os.path.isfile(apk):
        return {"ok": False, "error": "更新助手 APK 路径无效", "log": logs}
    try:
        rc, out = adb_shell(serial, ["install", "-r", "-g", apk], timeout=300)
        text = (out or "").strip()
        for ln in text.splitlines():
            ln = ln.strip()
            if ln:
                logs.append(ln)
        if rc != 0 or "success" not in text.lower():
            return {"ok": False, "error": text or "安装失败", "log": logs}
        rc2, _o2 = adb_shell(serial, ["shell", "appops", "set", HELPER_PKG,
                                      "REQUEST_INSTALL_PACKAGES", "allow"], timeout=30)
        if rc2 != 0:
            # appops set 在部分机型上即使生效也返回非 0，用 get 复核一下再下结论
            _rc3, _o3 = adb_shell(serial, ["shell", "appops", "get", HELPER_PKG,
                                           "REQUEST_INSTALL_PACKAGES"], timeout=30)
            rc2 = 0 if "allow" in (_o3 or "") else rc2
        logs.append("REQUEST_INSTALL_PACKAGES = " + ("allow" if rc2 == 0 else "设置失败"))

        # 装完顺手设成 Device Owner（这样它能给业务 App 直接授运行时权限）
        do_ok, do_err, owner = False, "", ""
        try:
            d = set_device_owner_pkg(serial, HELPER_PKG, apk)
            do_ok = bool(d.get("ok"))
            do_err = "" if do_ok else (d.get("error") or "设置失败")
            owner = d.get("owner") or ""
            for ln in (d.get("log") or []):
                logs.append(ln)
        except Exception as e:
            do_err = "设 Device Owner 异常：" + str(e)
            logs.append(do_err)
        return {"ok": True, "do_ok": do_ok, "do_error": do_err, "owner": owner,
                "error": "", "log": logs}
    except Exception as e:
        return {"ok": False, "error": "异常：" + str(e), "log": logs}


def install_helper_one(serial):
    """把「安装包更新」助手装到设备，结束后统一收尾状态。

    内部 set_device_owner_pkg() 会用 log() 写「admin 组件：…」，
    那条日志会把 STATUS 置成 running；这里必须 finish()，否则卡片永远显示「安装中」。
    """
    try:
        return _install_helper_one(serial)
    finally:
        finish(serial)


def plain_install_one(serial, apk, grant_perms=False):
    """普通安装：执行 adb install -r；可选在安装后授予运行时权限。

    与 install_one 的区别：不卸载旧包、不推送 fsa、不 root、不开关 WiFi/蓝牙、
    不连热点、不启动应用、不设默认桌面、不重启。
    grant_perms=True 时安装成功后仅执行 pm grant 授予运行时权限（不设 home）。
    """
    with LOCK:
        STATUS[serial] = {"serial": serial, "state": "running", "steps": [],
                          "logs": [], "result": "RUNNING",
                          "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
    log(serial, "=" * 50)
    log(serial, " [普通安装] 仅 adb install -r，不卸载旧包 / 不推 fsa / 不 root /")
    if grant_perms:
        log(serial, "            不连 WiFi / 安装后授予运行时权限 / 不设桌面 / 不重启")
    else:
        log(serial, "            不连 WiFi / 不授权限 / 不设桌面 / 不重启")
    log(serial, f" Device  : {serial}")
    log(serial, f" APK     : {os.path.basename(apk)}")
    log(serial, "=" * 50)
    try:
        inst_args = ["install", "-r", "-g", apk] if grant_perms else ["install", "-r", apk]
        rc, out = adb_shell(serial, inst_args, timeout=600)
        if rc != 0 and grant_perms:
            log(serial, "       -g 安装失败，改用普通模式重试...")
            rc, out = adb_shell(serial, ["install", "-r", apk], timeout=600)
        text = (out or "").strip()
        for ln in text.splitlines():
            ln = ln.strip()
            if ln:
                log(serial, "       " + ln)
        if rc == 0 and "success" in text.lower():
            log(serial, "       [普通安装] Install succeeded.")
            step(serial, "plain_install", True)
            okp, msgp = ensure_local_adb_port(serial)
            log(serial, ("       " if okp else "       [WARN] ") + "本地授权端口: " + msgp)
            if grant_perms:
                det_pkg, _det_act = parse_apk_manifest(apk)
                if det_pkg:
                    declared_perms = parse_apk_permissions(apk)
                    log(serial, f"       Granting permissions to {det_pkg} ...")
                    result_ok, _g, _u, _f = grant_permissions(serial, det_pkg, declared_perms)
                    step(serial, "grant", result_ok)
                else:
                    log(serial, "       [WARN] 未能从 APK 识别包名，跳过授权。")
                    step(serial, "grant", False)
        else:
            log(serial, "       [普通安装] Install failed.")
            if not text:
                log(serial, "       (adb 无输出，设备可能已离线)")
            step(serial, "plain_install", False)
    except Exception as e:
        log(serial, f"[ERROR] {e}")
        step(serial, "plain_install", False)
    with LOCK:
        st = STATUS.get(serial, {})
        okc, failc = st.get("ok", 0), st.get("fail", 0)
    log(serial, "=" * 50)
    tail = "普通安装 + 授权" if grant_perms else "普通安装，无其他设置"
    log(serial, f"  SUMMARY  OK={okc}  FAIL={failc}  ({tail})")
    log(serial, "=" * 50)
    finish(serial)


def uninstall_one(serial, pkg):
    """卸载指定设备的应用，写入 STATUS 供前端轮询。"""
    try:
        with LOCK:
            STATUS[serial] = {"serial": serial, "state": "running", "steps": [],
                              "logs": [], "result": "RUNNING",
                              "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
        def step(serial, name, ok):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["steps"].append({"name": name, "ok": ok})
        def log(serial, msg):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["logs"].append(msg)
        log(serial, f"=== 卸载 {pkg} ===")
        rc, out = adb_shell(serial, ["uninstall", pkg])
        out = (out or "").strip()
        log(serial, f"uninstall rc={rc} out={out!r}")
        if rc == 0:
            step(serial, "uninstall", True)
            log(serial, "RESULT=OK")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["ok"] = 1
                    STATUS[serial]["result"] = "OK"
        else:
            step(serial, "uninstall", False)
            log(serial, f"RESULT=FAIL ({out})")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["fail"] = 1
                    STATUS[serial]["result"] = "FAIL"
        finish(serial)
    except Exception as e:
        log(serial, f"[ERROR] {e}")
        finish(serial)


# ---------- 已安装应用列表 ----------
_APK_PKG_CACHE = {}
_APK_SCAN_CACHE = {"at": 0, "map": {}}
# 文件名看不出是哪个景区的通用命名：清洗后没意义，退回显示包名
_GENERIC_APK_BASE = {"app", "app-release", "app-debug", "release", "base", "unsigned", "output", "launcher"}


def _apk_display_name(fn):
    """从 APK 文件名猜可读名称：沈阳故宫_v67.apk → 沈阳故宫。猜不出（app-release 之类）返回空。"""
    base = os.path.splitext(os.path.basename(fn))[0]
    base = re.sub(r"[_\-\s]*v\d+$", "", base, flags=re.I).strip()
    if not base or base.lower() in _GENERIC_APK_BASE:
        return ""
    return base


def local_apk_packages():
    """扫描项目目录（根目录 + 部署/ 下面几层）里的 APK，返回 {包名: {"file","label"}}。

    设备卡片的应用下拉优先显示这个 label（老板 2026-12-04：「直接显示 APP 名称，不再显示包名」）。
    目录扫描结果缓存 30 秒，避免每次刷新设备卡片都 walk 一遍部署目录。
    """
    now = time.time()
    if _APK_SCAN_CACHE["map"] and now - _APK_SCAN_CACHE["at"] < 30:
        return _APK_SCAN_CACHE["map"]

    result = {}

    def scan(path, label_hint=""):
        try:
            st = os.stat(path)
        except Exception:
            return
        key = (path, st.st_size, int(st.st_mtime))
        if key not in _APK_PKG_CACHE:
            try:
                pkg_name, _act = parse_apk_manifest(path)
            except Exception:
                pkg_name = ""
            _APK_PKG_CACHE[key] = pkg_name or ""
        pkg = _APK_PKG_CACHE.get(key) or ""
        if not pkg:
            return
        prev = result.get(pkg)
        label = label_hint or _apk_display_name(path)
        # 已经有可读 label 就不被空 label 覆盖
        if prev and prev.get("label") and not label:
            return
        result[pkg] = {"file": os.path.basename(path), "label": label}

    # ① 项目根目录的 APK
    try:
        for fn in os.listdir(PROJECT_DIR):
            if fn.lower().endswith(".apk"):
                scan(os.path.join(PROJECT_DIR, fn))
    except Exception:
        pass

    # ② 部署/{景区}/*.apk（并行安装/发布产物都在这）
    deploy = os.path.join(PROJECT_DIR, "部署")
    if os.path.isdir(deploy):
        for dirpath, dirs, files in os.walk(deploy):
            depth = dirpath[len(deploy):].count(os.sep)
            if depth > 2:
                dirs[:] = []
                continue
            for fn in files:
                if fn.lower().endswith(".apk"):
                    scan(os.path.join(dirpath, fn))

    # ③ 更新助手（在 devupdate-app/ 里，不在上面两个目录）
    helper = os.path.join(PROJECT_DIR, "devupdate-app", "DevUpdate.apk")
    if os.path.isfile(helper):
        scan(helper, "安装包更新")

    _APK_SCAN_CACHE.update({"at": now, "map": result})
    return result


def list_installed_apps(serial):
    """列出设备上已安装的第三方应用（pm list packages -3 -f），供前端显示与逐个卸载。

    label（显示名）优先从**设备上的 APK** 读，读不到才用本地部署目录的 APK 文件名，最后才显示包名。
    老板 2026-12-04：「不要显示包名，直接用应用名」——本地部署目录不一定有设备上装的包，必须从设备读。
    """
    if serial not in list_devices():
        return {"serial": serial, "apps": [], "error": f"设备 {serial} 不在线"}
    rc, out = adb_shell(serial, ["shell", "pm", "list", "packages", "-3", "-f"], timeout=60)
    if rc != 0:
        return {"serial": serial, "apps": [],
                "error": (((out or "").strip() or "adb 执行失败")[:300])}
    local = local_apk_packages()
    rows = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        body = line[len("package:"):].strip()
        if not body:
            continue
        # `package:/data/app/~~xxx==/com.hsy.hcxf-yyy==/base.apk=com.hsy.hcxf`
        # 路径里带 `==`，所以从右往左切最后一个 `=`
        if "=" in body:
            apk_path, pkg = body.rsplit("=", 1)
        else:
            apk_path, pkg = "", body
        pkg = pkg.strip()
        if not pkg:
            continue
        info = local.get(pkg) or {}
        rows.append({
            "pkg": pkg,
            "apk_path": apk_path.strip(),
            "apk": info.get("file", ""),
            "label": info.get("label", ""),
        })

    try:
        dev = device_app_labels(serial, [(r["pkg"], r["apk_path"]) for r in rows])
    except Exception:
        dev = {}

    apps = []
    for r in rows:
        apps.append({
            "pkg": r["pkg"],
            "apk": r["apk"],
            "label": dev.get(r["pkg"]) or r["label"] or "",
        })
    apps.sort(key=lambda a: ((a.get("label") or a["pkg"]).lower()))
    return {"serial": serial, "apps": apps, "error": ""}


# ---------- logcat 查看 ----------
# 只允许常规 logcat 过滤器表达式（tag:级别、*:W、tag:v *:S 等）
LOGCAT_SPEC_OK = re.compile(r"^[A-Za-z0-9_.*:()\s,+\-]+$")


def dump_logcat(serial, lines=600, spec=""):
    """抓取指定设备 logcat 缓冲区尾部若干行（-d 快照，读完即退出，不长期占用设备）。
    spec 为 logcat 过滤器表达式（可选），如 "*:W" 只看警告及以上。"""
    if serial not in list_devices():
        return {"serial": serial, "online": False, "lines": [], "error": "设备不在线",
                "note": ""}
    args = ["logcat", "-d", "-v", "time", "-t", str(lines)]
    if spec:
        args.append(spec)
    rows, rc = [], -1
    # 失败重试一次：其它工具的 adb（不同版本）抢占 5037 端口时会重启 adb server，
    # 首条命令容易瞬时失败，重试一次即可恢复。
    for attempt in range(2):
        rc, out = adb_shell(serial, args, timeout=30)
        rows = (out or "").splitlines()
        if rc == 0 or rows:
            break
        time.sleep(1)
    if rows:
        return {"serial": serial, "online": True, "lines": rows, "error": "", "note": ""}
    if rc != 0:
        return {"serial": serial, "online": True, "lines": [], "note": "",
                "error": f"logcat 读取失败 (rc={rc})"}
    return {"serial": serial, "online": True, "lines": [], "error": "",
            "note": "缓冲区为空：可能刚被清空、buffer 太小已滚动覆盖，或 logd 被系统限流"} 


def clear_logcat(serial):
    """清空设备 logcat 缓冲区（便于清屏后复现现场问题）。"""
    if serial not in list_devices():
        return {"serial": serial, "online": False, "ok": False,
                "error": "设备不在线"}
    rc, out = adb_shell(serial, ["logcat", "-c"], timeout=20)
    return {"serial": serial, "online": True, "ok": rc == 0,
            "error": (out or "").strip()[:300]}


def _decode_adb(data):
    """adb 输出解码：优先 UTF-8，失败再按 GBK 解（中文 Windows 路径/中文输出常见）。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


# adb 全局命令（作用于 adb server 或所有设备），带了 -s 会报错，故忽略所选设备
ADB_GLOBAL_CMDS = {"devices", "version", "start-server", "kill-server", "connect",
                   "disconnect", "get-state", "wait-for-device", "reconnect", "pair"}


def adb_run(serial, args, timeout=30, max_chars=50000):
    """执行任意 adb 子命令（供网页上的 ADB 终端使用），返回 {rc, out, cmd, note}。

    - args 以列表传给 subprocess，**不经过 shell**，因此不存在命令注入面；
    - serial 为空时不加 -s（供 devices / version 这类全局命令）；
    - 只剔除 **adb 全局选项位置**的 -s/--serial（子命令自带的 `-s` 必须保留，
      例如 `shell pm list packages -s` 是「只列系统应用」，语义不同）；
    - `logcat` 未带 -d 时自动补 -d（快照模式），否则会一直挂着直到超时；
    - 超时由 subprocess 终止子进程，返回 timeout=True 与已收到的输出。
    """
    args = [str(a) for a in args if str(a) != ""]
    out_args, skip, stripped, seen_sub = [], False, False, False
    for a in args:
        if skip:
            skip = False
            stripped = True
            continue
        if not seen_sub and a in ("-s", "--serial"):
            skip = True
            continue
        if not a.startswith("-"):
            seen_sub = True
        out_args.append(a)
    args = out_args

    notes = []
    if stripped:
        notes.append("已忽略命令里的 -s/--serial，统一使用上方下拉所选的设备")
    if not args:
        return {"rc": -1, "out": "", "error": "命令为空"}
    if args[0] in ADB_GLOBAL_CMDS and serial:
        notes.append("该命令为 adb 全局命令，未使用所选设备（未加 -s）")
        serial = ""
    if args[0] == "logcat" and "-d" not in args:
        args = ["logcat", "-d"] + args[1:]
        notes.append("已自动补 -d（快照模式）避免常驻阻塞，持续观察请用设备卡片上的日志面板")

    cmd = [ADB] + (["-s", serial] if serial else []) + args
    shown = "adb " + " ".join((["-s", serial] if serial else []) + args)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = _decode_adb((e.stdout or b"") + (e.stderr or b""))
        notes.append(f"命令超过 {timeout}s 未结束，已终止（交互式/常驻命令请用专用按钮或日志面板）")
        return {"rc": -1, "out": out[:max_chars], "timeout": True,
                "truncated": len(out) > max_chars, "cmd": shown,
                "note": "；".join(notes)}
    except Exception as e:
        return {"rc": -1, "out": "", "error": f"执行失败：{e}", "cmd": shown}

    out = _decode_adb((r.stdout or b"") + (r.stderr or b""))
    truncated = len(out) > max_chars
    if truncated:
        notes.append(f"输出过长，仅显示前 {max_chars} 字符")
    return {"rc": r.returncode, "out": out[:max_chars], "truncated": truncated,
            "cmd": shown, "note": "；".join(notes)}


def poweroff_one(serial):
    """主动关机：adb reboot -p（真关机），结果写入 STATUS。"""
    try:
        with LOCK:
            STATUS[serial] = {"serial": serial, "state": "running", "steps": [],
                              "logs": [], "result": "RUNNING",
                              "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
        def step(serial, name, ok):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["steps"].append({"name": name, "ok": ok})
        def log(serial, msg):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["logs"].append(msg)
        log(serial, "=== 主动关机 (reboot -p) ===")
        try:
            subprocess.run([ADB, "-s", serial, "reboot", "-p"],
                           capture_output=True, timeout=20)
            step(serial, "poweroff", True)
            log(serial, "RESULT=OK")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["ok"] = 1
                    STATUS[serial]["result"] = "OK"
        except Exception as e:
            step(serial, "poweroff", False)
            log(serial, f"RESULT=FAIL ({e})")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["fail"] = 1
                    STATUS[serial]["result"] = "FAIL"
        finish(serial)
    except Exception as e:
        log(serial, f"[ERROR] {e}")
        finish(serial)


def reboot_one(serial):
    """重启指定设备：adb reboot，结果写入 STATUS。"""
    try:
        with LOCK:
            STATUS[serial] = {"serial": serial, "state": "running", "steps": [],
                              "logs": [], "result": "RUNNING",
                              "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
        def step(serial, name, ok):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["steps"].append({"name": name, "ok": ok})
        def log(serial, msg):
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["logs"].append(msg)
        log(serial, "=== 重启设备 (reboot) ===")
        try:
            r = subprocess.run([ADB, "-s", serial, "reboot"],
                               capture_output=True, timeout=20)
            out = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", errors="replace").strip()
            if out:
                log(serial, f"adb reboot: {out}")
            low = out.lower()
            if r.returncode != 0 or "error" in low or "not found" in low or "offline" in low:
                raise RuntimeError(out or f"adb rc={r.returncode}")
            step(serial, "reboot", True)
            log(serial, "RESULT=OK")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["ok"] = 1
                    STATUS[serial]["result"] = "OK"
        except Exception as e:
            step(serial, "reboot", False)
            log(serial, f"RESULT=FAIL ({e})")
            with LOCK:
                if serial in STATUS:
                    STATUS[serial]["fail"] = 1
                    STATUS[serial]["result"] = "FAIL"
        finish(serial)
    except Exception as e:
        log(serial, f"[ERROR] {e}")
        finish(serial)


def finish(serial):
    with LOCK:
        st = STATUS.get(serial, {})
        result = "FAIL"
        if st.get("fail", 0) == 0 and st.get("state") != "error":
            result = "OK"
        st["state"] = "done"
        st["result"] = result


# ---------- HTTP handler ----------
# 应用默认配置（配置在网页上直接填写，不再读取 app.config 文件）
DEFAULTS = {"PKG": "com.hsy.sygg", "ACT": "com.unity3d.player.UnityPlayerActivity"}


def resolve_apk(data):
    """从请求体解析 APK 路径（相对名拼到项目目录），返回 (绝对路径, 错误信息)。"""
    apk = (data.get("apk") or "").strip()
    if not apk:
        return "", "APK not selected"
    if not os.path.isabs(apk):
        apk = os.path.join(PROJECT_DIR, apk)
    if not os.path.exists(apk):
        return "", f"APK not found: {apk}"
    if not apk.lower().endswith(".apk"):
        return "", "Selected file is not an .apk"
    return apk, ""


# ---------- 从 URL 下载 APK ----------
# 现场电脑没 Unity、也不想手动从 CDN 拖几百 MB 的包时，粘个链接直接下到项目目录。
# 只允许同时 1 个任务；进度写内存，前端每秒轮询 /api/download_status。
DL_LOCK = threading.Lock()
DL_TASK = {}          # 当前（或最近一次）下载任务的状态


class _DLCanceled(Exception):
    pass


def _dl_get(key, default=None):
    with DL_LOCK:
        return DL_TASK.get(key, default)


def _dl_set(**kw):
    with DL_LOCK:
        if DL_TASK:
            DL_TASK.update(kw)


def _sha256_file(path, chunk=8 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _clean_name(n):
    """去掉路径与 Windows 非法字符，只留裸文件名。"""
    n = os.path.basename(str(n or "").replace("\\", "/")).strip()
    n = re.sub(r'[<>:"|?*\x00-\x1f]', "_", n)
    n = n.strip(" .")
    return "" if not n else n


def _force_apk(n):
    """强制 .apk 结尾（latest.json → latest.apk），避免出现后缀不符的文件。"""
    if not n:
        return "download.apk"
    if not n.lower().endswith(".apk"):
        n = os.path.splitext(n)[0] + ".apk"
    return n


def _unique_name(fname):
    """项目目录里重名就加 _1/_2，不静默覆盖已有包（.part 也算占用）。"""
    dest = os.path.join(PROJECT_DIR, fname)
    if not os.path.exists(dest) and not os.path.exists(dest + ".part"):
        return fname
    stem, ext = os.path.splitext(fname)
    i = 1
    while True:
        cand = "%s_%d%s" % (stem, i, ext)
        p = os.path.join(PROJECT_DIR, cand)
        if not os.path.exists(p) and not os.path.exists(p + ".part"):
            return cand
        i += 1


def _filename_from_headers(headers):
    """从 Content-Disposition 取文件名（兼容 RFC 5987 的 filename*=UTF-8''xxx）。"""
    cd = (headers or {}).get("Content-Disposition") or ""
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", cd, re.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8")
        except Exception:
            return urllib.parse.unquote(m.group(2).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    return m.group(1).strip() if m else ""


def _head_headers(url):
    """轻量 HEAD 探测（很多 CDN 不支持 HEAD，失败就改用 Range GET 探一次头）。"""
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "sygg-adb-tool"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return dict(r.headers)
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "sygg-adb-tool",
                                                   "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return dict(r.headers)
    except Exception:
        return {}


# 2026-11-05：发布链路统一走 cdn2（oss-direct 直传 OSS，清单与整包都在 cdn2 子目录
# `{project}/v{versionCode}/`）。旧的 cdn.vr 只剩服务器本地老清单，新对象请一律用 cdn2。
CDN_DEFAULT = "http://cdn2.vr.hoseavr.com/arasset/"

# 发布后台（景区注册表 / 资产列表），鉴权走请求头 X-AR-API-Key，密钥由使用者在页面里填。
AR_API_BASE = "http://www.hoseavr.com:8081/book/main/"


class ArAuthError(Exception):
    """密钥缺失或错误（后端 401）。"""


def _ar_get(endpoint, api_key, params=None, timeout=25):
    """调发布后台接口；401 / 业务码 401 统一抛 ArAuthError。"""
    url = AR_API_BASE + endpoint
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "X-AR-API-Key": api_key,
        "User-Agent": "sygg-adb-tool",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ArAuthError("密钥无效或已过期")
        raise
    try:
        j = json.loads(raw)
    except Exception:
        raise RuntimeError("接口返回的不是 JSON")
    if not j.get("success"):
        msg = j.get("message") or "接口返回失败"
        if j.get("code") == 401 or "密钥" in msg or "秘钥" in msg:
            raise ArAuthError(msg)
        raise RuntimeError(msg)
    return j.get("data") or {}


_CDN_PKG_CACHE = {"at": 0.0, "data": None}


def _cdn_json(url, timeout=10):
    """直接读 CDN 上的公开 json（不需要接口密钥）。失败返回 None。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "sygg-adb-tool"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


# 后端有个别景区的 displayName 存成了乱码：注册 niangziguan 时中文经命令行按 GBK 传过去，
# 落到库里就是 U+FFFD 替换字符（读回来 '\ufffd\ufffd\ufffd\u04f9\ufffd'），而后端没有
# update/delete 景区的接口，改不了。只能在展示层兜底。
PROJECT_CN_NAMES = {
    "shenyang_palace": "沈阳故宫",
    "huangcheng": "皇城相府",
    "anhui_xidi": "安徽西递",
    "niangziguan": "娘子关",
    "song_chao_bu_ye_cheng": "宋潮不夜城",
    "qiao_jia_da_yuan": "乔家大院",
    "yun_gang_shi_ku": "云冈石窟",
    "qufu_san_kong": "曲阜三孔",
    "qinghuiyuan": "顺德清晖园",
    "shenxi": "山西",
    # 2026-12-04：后台 displayName 有错别字（张壁古堡 写成 张碧古堡），这里兜一层
    "zhang_bi_gu_bao": "张壁古堡",
    "xin_si_jun_ji_nian_guan": "新四军纪念馆",
    "ri_sheng_chang_piao_hao": "日升昌票号",
    "jin_shang_bo_wu_yuan": "晋商博物院",
    "jin_ci_bo_wu_guan": "晋祠博物馆",
    "hong_dong_da_huai_shu": "洪洞大槐树",
}


def _display_name(p):
    """取景区显示名：本地校对表优先，其次后端 displayName，乱码/空时退回项目 key。

    PROJECT_CN_NAMES 是**权威表**（不是只兜乱码）：后端 displayName 有错别字（张壁古堡→张碧古堡）
    和乱码，注册后改不了，只能展示层纠正。
    """
    name = (p.get("displayName") or "").strip()
    proj = (p.get("project") or "").strip()
    if proj in PROJECT_CN_NAMES:
        return PROJECT_CN_NAMES[proj]
    if (not name) or ("\ufffd" in name):
        return proj or "未知景区"
    return name


def _packages_from_index(proj, display, cur):
    """从 {proj}/index.json + 各版本 meta.json 拼下载列表（2026-11-17 新增）。

    为什么不用 listArAssets.do：该接口**不返回大文件** —— 西递 149MB、娘子关 631MB 的包
    根本列不出来，导致下载列表缺版本。index.json 列全部版本，meta.json 给真实文件名与大小。
    """
    idx = _cdn_json(CDN_DEFAULT + proj + "/index.json")
    if not idx:
        return None
    out = []
    for v in (idx.get("versions") or []):
        status = (v.get("status") or "").strip().lower()
        if status in ("deleted", "removed"):
            continue
        vc = int(v.get("versionCode") or 0)
        if vc <= 0:
            continue
        meta = _cdn_json(CDN_DEFAULT + "%s/v%d/meta.json" % (proj, vc)) or {}
        apk_name = ""
        apk_size = 0
        for f in (meta.get("files") or []):
            nm = str(f.get("name") or "")
            if nm.lower().endswith(".apk"):
                apk_name = nm
                apk_size = int(f.get("size") or 0)
                break
        pkg = (meta.get("packageName") or v.get("packageName") or "").strip()
        if not apk_name:
            if not pkg:
                continue
            apk_name = "%s_v%d.apk" % (pkg, vc)
        out.append({
            "name": display,
            "project": proj,
            "key": pkg,
            "versionCode": vc,
            "size": apk_size,
            "sha256": meta.get("sha256") or v.get("sha256") or "",
            "url": CDN_DEFAULT + "%s/v%d/%s" % (proj, vc, apk_name),
            "publishedAt": meta.get("publishedAt") or v.get("publishedAt") or "",
            "latest": bool(cur and vc == cur),
        })
    return out


def list_ar_packages(api_key, include_all=False):
    """景区列表 + 各景区 APK 资产，拼成可直接下载的 CDN 地址。

    优先 index.json（新链路，能列全），拿不到再回落到 listArAssets.do（老链路项目）。

    2026-12-04：整条链路改成并发。原来是「逐景区拉 index → 逐版本拉 meta → 逐包 HEAD」
    三层串行，19 个景区 52 个包实测 **26 秒**（老板：「这个列表获取的很慢」）。
    现在三层都用线程池并发，同一份数据 1~3 秒。

    同时把「后台已注册、但还没发布过安装包」的景区也列出来（url 为空、unpublished=true），
    免得新注册的景区在列表里找不到；这种项前端提示「未发布」、不可下载。
    """
    api_key = (api_key or "").strip()
    if not api_key:
        raise ArAuthError("需要访问密钥")

    now = time.time()
    if not include_all and _CDN_PKG_CACHE["data"] is not None and now - _CDN_PKG_CACHE["at"] < 60:
        return _CDN_PKG_CACHE["data"]

    data = _ar_get("listArProjects.do", api_key)
    projects = []
    for p in (data.get("projects") or []):
        proj = (p.get("project") or "").strip()
        if not proj:
            continue
        projects.append({
            "project": proj,
            "name": _display_name(p),
            "cur": int(p.get("currentVersionCode") or 0),
            "pkg": (p.get("packageName") or "").strip(),
        })
    workers = min(16, max(4, len(projects) * 2))

    # ① 项目级并发：每个项目拉一次 index.json（单个失败不影响别的景区）
    def _load_index(item):
        try:
            return item, _cdn_json(CDN_DEFAULT + item["project"] + "/index.json")
        except Exception:
            return item, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        indexed = list(ex.map(_load_index, projects))

    # ② 版本级并发：把所有要拉的 meta.json 摊平后一次并发
    jobs = []
    for item, idx in indexed:
        for v in ((idx or {}).get("versions") or []):
            if (v.get("status") or "").strip().lower() in ("deleted", "removed"):
                continue
            vc = int(v.get("versionCode") or 0)
            if vc > 0:
                jobs.append((item["project"], vc))

    def _load_meta(job):
        try:
            return job, (_cdn_json(CDN_DEFAULT + "%s/v%d/meta.json" % job) or {})
        except Exception:
            return job, {}

    meta_map = {}
    if jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for job, meta in ex.map(_load_meta, jobs):
                meta_map[job] = meta

    # ③ 组装 index 链路结果
    out = []
    no_index = []
    for item, idx in indexed:
        proj, display, cur, pkg0 = item["project"], item["name"], item["cur"], item["pkg"]
        if not idx:
            no_index.append(item)
            continue
        for v in (idx.get("versions") or []):
            if (v.get("status") or "").strip().lower() in ("deleted", "removed"):
                continue
            vc = int(v.get("versionCode") or 0)
            if vc <= 0:
                continue
            meta = meta_map.get((proj, vc)) or {}
            apk_name = ""
            apk_size = 0
            for f in (meta.get("files") or []):
                nm = str(f.get("name") or "")
                if nm.lower().endswith(".apk"):
                    apk_name = nm
                    apk_size = int(f.get("size") or 0)
                    break
            pkg = (meta.get("packageName") or v.get("packageName") or pkg0 or "").strip()
            if not apk_name:
                if not pkg:
                    continue
                apk_name = "%s_v%d.apk" % (pkg, vc)
            out.append({
                "name": display,
                "project": proj,
                "key": pkg,
                "versionCode": vc,
                "size": apk_size,
                "sha256": meta.get("sha256") or v.get("sha256") or "",
                "url": CDN_DEFAULT + "%s/v%d/%s" % (proj, vc, apk_name),
                "publishedAt": meta.get("publishedAt") or v.get("publishedAt") or "",
                "latest": bool(cur and vc == cur),
            })

    # ④ 老链路兜底：cdn2 上没有 index.json 的项目走 listArAssets（同样并发）
    def _load_assets(item):
        try:
            ad = _ar_get("listArAssets.do", api_key,
                         {"project": item["project"], "page": 1, "pageSize": 500})
        except ArAuthError:
            raise
        except Exception:
            return item, []
        rows = []
        for f in (ad.get("files") or []):
            if (f.get("kind") or "") != "apk":
                continue
            rel = (f.get("path") or "").strip().lstrip("/")
            if not rel:
                continue
            vc = f.get("versionCode") or 0
            rows.append({
                "name": item["name"],
                "project": item["project"],
                "key": item["pkg"],
                "versionCode": vc,
                "size": int(f.get("size") or 0),
                "sha256": f.get("sha256") or "",
                "url": CDN_DEFAULT + rel,
                "publishedAt": f.get("mtime") or "",
                "latest": bool(item["cur"] and vc == item["cur"]),
            })
        return item, rows

    if no_index:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for item, rows in ex.map(_load_assets, no_index):
                out.extend(rows)

    # ⑤ 老链路发布的版本没有 meta.json，size 会是 0 —— 并发 HEAD/Range 探一次真实大小
    probe = [r for r in out if r["size"] <= 0]

    def _probe_size(rec):
        h = _head_headers(rec["url"])
        ln = 0
        for k in ("Content-Length", "content-length"):
            if h.get(k):
                try:
                    ln = int(h[k])
                    break
                except Exception:
                    pass
        if ln <= 0:
            cr = h.get("Content-Range") or h.get("content-range") or ""
            if "/" in cr:
                try:
                    ln = int(cr.rsplit("/", 1)[1])
                except Exception:
                    pass
        return ln

    if probe:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for rec, ln in zip(probe, ex.map(_probe_size, probe)):
                rec["size"] = ln

    # 连 HEAD 都探不到长度的（OSS 上对象已不存在）不列出来，免得点了下载才 404
    out = [r for r in out if r["size"] > 0]

    # ⑥ 后台已注册、但一个包都没有的景区：列最后，标记未发布（新注册的景区也要看得见）
    covered = {r["project"] for r in out}
    for item in projects:
        if item["project"] in covered:
            continue
        out.append({
            "name": item["name"],
            "project": item["project"],
            "key": item["pkg"],
            "versionCode": 0,
            "size": 0,
            "sha256": "",
            "url": "",
            "publishedAt": "",
            "latest": False,
            "unpublished": True,
        })

    out.sort(key=lambda r: (bool(r.get("unpublished")), r["name"], -(r["versionCode"] or 0)))

    # ⑦ 2026-12-04：下载下拉只列每个景区的最新版本（老板：「只显示最新的版本，不要历史版本」）。
    #    这里按 versionCode 取最大值，不依赖 currentVersionCode（线上版本可能落后于 index 里的最新记录）。
    #    需要历史版本时给 /api/cdn_packages 传 all=1（默认不带，走缓存）。
    if not include_all:
        newest = {}
        unpublished = []
        for r in out:
            if r.get("unpublished"):
                unpublished.append(r)
                continue
            k = r["project"]
            cur = newest.get(k)
            if cur is None or (r["versionCode"] or 0) > (cur["versionCode"] or 0):
                newest[k] = r
        out = list(newest.values()) + unpublished
        out.sort(key=lambda r: (bool(r.get("unpublished")), r["name"]))

    res = {"packages": out}
    if not include_all:
        _CDN_PKG_CACHE.update({"at": now, "data": res})
    return res


def _resolve_download_name(url, name, resume):
    """决定落盘文件名：自定义名 → Content-Disposition → URL 最后一段 → download.apk。"""
    cand = _clean_name(name)
    if not cand:
        cand = _clean_name(_filename_from_headers(_head_headers(url)))
    if not cand:
        cand = _clean_name(urllib.parse.unquote(urllib.parse.urlparse(url).path))
    cand = _force_apk(cand)
    if resume:
        # 同名 .part 还在 → 沿用原名，才能接着续传而不是另起一份
        if os.path.exists(os.path.join(PROJECT_DIR, cand + ".part")):
            return cand
    return _unique_name(cand)


def _download_once(url, part):
    """把 url 拉到 part（有 .part 就走 Range 续传），返回后由调用方校验。"""
    have = os.path.getsize(part) if os.path.exists(part) else 0
    req = urllib.request.Request(url, headers={"User-Agent": "sygg-adb-tool"})
    if have > 0:
        req.add_header("Range", "bytes=%d-" % have)
    with urllib.request.urlopen(req, timeout=10) as r:
        code = getattr(r, "status", None) or r.getcode()
        clen = int(r.headers.get("Content-Length") or 0)
        if have > 0 and code == 206:
            total = have + clen          # 服务端认了 Range，接着写
            mode = "ab"
        else:
            have = 0                     # 200 / 其他 → 从头覆盖
            total = clen or -1
            mode = "wb"
        _dl_set(total=total, received=have)
        speed = 0.0
        last_t, last_b = time.time(), have
        with open(part, mode) as f:
            while True:
                if _dl_get("cancel"):
                    raise _DLCanceled()
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                have += len(chunk)
                now = time.time()
                if now - last_t >= 0.3:
                    inst = (have - last_b) / (now - last_t) / 1048576.0
                    speed = inst if speed <= 0 else speed * 0.7 + inst * 0.3
                    eta = int((total - have) / (speed * 1048576)) if (total > 0 and speed > 0.01) else -1
                    _dl_set(received=have, speed_mbps=round(speed, 2), eta_sec=eta)
                    last_t, last_b = now, have
        _dl_set(received=have)
    if total > 0 and have != total:
        raise IOError("下载不完整：%d/%d 字节" % (have, total))


def _download_worker(task_id, url, fname, sha_want, expected_size, resume,
                     install_after, serials, pkg, act):
    dest = os.path.join(PROJECT_DIR, fname)
    part = dest + ".part"
    try:
        if not resume and os.path.exists(part):
            os.remove(part)
    except OSError:
        pass

    err, canceled = "", False
    for attempt in range(6):
        try:
            _download_once(url, part)
            err = ""
            _dl_set(error="")
            break
        except _DLCanceled:
            canceled = True
            break
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, e)
            if attempt < 2:
                wait = 3 * (attempt + 1)
                _dl_set(error="第 %d 次失败（%s），%d 秒后重试…" % (attempt + 1, err, wait))
                time.sleep(wait)

    if canceled:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        _dl_set(state="canceled", error="已取消", speed_mbps=0, eta_sec=-1)
        return

    if err:
        # .part 保留，下次带 resume 可以接着下
        _dl_set(state="failed", error=err, speed_mbps=0, eta_sec=-1)
        return

    size = os.path.getsize(part) if os.path.exists(part) else 0
    sha_ok = None
    if sha_want:
        try:
            sha_ok = _sha256_file(part).lower() == sha_want.lower()
        except Exception as e:
            _dl_set(state="failed", error="计算 SHA256 失败：%s" % e)
            return
        if not sha_ok:
            try:
                os.remove(part)
            except OSError:
                pass
            _dl_set(state="failed", error="SHA256 校验失败，文件已删除", sha256_ok=False)
            return

    try:
        os.replace(part, dest)
    except Exception as e:
        _dl_set(state="failed", error="重命名失败：%s" % e)
        return

    warn = ""
    if expected_size:
        try:
            if int(expected_size) != size:
                warn = "大小与预期不符：期望 %s，实际 %s（文件已保留）" % (expected_size, size)
        except Exception:
            pass
    _dl_set(state="done", path=fname, received=size, total=size, speed_mbps=0,
            eta_sec=0, sha256_ok=sha_ok, size_warn=warn, error="")

    if install_after:
        try:
            used = start_install(serials, dest, pkg, act)
            _dl_set(installed_serials=used)
        except Exception as e:
            _dl_set(error="下载完成，但启动安装失败：%s" % e)


def start_install(serials, apk, pkg, act, ssid="", pw=""):
    """起安装线程（与 /api/install 完全同一套 STATUS 初始化 + install_one）。"""
    if not serials:
        serials = list_devices()
    for s in serials:
        with LOCK:
            STATUS[s] = {"serial": s, "state": "running", "steps": [],
                         "logs": [], "result": "RUNNING",
                         "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
        threading.Thread(target=install_one, args=(s, apk, pkg, act, ssid, pw),
                         daemon=True).start()
    return serials


EXT_APK_FILE = os.path.join(BASE_DIR, ".apk_external.json")
EXT_APK_LOCK = threading.Lock()      # 保护「本机选过的外部 APK」列表的读-改-写
PICK_LOCK = threading.Lock()         # 同一时间只允许弹一个原生文件选择框


def load_ext_apks():
    """最近通过「本机选择」用过的外部 APK 绝对路径，只返回仍然存在的文件。"""
    try:
        with open(EXT_APK_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return []
    if not isinstance(items, list):
        return []
    return [p for p in items if isinstance(p, str) and os.path.isfile(p)][:20]


def save_ext_apk(path):
    """记录一个外部 APK 路径（最新的在最前，最多 20 条）。"""
    with EXT_APK_LOCK:
        items = [p for p in load_ext_apks() if os.path.normcase(p) != os.path.normcase(path)]
        items.insert(0, path)
        try:
            with open(EXT_APK_FILE, "w", encoding="utf-8") as f:
                json.dump(items[:20], f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def pick_apk_dialog(initial_dir=""):
    """弹 Windows 原生「打开」对话框选 APK，返回绝对路径；取消返回空串。

    服务和浏览器在同一台机器上，直接拿磁盘路径交给 adb 即可，
    不必像浏览器上传那样把几 GB 的包再复制一份到项目目录。
    """
    if os.name != "nt":
        return ""
    import ctypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", ctypes.c_uint32),
            ("hwndOwner", ctypes.c_void_p),
            ("hInstance", ctypes.c_void_p),
            ("lpstrFilter", ctypes.c_wchar_p),
            ("lpstrCustomFilter", ctypes.c_wchar_p),
            ("nMaxCustFilter", ctypes.c_uint32),
            ("nFilterIndex", ctypes.c_uint32),
            ("lpstrFile", ctypes.c_wchar_p),
            ("nMaxFile", ctypes.c_uint32),
            ("lpstrFileTitle", ctypes.c_wchar_p),
            ("nMaxFileTitle", ctypes.c_uint32),
            ("lpstrInitialDir", ctypes.c_wchar_p),
            ("lpstrTitle", ctypes.c_wchar_p),
            ("Flags", ctypes.c_uint32),
            ("nFileOffset", ctypes.c_uint16),
            ("nFileExtension", ctypes.c_uint16),
            ("lpstrDefExt", ctypes.c_wchar_p),
            ("lCustData", ctypes.c_void_p),
            ("lpfnHook", ctypes.c_void_p),
            ("lpTemplateName", ctypes.c_wchar_p),
            ("pvReserved", ctypes.c_void_p),
            ("dwReserved", ctypes.c_uint32),
            ("FlagsEx", ctypes.c_uint32),
        ]

    OFN_FILEMUSTEXIST = 0x00001000
    OFN_PATHMUSTEXIST = 0x00000800
    OFN_NOCHANGEDIR = 0x00000008    # 别让对话框改掉服务进程的工作目录
    OFN_EXPLORER = 0x00080000
    OFN_LONGNAMES = 0x00200000

    buf = ctypes.create_unicode_buffer(32768)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    try:
        ofn.hwndOwner = ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        ofn.hwndOwner = None
    ofn.lpstrFilter = "APK 安装包\0*.apk\0所有文件\0*.*\0"
    ofn.lpstrFile = ctypes.cast(buf, ctypes.c_wchar_p)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = "选择 APK（直接读取本地文件，不复制）"
    ofn.lpstrDefExt = "apk"
    if initial_dir and os.path.isdir(initial_dir):
        ofn.lpstrInitialDir = initial_dir
    ofn.Flags = (OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR
                 | OFN_EXPLORER | OFN_LONGNAMES)
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(-1)
        # 对话框是模态的，会一直阻塞到这个线程拿到结果
        if not ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            return ""
    except Exception:
        return ""
    return buf.value or ""


def list_devices_detail():
    """返回 [(serial, state)]，state 为 adb 报的 device / unauthorized / offline 等。

    list_devices() 只留可用设备；这里把未授权、离线的也带出来，前端才能提示
    「已插上但没在手机上点允许」，而不是看起来像根本没插设备。
    """
    out = []
    try:
        r = subprocess.run([ADB, "devices"], capture_output=True, text=True, timeout=30)
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line or line.startswith("List") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                out.append((parts[0], parts[1]))
    except Exception:
        pass
    return out


def list_devices():
    return [serial for serial, state in list_devices_detail() if state == "device"]


def device_owner_pkg(serial):
    """读设备当前 Device Owner 的包名，没有就返回空串。

    解析 `dumpsys device_policy` 开头那段（Android 11 没有 `dpm list-owners`）：
        Device Owner:
          admin=ComponentInfo{com.hsy.devupdate/com.hsy.devupdate.ApkDeviceAdmin}
          name=
          package=com.hsy.devupdate
    """
    try:
        rc, out = adb_shell(serial, ["shell", "dumpsys", "device_policy"], timeout=20)
        lines = (out or "").splitlines()
        for i, ln in enumerate(lines):
            if ln.strip().startswith("Device Owner:"):
                for nxt in lines[i + 1:i + 8]:
                    t = nxt.strip()
                    if not t:
                        continue
                    if t.startswith("package="):
                        return t.split("=", 1)[1].strip()
                    if t.startswith("Enabled"):
                        break
                return ""
    except Exception:
        pass
    return ""


def all_device_owners(serials=None):
    """并行读多台设备的 Device Owner 包名，返回 {serial: pkg}（没有为空串）。"""
    devs = list(serials) if serials else list_devices()
    result, guard = {}, threading.Lock()

    def work(s):
        pkg = device_owner_pkg(s)
        with guard:
            result[s] = pkg

    threads = [threading.Thread(target=work, args=(s,), daemon=True) for s in devs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=25)
    for s in devs:
        result.setdefault(s, "")
    return result


def get_battery(serial):
    """读单台设备电量，返回 {serial, level, charging, ok, error}。

    优先 `dumpsys battery`（能同时拿到充放电状态），失败再退到 sysfs capacity。
    level 取不到时为 None（前端显示“未知”，不猜 0）。
    """
    info = {"serial": serial, "level": None, "charging": False, "ok": False, "error": ""}
    scale = 100
    try:
        rc, out = adb_shell(serial, ["shell", "dumpsys", "battery"], timeout=15)
        text = out or ""
        raw = None
        if rc == 0 and "level" in text:
            for ln in text.splitlines():
                k, _, v = ln.strip().partition(":")
                k, v = k.strip().lower(), v.strip()
                if k == "level":
                    try:
                        raw = int(float(v))
                    except Exception:
                        pass
                elif k == "scale":
                    try:
                        scale = int(float(v)) or 100
                    except Exception:
                        scale = 100
                elif k == "status":
                    if v in ("2", "5"):            # 2=charging 5=full
                        info["charging"] = True
                elif k in ("ac powered", "usb powered", "wireless powered"):
                    if v.lower() == "true":
                        info["charging"] = True
        if raw is not None:
            lvl = raw * 100 // scale if scale > 0 else raw
            info["level"] = max(0, min(100, lvl))
    except Exception as e:
        info["error"] = str(e)

    if info["level"] is None:
        # 兜底：直接读 sysfs
        for node in ("/sys/class/power_supply/battery/capacity",
                     "/sys/class/power_supply/BAT0/capacity"):
            try:
                rc, out = adb_shell(serial, ["shell", "cat", node], timeout=10)
                first = (out or "").strip().splitlines()[0].strip() if (out or "").strip() else ""
                if first.isdigit():
                    info["level"] = max(0, min(100, int(first)))
                    info["error"] = ""
                    break
            except Exception:
                pass
        if info["level"] is None and not info["error"]:
            info["error"] = "读取不到电量（dumpsys 与 sysfs 均无数据）"

    info["ok"] = info["level"] is not None
    return info


def all_batteries(serials=None):
    """并行读多台设备电量，返回 {serial: info}。"""
    devs = list(serials) if serials else list_devices()
    result, guard = {}, threading.Lock()

    def work(s):
        b = get_battery(s)
        with guard:
            result[s] = b

    threads = [threading.Thread(target=work, args=(s,), daemon=True) for s in devs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=25)
    for s in devs:
        result.setdefault(s, {"serial": s, "level": None, "charging": False,
                              "ok": False, "error": "读取超时"})
    return result


LOCAL_ADB_PORT = 5555


def ensure_local_adb_port(serial, port=LOCAL_ADB_PORT):
    """让设备开机自动监听 adb 端口，供设备上「安装包更新」的一键授权使用。

    只写 persist.adb.tcp.port（重启后 adbd 自动监听），不在这里重启 adbd，
    避免打断安装流程；已经有值就直接跳过。返回 (ok, msg)。
    """
    try:
        cur = adb_shell(serial, ["getprop", "persist.adb.tcp.port"], timeout=15)[1]
        if (cur or "").strip() == str(port):
            return True, "persist.adb.tcp.port 已是 %s" % port
        adb_shell(serial, ["setprop", "persist.adb.tcp.port", str(port)], timeout=15)
        now = adb_shell(serial, ["getprop", "persist.adb.tcp.port"], timeout=15)[1]
        if (now or "").strip() == str(port):
            return True, "已设置 persist.adb.tcp.port=%s（重启后自动开启）" % port
        return False, "设置 persist.adb.tcp.port 失败"
    except Exception as e:
        return False, str(e)


def device_ip(serial):
    """读设备 wlan0 的 IPv4 地址；读不到返回空串。

    `ip addr show wlan0` 给的是 inet x.x.x.x；`ip route get` 给的是 src x.x.x.x，
    两种格式都兼容。刻意重试一次：刚连上 WiFi 时第一条命令偶尔还没地址。
    """
    for _ in range(2):
        for args in (["shell", "ip", "-4", "addr", "show", "wlan0"],
                     ["shell", "ip", "route", "get", "8.8.8.8"]):
            try:
                _rc, out = adb_shell(serial, args, timeout=20)
            except Exception:
                continue
            m = re.search(r"(?:inet|src)\s+(\d{1,3}(?:\.\d{1,3}){3})", out or "")
            if m and not m.group(1).startswith("127."):
                return m.group(1)
        time.sleep(1)
    return ""


def wifi_debug_enable(serial, port=5555, keep=True):
    """把 USB 设备切到无线调试（adb over TCP）。

    keep=True 时额外写 persist.adb.tcp.port，设备重启后 adbd 会自动监听该端口，
    现场批量部署不用每次重新插线。返回结果同时带日志，供前端卡片展示。
    """
    info = {"ok": False, "serial": serial, "ip": "", "addr": "",
            "keep": bool(keep), "log": [], "error": ""}

    def say(msg):
        info["log"].append(msg)

    try:
        port = int(port or 5555)
    except (TypeError, ValueError):
        port = 5555

    try:
        if ":" in serial:
            ip = serial.rsplit(":", 1)[0]
            say("已是无线设备：" + serial)
        else:
            ip = device_ip(serial)
            if not ip:
                info["error"] = "读不到设备 IP（WiFi 未连接，或设备没有 wlan0）"
                return info
            say("设备 IP：" + ip)
            rc, out = adb_shell(serial, ["root"], timeout=30)
            say("adb root：" + ((out or "").strip() or ("rc=%d" % rc)))
            adb_shell(serial, ["wait-for-device"], timeout=60)
            time.sleep(2)
            if keep:
                adb_shell(serial, ["shell", "setprop", "persist.adb.tcp.port", str(port)], timeout=20)
                say("已写 persist.adb.tcp.port=%d（重启后仍监听）" % port)
            rc, out = adb_shell(serial, ["tcpip", str(port)], timeout=30)
            txt = (out or "").strip()
            say("adb tcpip %d：%s" % (port, txt or ("rc=%d" % rc)))
            if rc != 0:
                info["error"] = txt or "adb tcpip 失败（设备可能没有 root）"
                return info
            time.sleep(2)

        addr = "%s:%d" % (ip, port)
        info["ip"], info["addr"] = ip, addr
        connected = False
        for attempt in range(1, 7):
            r = adb_run("", ["connect", addr], timeout=20)
            txt = (r.get("out") or "").strip()
            say("adb connect（第 %d 次）：%s" % (attempt, txt or r.get("error", "")))
            low = txt.lower()
            if "connected to" in low and "cannot" not in low and "failed" not in low:
                connected = True
                break
            time.sleep(2)
        if not connected:
            info["error"] = "adb connect 失败（检查电脑与设备是否同一网段、AP 是否开了客户端隔离）"
            return info

        for _attempt in range(1, 6):
            state = dict(list_devices_detail()).get(addr, "")
            if state == "device":
                info["ok"] = True
                say("校验通过：%s 已在线" % addr)
                break
            say("等待 %s 变为 device（当前 %s）" % (addr, state or "未出现"))
            time.sleep(2)
        if not info["ok"] and not info["error"]:
            info["error"] = "adb 已连接但设备未就绪"
    except Exception as e:
        info["error"] = str(e)
    return info


def wifi_debug_disable(serial):
    """关闭无线调试：清持久化属性 -> adb usb 切回 USB -> 断开该无线地址。"""
    res = {"ok": False, "serial": serial, "log": [], "error": ""}

    def say(msg):
        res["log"].append(msg)

    addr = serial if ":" in serial else ""
    try:
        adb_shell(serial, ["shell", "setprop", "persist.adb.tcp.port", ""], timeout=20)
        say("已清除 persist.adb.tcp.port")
        rc, out = adb_shell(serial, ["usb"], timeout=30)
        say("adb usb：" + ((out or "").strip() or ("rc=%d" % rc)))
        if addr:
            r = adb_run("", ["disconnect", addr], timeout=20)
            say("adb disconnect %s：%s" % (addr, (r.get("out") or "").strip() or "done"))
        res["ok"] = True
    except Exception as e:
        res["error"] = str(e)
    return res


def wifi_inject(serial, ssid, password, hidden=False):
    """主动注入 WiFi 配置：即使设备当前不在该热点范围内，也把网络写进设备。

    `cmd wifi connect-network` 会先把网络写入 WifiConfigStore 再尝试连接，
    所以现场没有这个 AP 时连接会失败，但配置已经保存；设备移动到覆盖范围后会自动连上。
    返回值区分 saved（配置已保存）与 connected（当前已连上）——老板要的是前者。
    """
    ssid = (ssid or "").strip().strip('"')
    password = password or ""
    res = {"ok": False, "serial": serial, "ssid": ssid, "saved": False,
           "connected": False, "log": [], "error": ""}

    def say(m):
        res["log"].append(m)

    if not ssid:
        res["error"] = "SSID 为空"
        return res
    try:
        adb_shell(serial, ["shell", "svc", "wifi", "enable"], timeout=20)
        sec = "wpa2" if password else "open"
        args = ["shell", "cmd", "wifi", "connect-network", ssid, sec]
        if password:
            args.append(password)
        if hidden:
            args.append("-m")
        rc, out = adb_shell(serial, args, timeout=120)
        text = (out or "").strip()
        say("connect-network：%s" % (text or ("rc=%d" % rc)))
        if rc != 0:
            res["error"] = (text[:300] or "connect-network 失败（设备可能不支持 cmd wifi）")
            return res

        # 配置是否真的进了网络列表 —— 与「当前是否连上」分开判断
        _rc2, out2 = adb_shell(serial, ["shell", "cmd", "wifi", "list-networks"], timeout=40)
        listed = out2 or ""
        if ssid in listed:
            res["saved"] = True
            say("已写入设备网络列表")
        else:
            say("list-networks 未匹配到该 SSID，输出：%s" % (listed.strip()[:300] or "（空）"))

        _rc3, out3 = adb_shell(serial, ["shell", "cmd", "wifi", "status"], timeout=30)
        st = (out3 or "").lower()
        if "wifi is connected" in st and ssid.lower() in st:
            res["connected"] = True
            say("当前已连接")
        else:
            say("当前未连接（不在覆盖范围时正常，配置已保留）")

        # 老固件没有 list-networks 时，退回看命令输出
        if not res["saved"] and not res["connected"]:
            low = text.lower()
            if "connected to" in low or "added" in low or "saved" in low:
                res["saved"] = True
        res["ok"] = bool(res["saved"] or res["connected"])
        if not res["ok"]:
            res["error"] = "未能确认配置已保存（设备可能不支持 cmd wifi list-networks）"
    except Exception as e:
        res["error"] = str(e)
    return res


def check_one_wifi(serial):
    """检测单台设备 WiFi 状态，返回 dict"""
    info = {"serial": serial, "wifi_on": False, "connected": False,
            "ssid": "", "rssi": None, "speed": ""}
    try:
        rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "status"], timeout=30)
        text = out or ""
        info["wifi_on"] = "wifi is enabled" in text.lower()
        if "wifi is connected" in text.lower():
            info["connected"] = True
        # 提取 SSID（兼容带引号/不带引号两种格式）
        import re
        m = re.search(r'WifiInfo:\s*SSID:\s*"?([^",\s]+)"?', text)
        if m:
            info["ssid"] = m.group(1)
        # 提取 RSSI
        m = re.search(r'RSSI:\s*(-?\d+)', text)
        if m:
            info["rssi"] = int(m.group(1))
        # 提取 link speed
        m = re.search(r'Link speed:\s*(\d+)Mbps', text)
        if m:
            info["speed"] = m.group(1) + " Mbps"
    except Exception as e:
        info["error"] = str(e)
    return info


def scan_wifi(serial):
    """让单台设备扫描附近热点，返回去重排序后的 SSID 列表。
    优先用 cmd wifi list-scan-results；失败/为空则回退 dumpsys wifi。
    扫描前先确保 WiFi 开关开启。"""
    ssids = []
    try:
        # 扫描前先确保 WiFi 开启
        rc, st = adb_shell(serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=30)
        if (st or "").strip() != "1":
            adb_shell(serial, ["shell", "svc", "wifi", "enable"], timeout=30)
            time.sleep(2)
        adb_shell(serial, ["shell", "cmd", "wifi", "start-scan"], timeout=20)
        time.sleep(3)
        rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "list-scan-results"], timeout=20)
        # 列格式：BSSID  Frequency  RSSI  Age  SSID  Flags
        # SSID 是第一个以 '[' 开头的 Flags 列之前的 token（BSSID/频率/信号/时长 之后的）
        for line in (out or "").splitlines():
            line = line.strip()
            if not line:
                continue
            tok = line.split()
            flag_idx = None
            for i, t in enumerate(tok):
                if t.startswith("["):
                    flag_idx = i
                    break
            if flag_idx is None or flag_idx <= 4:
                continue  # 无 Flags 或 SSID 为空（隐藏热点）
            ssid = " ".join(tok[4:flag_idx]).strip()
            if ssid:
                ssids.append(ssid)
    except Exception:
        pass
    if not ssids:
        try:
            rc, out = adb_shell(serial, ["shell", "dumpsys", "wifi"], timeout=30)
            import re
            for m in re.finditer(r'SSID:\s*"?([^",\s]+)"?', out or ""):
                s = m.group(1)
                if s and s not in ("<none>", "<unknown ssid>"):
                    ssids.append(s)
        except Exception:
            pass
    seen, result = set(), []
    for s in ssids:
        if s and s not in seen:
            seen.add(s)
            result.append(s)
    return sorted(result)


# ---------------------------------------------------------------- 蓝牙
_BT_MAC_RE = re.compile(r'^([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b\s*(.*)$')
_UI_BOUNDS_RE = re.compile(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"')


def _parse_bt_devices(text):
    """从 dumpsys bluetooth_manager 输出解析蓝牙设备（已配对 / 已连接）。
    返回 [{'mac','name','bonded','connected'}]，按出现顺序去重。"""
    devs, order, section = {}, [], ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        low = line.lower()
        if line.endswith(":"):
            if "bonded" in low:
                section = "bonded"
            elif "connected" in low:
                section = "connected"
            else:
                section = ""
            continue
        m = _BT_MAC_RE.match(line)
        if not m or section not in ("bonded", "connected"):
            continue
        mac = m.group(1).upper()
        name = m.group(2).split("[")[0].strip() or "(未知设备)"
        if mac not in devs:
            devs[mac] = {"mac": mac, "name": name, "bonded": False, "connected": False}
            order.append(mac)
        else:
            if devs[mac]["name"] == "(未知设备)" and name != "(未知设备)":
                devs[mac]["name"] = name
        if section == "bonded":
            devs[mac]["bonded"] = True
        else:
            devs[mac]["connected"] = True
    return [devs[m] for m in order]


def scan_bluetooth(serial):
    """读取单台设备蓝牙：已配对设备 + （若系统正在发现）附近设备。
    纯读取，不改变设备界面。"""
    try:
        rc, st = adb_shell(serial, ["shell", "settings", "get", "global", "bluetooth_on"], timeout=30)
        if (st or "").strip() != "1":
            adb_shell(serial, ["shell", "svc", "bluetooth", "enable"], timeout=30)
            time.sleep(2)
        rc, out = adb_shell(serial, ["shell", "dumpsys", "bluetooth_manager"], timeout=30)
        return {"devices": _parse_bt_devices(out or ""), "error": ""}
    except Exception as e:
        return {"devices": [], "error": str(e)}


def _dump_ui_nodes(serial):
    """uiautomator dump 当前界面，返回 [{'text','x','y'}]（x,y 为控件中心坐标）。"""
    adb_shell(serial, ["shell", "uiautomator", "dump", "/data/local/tmp/_bt_ui.xml"], timeout=30)
    rc, xml = adb_shell(serial, ["exec-out", "cat", "/data/local/tmp/_bt_ui.xml"], timeout=30)
    if not xml or "<node" not in xml:
        return []
    nodes = []
    for tag in re.findall(r'<node\b[^>]*?>', xml):
        m = re.search(r'text="([^"]*)"', tag)
        text = (m.group(1) if m else "").strip()
        if not text:
            continue
        b = _UI_BOUNDS_RE.search(tag)
        if not b:
            continue
        x1, y1, x2, y2 = map(int, b.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        nodes.append({"text": text, "x": (x1 + x2) // 2, "y": (y1 + y2) // 2})
    return nodes


def _find_ui_node(nodes, contains=None, texts=None):
    """找界面节点：text 含 contains（不区分大小写）；或 text 精确命中 texts 之一。
    比较前去掉空白，兼容部分 ROM 给中文按钮插空格（如「配 对」）的情况。"""
    def norm(s):
        return re.sub(r'\s+', '', s or "")
    if contains:
        c = norm(contains).lower()
        for n in nodes:
            if c in norm(n["text"]).lower():
                return n
    if texts:
        ts = {norm(t) for t in texts}
        for n in nodes:
            if norm(n["text"]) in ts:
                return n
    return None


def pair_bluetooth(serial, target):
    """UI 自动化配对蓝牙设备（主要针对蓝牙耳机）。

    流程：确保蓝牙开启 → 亮屏解锁 → 打开系统蓝牙设置（该页会自动扫描）→
    轮询界面找到目标设备并点击 → 如出现配对确认框则点确认 → 校验是否已配对。
    返回 {ok, steps, error}。注意：依赖系统界面文案，不同 ROM 可能需调整。
    """
    steps = []

    def note(msg):
        steps.append(msg)
        log(serial, "       " + msg)

    target = (target or "").strip()
    if not target:
        return {"ok": False, "steps": steps, "error": "未填写目标设备名称"}

    # 1) 确保蓝牙开启
    rc, st = adb_shell(serial, ["shell", "settings", "get", "global", "bluetooth_on"], timeout=30)
    if (st or "").strip() != "1":
        adb_shell(serial, ["shell", "svc", "bluetooth", "enable"], timeout=30)
        time.sleep(2)
    note("蓝牙已开启")

    # 2) 亮屏 + 解锁（UI 自动化需要屏幕可用）
    adb_shell(serial, ["shell", "input", "keyevent", "KEYCODE_WAKEUP"], timeout=15)
    adb_shell(serial, ["shell", "wm", "dismiss-keyguard"], timeout=15)
    time.sleep(1)

    # 3) 打开系统蓝牙设置页（该页会自动开始扫描附近设备）
    adb_shell(serial, ["shell", "am", "start", "-a", "android.settings.BLUETOOTH_SETTINGS"], timeout=30)
    time.sleep(3)
    note("已打开系统蓝牙设置")

    # 4) 轮询查找目标设备并点击
    tapped = False
    for attempt in range(6):
        nodes = _dump_ui_nodes(serial)
        if not nodes:
            note(f"第{attempt + 1}次：界面读取失败，重试…")
            time.sleep(2)
            continue
        hit = _find_ui_node(nodes, contains=target)
        if not hit:
            note(f"第{attempt + 1}次：暂未发现「{target}」，继续等待扫描…")
            time.sleep(2)
            continue
        adb_shell(serial, ["shell", "input", "tap", str(hit["x"]), str(hit["y"])], timeout=20)
        note(f"已点击「{hit['text']}」")
        tapped = True
        time.sleep(2)
        break
    if not tapped:
        return {"ok": False, "steps": steps,
                "error": f"未在蓝牙设置里找到「{target}」（请确认耳机已进入配对模式）"}

    # 5) 处理配对确认弹窗（不同 ROM 文案不同）
    for _ in range(3):
        nodes = _dump_ui_nodes(serial)
        btn = _find_ui_node(nodes, texts=("配对", "PAIR", "Pair", "确定", "OK", "连接", "Connect"))
        if btn:
            adb_shell(serial, ["shell", "input", "tap", str(btn["x"]), str(btn["y"])], timeout=20)
            note(f"点击确认「{btn['text']}」")
            time.sleep(2)
            break
        time.sleep(2)

    # 6) 校验是否已配对
    rc, out = adb_shell(serial, ["shell", "dumpsys", "bluetooth_manager"], timeout=30)
    devs = _parse_bt_devices(out or "")
    tl = target.lower()
    ok = any(tl in d["name"].lower() and d["bonded"] for d in devs)
    note("配对成功" if ok else "未能确认配对结果（设备可能仍需手动确认）")
    return {"ok": ok, "steps": steps, "error": "" if ok else "未确认配对成功"}


def check_all_wifi():
    """并行检测所有在线设备 WiFi，返回 [(device, list)]"""
    devs = list_devices()
    if not devs:
        return [], []
    results = {}
    ts = []
    for d in devs:
        t = threading.Thread(target=lambda s=d: results.__setitem__(s, check_one_wifi(s)),
                             daemon=True)
        t.start()
        ts.append(t)
    for t in ts:
        t.join(timeout=60)
    ls = [results.get(d) for d in devs]
    return devs, ls


def collect_device_info(serial):
    """收集单台设备 MAC + ANDROID_ID，返回 dict"""
    info = {"serial": serial, "mac": "", "android_id": ""}
    try:
        rc, out = adb_shell(serial, ["shell", "ip", "addr", "show", "wlan0"], timeout=20)
        for line in (out or "").splitlines():
            if "link/ether" in line:
                parts = line.split()
                if len(parts) >= 2:
                    info["mac"] = parts[1].lower()
                break
        rc, out = adb_shell(serial, ["shell", "settings", "get", "secure", "android_id"], timeout=20)
        info["android_id"] = (out or "").strip()
    except Exception as e:
        info["error"] = str(e)
    return info


def collect_device_id(serial, pkg, act, wait=20):
    """重启当前 Unity 应用（force-stop + am start，非重启设备），从 logcat 里
    [Heartbeat] 的 deviceId 提取 SystemInfo.deviceUniqueIdentifier（32 位 hex）。
    返回字符串，失败返回 ''。
    """
    pat = re.compile(r'"deviceId"\s*:\s*"([0-9a-fA-F]{32})"')
    found = ""
    try:
        adb_shell(serial, ["logcat", "-c"], timeout=10)     # 清空缓冲
        # 先停掉应用，再重新启动，强制重新发送 heartbeat（不重启设备）
        adb_shell(serial, ["shell", "am", "force-stop", pkg], timeout=30)
        time.sleep(2)
        adb_shell(serial, ["shell", "am", "start", "-n", f"{pkg}/{act}"], timeout=30)
        deadline = time.time() + wait
        while time.time() < deadline:
            rc, out = adb_shell(serial, ["logcat", "-d"], timeout=15)
            m = pat.search(out or "")
            if m:
                found = m.group(1).lower()
                break
            time.sleep(1)
    except Exception:
        pass
    return found


def collect_all_device_info():
    """并行收集所有在线设备的 MAC + ANDROID_ID"""
    devs = list_devices()
    if not devs:
        return [], []
    results = {}
    ts = []
    for d in devs:
        t = threading.Thread(target=lambda s=d: results.__setitem__(s, collect_device_info(s)),
                             daemon=True)
        t.start()
        ts.append(t)
    for t in ts:
        t.join(timeout=60)
    ls = [results.get(d) for d in devs]
    return devs, ls


def collect_all_device_id(serials=None, wait=30, pkg=None, act=None):
    """并行抓取所有（或指定）在线设备的 Unity deviceId，返回 {serial: device_id}"""
    pkg = pkg or DEFAULTS["PKG"]
    act = act or DEFAULTS["ACT"]
    if serials is None:
        serials = list_devices()
    if not serials:
        return {}
    results = {}
    ts = []
    for s in serials:
        t = threading.Thread(target=lambda ss=s: results.__setitem__(ss, collect_device_id(ss, pkg, act, wait=wait)),
                             daemon=True)
        t.start()
        ts.append(t)
    for t in ts:
        t.join(timeout=wait + 20)
    return results


def persist_device_id(serial, device_id):
    """把 device_id 写入持久化对照表（只增不减），并同步 STATUS 的 dev_info（不改 state）"""
    if not device_id:
        return
    with MACMAP_LOCK:
        fl = load_macmap()
        cur = fl.setdefault(serial, {})
        cur["device_id"] = device_id
        try:
            with open(MACMAP_FILE, "w", encoding="utf-8") as f:
                json.dump(fl, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    with LOCK:
        if serial in STATUS and isinstance(STATUS[serial], dict):
            STATUS[serial].setdefault("dev_info", {})["device_id"] = device_id


def delete_macmap(serial):
    """从持久化对照表删除指定 serial 的记录，并清掉内存里对应 dev_info"""
    with MACMAP_LOCK:
        data = load_macmap()
        if serial in data:
            del data[serial]
        try:
            with open(MACMAP_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    with LOCK:
        if serial in STATUS and isinstance(STATUS[serial], dict):
            STATUS[serial].pop("dev_info", None)


def clear_macmap():
    """一键清空采集对照表（重新开始记录装机台数），返回清掉的条数。"""
    with MACMAP_LOCK:
        try:
            n = len(load_macmap())
        except Exception:
            n = 0
        try:
            with open(MACMAP_FILE, "w", encoding="utf-8") as f:
                json.dump({}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return n


def reconnect_wifi(serial, ssid, wifi_pass):
    """单台设备重连 WiFi：确保开启 -> connect-network -> 验证，返回结果"""
    result = {"serial": serial, "ok": False, "connected": False,
              "ssid": ssid, "rssi": None, "speed": "", "steps": []}

    def st(title, ok, detail=""):
        result["steps"].append({"name": title, "ok": ok, "detail": detail})

    try:
        # 1. 确保 WiFi 开启
        rc, out = adb_shell(serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=30)
        if out.strip() != "1":
            adb_shell(serial, ["shell", "svc", "wifi", "enable"], timeout=30)
            time.sleep(2)
            st("enable_wifi", True)

        # 2. 连接
        if not ssid:
            result["steps"].append({"name": "ssid_empty", "ok": False, "detail": "未填 SSID"})
            return result
        if wifi_pass:
            rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "connect-network",
                                         ssid, "wpa2", wifi_pass], timeout=60)
        else:
            rc, out = adb_shell(serial, ["shell", "cmd", "wifi", "connect-network",
                                         ssid, "open"], timeout=60)
        st("connect", True, (out or "").strip())
        if "connection failed" in (out or "").lower():
            result["steps"].append({"name": "connect", "ok": False, "detail": (out or "").strip()})
        # 3. 轮询验证连接
        connected = False
        for attempt in range(1, 6):
            time.sleep(3)
            info = check_one_wifi(serial)
            if info["connected"] and ssid.lower() in (info.get("ssid") or "").lower():
                connected = True
                result.update(connected=True, rssi=info["rssi"], speed=info["speed"],
                              ssid=info["ssid"], ok=True)
                st("verify", True, f"第{attempt}次确认已连接 {ssid}")
                break
        if not connected:
            st("verify", False, f"未能确认连接到 {ssid}")
            last = check_one_wifi(serial)
            result["connected"] = last["connected"]
            result["ssid"] = last["ssid"]
    except Exception as e:
        st("error", False, str(e))
    return result


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            path = "/index.html"
        if path == "/api/devices":
            detail = list_devices_detail()
            online = [s for s, st in detail if st == "device"]
            self._send(200, {
                "devices": online,
                "pending": [{"serial": s, "state": st} for s, st in detail if st != "device"],
                "owners": all_device_owners(online) if online else {},
            })
            return
        if path == "/api/battery":
            self._send(200, {"batteries": all_batteries()})
            return
        if path == "/api/status":
            with LOCK:
                data = []
                for ser, st in sorted(STATUS.items()):
                    cp = dict(st)
                    cp["logs"] = list(st["logs"])
                    cp["steps"] = list(st["steps"])
                    data.append(cp)
            self._send(200, {"devices": data})
            return
        if path == "/api/config":
            self._send(200, dict(DEFAULTS))
            return
        if path == "/api/version":
            lv = read_local_version()
            self._send(200, {"version": lv.get("version", ""), "has_file": bool(lv)})
            return
        if path == "/api/cdn_packages":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            api_key = (qs.get("api_key") or [""])[0].strip()
            all_vers = (qs.get("all") or ["0"])[0].strip() in ("1", "true", "yes")
            try:
                self._send(200, list_ar_packages(api_key, include_all=all_vers))
            except ArAuthError as e:
                self._send(200, {"packages": [], "need_key": True,
                                 "error": str(e) or "需要访问密钥"})
            except Exception as e:
                self._send(200, {"packages": [], "error": "查询失败：%s" % e})
            return
        if path == "/api/check_update":
            local = read_local_version().get("version", "")
            # cached=1：用启动时静默检查的结果，秒回，避免页面一开就等十几秒
            if "cached=1" in (self.path or "") and REMOTE_UPDATE.get("checked") \
                    and time.time() - REMOTE_UPDATE.get("at", 0) < 600:
                rv = REMOTE_UPDATE.get("remote", "")
                self._send(200, {"ok": True, "local": local, "remote": rv,
                                 "has_update": bool(REMOTE_UPDATE.get("has")) and
                                               ver_tuple(rv) > ver_tuple(local),
                                 "changed": [], "notes": REMOTE_UPDATE.get("notes", "")})
                return
            try:
                remote = fetch_remote_version()
            except Exception as e:
                self._send(200, {"ok": False, "local": local, "error": str(e)})
                return
            rv = remote.get("version", "")
            changed = []
            for rel, want in (remote.get("files", {}) or {}).items():
                fp = os.path.join(PROJECT_DIR, rel.replace("/", os.sep))
                if _md5_file(fp).lower() != str(want).lower():
                    changed.append(rel)
            # 🔴 2026-12-21：`devupdate-app/*`（安装包更新助手的 APK / 清单）有自己的自更新通道。
            # 发助手新版时只 push 那两文件、不重发 launcher，仓库里的 APK 变了但 version.json 里
            # 记的 MD5 还是旧值 → 如果把它算进 changed，安装工具就会永远「发现新版本 v同号」
            # （老板反馈「一直显示有新版本」，实测 changed=["devupdate-app/DevUpdate.apk"]）。
            # 所以版本号相同时，只看 `devupdate-app/` 以外的文件有没有漂移；
            # 版本号真的更高时（rv > local）照常更新，顺便把 devupdate-app/ 对齐。
            only_helper = bool(changed) and all(r.startswith("devupdate-app/") for r in changed)
            has_update = (ver_tuple(rv) > ver_tuple(local)) or (bool(changed) and not only_helper)
            self._send(200, {"ok": True, "local": local, "remote": rv,
                             "has_update": has_update,
                             "changed": changed, "notes": remote.get("notes", "")})
            return
        if path == "/api/update_status":
            with LOCK:
                st = dict(UPDATE_STATE)
            st["progress"] = _read_update_progress()
            st["log"] = _read_update_log()
            st["version"] = read_local_version().get("version", "")
            self._send(200, st)
            return
        if path == "/api/apks":
            apks = [f for f in os.listdir(PROJECT_DIR)
                    if f.lower().endswith(".apk")]
            apks = sorted(apks, key=str.lower)
            # external：本机选过的外部 APK 绝对路径（不在项目目录里，也不复制过来）
            self._send(200, {"apks": apks, "external": load_ext_apks()})
            return
        if path == "/api/download_status":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tid = (qs.get("task_id") or [""])[0].strip()
            with DL_LOCK:
                task = dict(DL_TASK)
            if not task or (tid and task.get("task_id") != tid):
                self._send(404, {"error": "下载任务不存在（服务重启过？）"})
                return
            task.pop("cancel", None)
            self._send(200, task)
            return
        if path == "/api/apk_info":
            # 解析指定 APK 的包名与启动 Activity（项目目录内的文件名，或任意本地绝对路径）
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            apk_name = ""
            for kv in qs.split("&"):
                if kv.startswith("apk="):
                    apk_name = urllib.parse.unquote(kv[4:])
                    break
            full, err = resolve_apk({"apk": apk_name})
            if err:
                self._send(404, {"error": err})
                return
            pkg, act = parse_apk_manifest(full)
            self._send(200, {"apk": os.path.basename(full), "pkg": pkg or "", "act": act or ""})
            return
        if path == "/api/apps":
            # 列出指定设备已安装的第三方应用
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            serial = (qs.get("serial") or [""])[0].strip()
            if not serial:
                self._send(400, {"error": "serial required"})
                return
            self._send(200, list_installed_apps(serial))
            return
        if path == "/api/logcat":
            # 查看单台设备的 logcat 尾部（快照）。lines=尾部行数，spec=logcat 过滤器
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            serial = (qs.get("serial") or [""])[0].strip()
            if not serial:
                self._send(400, {"error": "serial required"})
                return
            try:
                lines = int((qs.get("lines") or ["600"])[0])
            except ValueError:
                lines = 600
            lines = max(50, min(lines, 3000))
            spec = (qs.get("spec") or [""])[0].strip()
            # 过滤表达式校验：拒绝含 - 开头（避免被 adb 当成选项）与非法字符
            if spec and (spec.startswith("-") or not LOGCAT_SPEC_OK.match(spec)):
                self._send(400, {"error": "invalid spec"})
                return
            self._send(200, dump_logcat(serial, lines, spec))
            return
        if path == "/api/fsa_status":
            fsa_dir = os.path.join(PROJECT_DIR, "fsa")
            files, bad = [], []
            if os.path.isdir(fsa_dir):
                for root, _dirs, fnames in os.walk(fsa_dir):
                    for fn in fnames:
                        if fn.lower().endswith(".meta"):
                            continue
                        rel = os.path.relpath(
                            os.path.join(root, fn), fsa_dir).replace("\\", "/")
                        (files if is_fsa_file(fn) else bad).append(rel)
            # 顺便报告当前选中 APK 是否内置 assets/aikit/fsa
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            apk_arg = (q.get("apk") or [""])[0]
            apk_has_fsa, apk_fsa_count, apk_fsa_bad = None, 0, []
            apk_base = os.path.basename(apk_arg.replace("\\", "/")) if apk_arg else ""
            if apk_arg:
                # 支持任意本地绝对路径（本机选择的外部 APK）
                apk_path, _err = resolve_apk({"apk": apk_arg})
                if apk_path and os.path.isfile(apk_path):
                    n, ab = fsa_in_apk_report(apk_path)
                    if n is not None:
                        apk_has_fsa, apk_fsa_count, apk_fsa_bad = n > 0, n, ab
            self._send(200, {"exists": os.path.isdir(fsa_dir),
                             "count": len(files), "files": files[:200],
                             "bad_count": len(bad), "bad_files": bad[:50],
                             "apk": apk_base,
                             "apk_has_fsa": apk_has_fsa,
                             "apk_fsa_count": apk_fsa_count,
                             "apk_fsa_bad": apk_fsa_bad[:50],
                             "local_apk": read_fsa_meta().get("apk", ""),
                             "local_for_apk": bool(apk_base and read_fsa_meta().get("apk") == apk_base)})
            return
        if path == "/api/prefs":
            # 上次填写的界面配置（WiFi 名称/密码），供前端自动回填
            self._send(200, load_prefs())
            return
        if path == "/api/wificheck":
            devs, results = check_all_wifi()
            summary = {"total": len(results),
                       "connected": sum(1 for r in results if r and r.get("connected")),
                       "wifi_off": sum(1 for r in results if r and not r.get("wifi_on"))}
            self._send(200, {"devices": devs, "wifi": results, "summary": summary})
            return
        if path == "/api/wifi_scan":
            # 用第一台在线设备扫描附近热点
            devs = list_devices()
            if not devs:
                self._send(200, {"ssids": [], "error": "no device"})
                return
            serial = (self.path.split("?serial=", 1)[1].split("&")[0]
                      if "serial=" in self.path else devs[0])
            ssids = scan_wifi(serial)
            self._send(200, {"serial": serial, "ssids": ssids})
            return
        if path == "/api/bt_scan":
            # 用第一台在线设备读取蓝牙设备（已配对/在线）
            devs = list_devices()
            if not devs:
                self._send(200, {"devices": [], "error": "no device"})
                return
            serial = (self.path.split("?serial=", 1)[1].split("&")[0]
                      if "serial=" in self.path else devs[0])
            result = scan_bluetooth(serial)
            self._send(200, {"serial": serial, **result})
            return
        if path == "/api/macmap":
            # auto=0 时只读文件历史记录，不自动采集/补全/落盘（删除记录后不会被重新加回）
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            auto_collect = "auto=0" not in qs
            filemap = load_macmap()
            if not auto_collect:
                merged = {}
                order = []
                for s, di in filemap.items():
                    merged[s] = {"serial": s, "mac": di.get("mac", ""),
                                 "android_id": di.get("android_id", ""),
                                 "device_id": di.get("device_id", "")}
                    order.append(s)
                info_list = [merged[s] for s in order]
                self._send(200, {"devices": order, "info": info_list})
                return
            online, onl_info_list = collect_all_device_info()
            onl_info = dict(zip(online, onl_info_list))
            with LOCK:
                known = dict(STATUS)
            merged = {}   # serial -> info
            order = []
            # 1) 持久化文件里的历史记录（跨重启、含离线设备）
            for s, di in filemap.items():
                merged[s] = {"serial": s, "mac": di.get("mac", ""),
                             "android_id": di.get("android_id", ""),
                             "device_id": di.get("device_id", "")}
                order.append(s)
            # 2) 本次会话 STATUS 覆盖（含 /api/devicewifi 等收集到的）
            for s, rec in known.items():
                di = (rec or {}).get("dev_info") or {}
                if not (di.get("mac") or di.get("android_id") or di.get("device_id")):
                    continue
                if s not in merged:
                    merged[s] = {"serial": s, "mac": "", "android_id": "", "device_id": ""}
                    order.append(s)
                if di.get("mac"):
                    merged[s]["mac"] = di["mac"]
                if di.get("android_id"):
                    merged[s]["android_id"] = di["android_id"]
                if di.get("device_id"):
                    merged[s]["device_id"] = di["device_id"]
            # 3) 当前在线设备实时补全（含未装过的新设备）
            for s in online:
                if s not in merged:
                    merged[s] = onl_info.get(s) or {"serial": s, "mac": "", "android_id": "",
                                                    "device_id": ""}
                    order.append(s)
                else:
                    di = onl_info.get(s) or {}
                    if di.get("mac"):
                        merged[s]["mac"] = di["mac"]
                    if di.get("android_id"):
                        merged[s]["android_id"] = di["android_id"]
            # 把本次在线/已采集到的值 patch 进持久化文件（只增不减，防止并发丢记录）
            try:
                with MACMAP_LOCK:
                    fl = load_macmap()
                    for s, mi in merged.items():
                        if not (mi.get("mac") or mi.get("android_id") or mi.get("device_id")):
                            continue
                        cur = fl.setdefault(s, {})
                        if mi.get("mac"):
                            cur["mac"] = mi["mac"]
                        if mi.get("android_id"):
                            cur["android_id"] = mi["android_id"]
                        if mi.get("device_id"):
                            cur["device_id"] = mi["device_id"]
                    with open(MACMAP_FILE, "w", encoding="utf-8") as f:
                        json.dump(fl, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
            info_list = [merged[s] for s in order]
            self._send(200, {"devices": order, "info": info_list})
            return
        # static files
        fname = os.path.normpath(os.path.join(BASE_DIR, path.lstrip("/")))
        if os.path.isfile(fname):
            if fname.endswith(".html"):
                ctype = "text/html; charset=utf-8"
            elif fname.endswith(".js"):
                ctype = "application/javascript; charset=utf-8"
            elif fname.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            else:
                ctype = "application/octet-stream"
            try:
                with open(fname, "rb") as f:
                    self._send(200, f.read(), ctype)
                return
            except Exception:
                pass
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] == "/api/update":
            ok, err = start_self_update()
            if not ok:
                self._send(200, {"ok": False, "running": True, "error": err})
                return
            self._send(200, {"ok": True, "started": True, "self": True})
            return
        if self.path.split("?")[0] == "/api/restart":
            # 重启主程序：复制自身到 %TEMP%，由副本在旧进程退出后拉起新版
            if not getattr(sys, "frozen", False):
                self._send(400, {"ok": False, "error": "命令行方式运行无需重启"})
                return
            copy = _copy_self_to_temp("restart")
            if not copy:
                self._send(500, {"ok": False, "error": "无法创建重启助手"})
                return
            try:
                _spawn_detached([copy, "--respawn", "--root", PROJECT_DIR])
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
                return
            self._send(200, {"ok": True})
            threading.Timer(1.0, lambda: os._exit(0)).start()
            return
        if self.path.split("?")[0] == "/api/pick_apk":
            # 本机原生文件框：返回磁盘绝对路径，APK 不用上传/复制
            if not PICK_LOCK.acquire(blocking=False):
                self._send(409, {"error": "已经有一个选择窗口打开了"})
                return
            try:
                known = load_ext_apks()
                init_dir = os.path.dirname(known[0]) if known else PROJECT_DIR
                picked = pick_apk_dialog(init_dir)
            finally:
                PICK_LOCK.release()
            if not picked:
                self._send(200, {"apk": "", "cancel": True})
                return
            save_ext_apk(picked)
            self._send(200, {"apk": picked})
            return
        if self.path.split("?")[0] == "/api/upload_apk":
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0:
                self._send(400, {"error": "empty body"})
                return
            if length > 4_000_000_000:   # 4GB 上限（流式写盘，不再整包读进内存）
                self._send(400, {"error": "file too large (>4GB)"})
                return
            name = urllib.parse.unquote(self.path.split("name=", 1)[1]) if "name=" in self.path else "upload.apk"
            fname = os.path.basename(name).strip()
            if not fname or fname.lower() == "blob":
                fname = "upload.apk"
            if not fname.lower().endswith(".apk"):
                fname += ".apk"
            dest = os.path.join(PROJECT_DIR, fname)
            try:
                remain = length
                with open(dest, "wb") as f:
                    while remain > 0:
                        chunk = self.rfile.read(min(8 * 1024 * 1024, remain))
                        if not chunk:
                            raise IOError("连接中断，上传不完整")
                        f.write(chunk)
                        remain -= len(chunk)
            except Exception as e:
                try:
                    if os.path.exists(dest):
                        os.remove(dest)
                except Exception:
                    pass
                self._send(400, {"error": str(e)})
                return
            self._send(200, {"apk": fname})
            return
        if self.path.split("?")[0] == "/api/bt_pair":
            # 蓝牙配对（UI 自动化）：打开系统蓝牙设置、点选目标设备完成配对
            data = self._read_body()
            target = (data.get("target") or "").strip()
            serial = (data.get("serial") or "").strip()
            devs = list_devices()
            if not devs:
                self._send(200, {"ok": False, "steps": [], "error": "no device"})
                return
            if not serial or serial not in devs:
                serial = devs[0]
            if not target:
                self._send(400, {"ok": False, "steps": [], "error": "target required"})
                return
            result = pair_bluetooth(serial, target)
            result["serial"] = serial
            self._send(200, result)
            return
        if self.path.split("?")[0] == "/api/adb":
            # ADB 终端：执行任意 adb 子命令（命令不带 adb 前缀，由后端以列表传参，无 shell 注入面）
            data = self._read_body()
            serial = (data.get("serial") or "").strip()
            cmd = (data.get("cmd") or "").strip()
            if not cmd:
                self._send(400, {"error": "cmd required"})
                return
            try:
                args = shlex.split(cmd, posix=True)
            except ValueError as e:
                self._send(400, {"error": f"命令解析失败：{e}"})
                return
            if serial and serial not in list_devices():
                self._send(200, {"rc": -1, "out": "",
                                 "error": f"设备未连接：{serial}（请先点「刷新设备」）"})
                return
            try:
                tmo = int(data.get("timeout") or 30)
            except (TypeError, ValueError):
                tmo = 30
            tmo = max(5, min(tmo, 120))
            self._send(200, adb_run(serial, args, tmo))
            return
        if self.path.split("?")[0] == "/api/logcat_clear":
            data = self._read_body()
            serial = (data.get("serial") or "").strip()
            if not serial:
                self._send(400, {"error": "serial required"})
                return
            self._send(200, clear_logcat(serial))
            return
        if self.path.split("?")[0] == "/api/prefs":
            data = self._read_body()
            ssid = (data.get("wifi_ssid") or "").strip()
            wifi_pass = data.get("wifi_pass")
            wifi_pass = "" if wifi_pass is None else str(wifi_pass)
            ok = save_prefs(ssid, wifi_pass)
            self._send(200, {"ok": ok})
            return
        if self.path.split("?")[0] == "/api/reboot":
            data = self._read_body()
            serials = data.get("serials") or []
            if not serials:
                serials = list_devices()
            for s in serials:
                threading.Thread(target=reboot_one, args=(s,)).start()
            self._send(200, {"ok": True, "started": len(serials)})
            return
        if self.path.split("?")[0] == "/api/scrcpy":
            data = self._read_body()
            serial = (data.get("serial") or "").strip()
            if not serial:
                self._send(400, {"ok": False, "error": "缺少 serial"})
                return
            ok, err = launch_scrcpy(serial)
            self._send(200, {"ok": ok, "error": err})
            return
        if self.path.split("?")[0] == "/api/poweroff":
            data = self._read_body()
            serials = data.get("serials") or []
            if not serials:
                serials = list_devices()
            for s in serials:
                threading.Thread(target=poweroff_one, args=(s,)).start()
            self._send(200, {"ok": True, "started": len(serials)})
            return
        if self.path.split("?")[0] == "/api/uninstall":
            data = self._read_body()
            serials = data.get("serials") or []
            pkg = (data.get("pkg") or DEFAULTS["PKG"]).strip()
            if not serials:
                serials = list_devices()
            for s in serials:
                threading.Thread(target=uninstall_one, args=(s, pkg)).start()
            self._send(200, {"ok": True, "started": len(serials)})
            return
        if self.path.split("?")[0] == "/api/install_helper":
            data = self._read_body()
            serials = data.get("serials") or list_devices()
            if not serials:
                self._send(400, {"ok": False, "error": "没有在线的设备"})
                return
            if not helper_apk_path():
                self._send(400, {"ok": False,
                                 "error": "找不到 devupdate-app/DevUpdate.apk，请确认程序目录完整"})
                return
            results = {}

            def _one(s):
                try:
                    return install_helper_one(s)
                except Exception as e:
                    return {"ok": False, "error": "异常：" + str(e), "log": []}

            # 多台并行装，否则 N 台串行要等到天荒地老
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(serials))) as ex:
                for s, r in zip(serials, ex.map(_one, serials)):
                    results[s] = r
            ok_count = sum(1 for r in results.values() if r.get("ok"))
            first_err = next((r.get("error") for r in results.values() if not r.get("ok")), "")
            self._send(200, {"ok": ok_count > 0, "total": len(serials),
                             "ok_count": ok_count, "results": results, "error": first_err})
            return

        if self.path.split("?")[0] == "/api/set_device_owner":
            data = self._read_body()
            serials = data.get("serials") or []
            if not serials:
                single = (data.get("serial") or "").strip()
                serials = [single] if single else list_devices()
            pkg = (data.get("pkg") or "").strip()
            apk = (data.get("apk") or "").strip() or None
            if not pkg:
                self._send(400, {"ok": False, "error": "缺少包名"})
                return
            if not serials:
                self._send(400, {"ok": False, "error": "没有在线的设备"})
                return
            results = {}
            for s in serials:
                try:
                    results[s] = set_device_owner_pkg(s, pkg, apk)
                except Exception as e:
                    results[s] = {"ok": False, "error": f"异常：{e}"}
                # set_device_owner_pkg 里的 log() 会把该设备置成 running，这里统一收尾
                finish(s)
            ok_count = sum(1 for r in results.values() if r.get("ok"))
            first_err = next((r.get("error") for r in results.values() if not r.get("ok")), "")
            self._send(200, {"ok": ok_count > 0, "pkg": pkg, "total": len(serials),
                             "ok_count": ok_count, "results": results,
                             "error": "" if ok_count else first_err})
            return
        if self.path.split("?")[0] == "/api/clear_device_owner":
            data = self._read_body()
            serials = data.get("serials") or []
            if not serials:
                serials = list_devices()
            for s in serials:
                with LOCK:
                    STATUS[s] = {"serial": s, "state": "running", "steps": [],
                                 "logs": [], "result": "RUNNING",
                                 "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}

                def _run_clear(serial=s):
                    try:
                        ok = clear_device_owner(serial)
                    except Exception as e:
                        log(serial, f"[解除DO] [FAIL] 异常：{e}")
                        ok = False
                    with LOCK:
                        st = STATUS.get(serial) or {}
                        st["state"] = "done"
                        st["result"] = "OK" if ok else "FAIL"
                        st["ok"] = 1 if ok else 0
                        st["fail"] = 0 if ok else 1
                        STATUS[serial] = st

                threading.Thread(target=_run_clear, daemon=True).start()
            self._send(200, {"ok": True, "started": len(serials), "serials": serials})
            return
        if self.path.split("?")[0] == "/api/download_apk":
            data = self._read_body()
            url = (data.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                self._send(400, {"error": "请填写 http:// 或 https:// 开头的下载地址"})
                return
            with DL_LOCK:
                busy = bool(DL_TASK) and DL_TASK.get("state") == "running"
            if busy:
                self._send(409, {"error": "已有下载任务在进行，先等它完成或取消"})
                return
            resume = bool(data.get("resume", True))
            try:
                fname = _resolve_download_name(url, (data.get("name") or "").strip(), resume)
            except Exception as e:
                self._send(400, {"error": "无法解析下载地址：%s" % e})
                return
            task_id = hashlib.md5(("%s|%s|%s" % (url, time.time(), os.getpid())).encode("utf-8")).hexdigest()[:12]
            with DL_LOCK:
                DL_TASK.clear()
                DL_TASK.update({
                    "task_id": task_id, "state": "running", "received": 0, "total": -1,
                    "speed_mbps": 0, "eta_sec": -1, "path": fname, "url": url,
                    "error": "", "sha256_ok": None, "size_warn": "",
                    "started_at": time.time(), "cancel": False,
                })
            threading.Thread(target=_download_worker, daemon=True, args=(
                task_id, url, fname, (data.get("sha256") or "").strip(),
                data.get("expected_size"), resume,
                bool(data.get("install_after")), data.get("serials") or [],
                (data.get("pkg") or DEFAULTS["PKG"]).strip(),
                (data.get("act") or DEFAULTS["ACT"]).strip())).start()
            self._send(200, {"task_id": task_id, "state": "running", "path": fname})
            return
        if self.path.split("?")[0] == "/api/download_cancel":
            data = self._read_body()
            tid = (data.get("task_id") or "").strip()
            with DL_LOCK:
                if not DL_TASK or (tid and DL_TASK.get("task_id") != tid):
                    self._send(404, {"error": "下载任务不存在"})
                    return
                DL_TASK["cancel"] = True
            self._send(200, {"ok": True})
            return
        if self.path.split("?")[0] == "/api/install":
            data = self._read_body()
            wifissid = (data.get("wifi_ssid") or "").strip()
            wifipass = (data.get("wifi_pass") or "").strip()
            pkg = (data.get("pkg") or DEFAULTS["PKG"]).strip()
            act = (data.get("act") or DEFAULTS["ACT"]).strip()
            serials = data.get("serials") or []
            apk, err = resolve_apk(data)
            if err:
                self._send(400, {"error": err})
                return
            used = start_install(serials, apk, pkg, act, wifissid, wifipass)
            self._send(200, {"started": len(used), "serials": used})
            return
        if self.path.split("?")[0] == "/api/plain_install":
            data = self._read_body()
            serials = data.get("serials") or []
            grant_perms = bool(data.get("grant_perms", False))
            apk, err = resolve_apk(data)
            if err:
                self._send(400, {"error": err})
                return
            if not serials:
                serials = list_devices()
            for s in serials:
                with LOCK:
                    STATUS[s] = {"serial": s, "state": "running", "steps": [],
                                 "logs": [], "result": "RUNNING",
                                 "ok": 0, "fail": 0, "skip": 0, "dev_info": {}}
                t = threading.Thread(target=plain_install_one, args=(s, apk, grant_perms), daemon=True)
                t.start()
            self._send(200, {"started": len(serials), "serials": serials})
            return
        if self.path.split("?")[0] == "/api/devicewifi":
            data = self._read_body()
            ser = (data.get("serial") or "").strip()
            ssid = (data.get("ssid") or "").strip()
            wpass = (data.get("pass") or "").strip()
            if not ser:
                self._send(400, {"error": "serial required"})
                return
            res = reconnect_wifi(ser, ssid, wpass)
            self._send(200, res)
            return
        if self.path.split("?")[0] == "/api/wifi_inject":
            data = self._read_body()
            ssid = (data.get("ssid") or "").strip()
            password = data.get("pass") or ""
            hidden = bool(data.get("hidden"))
            serials = data.get("serials") or list_devices()
            if not ssid:
                self._send(400, {"ok": False, "error": "SSID 为空"})
                return
            if not serials:
                self._send(400, {"ok": False, "error": "没有在线设备"})
                return
            results = {}

            def _inject_one(serial):
                try:
                    results[serial] = wifi_inject(serial, ssid, password, hidden)
                except Exception as e:
                    results[serial] = {"ok": False, "serial": serial, "ssid": ssid,
                                       "saved": False, "connected": False,
                                       "log": [], "error": str(e)}

            ths = [threading.Thread(target=_inject_one, args=(s,)) for s in serials]
            for t in ths:
                t.start()
            for t in ths:
                t.join(150)   # 单台最多等 150s，避免前端一直转圈
            ok_n = sum(1 for r in results.values() if r.get("ok"))
            self._send(200, {"ok": True, "ssid": ssid, "total": len(serials),
                             "ok_count": ok_n, "results": results})
            return
        if self.path.split("?")[0] == "/api/wifi_debug":
            data = self._read_body()
            ser = (data.get("serial") or "").strip()
            if not ser:
                self._send(400, {"error": "serial required"})
                return
            try:
                port = int(data.get("port") or 5555)
            except (TypeError, ValueError):
                port = 5555
            keep = data.get("keep", True)
            res = wifi_debug_enable(ser, port=port, keep=bool(keep))
            self._send(200, res)
            return
        if self.path.split("?")[0] == "/api/wifi_debug_off":
            data = self._read_body()
            ser = (data.get("serial") or "").strip()
            if not ser:
                self._send(400, {"error": "serial required"})
                return
            res = wifi_debug_disable(ser)
            self._send(200, res)
            return
        if self.path.split("?")[0] == "/api/deviceid":
            data = self._read_body()
            ser = (data.get("serial") or "").strip()
            pkg = (data.get("pkg") or "").strip()
            act = (data.get("act") or "").strip()
            if not ser:
                self._send(400, {"error": "serial required"})
                return
            pkg = pkg or DEFAULTS["PKG"]
            act = act or DEFAULTS["ACT"]
            did = collect_device_id(ser, pkg, act, wait=30)
            persist_device_id(ser, did)
            self._send(200, {"serial": ser, "device_id": did,
                             "ok": bool(did)})
            return
        if self.path.split("?")[0] == "/api/deviceid_all":
            data = self._read_body()
            pkg = (data.get("pkg") or "").strip()
            act = (data.get("act") or "").strip()
            pkg = pkg or DEFAULTS["PKG"]
            act = act or DEFAULTS["ACT"]
            serials = (data.get("serials") or None)
            shutdown = bool(data.get("shutdown"))
            results = collect_all_device_id(serials, wait=30, pkg=pkg, act=act)
            ok = sum(1 for v in results.values() if v)
            fail = sum(1 for v in results.values() if not v)
            # 全部落盘
            for s, did in results.items():
                persist_device_id(s, did)
            # 勾选「抓完自动关机」则对抓取成功的设备执行关机（真关机，非重启）
            shutdown_list = []
            if shutdown:
                for s, did in results.items():
                    if did:
                        try:
                            subprocess.run([ADB, "-s", s, "reboot", "-p"],
                                           capture_output=True, timeout=15)
                            shutdown_list.append(s)
                        except Exception:
                            pass
            info = [{"serial": s, "device_id": results.get(s, ""),
                     "ok": bool(results.get(s)),
                     "shutdown": s in shutdown_list}
                    for s in results]
            self._send(200, {"results": info, "total": len(results), "ok": ok,
                             "fail": fail, "shutdown": shutdown_list})
            return
        if self.path.split("?")[0] == "/api/macmap_clear":
            n = clear_macmap()
            self._send(200, {"ok": True, "cleared": n})
            return
        if self.path.split("?")[0] == "/api/macmap_delete":
            data = self._read_body()
            ser = (data.get("serial") or "").strip()
            if not ser:
                self._send(400, {"error": "serial required"})
                return
            delete_macmap(ser)
            self._send(200, {"ok": True})
            return
        self._send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def _free_port(port):
    """若端口已被占用，结束占用它的进程（通常是本工具的旧实例），让新实例直接接管。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                             capture_output=True, timeout=10).stdout.decode("gbk", "replace")
    except Exception:
        return
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            if parts[1].endswith(":%d" % port):
                pids.add(parts[-1])
    for pid in pids:
        if pid and pid != "0":
            try:
                subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True, timeout=10)
            except Exception:
                pass
    if pids:
        time.sleep(0.6)


def _hide_console():
    """隐藏控制台黑窗（仅在打包成 launcher.exe 时调用；命令行调试不受影响）。"""
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def _run_updater_mode(argv):
    """--update：以 %TEMP% 副本身份跑更新器，跑完就退，不起 web 服务。"""
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    from updater import main as updater_main
    return updater_main(argv)


def _run_respawn_mode():
    """--respawn：重启助手。等旧进程放开 8765 和 launcher.exe，再拉起新版。"""
    _free_port(PORT)
    time.sleep(1.0)
    exe = os.path.join(PROJECT_DIR, "launcher.exe")
    if os.path.isfile(exe):
        try:
            _spawn_detached([exe])
        except Exception:
            return 1
    return 0


def main():
    argv = sys.argv[1:]
    if "--update" in argv:
        sys.exit(_run_updater_mode(argv))
    if "--respawn" in argv:
        sys.exit(_run_respawn_mode())
    _free_port(PORT)
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        time.sleep(0.8)
        _free_port(PORT)
        try:
            server = ThreadingHTTPServer((HOST, PORT), Handler)
        except OSError as e:
            if getattr(sys, "frozen", False):
                try:
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(0, "无法占用端口 %d：%s" % (PORT, e),
                                                     "启动失败", 0x10)
                except Exception:
                    pass
            raise
    print(f"ADB      : {ADB}")
    print(f"Server   : http://{HOST}:{PORT}/")
    threading.Timer(0.8, lambda: webbrowser.open(f"http://{HOST}:{PORT}/")).start()
    threading.Thread(target=auto_check_update, daemon=True).start()
    if getattr(sys, "frozen", False):
        _hide_console()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
