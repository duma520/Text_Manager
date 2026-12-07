# -*- coding: utf-8 -*-
"""tm_login —— 高级文本管理工具 8.6.0 登录 / 注册 / 旧库迁移 / 用户管理界面

本模块只负责「界面 + 交互」，账号存储与迁移逻辑全在 tm_users.py，
这样后台逻辑可以脱离 Qt 单独回归（见 _scaffold/regression_86.py）。

对外入口：
    run_login_flow(parent=None) -> str|None     登录（含新建用户），返回选中的用户名
    maybe_run_migration(store, parent=None) -> str|None
                                                首次启动检测旧库并引导迁移，返回目标用户名
    UserManagerDialog(store, current, parent)   用户管理（菜单里可随时打开）
"""

import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QProgressDialog, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

import tm_users
from tm_users import UserStore


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _fmt_size(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{int(n)} B'
        n /= 1024
    return f'{n:.1f} GB'


def _user_line(rec, is_last):
    bits = [rec.display_name]
    if rec.display_name != rec.username:
        bits.append(f'@{rec.username}')
    if not rec.has_password:
        bits.append('（无密码）')
    if rec.get('last_login'):
        bits.append(f"上次登录 {rec.get('last_login')}")
    if is_last:
        bits.append('★ 上次使用')
    return '  '.join(bits)


# ---------------------------------------------------------------------------
# 新建用户
# ---------------------------------------------------------------------------
class RegisterDialog(QDialog):
    """新建用户 / 修改密码共用。

    mode='create'：要求填用户名；mode='password'：只改密码。
    密码可以为空（用户明确要求），空密码账号登录时不校验。
    """

    def __init__(self, store: UserStore, parent=None, mode='create', username=''):
        super().__init__(parent)
        self.store = store
        self.mode = mode
        self.created_username = ''
        self.setWindowTitle('新建用户' if mode == 'create' else f'修改密码 — {username}')
        self.setMinimumWidth(420)
        self.setModal(True)

        layout = QVBoxLayout(self)

        form = QFormLayout()
        if mode == 'create':
            self.name_input = QLineEdit()
            self.name_input.setPlaceholderText('登录用的用户名，例如：杜玛')
            self.name_input.setMaxLength(40)
            form.addRow('用户名：', self.name_input)

            self.display_input = QLineEdit()
            self.display_input.setPlaceholderText('显示名（留空则与用户名相同）')
            self.display_input.setMaxLength(40)
            form.addRow('显示名：', self.display_input)
        else:
            form.addRow('用户名：', QLabel(username))

        self.pwd_input = QLineEdit()
        self.pwd_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_input.setPlaceholderText('可以留空（空密码直接登录）')
        form.addRow('密码：', self.pwd_input)

        self.pwd2_input = QLineEdit()
        self.pwd2_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd2_input.setPlaceholderText('再输一次确认')
        form.addRow('确认密码：', self.pwd2_input)
        layout.addLayout(form)

        tip = QLabel(
            '密码非空时会用 PBKDF2-HMAC-SHA256 加盐哈希保存，明文不落盘。\n'
            '密码留空表示该账号不设密码，任何人在本机点一下即可进入。'
        )
        tip.setWordWrap(True)
        tip.setStyleSheet('color:#666;font-size:12px;')
        layout.addWidget(tip)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('保存')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if mode == 'create':
            QTimer.singleShot(0, self.name_input.setFocus)
        else:
            QTimer.singleShot(0, self.pwd_input.setFocus)

    def _on_ok(self):
        pwd = self.pwd_input.text()
        if pwd != self.pwd2_input.text():
            QMessageBox.warning(self, '提示', '两次输入的密码不一致。')
            self.pwd2_input.setFocus()
            self.pwd2_input.selectAll()
            return
        try:
            if self.mode == 'create':
                name = self.name_input.text().strip()
                if not name:
                    QMessageBox.warning(self, '提示', '用户名不能为空。')
                    self.name_input.setFocus()
                    return
                if any(ch in name for ch in '\\/:*?"<>|'):
                    QMessageBox.warning(self, '提示', '用户名不能包含 \\ / : * ? " < > | 这些字符。')
                    self.name_input.setFocus()
                    return
                rec = self.store.add_user(
                    name, pwd, self.display_input.text().strip()
                )
                self.created_username = rec.username
            else:
                self.store.set_password(self._username, pwd)
                self.created_username = self._username
        except Exception as e:
            QMessageBox.critical(self, '失败', str(e))
            return
        self.accept()

    # 供 mode='password' 用
    _username = ''

    def set_target_user(self, username):
        self._username = username


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------
class LoginDialog(QDialog):
    """登录窗口。

    - 列出全部用户，默认选中「上次使用」的那个；
    - 勾过「记住密码」的用户，密码框会自动填好（DPAPI 解出来的），回车即可；
    - 空密码账号密码框留空直接登录。
    """

    def __init__(self, store: UserStore, parent=None):
        super().__init__(parent)
        self.store = store
        self.username = ''
        self.setWindowTitle('高级文本管理工具 — 登录')
        self.setMinimumWidth(440)
        self.setModal(True)

        layout = QVBoxLayout(self)

        title = QLabel('选择用户')
        title.setStyleSheet('font-size:15px;font-weight:bold;')
        layout.addWidget(title)

        self.user_list = QListWidget()
        self.user_list.setMinimumHeight(150)
        self.user_list.itemDoubleClicked.connect(lambda _it: self._on_login())
        self.user_list.currentRowChanged.connect(self._on_user_changed)
        layout.addWidget(self.user_list)

        pwd_row = QHBoxLayout()
        pwd_row.addWidget(QLabel('密码：'))
        self.pwd_input = QLineEdit()
        self.pwd_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_input.returnPressed.connect(self._on_login)
        pwd_row.addWidget(self.pwd_input, 1)
        layout.addLayout(pwd_row)

        self.remember_chk = QCheckBox('记住密码（仅本机、当前 Windows 账号可解）')
        layout.addWidget(self.remember_chk)

        self.hint_label = QLabel('')
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet('color:#888;font-size:12px;')
        layout.addWidget(self.hint_label)

        btns = QHBoxLayout()
        self.new_btn = QPushButton('新建用户…')
        self.new_btn.clicked.connect(self._on_new_user)
        btns.addWidget(self.new_btn)
        btns.addStretch(1)
        self.ok_btn = QPushButton('登录')
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._on_login)
        btns.addWidget(self.ok_btn)
        self.quit_btn = QPushButton('退出')
        self.quit_btn.clicked.connect(self.reject)
        btns.addWidget(self.quit_btn)
        layout.addLayout(btns)

        self._reload()

    # ---- 数据 ----
    def _reload(self, select=None):
        self.user_list.blockSignals(True)
        self.user_list.clear()
        last = self.store.last_user()
        users = self.store.users()
        target_row = 0
        for i, rec in enumerate(users):
            item = QListWidgetItem(_user_line(rec, rec.username == last))
            item.setData(Qt.ItemDataRole.UserRole, rec.username)
            self.user_list.addItem(item)
            if select and rec.username.lower() == str(select).lower():
                target_row = i
            elif not select and rec.username == last:
                target_row = i
        self.user_list.blockSignals(False)
        if users:
            self.user_list.setCurrentRow(target_row)
            self._on_user_changed(target_row)
        else:
            self.hint_label.setText('还没有任何用户，点「新建用户…」创建一个。')
            self.ok_btn.setEnabled(False)

    def _current_user(self):
        item = self.user_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else ''

    def _on_user_changed(self, _row=None):
        name = self._current_user()
        if not name:
            return
        rec = self.store.find(name)
        if not rec:
            return
        if not rec.has_password:
            self.pwd_input.clear()
            self.pwd_input.setEnabled(False)
            self.pwd_input.setPlaceholderText('该用户没有密码，直接点登录')
            self.remember_chk.setChecked(False)
            self.remember_chk.setEnabled(False)
            self.hint_label.setText('该账号未设密码，点「登录」即可进入。')
        else:
            self.pwd_input.setEnabled(True)
            self.pwd_input.setPlaceholderText('请输入密码')
            self.remember_chk.setEnabled(True)
            self.remember_chk.setChecked(bool(rec.get('remember')))
            remembered = self.store.remembered_password(name)
            if remembered is not None:
                self.pwd_input.setText(remembered)
                self.hint_label.setText('已按「记住密码」自动填入，回车即可登录。')
            else:
                self.pwd_input.clear()
                self.hint_label.setText('')
        self.ok_btn.setEnabled(True)
        self.pwd_input.setFocus()

    # ---- 动作 ----
    def _on_new_user(self):
        dlg = RegisterDialog(self.store, self, mode='create')
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.created_username:
            self._reload(select=dlg.created_username)
            self.pwd_input.setFocus()

    def _on_login(self):
        name = self._current_user()
        if not name:
            QMessageBox.information(self, '提示', '请先选择一个用户。')
            return
        rec = self.store.find(name)
        pwd = self.pwd_input.text() if (rec and rec.has_password) else ''
        ok, msg = self.store.authenticate(name, pwd)
        if not ok:
            QMessageBox.warning(self, '登录失败', msg or '密码不正确')
            self.pwd_input.selectAll()
            self.pwd_input.setFocus()
            return
        # 记住 / 忘记密码
        if rec and rec.has_password and self.remember_chk.isChecked():
            if not self.store.remember_password(name, pwd):
                QMessageBox.information(
                    self, '提示',
                    '当前系统无法使用 Windows 凭据保护（DPAPI），\n'
                    '为了不把密码明文写进文件，这次不记住密码。'
                )
        elif rec and rec.has_password and not self.remember_chk.isChecked():
            self.store.forget_password(name)
        self.store.touch_login(name)
        self.username = name
        self.accept()


# ---------------------------------------------------------------------------
# 旧库迁移向导
# ---------------------------------------------------------------------------
class MigrateDialog(QDialog):
    """首次启动检测到旧库时弹出：把现有数据库交给哪个用户。

    三种选择：
      A. 迁移到已有用户（下拉选）
      B. 新建一个用户并把库交给他
      C. 暂不迁移（保留旧库，继续用登录流程）
    """

    def __init__(self, store: UserStore, info: dict, parent=None):
        super().__init__(parent)
        self.store = store
        self.info = info
        self.chosen_user = ''
        self.setWindowTitle('升级到多用户 — 迁移现有数据库')
        self.setMinimumWidth(560)
        self.setModal(True)

        layout = QVBoxLayout(self)

        head = QLabel('检测到升级前的旧数据库')
        head.setStyleSheet('font-size:15px;font-weight:bold;')
        layout.addWidget(head)

        detail = QLabel(
            f"文件：{os.path.basename(info.get('path', ''))}\n"
            f"大小：{_fmt_size(info.get('size', 0))}\n"
            f"内容：{info.get('texts', 0)} 条文本 / {info.get('categories', 0)} 个分类 / "
            f"{info.get('tags', 0)} 个标签 / 回收站 {info.get('recycle', 0)} 条\n\n"
            '从 8.6.0 起每个用户使用自己独立的数据库文件，所以要先决定这个旧库归谁。\n'
            '迁移只会搬走 / 复制数据库本身，动手前会自动在 backups 里留一份完整副本。'
        )
        detail.setWordWrap(True)
        layout.addWidget(detail)

        box = QGroupBox('这个数据库归谁？')
        box_layout = QVBoxLayout()

        self.radio_existing = QComboBox()
        for rec in store.users():
            self.radio_existing.addItem(_user_line(rec, rec.username == store.last_user()), rec.username)
        row1 = QHBoxLayout()
        self.btn_existing = QPushButton('迁移到已有用户')
        self.btn_existing.clicked.connect(self._migrate_existing)
        self.btn_existing.setEnabled(store.count() > 0)
        row1.addWidget(self.btn_existing)
        row1.addWidget(self.radio_existing, 1)
        box_layout.addLayout(row1)

        self.btn_new = QPushButton('新建用户并迁移过去…')
        self.btn_new.clicked.connect(self._migrate_new)
        box_layout.addWidget(self.btn_new)

        self.btn_skip = QPushButton('暂不迁移（保留旧库，之后可从菜单再迁移）')
        self.btn_skip.clicked.connect(self._skip)
        box_layout.addWidget(self.btn_skip)

        box.setLayout(box_layout)
        layout.addWidget(box)

        self.copy_chk = QCheckBox('复制而不是移动（旧库原地保留副本，稳妥但占双倍空间）')
        layout.addWidget(self.copy_chk)

        tip = QLabel('「移动」模式下旧库会被改名成 *.migrated-时间戳 留档，不会删除。')
        tip.setWordWrap(True)
        tip.setStyleSheet('color:#888;font-size:12px;')
        layout.addWidget(tip)

    # ---- 内部 ----
    def _do_migrate(self, username):
        move = not self.copy_chk.isChecked()
        progress = QProgressDialog('正在迁移数据库…', '', 0, 3, self)
        progress.setWindowTitle('迁移中')
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(1)
        progress.show()
        QApplication_process = None  # 保持与 Qt 事件循环解耦：迁移本身很快，不需要 pump
        try:
            result = tm_users.migrate_legacy_to_user(
                username, move=move, basedir=self.store.basedir
            )
        finally:
            progress.setValue(3)
            progress.close()

        if not result.get('ok'):
            QMessageBox.critical(self, '迁移失败', result.get('error') or '未知错误')
            return False

        lines = [f"已迁移到用户「{username}」", f"数据库：{result.get('target')}"]
        if result.get('backup'):
            lines.append(f"迁移前副本：{result['backup']}")
        if result.get('archived'):
            lines.append(f"旧库留档：{result['archived']}")
        QMessageBox.information(self, '迁移完成', '\n'.join(lines))
        self.chosen_user = username
        return True

    def _migrate_existing(self):
        name = self.radio_existing.currentData()
        if not name:
            QMessageBox.information(self, '提示', '还没有用户，请用「新建用户并迁移过去」。')
            return
        if self._do_migrate(name):
            self.accept()

    def _migrate_new(self):
        dlg = RegisterDialog(self.store, self, mode='create')
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if dlg.created_username and self._do_migrate(dlg.created_username):
            self.accept()

    def _skip(self):
        self.chosen_user = ''
        self.reject()


# ---------------------------------------------------------------------------
# 用户管理
# ---------------------------------------------------------------------------
class UserManagerDialog(QDialog):
    """用户列表 + 新建 / 改名 / 改密码 / 删除 / 切换。"""

    def __init__(self, store: UserStore, current_user='', parent=None):
        super().__init__(parent)
        self.store = store
        self.current_user = current_user
        self.switch_to = ''
        self.setWindowTitle('用户管理')
        self.setMinimumSize(620, 420)
        self.setModal(True)

        layout = QHBoxLayout(self)

        # 左：用户列表
        left = QVBoxLayout()
        left.addWidget(QLabel('用户'))
        self.list = QListWidget()
        self.list.itemSelectionChanged.connect(self._refresh_detail)
        left.addWidget(self.list, 1)
        layout.addLayout(left, 2)

        # 右：详情 + 按钮
        right = QVBoxLayout()
        self.detail = QLabel('')
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet('font-size:12px;')
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        right.addWidget(self.detail, 1)

        self.btn_new = QPushButton('新建用户')
        self.btn_new.clicked.connect(self._on_new)
        right.addWidget(self.btn_new)

        self.btn_rename = QPushButton('改名…')
        self.btn_rename.clicked.connect(self._on_rename)
        right.addWidget(self.btn_rename)

        self.btn_pwd = QPushButton('修改密码…')
        self.btn_pwd.clicked.connect(self._on_pwd)
        right.addWidget(self.btn_pwd)

        self.btn_switch = QPushButton('切换到该用户')
        self.btn_switch.clicked.connect(self._on_switch)
        right.addWidget(self.btn_switch)

        self.btn_delete = QPushButton('删除用户…')
        self.btn_delete.clicked.connect(self._on_delete)
        right.addWidget(self.btn_delete)

        right.addStretch(1)
        close_btn = QPushButton('关闭')
        close_btn.clicked.connect(self.reject)
        right.addWidget(close_btn)

        layout.addLayout(right, 3)

        self._reload()

    def _reload(self, select=None):
        self.list.blockSignals(True)
        self.list.clear()
        target = 0
        for i, rec in enumerate(self.store.users()):
            mark = '  ← 当前' if rec.username == self.current_user else ''
            item = QListWidgetItem(f'{rec.display_name}（{rec.username}）{mark}')
            item.setData(Qt.ItemDataRole.UserRole, rec.username)
            self.list.addItem(item)
            if select and rec.username == select:
                target = i
        self.list.blockSignals(False)
        if self.store.count():
            self.list.setCurrentRow(target)
        self._refresh_detail()

    def _current(self):
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else ''

    def _refresh_detail(self):
        name = self._current()
        rec = self.store.find(name) if name else None
        if not rec:
            self.detail.setText('（未选择用户）')
            for b in (self.btn_rename, self.btn_pwd, self.btn_switch, self.btn_delete):
                b.setEnabled(False)
            return
        for b in (self.btn_rename, self.btn_pwd, self.btn_switch, self.btn_delete):
            b.setEnabled(True)
        dbp = tm_users.user_db_path(rec.username, self.store.basedir)
        exists = os.path.exists(dbp) and os.path.getsize(dbp) > 0
        size = _fmt_size(os.path.getsize(dbp)) if exists else '（还没有数据库）'
        count = ''
        if exists:
            try:
                import sqlite3
                c = sqlite3.connect(dbp)
                try:
                    count = f"\n文本：{c.execute('SELECT COUNT(*) FROM texts').fetchone()[0]} 条"
                finally:
                    c.close()
            except Exception:
                count = ''
        self.detail.setText(
            f"显示名：{rec.display_name}\n"
            f"用户名：{rec.username}\n"
            f"目录名：{rec.slug}\n"
            f"密码：{'已设置' if rec.has_password else '未设置（空密码）'}\n"
            f"创建于：{rec.get('created_at') or '—'}\n"
            f"上次登录：{rec.get('last_login') or '—'}\n"
            f"数据库：{size}{count}\n"
            f"路径：{dbp}"
        )

    # ---- 动作 ----
    def _on_new(self):
        dlg = RegisterDialog(self.store, self, mode='create')
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.created_username:
            self._reload(select=dlg.created_username)

    def _on_rename(self):
        name = self._current()
        if not name:
            return
        from PySide6.QtWidgets import QInputDialog
        new_name, ok = QInputDialog.getText(self, '改名', '新的用户名：', text=name)
        if not ok or not new_name.strip() or new_name.strip() == name:
            return
        try:
            self.store.rename_user(name, new_name.strip())
        except Exception as e:
            QMessageBox.critical(self, '改名失败', str(e))
            return
        if self.current_user == name:
            self.current_user = new_name.strip()
        self._reload(select=new_name.strip())

    def _on_pwd(self):
        name = self._current()
        if not name:
            return
        dlg = RegisterDialog(self.store, self, mode='password')
        dlg.set_target_user(name)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._refresh_detail()

    def _on_switch(self):
        name = self._current()
        if not name:
            return
        if name == self.current_user:
            QMessageBox.information(self, '提示', '已经是当前用户。')
            return
        self.switch_to = name
        self.accept()

    def _on_delete(self):
        name = self._current()
        if not name:
            return
        if name == self.current_user:
            QMessageBox.warning(self, '不能删除', '不能删除当前正在使用的用户。\n请先切换到其他用户。')
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle('删除用户')
        box.setText(f'要删除用户「{name}」吗？')
        box.setInformativeText('删除账号后，该用户的数据目录会保留（可手动找回）。')
        del_data = box.addButton('连同数据一起删除', QMessageBox.ButtonRole.DestructiveRole)
        keep_data = box.addButton('只删账号，保留数据', QMessageBox.ButtonRole.AcceptRole)
        box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is keep_data:
            remove_data = False
        elif clicked is del_data:
            remove_data = True
        else:
            return
        if remove_data:
            confirm = QMessageBox.question(
                self, '确认', f'「{name}」的全部文本与备份将永久删除，无法恢复。继续？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
        try:
            self.store.delete_user(name, remove_data=remove_data)
        except Exception as e:
            QMessageBox.critical(self, '删除失败', str(e))
            return
        self._reload()


# ---------------------------------------------------------------------------
# 流程入口
# ---------------------------------------------------------------------------
def run_login_flow(store: UserStore = None, parent=None):
    """→ 用户名（登录成功）或 None（用户取消 / 退出）"""
    if store is None:
        store = UserStore()
    dlg = LoginDialog(store, parent)
    if dlg.exec() == QDialog.DialogCode.Accepted and dlg.username:
        return dlg.username
    return None


def maybe_run_migration(store: UserStore, parent=None):
    """升级到 8.6.0 后首次启动：旧库存在且还没有用户接管时，弹迁移向导。

    返回：
        用户名      → 已完成迁移，直接用该用户启动
        ''          → 用户选择「暂不迁移」，走正常登录流程
        None        → 无需迁移（没有旧库 / 已经有用户在用库）
    """
    info = tm_users.legacy_db_info(store.basedir)
    if not info or not info.get('ok'):
        return None
    # 已经有任何用户目录里存在数据库 → 说明迁移做过了，别再反复打扰
    if users_with_db(store):
        return None
    dlg = MigrateDialog(store, info, parent)
    if dlg.exec() == QDialog.DialogCode.Accepted and dlg.chosen_user:
        return dlg.chosen_user
    return ''


def users_with_db(store: UserStore):
    """列出已经有数据库文件的用户（迁移向导用来判断是不是首次）"""
    out = []
    for rec in store.users():
        p = tm_users.user_db_path(rec.username, store.basedir)
        if os.path.exists(p) and os.path.getsize(p) > 0:
            out.append(rec.username)
    return out


# 供 _do_migrate 里的占位变量不产生 NameError（保持简单，不留副作用）
QApplication_process = None
