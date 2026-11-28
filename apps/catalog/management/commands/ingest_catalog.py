import json
from argparse import ArgumentParser
from dataclasses import asdict
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from apps.catalog.ingestion.http import IngestionError
from apps.catalog.ingestion.services import (
    MAX_PAGES,
    MAX_ROWS,
    RunReport,
    fail_stale_run,
    run_ingestion,
)
from apps.catalog.models import IngestionRun


class Command(BaseCommand):
    help = "Собрать метаданные одобренного каталога. Без --apply БД и файлы не изменяются."

    def add_arguments(self, parser: ArgumentParser) -> None:
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--source", help="Код одобренного источника.")
        mode.add_argument(
            "--fail-stale-run", type=UUID, help="Закрыть просроченный запуск по UUID."
        )
        parser.add_argument(
            "--apply", action="store_true", help="Сохранить кандидатов на проверку."
        )
        parser.add_argument(
            "--download-drawings",
            action="store_true",
            help="Поместить разрешённые файлы в карантин.",
        )
        parser.add_argument("--max-pages", type=int)
        parser.add_argument("--max-rows", type=int)

    def handle(self, *args, **options) -> None:
        stale = options["fail_stale_run"]
        if stale:
            if (
                options["apply"]
                or options["download_drawings"]
                or any(options[key] is not None for key in ("max_pages", "max_rows"))
            ):
                raise CommandError("--fail-stale-run нельзя совмещать с флагами импорта.")
            try:
                report = fail_stale_run(stale)
            except IngestionError as exc:
                report = RunReport(dry_run=False, run_id=stale)
                report.record_failure(exc)
            else:
                self.stdout.write(json.dumps(asdict(report), default=str, ensure_ascii=False))
                return
        else:
            report = run_ingestion(
                options["source"],
                apply=options["apply"],
                download=options["download_drawings"],
                max_pages=MAX_PAGES if options["max_pages"] is None else options["max_pages"],
                max_rows=MAX_ROWS if options["max_rows"] is None else options["max_rows"],
            )
        self.stdout.write(json.dumps(asdict(report), default=str, ensure_ascii=False))
        for item in report.diagnostics[:20]:
            self.stderr.write(f"{item['code']}: {item['message']}")
        if report.status != IngestionRun.Status.SUCCEEDED:
            raise CommandError("Импорт не завершён без ошибок. См. JSON-отчёт.")
