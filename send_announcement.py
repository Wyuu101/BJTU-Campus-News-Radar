"""Send one service announcement to every active subscriber."""

from __future__ import annotations

import argparse
import html
import sys
from collections.abc import Sequence
from email.message import EmailMessage

import config
from data_formats import NoticeRecord
from email_notifier import EmailNotifier
from web_integration import setup_django


# 留空（None 或空字符串）时继承 config_local.py 的 NOTIFICATION_SMTP_*。
# 请优先在本地配置里保存授权码，不要把密钥提交到版本库。
SMTP_HOST = ""
SMTP_PORT: int | None = None
SMTP_USE_SSL: bool | None = None  # True: SSL；False: STARTTLS
SMTP_USERNAME = ""
SMTP_PASSWORD = ""
SMTP_FROM = ""

SUBJECT = "BJTU Campus News Radar 服务公告"


class AnnouncementNotifier(EmailNotifier):
    """Reuse the daily notification layout with one text-only card."""

    def __init__(self, body: str) -> None:
        super().__init__()
        self.body = body
        self.smtp_host = SMTP_HOST or self.smtp_host
        self.smtp_port = self.smtp_port if SMTP_PORT is None else SMTP_PORT
        self.smtp_use_ssl = self.smtp_use_ssl if SMTP_USE_SSL is None else SMTP_USE_SSL
        self.smtp_username = SMTP_USERNAME or self.smtp_username
        self.smtp_password = SMTP_PASSWORD or self.smtp_password
        self.smtp_from = SMTP_FROM or self.smtp_from
        self.enabled = all((self.smtp_host, self.smtp_username, self.smtp_password, self.smtp_from))

    # 复用日常模板的板块插槽，不生成虚假的校园通知记录。
    def _group_notices_by_section(self, notices: Sequence[NoticeRecord]) -> dict[str, list[NoticeRecord]]:
        return {"服务公告": []}

    def _build_section_block(self, section: str, notices: Sequence[NoticeRecord]) -> str:
        body = html.escape(self.body).replace("\n", "<br>")
        return (
            '<tr><td class="notice-card" style="padding:22px;border-radius:14px;'
            'background:#fff;border:1px solid #e2e8f0;'
            'box-shadow:0 8px 24px rgba(31,45,61,0.08);color:#172033;'
            'font-size:16px;line-height:1.7;overflow-wrap:anywhere;">'
            f'{body}</td></tr>'
        )

    def _build_html_body(self, notices: Sequence[NoticeRecord], unsubscribe_url: str = "") -> str:
        return (
            super()._build_html_body(notices, unsubscribe_url)
            .replace("叮咚~本轮为您捕捉到 0 条校园新事。", SUBJECT, 1)
            .replace("叮咚~已为您捕捉到 0 条校园新事", SUBJECT, 1)
        )

    def _build_plain_text_body(self, notices: Sequence[NoticeRecord], unsubscribe_url: str = "") -> str:
        return "\n".join((
            SUBJECT, "", self.body, "",
            "此邮件由 BJTU Campus News Radar 自动发送。请勿直接回复。",
            f"访问首页：{str(config.SITE_BASE_URL).rstrip('/')}",
            f"退订链接：{unsubscribe_url}",
        ))

    def build_announcement(self, recipient: str, unsubscribe_url: str) -> EmailMessage:
        message = super()._build_message(recipient, [], unsubscribe_url)
        message.replace_header("Subject", SUBJECT)
        return message

    # 单次登录，逐封发送，不向任何收件人公开其他用户的邮箱。
    def send_announcements(self, deliveries: Sequence[tuple[int, EmailMessage]]) -> int:
        accepted = 0
        attempted = 0
        try:
            with self._smtp_session() as smtp:
                last_sent_at = 0.0
                for subscriber_id, message in deliveries:
                    last_sent_at = self._wait_for_send_slot(last_sent_at)
                    attempted += 1
                    try:
                        smtp.send_message(message, from_addr=self.smtp_from, to_addrs=[message["To"]])
                        accepted += 1
                    except Exception as error:
                        print(f"订阅 ID {subscriber_id}：发送失败（{type(error).__name__}）", file=sys.stderr)
        except Exception as error:
            print(f"SMTP 会话异常（{type(error).__name__}）", file=sys.stderr)
        print(f"SMTP 已接收 {accepted} 封，发送失败 {attempted - accepted} 封，未尝试 {len(deliveries) - attempted} 封。")
        return len(deliveries) - accepted


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="向所有激活的订阅用户发送服务公告。")
    parser.add_argument("-m", "--message", required=True, help="公告的纯文本正文")
    parser.add_argument("--dry-run", action="store_true", help="只统计目标用户，不发送邮件")
    args = parser.parse_args(argv)
    body = args.message.strip().replace("\r\n", "\n").replace("\r", "\n")
    if not body:
        parser.error("公告正文不能为空。")
    if not setup_django():
        parser.error("未安装 Django，请使用网站的 Python 虚拟环境。")

    from web.notice_app.models import Subscriber
    from web.notice_app.services import build_unsubscribe_url, decrypt_email

    subscribers = Subscriber.objects.filter(is_active=True)
    if args.dry_run:
        print(f"预演：{subscribers.count()} 位激活订阅用户，未发送邮件。")
        return 0

    notifier = AnnouncementNotifier(body)
    if not notifier.enabled:
        parser.error("每日通知 SMTP 未配置。请检查脚本顶部或 config_local.py。")

    deliveries = []
    preparation_failures = 0
    for subscriber in subscribers.iterator():
        try:
            address = decrypt_email(subscriber.encrypted_email)
            message = notifier.build_announcement(address, build_unsubscribe_url(subscriber))
            deliveries.append((subscriber.pk, message))
        except Exception as error:
            preparation_failures += 1
            print(f"订阅 ID {subscriber.pk}：无法准备邮件（{type(error).__name__}）", file=sys.stderr)

    if preparation_failures:
        print(f"准备失败 {preparation_failures} 封。", file=sys.stderr)
    if not deliveries:
        print("没有可发送的公告邮件。")
        return int(bool(preparation_failures))
    failed = notifier.send_announcements(deliveries)
    return int(bool(failed or preparation_failures))


if __name__ == "__main__":
    raise SystemExit(main())
