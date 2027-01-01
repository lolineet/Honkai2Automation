"""Screen driven 崩坏学园2 flows for the 1600×900 landscape layout.

Every operation that can spend premium currency or stamina checks the visible
screen again immediately before its final confirmation. Unknown UI states stop.
"""
from __future__ import annotations

import io
import re
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat

from .adb import AdbTransportError
from .retry import RetryExhausted, retry_call, retry_lag
from .ocr import TextHit, double_stamina, find_text, integer_after, read_stamina_hud, read_text, stage_labels, stamina
from .runner import SkipTask
from .vision import find_image
from .inventory import check_equipment_capacity
from .combat import weapon_controls


_MAILBOX_HEADER_BOX = (770, 140, 1570, 225)


class GameFlows:
    def __init__(self, runner: Any):
        self.runner = runner
        self.device = runner.device
        self.log = runner.log
        self.sleep = runner.sleep

    def _check_cancel(self) -> None:
        if self.runner.cancel.is_set():
            from .runner import Cancelled
            raise Cancelled()

    def _tap(self, x: int, y: int, wait: float = 0.65) -> None:
        self._check_cancel()
        width, height = self.runner._size()
        self.device.tap(round(x * width / 1600), round(y * height / 900))
        self.sleep(wait)

    def _swipe(self, x1: int, y1: int, x2: int, y2: int,
               duration_ms: int = 450, wait: float = 0.55) -> None:
        self._check_cancel()
        width, height = self.runner._size()
        self.device.swipe(round(x1 * width / 1600), round(y1 * height / 900),
                          round(x2 * width / 1600), round(y2 * height / 900), duration_ms)
        self.sleep(wait)

    @retry_lag
    def _screen(self) -> bytes:
        self._check_cancel()
        png = self.device.screen()
        with Image.open(io.BytesIO(png)) as screen:
            if abs(screen.width / screen.height - 1600 / 900) > 0.03:
                raise RuntimeError("游戏流程需要横屏 16:9 画面")
            if screen.size == (1600, 900):
                return png
            output = io.BytesIO()
            screen.convert("RGB").resize((1600, 900)).save(output, format="PNG")
            return output.getvalue()

    @retry_lag
    def _hits(self, box: tuple[int, int, int, int] = (0, 0, 1600, 900),
              *, score: float = 0.75) -> list[TextHit]:
        self._check_cancel()
        png = self._screen()
        full = read_text(png, min_score=score)
        check_equipment_capacity(full)
        if box == (0, 0, 1600, 900):
            return full
        return read_text(png, tuple(v / (1600 if i % 2 == 0 else 900)
                                    for i, v in enumerate(box)), min_score=score)

    def _text(self, needle: str, box: tuple[int, int, int, int] = (0, 0, 1600, 900)) -> TextHit | None:
        for attempt in range(3):
            hit = find_text(self._hits(box), needle)
            if hit is not None:
                return hit
            if attempt < 2:
                self.sleep(1.0)
        return None

    def _observe(self, read, valid, label):
        def check():
            value = read()
            if not valid(value):
                raise RuntimeError(label)
            return value
        return retry_call(check, sleep=self.sleep, log=self.log, label=label)

    def _poll(self, frames: int, label: str):
        """Keep local progress while giving a delayed response three windows."""
        for attempt in range(1, 4):
            for frame in range(frames):
                yield frame
            self.log(f"{label}：第 {attempt}/3 次等待结束，尚未确认结果")
            if attempt < 3:
                self.sleep(1.5)

    def _click(self, needle: str, box: tuple[int, int, int, int] = (0, 0, 1600, 900),
               *, missing: str = "fail") -> bool:
        hit = None
        for _ in range(3):
            hit = self._text(needle, box)
            if hit is not None:
                break
            self.sleep(0.6)
        if hit is None:
            if missing == "skip":
                raise SkipTask(f"当前页面未找到“{needle}”")
            if missing == "continue":
                return False
            raise RetryExhausted(f"尝试 3 次仍未找到“{needle}”，停止本轮运行")
        self._tap(hit.x + hit.width // 2, hit.y + hit.height // 2)
        return True

    def _dismiss_combat_result(self, hits: list[TextHit], *, quick_only: bool = False) -> bool:
        title = find_text([h for h in hits if 680 <= h.x <= 1000 and 120 <= h.y <= 200], "战斗结算")
        if not title:
            return False
        # Earlier rows can scroll out of view. Look for a numbered result
        # anywhere in the rewards area above the confirmation button.
        quick = any(680 <= h.x <= 1050 and 175 <= h.y <= 700 and
                    re.search(r"第\s*[1-9一二三四五六七八九]\s*次\s*(?:快捷|快速)战斗结果", h.text) for h in hits)
        if quick:
            confirms = [h for h in hits if 840 <= h.x <= 1150 and 700 <= h.y <= 825 and
                        h.text.strip() == "确定"]
            if len(confirms) != 1:
                return False
            confirm = confirms[0]
        else:
            if quick_only:
                return False
            buttons = [h for h in hits if 730 <= h.y <= 805]
            confirm = next((h for h in buttons if 950 <= h.x <= 1170 and h.text.strip() == "确定"), None)
            replay = find_text([h for h in buttons if 700 <= h.x < 950], "再次挑战")
            # First-clear results have no replay button. Check both result stats.
            duration = find_text([h for h in hits if 680 <= h.x <= 950 and 195 <= h.y <= 245], "挑战时间")
            score = find_text([h for h in hits if 920 <= h.x <= 1170 and 245 <= h.y <= 295], "本次积分")
            if not confirm or not (replay or (duration and score)):
                return False
        self._tap(confirm.x + confirm.width // 2, confirm.y + confirm.height // 2, 1.0)
        self.log("已确认战斗结算，返回关卡地图")
        return True

    def _dismiss_navigation_notice(self, hits: list[TextHit]) -> bool:
        rewards = find_text(hits, "已领取以下奖励")
        if rewards and rewards.y < 150:
            self.log("关闭已领取奖励展示")
            self._tap(1450, 740, 1.0)
            return True
        dialog = [h for h in hits if 480 <= h.x <= 1100 and 240 <= h.y <= 650]
        words = "".join(h.text for h in dialog)
        # Only this informational notice is allowed to use its confirm button.
        # Never confirm an arbitrary dialog while recovering navigation.
        if all(word in words for word in ("提示", "未领取", "活动奖励", "背包")):
            confirm = next((h for h in dialog if h.text.strip() == "确定" and
                            650 <= h.x <= 900 and 535 <= h.y <= 640), None)
            if confirm:
                self.log("关闭活动奖励送达背包提示")
                self._tap(confirm.x + confirm.width // 2, confirm.y + confirm.height // 2, 1.0)
                return True
        return False

    def _dismiss_navigation_card(self) -> bool:
        screenshot = self._screen()
        for image, region, label in (
                ("navigation_close.png", [0.65, 0.08, 0.95, 0.5], "活动宣传卡片"),
                ("navigation_announcement_close.png", [0.8, 0, 1, 0.25], "游戏公告")):
            close = find_image(screenshot, Path(__file__).parent / "assets", {
                "image": image, "region": region, "threshold": 0.94})
            if close:
                self.log(f"关闭遮挡导航的{label}")
                self._tap(close[0], close[1], 1.0)
                return True
        return False

    @retry_lag
    def _home(self) -> None:
        clicked_home = False
        for _ in range(8):
            hits = self._hits()
            modal = [h for h in hits if 300 <= h.x <= 1300 and 220 <= h.y <= 730]
            words = "".join(h.text for h in modal)
            if find_text(modal, "取消") and "体力" in words and any(
                    token in words for token in ("水晶", "钻石", "双倍体力", "将消耗")):
                self._cancel_exchange(modal, "返回首页前关闭体力兑换提示")
                continue
            if self._dismiss_combat_result(hits) or self._dismiss_navigation_notice(hits) or self._dismiss_navigation_card():
                continue
            screenshot = self._screen()
            hit = next((hit for hit in hits if "首页" in hit.text and
                        750 <= hit.x <= 890 and 70 <= hit.y < 130), None)
            if hit:
                active = find_image(screenshot, Path(__file__).parent / "assets", {
                    "image": "home_active.png", "region": [0.47, 0, 0.56, 0.15], "threshold": 0.94})
                # The task panel also highlights Home. A click must first
                # return to the character screen before callers open its menu.
                sidebar = [h for h in hits if h.x < 180 and 250 <= h.y < 650]
                task_panel = sum(find_text(sidebar, label) is not None for label in
                                 ("存在感", "每周任务", "使魔探险")) >= 2
                if active and clicked_home and not task_panel:
                    return
                self._tap(hit.x + hit.width // 2, hit.y + hit.height // 2, 2.5)
                clicked_home = True
                continue
            # Full-screen chapters replace the top menu with a house icon.
            # It returns to the battle picker; then use its normal Home tab.
            home = find_image(screenshot, Path(__file__).parent / "assets", {
                "image": "navigation_home.png", "region": [0.075, 0.015, 0.16, 0.13],
                "threshold": 0.94})
            if home:
                self.log("通过章节首页图标恢复顶部导航")
                self._tap(home[0], home[1], 1.5)
                continue
            self.sleep(0.6)
        raise RuntimeError("未确认顶部首页入口或首页激活状态，已停止导航")

    @retry_lag
    def _shop(self) -> None:
        self._home()
        self._tap(1240, 68, 1.5)
        for _ in range(5):
            if self._text("礼包商店", (160, 145, 1440, 410)):
                return
            self.sleep(0.7)
        raise RuntimeError("未进入商店首页")

    def _startup_prompt(self, hits: list[TextHit]) -> str | None:
        words = "".join(re.sub(r"\s+", "", hit.text) for hit in hits)
        agreement = any(token in words for token in (
            "用户协议", "隐私政策", "隐私协议", "服务协议", "授权声明", "隐私保护提示", "权限申请"))
        update = any(token in words for token in (
            "资源更新", "版本更新", "游戏更新", "更新资源", "更新包", "新版本", "资源下载", "检测到新资源")) or (
            "资源包大小" in words and "下载" in words)
        if agreement:
            labels = {"同意", "同意并继续", "同意并进入", "同意并接受", "接受", "允许", "同意并授权"}
            kind = "agreement"
        elif update:
            labels = {"确定", "确认", "更新", "立即更新", "开始更新", "下载", "立即下载", "开始下载", "安装", "快给我下"}
            kind = "update"
        else:
            return None
        buttons = [hit for hit in hits if re.sub(r"\s+", "", hit.text) in labels]
        if len(buttons) == 1:
            button = buttons[0]
            self.log("检测到协议授权，自动同意" if agreement else "检测到游戏更新，自动确认更新")
            self._tap(button.x + button.width // 2, button.y + button.height // 2, 1)
            return kind
        if update and any(token in words for token in (
                "下载中", "正在下载", "更新中", "正在更新", "解压", "下载进度")):
            return "updating"
        return None

    @retry_lag
    def enter_game(self, options: dict[str, Any]) -> None:
        entered = False
        deadline = time.monotonic() + 90
        update_started = False
        while time.monotonic() < deadline:
            hits = self._hits()
            prompt = self._startup_prompt(hits)
            if prompt is not None:
                if prompt in {"update", "updating"} and not update_started:
                    self.log("等待游戏更新完成，最多等待 15 分钟")
                    deadline = time.monotonic() + 900
                    update_started = True
                self.sleep(1)
                continue
            if (any("首页" in hit.text and 750 <= hit.x <= 900 and hit.y < 135 for hit in hits)
                    or self._birthday_reward_stage(hits) or self._login_reward_page(hits)):
                self.log("已进入游戏")
                return
            if find_text(hits, "选择服务器"):
                previous = find_text(hits, "上次登录")
                if previous is None:
                    raise RuntimeError("没有上次登录服务器，请先在模拟器选择一次服务器")
                enter = next((hit for hit in hits if hit.text.strip() == "进入" and
                              hit.x > 1000 and 0 <= hit.y - previous.y < 150), None)
                if enter is None:
                    raise RuntimeError("未找到上次登录服务器的进入按钮")
                if not entered:
                    self._tap(enter.x + enter.width // 2, enter.y + enter.height // 2, 2)
                    entered = True
            elif find_text(hits, "验证码") or find_text(hits, "账号密码"):
                raise RuntimeError("游戏需要登录验证，请在模拟器完成后再运行")
            elif find_text(hits, "屏幕继续"):
                self._tap(800, 835, 2)
            self.sleep(1)
        raise RuntimeError("游戏更新或进入游戏超时，请检查模拟器中的更新、登录或加载提示")

    @staticmethod
    def _birthday_reward_stage(hits: list[TextHit]) -> str | None:
        message = "".join(re.sub(r"\s+", "", hit.text) for hit in hits
                          if 480 <= hit.x <= 1100 and 240 <= hit.y <= 350)
        if "有你的祝福" in message and "开心" in message:
            return "claim"
        # Characters use different reply text. The claim dialog can cover the
        # birthday title and date while leaving the wish button visible.
        wish_button = any(
                hit.text.strip() == "生日快乐" and 1000 <= hit.x <= 1350 and 600 <= hit.y <= 730
                for hit in hits)
        if wish_button:
            if "我会好好珍藏这一切" in message:
                return "claim"
            # The dialog can leave only the right ends of HAPPY and BIRTHDAY
            # visible. Together with the wish button, these identify the page
            # without relying on the character's reply.
            right_titles = {hit.text.strip().upper() for hit in hits
                            if 1100 <= hit.x <= 1550 and 180 <= hit.y <= 480}
            if "APPY" in right_titles and right_titles & {"BIRTHDAY", "IRTHDAY", "RTHDAY", "THDAY", "HDAY"}:
                return "claim"
        titles = "".join(hit.text.upper() for hit in hits
                         if 750 <= hit.x <= 1550 and 180 <= hit.y <= 480)
        date = any(750 <= hit.x <= 1250 and 450 <= hit.y <= 600 and
                   re.fullmatch(r"\s*\d{1,2}\s*/\s*\d{1,2}\s*", hit.text) for hit in hits)
        if "HAPPY" in titles and "BIRTHDAY" in titles and date:
            return "wish"
        return None

    @staticmethod
    def _login_reward_page(hits: list[TextHit]) -> str | None:
        titles = [hit.text for hit in hits if 400 <= hit.x <= 1100 and 200 <= hit.y <= 340]
        days = [hit for hit in hits if 330 <= hit.x <= 1250 and 400 <= hit.y <= 550
                and re.fullmatch(r"第[一二三四五六七八九十\d]+天", hit.text.strip())]
        if len(days) < 2:
            return None
        for title in titles:
            if "每日签到" in title:
                return "每日签到"
            if any(token in title for token in ("连登", "连续登录", "连续登陆")):
                return title
        return None

    def claim_login_rewards(self, options: dict[str, Any]) -> dict[str, Any]:
        claimed: list[str] = []
        pending = None
        idle = 0
        waiting = 0
        birthday_actions: set[str] = set()
        for _ in self._poll(40, "登录奖励"):
            self._check_cancel()
            hits = self._hits()
            if self._dismiss_navigation_notice(hits):
                if pending:
                    claimed.append(pending)
                    self.log(f"已确认领取：{pending}")
                    pending = None
                idle = 0
                continue
            birthday_stage = self._birthday_reward_stage(hits)
            page = "角色生日奖励" if birthday_stage else self._login_reward_page(hits)
            if pending and page != pending:
                claimed.append(pending)
                self.log(f"已确认领取：{pending}")
                pending = None
                waiting = 0
            if birthday_stage:
                idle = 0
                if birthday_stage in birthday_actions or page in claimed:
                    waiting += 1
                    if waiting >= 24:
                        raise RetryExhausted("尝试 3 次后角色生日奖励操作后页面未变化，停止重复点击")
                    self.sleep(0.6)
                    continue
                label = "生日快乐" if birthday_stage == "wish" else "领取"
                buttons = [hit for hit in hits if hit.text.strip() == label and (
                    1000 <= hit.x <= 1350 and 600 <= hit.y <= 730 if birthday_stage == "wish"
                    else 650 <= hit.x <= 900 and 520 <= hit.y <= 620)]
                if len(buttons) != 1:
                    waiting += 1
                    if waiting >= 24:
                        raise RetryExhausted(f"尝试 3 次后已识别角色生日奖励，但未确认{label}按钮")
                    self.sleep(0.6)
                    continue
                button = buttons[0]
                self.log("送上角色生日祝福" if birthday_stage == "wish" else "领取角色生日奖励")
                self._tap(button.x + button.width // 2, button.y + button.height // 2, 1)
                birthday_actions.add(birthday_stage)
                if birthday_stage == "claim":
                    pending = page
                waiting = 0
                continue
            if page is not None:
                idle = 0
                if pending or page in claimed:
                    waiting += 1
                    if waiting >= 24:
                        raise RetryExhausted(f"尝试等待 3 次后{page}领取后页面未消失，停止重复点击")
                    self.sleep(0.6)
                    continue
                buttons = [hit for hit in hits if hit.text.strip() == "领取" and
                           1050 <= hit.x <= 1300 and 560 <= hit.y <= 700]
                if len(buttons) == 1:
                    button = buttons[0]
                    self.log(f"领取{page}奖励")
                    self._tap(button.x + button.width // 2, button.y + button.height // 2, 1)
                    pending = page
                    waiting = 0
                else:
                    waiting += 1
                    if waiting >= 24:
                        raise RetryExhausted(f"尝试 3 次后已识别{page}，但未确认领取按钮")
                    self.sleep(0.6)
                continue
            idle += 1
            if idle >= 3:
                if "wish" in birthday_actions and "claim" not in birthday_actions:
                    if idle < 9:
                        self.sleep(1.5)
                        continue
                    raise RetryExhausted("已送上生日祝福，尝试等待 3 次仍未确认生日奖励领取弹窗")
                self.log(f"签到、连登与角色生日奖励处理完成，共领取 {len(claimed)} 份")
                return {"claimed": len(claimed), "pages": claimed}
            self.sleep(0.6)
        raise RetryExhausted("登录奖励尝试 3 次仍未确认")

    @staticmethod
    def _mailbox_page(hits: list[TextHit]) -> bool:
        header = [h for h in hits if 1020 <= h.x <= 1560 and 125 <= h.y <= 225]
        return find_text(header, "体力领取") is not None and find_text(header, "一键领取") is not None

    def _dismiss_mail_receipt(self, hits: list[TextHit]) -> bool:
        receipt = any(h.text.strip() == "领取成功" and 650 <= h.x <= 900 and 235 <= h.y <= 335
                      for h in hits)
        if not receipt:
            return False
        header = [h for h in hits if 125 <= h.y <= 225]
        # The modal dims the inbox. OCR can drop the leading 一 from 一键领取.
        stamina_button = find_text([h for h in header if 1020 <= h.x <= 1300], "体力领取")
        claim_button = find_text([h for h in header if 1320 <= h.x <= 1560], "键领取")
        if not (stamina_button and claim_button):
            return False
        self._tap(1450, 740, 1.0)
        self.log("已确认邮件领取成功，关闭奖励回执")
        return True

    def _open_mailbox(self) -> list[TextHit]:
        self._home()
        for _ in self._poll(8, "进入邮箱"):
            hits = self._hits()
            if self._mailbox_page(hits):
                return hits
            if find_text(hits, "一键删除") or find_text(hits, "体力领取"):
                header = self._hits(_MAILBOX_HEADER_BOX)
                if self._mailbox_page(header):
                    return header
            messages = next((h for h in hits if h.text.strip() == "我的消息" and
                             650 <= h.x <= 1000 and 390 <= h.y <= 520), None)
            if messages:
                self._tap(messages.x + messages.width // 2, messages.y + messages.height // 2, 1)
                continue
            if self._dismiss_navigation_notice(hits) or self._dismiss_navigation_card():
                continue
            social = next((h for h in hits if h.text.strip() == "社交" and
                           1280 <= h.x <= 1450 and 40 <= h.y <= 140), None)
            if social:
                self._tap(social.x + social.width // 2, social.y + social.height // 2, 1.5)
            else:
                self.sleep(0.6)
        raise RetryExhausted("尝试 3 次仍未确认我的消息邮箱页面，未领取邮件")

    def claim_mail(self, options: dict[str, Any]) -> dict[str, Any]:
        claimed = self._dismiss_mail_receipt(self._hits())
        if not claimed:
            hits = self._open_mailbox()
            buttons = [h for h in hits if h.text.strip() == "一键领取" and
                       1320 <= h.x <= 1560 and 125 <= h.y <= 225]
            if len(buttons) != 1:
                raise RuntimeError("未确认邮箱的一键领取按钮，未领取邮件")
            button = buttons[0]
            self._tap(button.x + button.width // 2, button.y + button.height // 2, 0.2)
        stable = 0
        for _ in self._poll(12, "确认邮件领取"):
            hits = self._hits()
            if self._dismiss_mail_receipt(hits):
                claimed = True
                stable = 0
                continue
            if self._dismiss_navigation_notice(hits):
                rewards = find_text(hits, "已领取以下奖励")
                claimed = claimed or (rewards is not None and rewards.y < 150)
                stable = 0
                continue
            # With no eligible attachments the game keeps displaying the inbox.
            # Confirm that page repeatedly, rather than interpreting any missing
            # receipt or an unrelated popup as an empty mailbox.
            inbox = self._mailbox_page(hits)
            if not inbox and (find_text(hits, "一键删除") or find_text(hits, "体力领取")):
                inbox = self._mailbox_page(self._hits(_MAILBOX_HEADER_BOX))
            stable = stable + 1 if inbox else 0
            if stable >= 4:
                self._home()
                if claimed:
                    self.log("邮件附件领取完成")
                    return {"claimed": True}
                raise SkipTask("邮箱没有可领取附件")
            self.sleep(0.5)
        raise RetryExhausted("尝试 3 次后邮件领取后未回到邮箱，未确认处理结果")

    @staticmethod
    def _guild_info_page(hits: list[TextHit]) -> bool:
        labels = [h for h in hits if 550 <= h.x <= 1350 and 250 <= h.y <= 500]
        return find_text(labels, "社团名") is not None and find_text(labels, "成员数") is not None

    @staticmethod
    def _guild_reward_dialog(hits: list[TextHit]) -> bool:
        # Personal-only rewards use a shorter dialog centered lower on the
        # screen than the combined guild and personal reward layout.
        title = "".join(h.text for h in hits if 500 <= h.x <= 1100 and 150 <= h.y <= 310)
        return "昨日社团" in title and "贡献奖励" in title

    @staticmethod
    def _guild_success_dialog(hits: list[TextHit]) -> bool:
        message = "".join(h.text for h in hits if 450 <= h.x <= 1100 and 300 <= h.y <= 480)
        return "奖励领取成功" in message and any(
            "社团宣言" in h.text or "活跃度" in h.text for h in hits)

    def claim_guild_daily(self, options: dict[str, Any]) -> dict[str, Any]:
        hits = self._hits()
        resuming = self._guild_success_dialog(hits)
        if not resuming and not self._guild_reward_dialog(hits):
            self._home()
            for _ in self._poll(8, "进入社团"):
                hits = self._hits()
                if self._guild_info_page(hits) or self._guild_reward_dialog(hits):
                    break
                if any(any(word in h.text for word in ("尚未加入社团", "未加入任何社团", "未加入社团"))
                       for h in hits if 200 <= h.x <= 1400 and 150 <= h.y <= 800):
                    self._home()
                    raise SkipTask("尚未加入社团，跳过社团每日奖励")
                entry = next((h for h in hits if h.text.strip() == "我的社团" and
                              700 <= h.x <= 1020 and 240 <= h.y <= 370), None)
                if entry:
                    self._tap(entry.x + entry.width // 2, entry.y + entry.height // 2, 1.5)
                    continue
                if self._dismiss_navigation_notice(hits) or self._dismiss_navigation_card():
                    continue
                social = next((h for h in hits if h.text.strip() == "社交" and
                               1280 <= h.x <= 1450 and 40 <= h.y <= 140), None)
                if social:
                    self._tap(social.x + social.width // 2, social.y + social.height // 2, 1.5)
                else:
                    self.sleep(0.6)
            else:
                raise RetryExhausted("尝试 3 次仍未确认我的社团信息页面，未领取社团奖励")

        opened = resuming
        submitted = resuming
        acknowledged = False

        def claim_buttons(frame: list[TextHit]) -> list[TextHit]:
            if not self._guild_reward_dialog(frame):
                return []
            return [h for h in frame if h.text.strip() == "领取" and
                    580 <= h.x <= 800 and 550 <= h.y <= 720]

        for _ in self._poll(16, "确认社团奖励"):
            self._check_cancel()
            if self._guild_reward_dialog(hits):
                if not submitted:
                    buttons = claim_buttons(hits)
                    if len(buttons) != 1:
                        buttons = self._observe(lambda: claim_buttons(self._hits()),
                            lambda items: len(items) == 1, "未确认社团贡献奖励弹窗的领取按钮")
                    button = buttons[0]
                    self.log("领取昨日社团贡献奖励")
                    self._tap(button.x + button.width // 2, button.y + button.height // 2, 0.6)
                    submitted = True
            elif submitted and self._guild_success_dialog(hits):
                if not acknowledged:
                    buttons = [h for h in hits if h.text.strip() == "确定" and
                               650 <= h.x <= 900 and 500 <= h.y <= 620]
                    if len(buttons) != 1:
                        buttons = self._observe(lambda: [h for h in self._hits()
                            if h.text.strip() == "确定" and 650 <= h.x <= 900 and 500 <= h.y <= 620],
                            lambda items: len(items) == 1, "已收到社团奖励，但未确认成功提示的确定按钮")
                    button = buttons[0]
                    self._tap(button.x + button.width // 2, button.y + button.height // 2, 0.6)
                    acknowledged = True
            elif submitted and self._dismiss_navigation_notice(hits):
                pass
            elif self._guild_info_page(hits):
                status = [h for h in hits if 1100 <= h.x <= 1350 and 500 <= h.y <= 625]
                if any(h.text.strip() in {"已领", "已领取", "不可领", "明日再来"} for h in status):
                    self._home()
                    if submitted:
                        self.log("已确认社团每日奖励领取完成")
                        return {"claimed": True}
                    raise SkipTask("社团每日奖励当前不可领，已领取或未满足领取条件")
                buttons = [h for h in status if h.text.strip() == "可领"]
                if len(buttons) == 1 and not opened and not submitted:
                    button = buttons[0]
                    self._tap(button.x + button.width // 2, button.y + button.height // 2, 0.6)
                    opened = True
            self.sleep(0.5)
            hits = self._hits()
        raise RetryExhausted("尝试 3 次后社团奖励领取后未确认已领取状态，停止重复点击")

    def refresh_resonance(self, options: dict[str, Any]) -> None:
        self._shop()
        self._click("崩坏屋", (1000, 175, 1450, 410))
        self._click("共鸣屋", (0, 240, 225, 520))
        hits = self._hits((1010, 145, 1410, 235))
        remaining = integer_after(hits, "剩余次数")
        if remaining is None or remaining <= 0:
            raise SkipTask("共鸣屋免费刷新次数为零或无法识别，已跳过")
        self.log(f"共鸣屋剩余刷新次数 {remaining}")
        self._tap(1360, 190)
        dialog = self._observe(lambda: self._hits((450, 220, 1150, 670)),
                               lambda hits: find_text(hits, "免费刷新") and find_text(hits, "确定"),
                               "无法核对刷新确认框")
        words = "".join(hit.text for hit in dialog)
        if not ("免费刷新" in words and "确定" in words):
            raise RuntimeError("无法核对刷新确认框，未确认")
        if re.search(r"(?:消耗|花费|水晶|共鸣)[^。]{0,12}\d", words):
            raise RuntimeError("刷新确认框疑似提示付费，未确认")
        hit = next((item for item in dialog if item.text.strip() == "确定" and item.y > 500), None)
        if hit is None:
            raise RuntimeError("未找到免费刷新确认按钮")
        self._tap(hit.x + hit.width // 2, hit.y + hit.height // 2, 1.0)
        after = self._observe(lambda: integer_after(self._hits((1010, 145, 1410, 235)), "剩余次数"),
                              lambda value: value is not None and value < remaining,
                              "刷新后剩余次数未减少，无法确认刷新成功")
        if after is None or after >= remaining:
            raise RuntimeError("刷新后剩余次数未减少，无法确认刷新成功")

    def free_gift(self, options: dict[str, Any]) -> None:
        self._shop()
        self._click("礼包商店", (420, 165, 860, 410))
        self._click("吼美礼包", (0, 245, 230, 550))
        card_hits: list[TextHit] = []
        for _ in range(8):
            card_hits = self._hits((230, 180, 1500, 820))
            title = find_text(card_hits, "零时馈礼")
            if title and title.y <= 380:
                break
            if title:
                # A title at the bottom belongs to a partly hidden card. Bring
                # its price and purchase button into view before checking it.
                self._swipe(900, 775, 900, 775 - min(475, title.y - 260))
                continue
            self._swipe(900, 775, 900, 300)
        title = find_text(card_hits, "零时馈礼")
        if title is None or title.y > 380:
            raise SkipTask("未找到零时馈礼")
        card_x = title.x
        card = [hit for hit in card_hits if abs(hit.x - card_x) < 250 and title.y <= hit.y < title.y + 440]
        price = next((hit for hit in card if re.fullmatch(r"[×xX*]\s*0", hit.text.strip())), None)
        buy = find_text(card, "购买")
        if price is None or buy is None:
            raise SkipTask("零时馈礼价格不是 0，或已售完")
        self.log("已确认零时馈礼价格为 0")
        self._tap(buy.x + buy.width // 2, buy.y + buy.height // 2)
        dialog = self._observe(lambda: self._hits((500, 230, 1080, 630)),
                               lambda hits: find_text(hits, "零时馈礼") and any(
                                   "购买" in hit.text and hit.y > 490 for hit in hits),
                               "未确认零时馈礼购买弹窗")
        if not find_text(dialog, "零时馈礼"):
            raise RuntimeError("购买确认框不是零时馈礼，未确认")
        candidates = [hit for hit in dialog if "购买" in hit.text and hit.y > 490]
        if not candidates:
            raise RuntimeError("未找到零时馈礼确认按钮")
        hit = min(candidates, key=lambda h: h.x)
        self._tap(hit.x + hit.width // 2, hit.y + hit.height // 2, 0.9)
        self._observe(lambda: self._text("购买成功", (490, 220, 1110, 650)), bool,
                      "未看到零时馈礼购买成功提示")
        self._tap(800, 555)

    @retry_lag
    def _battle_picker(self) -> list[TextHit]:
        self._home()
        self._tap(955, 70, 1.5)
        home_retries = 0
        for _ in range(12):
            # The activity picker has three left-hand tabs. Its right-hand
            # artwork occupies the same coordinates as a stage map's reset
            # button, so a blind tap there may enter an unrelated activity.
            tabs = self._hits((35, 175, 185, 490), score=0.6)
            if sum(find_text(tabs, label) is not None
                   for label in ("主线", "活动", "挑战")) >= 2:
                return self._hits((180, 160, 1550, 875))
            if self._dismiss_navigation_notice(self._hits()) or self._dismiss_navigation_card():
                continue
            screenshot = self._screen()
            reset = None
            for image in ("battle_reset.png", "battle_reset_compact.png"):
                reset = find_image(screenshot, Path(__file__).parent / "assets", {
                    "image": image, "region": [0.8, 0.16, 1, 0.28], "threshold": 0.94})
                if reset:
                    break
            if reset:
                self._tap(reset[0], reset[1], 0.8)
                continue
            home = find_image(screenshot, Path(__file__).parent / "assets", {
                "image": "home_active.png", "region": [0.47, 0, 0.56, 0.15], "threshold": 0.94})
            if home and home_retries < 3:
                battle = self._text("战斗", (900, 0, 1020, 135))
                if battle:
                    home_retries += 1
                    self.log(f"仍停留首页，重新进入战斗页面（{home_retries}/3）")
                    self._tap(battle.x + battle.width // 2, battle.y + battle.height // 2, 1.5)
                    continue
            self.sleep(0.7)
        raise RuntimeError("未确认战斗关卡选择页面，已停止以避免误入其他活动")

    @retry_lag
    def _rift(self) -> None:
        self._battle_picker()
        self._click("活动", (35, 175, 185, 490))
        # The picker retains its scroll position. Search towards the top first,
        # then scan down with overlapping steps so an entry cannot be skipped.
        for start, end in ((350, 650), (740, 440)):
            previous = None
            for attempt in range(9):
                hits = self._hits((925, 180, 1535, 875), score=0.65)
                hit = find_text(hits, "多元裂缝")
                if hit:
                    if hit.y < 210:
                        self._swipe(1290, 350, 1290, 650, 650, 0.8)
                        continue
                    self._tap(hit.x + hit.width // 2, hit.y + hit.height // 2, 1.0)
                    for _ in range(6):
                        stages = self._hits((550, 150, 1535, 740), score=0.65)
                        if all(find_text(stages, name) is not None
                               for name in ("使魔的爱", "虚轴之庭")):
                            return
                        self.sleep(0.6)
                    raise RuntimeError("点击多元裂缝后未确认关卡地图，已停止导航")
                visible = [h for h in hits if not any(
                    label in h.text for label in ("重置时间", "剩余时间", "展示时间"))]
                unchanged = previous and visible and len(previous) == len(visible) and all(
                    a.text == b.text and abs(a.y - b.y) < 12
                    for a, b in zip(previous, visible))
                if unchanged or attempt == 8:
                    break
                previous = visible
                self._swipe(1290, start, 1290, end, 650, 0.8)
        raise RuntimeError("活动列表双向查找后仍未找到多元裂缝，请确认入口是否开放")

    @retry_lag
    def _open_quick_detail(self, stage: str) -> None:
        self._rift()
        if stage == "使魔的爱":
            hit = self._text(stage, (570, 160, 990, 740))
            if hit is None:
                raise RuntimeError("多元裂缝未找到使魔的爱入口")
            # The caption is above the clickable stage icon.
            self._tap(hit.x + hit.width // 2, hit.y + hit.height + 75, 1.2)
        else:
            self._click(stage, (570, 160, 1520, 740))
            if not self._text("虚轴之庭", (1290, 150, 1580, 240)):
                raise RuntimeError("未确认虚轴之庭地图，未点击出击")
            # The blue triangle prints 出/击 vertically, which OCR may split.
            self._tap(850, 660)
    def quick_battle(self, options: dict[str, Any]) -> dict[str, Any]:
        stage = str(options.get("stage", "使魔的爱"))
        if stage not in {"使魔的爱", "虚轴之庭"}:
            raise ValueError("快捷战斗 stage 仅支持使魔的爱或虚轴之庭")
        operations = battles = 0
        expected_remaining = None
        for _ in range(12):
            self._open_quick_detail(stage)
            allowance = self._quick_allowance(stage, allow_zero=operations > 0)
            if expected_remaining is not None and allowance != expected_remaining:
                raise RuntimeError("免费次数未按确认的战斗次数减少，已停止后续快捷战斗")
            if allowance == 0:
                self.log(f"{stage}免费次数已用完，共确认 {operations} 次快捷战斗、完成 {battles} 场")
                return {"operations": operations, "battles": battles, "remaining_free": 0}
            count = self._execute_quick(stage, allowance)
            operations += 1
            battles += count
            expected_remaining = allowance - count
            if stage == "使魔的爱":
                return {"operations": operations, "battles": battles,
                        "remaining_free": expected_remaining}
        raise RuntimeError("虚轴之庭快捷战斗超过安全上限，已停止")

    def _execute_quick(self, stage: str, allowance: int) -> int:
        self._click("快捷战斗", (1040, 740, 1440, 870))
        previous_count = None
        for _ in range(3):
            dialog = self._observe(lambda: self._hits((600, 300, 1010, 620)),
                                   lambda hits: (find_text(hits, "快速战斗") or find_text(hits, "快捷战斗"))
                                   and len([h for h in hits if 465 <= h.y <= 515 and 670 <= h.x <= 810
                                            and re.fullmatch(r"\d{1,2}", h.text)]) == 1,
                                   "无法核对快捷战斗确认框或场数")
            if not find_text(dialog, "快速战斗") and not find_text(dialog, "快捷战斗"):
                raise RuntimeError("无法核对快捷战斗确认框")
            counts = [int(hit.text) for hit in dialog if 465 <= hit.y <= 515 and
                      670 <= hit.x <= 810 and re.fullmatch(r"\d{1,2}", hit.text)]
            if len(counts) != 1 or not 1 <= counts[0] <= 3:
                raise RuntimeError("无法识别快捷战斗场数，未确认")
            if previous_count is not None and counts[0] != previous_count - 1:
                raise RuntimeError("快捷战斗场数调整未生效，未确认")
            if counts[0] <= allowance:
                break
            previous_count = counts[0]
            self._tap(641, 492)
        else:
            raise RuntimeError("快捷战斗次数超出免费次数，未确认")
        values = [int(hit.text) for hit in sorted(dialog, key=lambda hit: hit.x)
                  if 385 <= hit.y <= 455 and re.fullmatch(r"\d{1,4}", hit.text)]
        if len(values) != 2 or len(counts) != 1 or not 1 <= counts[0] <= allowance:
            raise RuntimeError("无法确认快捷战斗次数与体力变化，未确认")
        expected_cost = counts[0] * 30 if stage == "使魔的爱" else 0
        if values[0] < expected_cost or values[0] - values[1] != expected_cost:
            raise RuntimeError("快捷战斗体力消耗与预期不符，未确认")
        self._click("确定", (600, 535, 800, 640))
        for _ in self._poll(12, "快捷战斗结算"):
            self.sleep(0.6)
            if self._dismiss_combat_result(self._hits(), quick_only=True):
                return counts[0]
        raise RetryExhausted("快捷战斗尝试等待 3 次仍未识别到结算")

    @retry_lag
    def _quick_allowance(self, stage: str, *, allow_zero: bool = False) -> int:
        label = "今日剩余次数" if stage == "使魔的爱" else "今日免费"
        for _ in range(8):
            hits = self._hits((735, 145, 1450, 850))
            if stage == "使魔的爱":
                detail = any(stage in hit.text and hit.y < 230 for hit in hits)
            else:
                # Axis details are titled with the rotating character's name,
                # not the map name. Require the detail controls and progress
                # labels; the dimmed map name behind the panel is unreliable.
                detail = all(find_text(hits, text) is not None for text in
                             ("进度", "已参与次数", "选择助战好友", "快捷战斗"))
            remaining = integer_after(hits, label) if detail else None
            if stage == "虚轴之庭" and remaining is None and self._axis_exhausted(hits):
                # Once the last free stage is complete, the game removes both
                # the free-count label and quick-battle button and shows a paid
                # 35-stamina replay instead. Never enter that replay.
                remaining = 0
            if remaining is not None:
                if remaining == 0 and not allow_zero:
                    raise SkipTask(f"{stage}{'今日次数' if stage == '使魔的爱' else '今日免费次数'}已用完")
                self.log(f"{stage}可用次数 {remaining}")
                return remaining
            self.sleep(0.6)
        raise RuntimeError(f"未确认{stage}详情页或无法识别{label}，未执行快捷战斗")

    @staticmethod
    def _axis_exhausted(hits: list[TextHit]) -> bool:
        participation = find_text(hits, "已参与次数")
        counts = re.fullmatch(r"已参与次数\s*[:：]?\s*(\d+)\s*/\s*(\d+)",
                              participation.text.strip()) if participation else None
        return (find_text(hits, "进度") is not None and
                find_text(hits, "选择助战好友") is not None and
                integer_after(hits, "消耗体力") == 35 and
                counts is not None and int(counts[1]) == int(counts[2]) > 0 and
                find_text(hits, "今日免费") is None and find_text(hits, "快捷战斗") is None)

    @retry_lag
    def _activity(self) -> None:
        self._battle_picker()
        self._click("活动", (35, 175, 185, 490))
        # The event artwork moves between releases; use the B difficulty tag and
        # its nearby remaining-time tag to identify a live activity card. Only
        # the right column scrolls, and it retains the previous task's position.
        for start, end in ((350, 650), (740, 440)):
            previous = None
            for attempt in range(9):
                hits = self._hits((180, 160, 1550, 875))
                difficulty = [h for h in hits if re.search(r"难度指数\s*[:：]?\s*B\b", h.text, re.I)
                              and 190 <= h.y <= 700]
                timers = [h for h in hits if "剩余时间" in h.text and
                          any(int(value) > 0 for value in re.findall(r"\d+", h.text.split("剩余时间", 1)[1]))]
                for tag in difficulty:
                    same_column = lambda h: (h.x >= 900) == (tag.x >= 900)
                    if any("空想迷域" in h.text and same_column(h) and
                           -80 <= h.y - tag.y < 180 for h in hits):
                        continue
                    if any(same_column(timer) and abs(tag.x - timer.x) < 340 and
                           abs(tag.y - timer.y) < 65 for timer in timers):
                        self._tap(max(300, tag.x - 190), tag.y + 115, 1.0)
                        for _ in range(6):
                            if self._text("空想迷域"):
                                raise SkipTask("空想迷域不属于本次每日副本流程")
                            labels = stage_labels(self._screen())
                            if any(re.fullmatch(r"(?:\d+-\d+|BONUS)", h.text.strip(), re.I)
                                   for h in labels):
                                return
                            self.sleep(0.6)
                        self._home()
                        raise RuntimeError("点击活动后未确认日常关卡地图，已返回首页")
                signature = tuple((h.text, round(h.y / 30)) for h in hits if h.x >= 925)
                if signature and signature == previous:
                    break
                previous = signature
                if attempt < 8:
                    self._swipe(1290, start, 1290, end, 650, 0.8)
        raise SkipTask("未找到难度 B 且仍有剩余时间的活动")

    @retry_lag
    def _stage(self, name: str) -> None:
        for _ in range(6):
            hits = stage_labels(self._screen(), expected=name)
            hit = next((h for h in hits if re.sub(r"\s+", "", h.text).upper() == name.upper()), None)
            if hit:
                # Stage name is printed immediately above the stage icon.
                self._tap(hit.x + hit.width // 2, hit.y + 110, 1.2)
                if self._stage_detail_visible(name):
                    return
                self.sleep(0.8)
                continue
            if self._stage_detail_visible(name):
                return
            page = self._hits()
            page_hit = next((h for h in page if 740 < h.x < 850 and h.y > 780 and
                             re.fullmatch(r"\d+\s*/\s*\d+", h.text)), None)
            if page_hit:
                current, total = map(int, re.findall(r"\d+", page_hit.text))
                stage_number = re.fullmatch(r"(\d+)-\d+", name)
                target_page = total if name == "BONUS" else int(stage_number.group(1)) if stage_number else 1
                if not 1 <= target_page <= total:
                    raise RuntimeError(f"关卡 {name} 所在页超出当前地图范围")
                if current < target_page:
                    self._tap(928, 828, 1.2)
                    continue
                if current > target_page:
                    self._tap(674, 828, 1.2)
                    continue
            self.sleep(0.6)
        raise RuntimeError(f"关卡地图未找到 {name}")

    def _stage_detail_hits(self, name: str) -> list[TextHit]:
        # Some events add instructions above the best score.
        hits = self._hits((735, 145, 1040, 330))
        if any(hit.y < 205 and re.sub(r"\s+", "", hit.text).upper() == name.upper() for hit in hits):
            return hits
        return []

    def _stage_detail_visible(self, name: str) -> bool:
        return find_text(self._stage_detail_hits(name), "最高得分") is not None

    def _stamina(self) -> int:
        return self._confirmed_stamina(doubled=False)

    def _double_stamina(self, *, skip_if_hidden: bool = False) -> int:
        return self._confirmed_stamina(doubled=True, skip_if_hidden=skip_if_hidden)

    @retry_lag
    def _confirmed_stamina(self, *, doubled: bool, skip_if_hidden: bool = False) -> int:
        previous = None
        ordinary_only = skip_if_hidden
        parse = double_stamina if doubled else stamina
        label = "双倍体力" if doubled else "普通体力"
        for _ in range(20):
            hits = read_stamina_hud(self._screen())
            value = parse(hits)
            # A crossfade can briefly leave only "70" of "270" readable.
            # Missing labels or the other resource interrupt confirmation.
            if value is not None and value == previous:
                raw = " / ".join(h.text for h in hits)
                self.log(f"{label}复核：{value}（连续两帧一致；OCR：{raw}）")
                return value
            previous = value
            ordinary_only = ordinary_only and stamina(hits) is not None
            self.sleep(0.4)
        if ordinary_only:
            raise SkipTask("顶部持续只显示普通体力，已跳过额外 BONUS")
        raise RuntimeError(f"无法连续确认{label}，未使用本次识别结果（顶部可能正在切换显示）")

    @retry_lag
    def _exchange_snapshot(self) -> tuple[list[TextHit], bool]:
        frame = self._screen()
        hits = read_text(frame, (300 / 1600, 220 / 900, 1300 / 1600, 730 / 900))
        premium = bool(re.search(r"钻石|水晶|充值|人民币|￥|¥", "".join(h.text for h in hits)))
        premium = premium or find_image(frame, Path(__file__).parent / "assets", {
            "image": "premium_diamond.png", "region": [0.25, 0.25, 0.8, 0.75],
            "threshold": 0.92}) is not None
        return hits, premium

    def _cancel_exchange(self, hits: list[TextHit], reason: str) -> None:
        for _ in range(3):
            cancel = next((h for h in hits if h.text.strip() == "取消" and
                           800 <= h.x <= 1200 and 500 <= h.y <= 700), None)
            if cancel is not None:
                self._tap(cancel.x + cancel.width // 2, cancel.y + cancel.height // 2, 1.0)
            else:
                # Android Back closes an unknown dialog without approving a purchase.
                self._check_cancel()
                self.device.key(4)
                self.sleep(1.0)
            self.log(f"已取消体力兑换：{reason}")
            hits, premium = self._exchange_snapshot()
            if not premium and not any(h.text.strip() == "取消" for h in hits):
                return
            reason = "继续关闭后续体力兑换弹窗"
        raise RetryExhausted("体力兑换弹窗尝试 3 次仍未关闭，未确认任何购买")

    @staticmethod
    def _safe_double_exchange(hits: list[TextHit], premium: bool,
                              balance: int) -> tuple[int, int, TextHit] | None:
        if premium or not find_text(hits, "兑换双倍体力"):
            return None
        words = re.sub(r"\s+", "", "".join(h.text for h in sorted(hits, key=lambda h: (h.y, h.x))))
        match = re.search(r"(?:主人)?可兑换(\d+)双倍体力[，,]?补充(\d+)体力", words)
        confirm = next((h for h in hits if h.text.strip() == "兑换" and
                        500 <= h.x <= 800 and 520 <= h.y <= 620), None)
        cancel = next((h for h in hits if h.text.strip() == "取消" and
                       800 <= h.x <= 1200 and 500 <= h.y <= 700), None)
        if match is None or confirm is None or cancel is None:
            return None
        amount, restored = map(int, match.groups())
        if balance < 50 or not 0 < amount <= balance or restored != amount * 2:
            return None
        return amount, restored, confirm

    def _exchange_double_stamina(self) -> None:
        balance = self._double_stamina()
        if balance < 50:
            raise SkipTask("双倍体力不足 50，未补充体力")
        ordinary = self._stamina()
        self._click("补充体力", (725, 745, 1090, 865))
        first_hits, first_premium = self._exchange_snapshot()
        first = self._safe_double_exchange(first_hits, first_premium, balance)
        if first is None:
            reason = "出现钻石或水晶兑换" if first_premium else "无法确认双倍体力兑换资源及数量"
            self._cancel_exchange(first_hits, reason)
            raise SkipTask(reason + "，已关闭兑换")
        # Read a fresh screenshot, including currency icons, immediately before
        # clicking. Never approve a dialog that changed between the two reads.
        self.sleep(0.25)
        second_hits, second_premium = self._exchange_snapshot()
        second = self._safe_double_exchange(second_hits, second_premium, balance)
        if second is None or second[:2] != first[:2] or (
                abs(second[2].x - first[2].x) > 8 or abs(second[2].y - first[2].y) > 8):
            reason = "二次检查发现钻石或水晶兑换" if second_premium else "二次检查的兑换信息与首次不一致"
            self._cancel_exchange(second_hits, reason)
            raise SkipTask(reason + "，已关闭兑换")
        amount, restored, confirm = second
        self._tap(confirm.x + confirm.width // 2, confirm.y + confirm.height // 2, 1.0)
        for _ in self._poll(8, "兑换结果"):
            hits, premium = self._exchange_snapshot()
            # A second purchase prompt is never confirmed, even if the first
            # prompt correctly identified the free double-stamina resource.
            if premium or any(h.text.strip() == "取消" for h in hits):
                self._cancel_exchange(hits, "兑换后出现额外确认弹窗")
                raise RuntimeError("体力兑换出现额外确认，已取消并停止本局 BONUS")
            if self._text("选择助战好友", (725, 745, 1090, 865)):
                break
            self.sleep(0.6)
        else:
            raise RetryExhausted("兑换后尝试等待 3 次仍未恢复关卡助战入口")
        # A natural recovery tick can land between the two ordinary readings.
        # A full exchange can also hide the now-empty double-stamina HUD.
        expected_ordinary = ordinary + restored
        actual_ordinary = self._observe(self._stamina,
            lambda value: expected_ordinary <= value <= expected_ordinary + 1,
            "兑换后的普通体力或双倍体力变化与预期不符，未开战")
        if amount < balance:
            self._observe(lambda: self._double_stamina(), lambda value: value == balance - amount,
                          "兑换后的普通体力或双倍体力变化与预期不符，未开战")
        if actual_ordinary == expected_ordinary + 1:
            self.log(f"兑换后普通体力 {actual_ordinary}，比预计 {expected_ordinary} 多 1 点，按自然恢复处理")
        self._double_exchange_details = {"double_spent": amount, "restored_stamina": restored}
        self.log(f"已核对两次并兑换 {amount} 双倍体力，补充 {restored} 普通体力")

    @staticmethod
    def _combat_hud_visible(hits: list[TextHit]) -> bool:
        hp_label = any(hit.text.strip().upper() == "HP" and hit.x < 90 and hit.y < 55 for hit in hits)
        hp_value = any(80 <= hit.x < 570 and hit.y < 55 and
                       re.fullmatch(r"\d+\s*/\s*\d+", hit.text.strip()) for hit in hits)
        return hp_label and hp_value

    def _combat(self, options: dict[str, Any]) -> None:
        combat = options.get("combat", {})
        weapons = weapon_controls(combat)
        max_cycles = int(combat.get("max_cycles", 24))
        movement_ms = int(combat.get("movement_ms", 6500))
        hold_ms = int(combat.get("hold_ms", 900))
        combat_mode = combat.get("mode", "move_shoot")
        self.log("战斗按键：" + "，".join(f"{slot}={weapon['mode']}" for slot, weapon in weapons.items()))
        cycle = 0
        reconnects = 0
        verify_hud = False
        once_sent: set[str] = set()
        while cycle < max_cycles * 3:
            self._check_cancel()
            try:
                if self.device.foreground_package() != self.device.package:
                    raise RuntimeError("游戏已离开前台或前台状态不明，已停止战斗输入，请重新启动游戏")
                hits = self._hits()
                if find_text(hits, "失败"):
                    raise RuntimeError("体力本战斗失败")
                if find_text(hits, "战斗结算"):
                    if not self._dismiss_combat_result(hits):
                        raise RuntimeError("已发现战斗结算，但未完整确认结算按钮")
                    return
                if verify_hud and not self._combat_hud_visible(hits):
                    hits = self._observe(self._hits, lambda current: self._combat_hud_visible(current)
                                         or find_text(current, "战斗结算"), "ADB 重连后未确认战斗画面")
                    if find_text(hits, "战斗结算"):
                        if not self._dismiss_combat_result(hits):
                            raise RuntimeError("已发现战斗结算，但未完整确认结算按钮")
                        return
                if self.device.foreground_package() != self.device.package:
                    raise RuntimeError("游戏已离开前台或前台状态不明，已停止战斗输入，请重新启动游戏")
                verify_hud = False
                for slot, weapon in weapons.items():
                    mode = weapon.get("mode", "off")
                    if mode == "tap" or (mode == "once" and cycle == 0 and slot not in once_sent):
                        if mode == "once":
                            once_sent.add(slot)
                        self._tap(int(weapon["x"]), int(weapon["y"]), 0.1)
                        self.log(f"战斗循环 {cycle + 1}/{max_cycles}：{slot} 点按已发送（{mode}）")
                    elif mode == "hold":
                        self._swipe(int(weapon["x"]), int(weapon["y"]), int(weapon["x"]), int(weapon["y"]), hold_ms, 0.1)
                        self.log(f"战斗循环 {cycle + 1}/{max_cycles}：{slot} 长按 {hold_ms} 毫秒已发送")
                if combat_mode == "move_shoot":
                    self._swipe(210, 690, 345, 690, movement_ms, 0.5)
                else:
                    self.sleep(movement_ms / 1000)
            except AdbTransportError as exc:
                if reconnects >= 2:
                    raise RetryExhausted("战斗中 ADB 连接尝试 3 次仍中断，停止本轮运行") from exc
                reconnects += 1
                serial = self.device.serial
                self.log(f"战斗中 ADB 连接中断，尝试重新连接（{reconnects}/2）：{exc}")
                retry_call(self.device.connect, sleep=self.sleep, log=self.log, label="战斗重连")
                if self.device.serial != serial:
                    raise RuntimeError("ADB 重连后设备地址已变化，已停止战斗输入")
                verify_hud = True
                continue
            cycle += 1
            if cycle % max_cycles == 0:
                self.log(f"战斗结算等待：第 {cycle // max_cycles}/3 次超时，继续核对当前战斗")
        raise RetryExhausted("体力本战斗超时，尝试等待 3 次仍未结算，停止本轮运行")

    def _run_stage(self, name: str, options: dict[str, Any], *, double_extra: bool = False,
                   double_already_exchanged: bool = False) -> None:
        self._stage(name)
        if not self._text(name, (735, 145, 1040, 220)):
            raise RetryExhausted(f"尝试 3 次仍未进入 {name} 关卡详情")
        if name != "BONUS":
            detail_cost = self._observe(lambda: integer_after(self._hits((760, 635, 1050, 730)), "消耗体力"),
                                        lambda value: value is not None and value >= 0, f"无法识别 {name} 消耗体力")
            if detail_cost is None or detail_cost < 0:
                raise RuntimeError(f"无法识别 {name} 消耗体力")
            if self._stamina() < detail_cost:
                raise SkipTask(f"体力不足以挑战 {name}")
        if name == "BONUS":
            # This threshold is intentionally stricter than the displayed 50 cost.
            if double_extra:
                if not double_already_exchanged and self._double_stamina() < 50:
                    raise SkipTask("双倍体力不足 50，已跳过额外 BONUS")
            elif self._stamina() < int(options.get("min_stamina", 100)):
                raise SkipTask("体力不足 100，已停止 BONUS 刷取")
            detail = self._observe(lambda: self._hits((760, 635, 1415, 730)),
                                   lambda hits: integer_after(hits, "消耗体力") in {50, 100},
                                   "BONUS 消耗体力与预期不符")
            cost = integer_after(detail, "消耗体力")
            if cost not in {50, 100}:
                raise RuntimeError("BONUS 消耗体力与预期不符")
            use_ticket = not double_extra and bool(options.get("use_double_ticket", False))
            expected_cost = 100 if use_ticket else 50
            if cost != expected_cost:
                self._tap(1375, 680)
                updated_cost = self._observe(lambda: integer_after(self._hits((760, 635, 1415, 730)), "消耗体力"),
                                             lambda value: value == expected_cost, "双倍券开关状态无法确认，未进入战斗")
                if updated_cost != expected_cost:
                    raise RuntimeError("双倍券开关状态无法确认，未进入战斗")
            if double_extra and not double_already_exchanged and self._stamina() < 50:
                self._exchange_double_stamina()
            confirmed_stamina = self._stamina()
            if confirmed_stamina < (50 if double_extra else int(options.get("min_stamina", 100))):
                raise SkipTask("普通体力仍不足，本局 BONUS 未进入战斗")
            self.log(f"BONUS 开战核对：普通体力 {confirmed_stamina}，"
                     f"双倍券{'开启' if use_ticket else '关闭'}，详情页消耗 {expected_cost}")
        self._click("选择助战好友", (725, 745, 1090, 865))
        self._tap(530, 325)
        self._click("开战", (820, 765, 1240, 885))
        self.sleep(float(options.get("load_wait", 8)))
        self._combat(options)

    def bonus_double_stamina(self, options: dict[str, Any]) -> dict[str, Any]:
        self._home()
        balance = self._double_stamina(skip_if_hidden=True)
        if balance < 50:
            raise SkipTask(f"当前双倍体力 {balance} 不足 50，已跳过额外 BONUS")
        self._double_exchange_details = {}
        self._activity()
        self.log(f"当前双倍体力 {balance}，增加一次 BONUS（不使用双倍券）")
        self._run_stage("BONUS", options, double_extra=True)
        return {"runs": 1, "stop_reason": "daily_extra_completed", "initial_double_stamina": balance,
                "final_stamina": self._stamina(), "max_runs": 1, **self._double_exchange_details}

    def stamina_farm(self, options: dict[str, Any]) -> dict[str, Any]:
        self._activity()
        # First-clear detection uses the stage's displayed best score. A missing
        # value is ambiguous and stops rather than entering an unknown stage.
        if options.get("first_clear", "auto") in {True, "auto"}:
            for name in ("1-1", "1-2", "1-3", "2-1"):
                self._first_clear_stage(name, options)
            # The next stage can remain hidden until 2-1 is complete. Check the
            # map after clearing 2-1 rather than caching the initial stage list.
            for number in range(2, 9):
                name = f"2-{number}"
                if not self._optional_stage_visible(name):
                    break
                self._first_clear_stage(name, options)
            else:
                raise RuntimeError("第二页首通检查达到安全上限，未开始 BONUS")
        runs = 0
        limit = int(options.get("max_runs", 20))
        while runs < limit:
            current = self._stamina()
            if current < int(options.get("min_stamina", 100)):
                self.log(f"BONUS 已完成 {runs} 次；当前普通体力 {current} 不足 {options.get('min_stamina', 100)}，结束刷取")
                return {"runs": runs, "stop_reason": "stamina_below_minimum", "final_stamina": current,
                        "max_runs": limit, "min_stamina": options.get("min_stamina", 100)}
            self.log(f"当前体力 {current}，开始第 {runs + 1} 次 BONUS")
            self._run_stage("BONUS", options)
            runs += 1
            self.log(f"第 {runs} 次 BONUS 已完成，继续检查普通体力")
        self.log(f"BONUS 已达到本次上限 {limit} 次")
        return {"runs": runs, "stop_reason": "max_runs_reached", "max_runs": limit,
                "min_stamina": options.get("min_stamina", 100)}

    def _first_clear_stage(self, name: str, options: dict[str, Any]) -> None:
        self._stage(name)
        score = None
        for _ in self._poll(5, "首通得分识别"):
            score = integer_after(self._stage_detail_hits(name), "最高得分")
            if score is not None:
                break
            self.sleep(0.5)
        if score is None:
            raise RetryExhausted(f"尝试 3 次仍无法识别 {name} 最高得分，未判断是否需首通")
        self._tap(70, 168, 1.2)
        self.log(f"{name} 最高得分 {score}，{'开始首通' if score == 0 else '已通关'}")
        if score == 0:
            self._run_stage(name, options)

    @retry_lag
    def _optional_stage_visible(self, name: str) -> bool:
        # New stage icons and their orange captions fade in separately after
        # settlement. Let the unlock animation finish before testing absence.
        self.sleep(2.0)
        missing_frames = 0
        for _ in range(5):
            frame = self._screen()
            labels = {re.sub(r"\s+", "", h.text).upper() for h in stage_labels(frame, expected=name)}
            # Keep both arrow buttons out of the crop so OCR detects the page number.
            footer = read_text(frame, (710 / 1600, 780 / 900, 895 / 1600, 885 / 900), min_score=0.6)
            on_page_two = any(re.fullmatch(r"2\s*/\s*[2-6]", h.text.strip()) for h in footer)
            if on_page_two and any(label == "BONUS" or re.fullmatch(r"2-\d+", label) for label in labels):
                if name.upper() in labels:
                    self.log(f"第二页已出现 {name}，继续检查首通")
                    return True
                missing_frames += 1
                if missing_frames >= 2:
                    self.log(f"已重复检查第二页，当前未出现 {name}")
                    return False
            else:
                missing_frames = 0
            self.sleep(0.8)
        raise RuntimeError(f"未确认第二页地图，无法判断是否出现 {name}")

    @retry_lag
    def _tasks(self) -> None:
        self._home()
        self._tap(65, 205, 1.5)
        if not self._text("使魔探险", (0, 180, 180, 700)):
            raise RuntimeError("未进入首页任务页面")

    def _scroll_expeditions(self) -> bool:
        with Image.open(io.BytesIO(self._screen())) as image:
            before = image.convert("RGB").crop((1080, 270, 1500, 850))
        self._swipe(1210, 770, 1210, 285)
        with Image.open(io.BytesIO(self._screen())) as image:
            after = image.convert("RGB").crop((1080, 270, 1500, 850))
        return max(ImageStat.Stat(ImageChops.difference(before, after)).mean) >= 2

    def expeditions(self, options: dict[str, Any]) -> None:
        self._tasks()
        self._click("使魔探险", (0, 180, 180, 700))
        claimed = 0
        stationary = 0
        for _ in range(60):
            hits = self._hits((1130, 250, 1480, 870))
            reward = find_text(hits, "点击领取奖励")
            if reward:
                accepted = integer_after(self._hits(), "已接收的探险数")
                self._tap(reward.x + reward.width // 2, reward.y + reward.height // 2, 0.6)
                for _ in self._poll(5, "探险领奖结果"):
                    after = self._hits()
                    if find_text(after, "获得奖励"):
                        self._tap(800, 740)
                        break
                    remaining = integer_after(after, "已接收的探险数")
                    if accepted is not None and remaining is not None and remaining < accepted:
                        break
                    self.sleep(0.4)
                else:
                    raise RetryExhausted("尝试等待 3 次仍未确认使魔探险奖励领取成功")
                claimed += 1
                stationary = 0
                continue
            stationary = 0 if self._scroll_expeditions() else stationary + 1
            if stationary >= 2:
                break
        else:
            raise RuntimeError("使魔探险领取扫描超过上限")
        self.log(f"使魔探险领取 {claimed} 份奖励")
        # Claiming scans down the whole list. Dispatch must begin at the top.
        for _ in range(6):
            self._swipe(1210, 300, 1210, 790)
        dispatched = 0
        stationary = 0
        for _ in range(60):
            hits = self._hits((1120, 270, 1490, 875))
            select = find_text(hits, "点击选择使魔")
            if select:
                self._tap(select.x + select.width // 2, select.y + select.height // 2)
                self._click("一键派遣", (860, 730, 1200, 865))
                success = self._observe(lambda: self._text("成功率", (1200, 135, 1530, 285)), bool,
                                        "一键派遣后未显示成功率")
                if success is None:
                    raise RuntimeError("一键派遣后未显示成功率")
                self._click("出发", (1180, 730, 1510, 865))
                dispatched += 1
                stationary = 0
                continue
            stationary = 0 if self._scroll_expeditions() else stationary + 1
            if stationary >= 2:
                break
        else:
            raise RuntimeError("使魔探险派遣扫描超过上限")
        self.log(f"使魔探险派遣 {dispatched} 队")

    def claim_presence(self, options: dict[str, Any]) -> None:
        self._tasks()
        self._click("存在感", (0, 180, 180, 700))
        self._claim_task_rewards("存在感")

    def claim_weekly(self, options: dict[str, Any]) -> None:
        self._tasks()
        self._click("每周任务", (0, 180, 180, 700))
        # Tight crops cut through the decorative logo and can merge its two
        # lines with the adjacent stars. OCR the page, then restrict positions.
        header = self._observe(lambda: [h for h in self._hits() if 280 <= h.x <= 570 and 180 <= h.y <= 320],
                               lambda hits: find_text(hits, "每周") and find_text(hits, "存在感"),
                               "未确认每周任务奖励页面，未领取")
        if not (find_text(header, "每周") and find_text(header, "存在感")):
            raise RuntimeError("未确认每周任务奖励页面，未领取")
        self._claim_task_rewards("每周")

    def _claim_task_rewards(self, label: str) -> None:
        self._click("一键领取", (1150, 230, 1400, 320), missing="skip")
        claimed = False
        for _ in self._poll(10, "任务奖励领取结果"):
            if self._text("已领取以下奖励"):
                claimed = True
                # The reward panel grows with its contents. Tap outside it and
                # allow the loading animation to finish before checking again.
                self._tap(1450, 740, 1.0)
                continue
            if claimed:
                self.log(f"已领取{label}奖励")
                return
            self.sleep(0.5)
        if claimed:
            raise RetryExhausted(f"{label}奖励弹窗尝试 3 次仍未关闭")
        raise SkipTask(f"{label}没有可领取奖励")


def run_game_flow(runner: Any, step: dict[str, Any]) -> dict[str, Any] | None:
    flows = GameFlows(runner)
    name = step["flow"]
    options = step.get("options", {})
    mapping = {
        "enter_game": flows.enter_game,
        "claim_login_rewards": flows.claim_login_rewards,
        "claim_mail": flows.claim_mail,
        "claim_guild_daily": flows.claim_guild_daily,
        "refresh_resonance": flows.refresh_resonance,
        "free_gift": flows.free_gift,
        "quick_battle": flows.quick_battle,
        "stamina_farm": flows.stamina_farm,
        "bonus_double_stamina": flows.bonus_double_stamina,
        "expeditions": flows.expeditions,
        "claim_presence": flows.claim_presence,
        "claim_weekly": flows.claim_weekly,
    }
    if name not in mapping:
        raise ValueError(f"未知游戏流程: {name}")
    return mapping[name](options)
