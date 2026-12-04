from django.core.management.base import BaseCommand, CommandError

from core.catalogo import sincronizar
from core.integracao.cliente import ErroFonte


class Command(BaseCommand):
    help = "Atualiza o custo de cada serviço pelo catálogo da fonte. Rode via cron (ex.: 1x por hora)."

    def add_arguments(self, parser):
        parser.add_argument("--sem-novos", action="store_true", help="Só atualiza custos; não cria serviços novos.")

    def handle(self, *args, **opts):
        try:
            r = sincronizar(criar_novos=not opts["sem_novos"])
        except (ErroFonte, ValueError) as exc:
            raise CommandError(f"Falha ao sincronizar o catálogo: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(
            f"{r['total_catalogo']} SKU(s) no catálogo · {r['atualizados']} custo(s) atualizado(s) · "
            f"{len(r['criados'])} serviço(s) novo(s) criado(s) inativo(s)."))
        if r["fora_do_catalogo"]:
            self.stdout.write(self.style.WARNING(f"Fora do catálogo (bloqueados): {', '.join(r['fora_do_catalogo'])}"))
        if r["abaixo_do_custo"]:
            self.stdout.write(self.style.ERROR(f"Abaixo do custo (bloqueados até ajuste): {', '.join(r['abaixo_do_custo'])}"))
