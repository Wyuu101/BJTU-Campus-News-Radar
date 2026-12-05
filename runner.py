from __future__ import annotations

import argparse
import importlib
from collections.abc import Callable
from dataclasses import dataclass

import config
from app_logging import get_runner_logger, setup_logging
from data_formats import ResultSummary
from email_notifier import EmailNotifier
from storage import NoticeStore
from utils import normalize_text
from web_integration import dispatch_pending_notices, record_new_notice_count


logger = get_runner_logger("runner")


SourceCrawler = Callable[[], list[ResultSummary] | None]


@dataclass(frozen=True, slots=True)
class LoadedCrawler:
    """Runner 已加载的单个板块扫描入口。"""

    module_name: str
    section_id: str
    section_name: str
    crawl: SourceCrawler


# 从配置中加载各网页板块的入口函数。
def load_crawlers() -> list[LoadedCrawler]:
    crawlers: list[LoadedCrawler] = []
    for module_name, function_name in config.SOURCE_ADAPTERS:
        module = importlib.import_module(module_name)
        crawl = getattr(module, function_name, None)
        if not callable(crawl):
            raise TypeError(f"{module_name} 必须暴露可调用的 {function_name}() 函数")
        section_id = getattr(module, "SECTION_ID", "")
        section_name = getattr(module, "SECTION_NAME", "")
        crawlers.append(
            LoadedCrawler(
                module_name=f"{module_name}.{function_name}",
                section_id=normalize_text(section_id) if isinstance(section_id, str) else "",
                section_name=normalize_text(section_name) if isinstance(section_name, str) else "",
                crawl=crawl,
            )
        )
    return crawlers


# 执行一轮完整雷达扫描：扫描、入库去重、按 Web 用户偏好发送邮件。
def run_once(*, backfill_only: bool = False) -> int:
    setup_logging()
    logger.info("=" * 72)

    store = NoticeStore()
    is_initial_deploy = not store.exists()
    store.initialize()
    existing_section_ids_before_scan = store.get_existing_section_ids()

    crawlers = load_crawlers()
    logger.info("雷达扫描启动：%s 个网页板块。", len(crawlers))

    all_new_count = 0
    notifiable_new_records = []
    scan_success_count = 0
    scan_failure_count = 0
    scan_failures: list[str] = []
    for crawler in crawlers:
        logger.info("开始扫描：%s", crawler.module_name)
        try:
            results = crawler.crawl()
        except Exception as error:
            scan_failure_count += 1
            scan_failures.append(f"{crawler.module_name}: {_summarize_error(error)}")
            logger.exception("扫描失败：%s", crawler.module_name)
            continue

        if results is None:
            scan_failure_count += 1
            scan_failures.append(f"{crawler.module_name}: 返回结果为空")
            logger.warning("扫描中止：%s", crawler.module_name)
            continue

        new_records = store.add_notices(results, section_id=crawler.section_id)
        all_new_count += len(new_records)
        if not backfill_only and not is_initial_deploy and _is_new_section_id(
            crawler.section_id, existing_section_ids_before_scan
        ):
            logger.info(
                "检测到新板块初始化：%s，本轮新增 %s 条仅入库，不纳入今日统计和邮件通知。",
                crawler.section_id or crawler.module_name,
                len(new_records),
            )
        elif not backfill_only and not is_initial_deploy:
            notifiable_new_records.extend(new_records)

        if len(results) == 0:
            scan_failure_count += 1
            scan_failures.append(f"{crawler.module_name}: 本次获取 0 条")
        else:
            scan_success_count += 1
        logger.info(
            "扫描完成：%s，本次获取 %s 条，新增 %s 条。",
            crawler.module_name,
            len(results),
            len(new_records),
        )

    logger.info("扫描完毕，%s成功，%s异常。", scan_success_count, scan_failure_count)

    mail_success_count = 0
    mail_failure_count = 0
    mail_failures: list[tuple[str, str]] = []
    if backfill_only:
        logger.info("静默补录：已入库 %s 条，本轮不写入今日统计，也不发送任何邮件。", all_new_count)
        for reason in scan_failures:
            logger.info("静默补录扫描异常：%s", reason)
    elif is_initial_deploy:
        logger.info("检测到首次初始化部署：已入库 %s 条通知，本轮不写入今日统计，也不发送邮件。", all_new_count)
    else:
        if not notifiable_new_records:
            logger.info("本轮没有新增通知，无需发送邮件。")
        else:
            try:
                stats_recorded = record_new_notice_count(len(notifiable_new_records))
            except Exception as error:
                mail_failure_count += 1
                mail_failures.append(("<统计写入>", _summarize_error(error)))
                logger.exception("新增通知统计写入失败：%s", error)
            else:
                if not stats_recorded:
                    mail_failure_count += 1
                    mail_failures.append(("<统计写入>", "Web 环境不可用"))
                else:
                    try:
                        mail_summary = dispatch_pending_notices(notifiable_new_records)
                    except Exception as error:
                        mail_failure_count += 1
                        mail_failures.append(("<邮件任务>", _summarize_error(error)))
                        logger.exception("邮件发送失败。")
                    else:
                        if mail_summary is None:
                            mail_failure_count += 1
                            mail_failures.append(("<邮件任务>", "Web 环境不可用"))
                        else:
                            mail_success_count = mail_summary.success_count
                            mail_failure_count = mail_summary.failure_count
                            mail_failures = mail_summary.failures
                logger.info("邮件通知任务完成，成功%s，异常%s", mail_success_count, mail_failure_count)
                if mail_failures:
                    for email, reason in mail_failures:
                        logger.info("%s：%s", email, reason)

        if scan_failure_count or mail_failure_count:
            _report_runner_abnormalities(
                scan_success_count=scan_success_count,
                scan_failure_count=scan_failure_count,
                scan_failures=scan_failures,
                mail_success_count=mail_success_count,
                mail_failure_count=mail_failure_count,
                mail_failures=mail_failures,
            )

    logger.info("雷达扫描结束：本轮新增 %s 条。", all_new_count)
    return 1 if scan_failure_count or mail_failure_count else 0


# 判断当前唯一板块脚本 ID 在本轮扫描开始前是否从未入库过。
def _is_new_section_id(section_id: str, existing_section_ids_before_scan: set[str]) -> bool:
    return bool(section_id) and section_id not in existing_section_ids_before_scan


# 将异常压缩为适合 INFO 级日志展示的短原因。
def _summarize_error(error: Exception) -> str:
    message = str(error).strip()
    if not message:
        return error.__class__.__name__
    return message[:120]


# 异常存在时发送管理员报告，报告发送失败不再触发二次上报。
def _report_runner_abnormalities(
    *,
    scan_success_count: int,
    scan_failure_count: int,
    scan_failures: list[str],
    mail_success_count: int,
    mail_failure_count: int,
    mail_failures: list[tuple[str, str]],
) -> None:
    try:
        sent = EmailNotifier().send_admin_report(
            scan_success_count=scan_success_count,
            scan_failure_count=scan_failure_count,
            scan_failures=scan_failures,
            mail_success_count=mail_success_count,
            mail_failure_count=mail_failure_count,
            mail_failures=mail_failures,
        )
    except Exception as error:
        logger.exception("异常报告发送失败：%s", error)
        return

    if sent:
        logger.info("已上报异常")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="运行一轮校园资讯扫描。")
    parser.add_argument("--backfill-only", action="store_true", help="只扫描并入库，不更新统计或发送邮件")
    raise SystemExit(run_once(backfill_only=parser.parse_args().backfill_only))
