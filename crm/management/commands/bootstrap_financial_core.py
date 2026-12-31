from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from crm.services.chart_of_accounts import ChartOfAccountsError, bootstrap_chart_of_accounts, prepare_prospective_canadian_banks, prepare_intercompany_advance_accounts, prepare_step9_financial_setup, prepare_2027_readiness


class Command(BaseCommand):
    help = "Create the approved Financial Core Chart of Accounts and expense categories."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--readiness-2027", action="store_true", help="Prepare 2027 periods and missing-amount opening drafts; never activate or post.")
        group.add_argument("--step9-setup", action="store_true", help="Prepare missing inactive instruments and approved categories only; never activate or post.")
        group.add_argument("--intercompany-advances", action="store_true", help="Prepare only inactive intercompany advance accounts.")
        group.add_argument("--prospective-banks", action="store_true", help="Prepare only inactive RBC/Scotiabank assets; preserve the existing chart.")
        parser.add_argument("--actor", required=True, help="Username recorded as the configuration actor.")
        parser.add_argument("--apply", action="store_true", help="Persist configuration. Default is a rolled-back dry run.")

    def handle(self, *args, **options):
        try:
            actor = get_user_model().objects.get(username=options["actor"])
        except get_user_model().DoesNotExist as exc:
            raise CommandError("Actor username does not exist.") from exc
        try:
            prepare = (prepare_2027_readiness if options["readiness_2027"] else
                       prepare_step9_financial_setup if options["step9_setup"] else
                       prepare_intercompany_advance_accounts if options["intercompany_advances"] else
                       prepare_prospective_canadian_banks if options["prospective_banks"] else bootstrap_chart_of_accounts)
            result = prepare(actor=actor, dry_run=not options["apply"])
        except ChartOfAccountsError as exc:
            raise CommandError(str(exc)) from exc
        mode = "APPLIED" if options["apply"] else "DRY RUN (rolled back)"
        self.stdout.write(self.style.SUCCESS(f"{mode}: {result}"))
