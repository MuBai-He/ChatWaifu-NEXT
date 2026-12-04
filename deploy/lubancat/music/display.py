"""Board-local management of the paired kiosk, independent of playback state."""

import subprocess
import threading
import time
from uuid import UUID, uuid4

UNIT = "chatwaifu-web-local.service"


class DisplayUnavailable(Exception):
    pass


class Display:
    def __init__(self):
        self.changed = threading.Condition()
        self.actions = threading.Lock()
        self.page = None
        self.last_seen = 0.0
        self.pending = None
        self.confirmed = None

    def heartbeat(self, page, ack):
        page = str(UUID(page))
        if ack is not None:
            ack = str(UUID(ack))
        with self.changed:
            self.page = page
            self.last_seen = time.monotonic()
            if self.pending:
                previous, ticket = self.pending
                if page == previous:
                    return {"reload": ticket}
                if ack == ticket:
                    self.confirmed = ticket
                    self.changed.notify_all()
            return {"reload": None}

    def reload(self):
        with self.changed:
            if not self.online():
                raise DisplayUnavailable("电视桌宠页面当前离线")
            ticket = str(uuid4())
            self.pending = (self.page, ticket)
            self.changed.notify_all()
            try:
                if not self.changed.wait_for(lambda: self.confirmed == ticket, timeout=15):
                    raise DisplayUnavailable("电视未确认新页面已载入，请核对设备状态")
            finally:
                self.pending = self.confirmed = None

    def online(self):
        return self.page is not None and time.monotonic() - self.last_seen < 10

    def systemctl(self, *args):
        try:
            return subprocess.run(
                ["systemctl", "--user", *args, UNIT],
                check=True,
                capture_output=True,
                text=True,
                timeout=4,
            ).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise DisplayUnavailable("读取或更新板端桌宠服务失败") from error

    def status(self):
        output = self.systemctl(
            "show", "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState"
        )
        fields = dict(line.split("=", 1) for line in output.splitlines())
        if fields.get("LoadState") != "loaded":
            raise DisplayUnavailable("板端尚未安装桌宠服务")
        with self.changed:
            return {
                "autostart": fields["UnitFileState"] == "enabled",
                "running": fields["ActiveState"] == "active",
                "online": self.online(),
            }

    def operate(self, action):
        if action == "status":
            return self.status()
        if action not in ("enable", "disable", "reload"):
            raise ValueError("unknown display action")
        if not self.actions.acquire(blocking=False):
            raise DisplayUnavailable("板端正在处理另一个桌宠操作")
        try:
            if action == "reload":
                self.reload()
            else:
                self.systemctl(action)
            state = self.status()
            if action != "reload" and state["autostart"] != (action == "enable"):
                raise DisplayUnavailable("板端尚未确认自启状态")
            return state
        finally:
            self.actions.release()
