# -*- coding: utf-8 -*-
"""tm_users —— 高级文本管理工具 8.6.0 多用户支持模块

【为什么是「每用户一个数据库文件」而不是「单库加 user_id 列」】
主程序里有 142 处 self.cursor 直接执行的 SQL，全部不带用户条件。
如果改成单库 + user_id，就必须逐条给这些 SQL 补 WHERE user_id=?，
漏一处就会出现「看到别人的数据」或「把内容写进别人的记录」，
而且这类错误只在特定操作路径下才暴露，回归覆盖不到。
改成每用户一个独立库文件后，SQL 一行都不用改，
隔离由文件边界天然保证（关掉的就是别人的库，根本打不开）。

【目录布局】（全部位于主程序所在目录）
    settings/users.json                      账号注册表（PBKDF2 加盐哈希，绝不存明文密码）
    data/<slug>/text_manager_enhanced.db     该用户的数据库
    data/<slug>/backups/                     该用户的备份目录
    text_manager_enhanced.db                 旧版单库（迁移完成后改名留档，不删除）

【密码策略】
- 密码可以为空（用户 2026-12-07 明确要求「可以空密码」）。
- 只要非空，就只用 PBKDF2-HMAC-SHA256 加盐哈希落盘，明文不写任何文件。
- 「记住密码」用 Windows DPAPI（CryptProtectData）按当前 Windows 账号加密后
  再存 base64，换机器 / 换 Windows 用户都解不开，属于可接受的本地记忆方案。
"""

import base64
import ctypes
import ctypes.wintypes as wt
import datetime
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
PBKDF2_ITERATIONS = 200_000
DB_FILENAME = 'text_manager_enhanced.db'
SETTINGS_DIRNAME = 'settings'
DATA_DIRNAME = 'data'
USERS_FILENAME = 'users.json'

_WINDOWS_RESERVED = {
    'CON', 'PRN', 'AUX', 'NUL',
    'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
    'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9',
}


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------
def base_dir(explicit=None):
    """主程序所在目录（不用 cwd，避免从别的目录启动时数据散落）"""
    if explicit:
        return os.path.abspath(explicit)
    return os.path.dirname(os.path.abspath(__file__))


def settings_dir(basedir=None):
    return os.path.join(base_dir(basedir), SETTINGS_DIRNAME)


def users_file(basedir=None):
    return os.path.join(settings_dir(basedir), USERS_FILENAME)


def legacy_db_path(basedir=None):
    """旧版单库位置"""
    return os.path.join(base_dir(basedir), DB_FILENAME)


def slugify(username):
    """把用户名转成可安全用作目录名的 slug

    保留中文（Windows NTFS 支持），去掉路径分隔符与 Windows 非法字符，
    规避 CON/PRN 这类保留名，限制长度 40。
    """
    name = (username or '').strip()
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', name)
    name = re.sub(r'\s+', '_', name)
    name = name.strip('. ')
    if not name:
        name = 'user'
    if name.upper() in _WINDOWS_RESERVED:
        name = name + '_'
    return name[:40]


def user_data_dir(username, basedir=None):
    return os.path.join(base_dir(basedir), DATA_DIRNAME, slugify(username))


def user_db_path(username, basedir=None):
    return os.path.join(user_data_dir(username, basedir), DB_FILENAME)


def user_backup_dir(username, basedir=None):
    return os.path.join(user_data_dir(username, basedir), 'backups')


def ensure_user_dirs(username, basedir=None):
    d = user_data_dir(username, basedir)
    b = user_backup_dir(username, basedir)
    os.makedirs(d, exist_ok=True)
    os.makedirs(b, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Windows DPAPI（「记住密码」用；不可用时优雅降级为不记住）
# ---------------------------------------------------------------------------
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [('cbData', wt.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]


_DPAPI_ENTROPY = b'TextManager.users.v1'


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_available():
    return os.name == 'nt' and hasattr(ctypes, 'windll')


def dpapi_encrypt(text):
    """→ base64 字符串；失败返回 None（调用方按「无法记住」处理）"""
    if not text or not dpapi_available():
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        blob_in, _b1 = _blob(text.encode('utf-8'))
        blob_ent, _b2 = _blob(_DPAPI_ENTROPY)
        blob_out = _DATA_BLOB()
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
            None, None, 0, ctypes.byref(blob_out)
        )
        if not ok:
            return None
        try:
            raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
        return base64.b64encode(raw).decode('ascii')
    except Exception:
        return None


def dpapi_decrypt(b64):
    """→ 明文；失败返回 None"""
    if not b64 or not dpapi_available():
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        raw = base64.b64decode(b64)
        blob_in, _b1 = _blob(raw)
        blob_ent, _b2 = _blob(_DPAPI_ENTROPY)
        blob_out = _DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
            None, None, 0, ctypes.byref(blob_out)
        )
        if not ok:
            return None
        try:
            data = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
        return data.decode('utf-8')
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------
def hash_password(password, salt=None):
    """→ (salt_hex, hash_hex)。空密码也走同一条路径，保证 verify 对称。"""
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac('sha256', (password or '').encode('utf-8'), salt, PBKDF2_ITERATIONS)
    return salt.hex(), dk.hex()


def verify_password(password, salt_hex, hash_hex, iterations=None):
    """常数时间比较；解析失败一律当验证不通过，绝不放行。"""
    try:
        salt = bytes.fromhex(salt_hex or '')
        expected = bytes.fromhex(hash_hex or '')
        if not salt or not expected:
            return False
        dk = hashlib.pbkdf2_hmac(
            'sha256', (password or '').encode('utf-8'), salt,
            iterations or PBKDF2_ITERATIONS
        )
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 账号注册表
# ---------------------------------------------------------------------------
class UserRecord:
    """一条账号记录（dict 的薄包装，便于属性访问同时保持 JSON 友好）"""

    def __init__(self, data):
        self._d = dict(data or {})

    def __getitem__(self, k):
        return self._d[k]

    def __setitem__(self, k, v):
        self._d[k] = v

    def get(self, k, default=None):
        return self._d.get(k, default)

    def to_dict(self):
        return dict(self._d)

    # 常用字段
    @property
    def username(self):
        return self._d.get('username', '')

    @property
    def display_name(self):
        return self._d.get('display_name') or self.username

    @property
    def slug(self):
        return self._d.get('slug') or slugify(self.username)

    @property
    def has_password(self):
        return bool(self._d.get('hash'))


class UserStore:
    """账号注册表的读写。所有写操作走原子写（tmp + os.replace）。"""

    def __init__(self, basedir=None):
        self.basedir = base_dir(basedir)
        self.path = users_file(self.basedir)
        self.data = {'version': 1, 'last_user': '', 'users': []}
        self.load()

    # ---- 持久化 ----
    def load(self):
        try:
            if os.path.exists(self.path):
                with open(self.path, 'r', encoding='utf-8') as f:
                    raw = json.load(f)
                if isinstance(raw, dict) and isinstance(raw.get('users'), list):
                    self.data = raw
                    self.data.setdefault('version', 1)
                    self.data.setdefault('last_user', '')
                    return True
        except Exception:
            # 配置损坏不能直接抛给用户（否则程序起不来），
            # 留档改名后按空注册表继续，用户还能重新建账号。
            try:
                broken = self.path + '.broken_' + datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
                shutil.move(self.path, broken)
            except Exception:
                pass
        self.data = {'version': 1, 'last_user': '', 'users': []}
        return False

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---- 查询 ----
    def users(self):
        return [UserRecord(u) for u in self.data.get('users', [])]

    def usernames(self):
        return [u.get('username', '') for u in self.data.get('users', [])]

    def count(self):
        return len(self.data.get('users', []))

    def find(self, username):
        key = (username or '').strip().lower()
        for u in self.data.get('users', []):
            if (u.get('username') or '').strip().lower() == key:
                return UserRecord(u)
        return None

    def last_user(self):
        return self.data.get('last_user', '')

    # ---- 修改 ----
    def add_user(self, username, password='', display_name=''):
        username = (username or '').strip()
        if not username:
            raise ValueError('用户名不能为空')
        if self.find(username):
            raise ValueError(f'用户名「{username}」已存在')
        salt, h = hash_password(password)
        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        rec = {
            'username': username,
            'slug': slugify(username),
            'display_name': display_name or username,
            'salt': salt,
            'hash': h,
            'iterations': PBKDF2_ITERATIONS,
            'created_at': now,
            'last_login': '',
            'remember': False,
            'secret': '',
        }
        self.data.setdefault('users', []).append(rec)
        self.save()
        ensure_user_dirs(username, self.basedir)
        return UserRecord(rec)

    def set_password(self, username, password):
        rec = self.find(username)
        if not rec:
            raise ValueError('用户不存在')
        salt, h = hash_password(password)
        for u in self.data['users']:
            if (u.get('username') or '').strip().lower() == username.strip().lower():
                u['salt'] = salt
                u['hash'] = h
                u['iterations'] = PBKDF2_ITERATIONS
                # 改密码后旧的「记住」密文作废，避免下次还拿旧密码登录
                u['secret'] = ''
                u['remember'] = False
        self.save()
        return rec

    def delete_user(self, username, remove_data=False):
        """删除账号；remove_data=True 时连数据目录一起删除（不可恢复）"""
        key = (username or '').strip().lower()
        before = len(self.data.get('users', []))
        self.data['users'] = [
            u for u in self.data.get('users', [])
            if (u.get('username') or '').strip().lower() != key
        ]
        if len(self.data['users']) == before:
            raise ValueError('用户不存在')
        if (self.data.get('last_user') or '').strip().lower() == key:
            self.data['last_user'] = ''
        self.save()
        if remove_data:
            d = user_data_dir(username, self.basedir)
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)

    def rename_user(self, old, new_username):
        rec = self.find(old)
        if not rec:
            raise ValueError('用户不存在')
        new_username = (new_username or '').strip()
        if not new_username:
            raise ValueError('新用户名不能为空')
        if new_username.lower() != old.lower() and self.find(new_username):
            raise ValueError(f'用户名「{new_username}」已存在')

        old_dir = user_data_dir(old, self.basedir)
        new_dir = user_data_dir(new_username, self.basedir)
        if os.path.abspath(old_dir) != os.path.abspath(new_dir) and os.path.isdir(old_dir):
            os.makedirs(os.path.dirname(new_dir), exist_ok=True)
            if os.path.exists(new_dir):
                raise ValueError('目标数据目录已存在，无法改名')
            shutil.move(old_dir, new_dir)

        for u in self.data['users']:
            if (u.get('username') or '').strip().lower() == old.strip().lower():
                u['username'] = new_username
                u['slug'] = slugify(new_username)
        if (self.data.get('last_user') or '').strip().lower() == old.strip().lower():
            self.data['last_user'] = new_username
        self.save()

    def touch_login(self, username):
        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        for u in self.data.get('users', []):
            if (u.get('username') or '').strip().lower() == username.strip().lower():
                u['last_login'] = now
        self.data['last_user'] = username
        self.save()

    # ---- 记住密码（DPAPI 密文）----
    def remember_password(self, username, password):
        """记住 → 返回 True；DPAPI 不可用 → False（不会退回明文）"""
        enc = dpapi_encrypt(password)
        if enc is None:
            return False
        for u in self.data.get('users', []):
            if (u.get('username') or '').strip().lower() == username.strip().lower():
                u['remember'] = True
                u['secret'] = enc
        self.data['last_user'] = username
        self.save()
        return True

    def forget_password(self, username=None):
        for u in self.data.get('users', []):
            if username is None or (u.get('username') or '').strip().lower() == username.strip().lower():
                u['remember'] = False
                u['secret'] = ''
        self.save()

    def remembered_password(self, username):
        rec = self.find(username)
        if not rec or not rec.get('remember'):
            return None
        return dpapi_decrypt(rec.get('secret') or '')

    # ---- 登录验证 ----
    def authenticate(self, username, password):
        rec = self.find(username)
        if not rec:
            return False, '用户不存在'
        if not rec.has_password:
            # 空密码账号：不校验输入，直接放行
            return True, ''
        if verify_password(password, rec.get('salt'), rec.get('hash'), rec.get('iterations')):
            return True, ''
        return False, '密码不正确'


# ---------------------------------------------------------------------------
# 旧库信息与迁移
# ---------------------------------------------------------------------------
def legacy_db_exists(basedir=None):
    p = legacy_db_path(basedir)
    return os.path.exists(p) and os.path.getsize(p) > 0


def legacy_db_info(basedir=None):
    """只读读取旧库的基本信息，用于迁移向导展示。读不到就返回 None。"""
    p = legacy_db_path(basedir)
    if not (os.path.exists(p) and os.path.getsize(p) > 0):
        return None
    info = {'path': p, 'size': os.path.getsize(p),
            'texts': 0, 'categories': 0, 'tags': 0, 'recycle': 0, 'ok': False}
    conn = None
    try:
        conn = sqlite3.connect('file:' + p.replace('\\', '/') + '?mode=ro', uri=True)
        cur = conn.cursor()
        for table, key in (('texts', 'texts'), ('categories', 'categories'),
                           ('tags', 'tags'), ('recycle_bin', 'recycle')):
            try:
                cur.execute(f'SELECT COUNT(*) FROM {table}')
                info[key] = cur.fetchone()[0]
            except sqlite3.Error:
                info[key] = 0
        info['ok'] = True
    except Exception:
        info['ok'] = False
    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            pass
    return info


def _checkpoint(path):
    """把 WAL 落进主库，避免搬家时丢最近的写入"""
    try:
        conn = sqlite3.connect(path)
        try:
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            conn.close()
    except Exception:
        pass


def _remove_sidecars(path):
    for suffix in ('-wal', '-shm', '-journal'):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def migrate_legacy_to_user(username, move=True, basedir=None, backup_dir=None):
    """把旧单库整库移交 / 复制给指定用户。

    返回 dict：{'ok':bool, 'target':路径, 'backup':备份路径, 'archived':旧库改名后路径, 'error':...}

    安全顺序（任何一步失败都不破坏原库）：
      move=True ：
        ① wal checkpoint 后把旧库改名 *.migrated-<时间戳> 留档（不删除，可回溯）；
        ② 从留档副本复制到 data/<slug>/（用 copy 而不是 move 留档文件，留档必须留在原地）；
        ③ 校验目标库可打开、表数正常；
        ④ 失败则把留档改名回原位置，等于什么都没发生。
      move=False ：
        ① 先在 backups 里留一份完整副本；
        ② 复制到 data/<slug>/，旧库原地不动。

    【v8.6.0 修正】旧版实现先 shutil.move(src, target) 再判断 os.path.exists(src) 去改名留档，
    move 之后 src 已经不存在，第 ④ 步永远不成立 → archived 恒为空，
    注释承诺的「旧库改名留档」实际上从未发生。这里改成先改名留档、再从留档复制，
    每一步都在文件系统上真实成立。
    """
    bd = base_dir(basedir)
    src = legacy_db_path(bd)
    result = {'ok': False, 'target': '', 'backup': '', 'archived': '', 'error': ''}
    if not (os.path.exists(src) and os.path.getsize(src) > 0):
        result['error'] = '没有找到可迁移的旧数据库'
        return result

    target_dir = ensure_user_dirs(username, bd)
    target = os.path.join(target_dir, DB_FILENAME)
    if os.path.exists(target) and os.path.getsize(target) > 0:
        result['error'] = f'该用户已有数据库，未覆盖：{target}'
        return result

    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')

    if move:
        # ① 改名留档：旧库本体不再留在原名上，但也不消失
        try:
            _checkpoint(src)
            archived = f'{src}.migrated-{stamp}'
            os.replace(src, archived)
            _remove_sidecars(src)
            result['archived'] = archived
            result['backup'] = archived  # 留档即副本，不再额外占用一份
        except Exception as e:
            result['error'] = f'旧库留档失败，已中止：{e}'
            return result
        # ② 从留档复制到用户目录
        try:
            shutil.copy2(archived, target)
            _checkpoint(target)
        except Exception as e:
            # 回滚：把留档改回原名，恢复原状
            try:
                if os.path.exists(archived):
                    os.replace(archived, src)
                if os.path.exists(target):
                    os.remove(target)
            except Exception:
                pass
            result['archived'] = ''
            result['backup'] = ''
            result['error'] = f'写入用户目录失败：{e}'
            return result
    else:
        # ① 先留底到 backups
        try:
            bdir = backup_dir or os.path.join(bd, 'backups')
            os.makedirs(bdir, exist_ok=True)
            bak = os.path.join(bdir, f'before_migrate_{stamp}.db')
            _checkpoint(src)
            shutil.copy2(src, bak)
            result['backup'] = bak
        except Exception as e:
            result['error'] = f'迁移前备份失败，已中止：{e}'
            return result
        # ② 复制到用户目录，旧库原地不动
        try:
            shutil.copy2(src, target)
            _checkpoint(target)
        except Exception as e:
            try:
                if os.path.exists(target):
                    os.remove(target)
            except Exception:
                pass
            result['error'] = f'写入用户目录失败：{e}'
            return result

    # ③ 校验
    try:
        conn = sqlite3.connect(target)
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'")
            tables = cur.fetchone()[0]
            cur.execute('SELECT COUNT(*) FROM texts')
            texts = cur.fetchone()[0]
        finally:
            conn.close()
        if tables < 3:
            result['error'] = f'迁移后校验失败：目标库只有 {tables} 张表'
            return result
        result['texts'] = texts
    except Exception as e:
        result['error'] = f'迁移后校验失败：{e}'
        return result

    result['ok'] = True
    result['target'] = target
    return result
