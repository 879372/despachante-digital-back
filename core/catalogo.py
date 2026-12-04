"""Sincroniza o custo de cada serviço com o catálogo da fonte (GET /v1/catalogo).

O catálogo traz o preço de cada SKU para a nossa chave. Guardamos esse custo no
`Servico` para que o Admin nunca consiga vender abaixo dele. SKUs novos entram
inativos, para revisão de nome e preço antes de liberar.
"""

import logging
import re
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from .integracao.cliente import ClienteFonte
from .models import Servico

log = logging.getLogger("core.catalogo")

_LISTAS = ("produtos", "itens", "items", "skus", "catalogo", "servicos", "resultados", "data")
_CHAVES_SKU = ("sku", "codigo", "code", "id", "slug")
_CHAVES_NOME = ("nome", "name", "titulo", "title", "descricao", "label")
_CHAVES_CENTAVOS = ("precoCentavos", "valorCentavos", "custoCentavos", "preco_centavos", "valor_centavos", "priceCents")
_CHAVES_REAIS = ("preco", "valor", "price", "custo")
_CHAVES_CAMPOS = ("campos", "camposEntrada", "entradas", "entrada", "inputs", "fields")
_CAMPOS_PLACA = re.compile(r"placa|plate", re.I)


def _itens(dados):
    """Encontra a lista de SKUs, venha ela como lista, dicionário de listas ou mapa sku -> dados."""
    if isinstance(dados, list):
        return dados
    if not isinstance(dados, dict):
        return []
    for chave in _LISTAS:
        if chave in dados:
            achados = _itens(dados[chave])
            if achados:
                return achados
    # Mapa {"sku-x": {...}, "sku-y": {...}}
    if dados and all(isinstance(v, dict) for v in dados.values()):
        return [{"sku": k, **v} for k, v in dados.items()]
    return []


def _primeiro(item, chaves):
    for chave in chaves:
        if item.get(chave) not in (None, ""):
            return item[chave]
    return None


def _para_centavos(valor, em_reais):
    if isinstance(valor, dict):  # {"centavos": 150} ou {"valor": 1.5}
        if "centavos" in valor:
            return _para_centavos(valor["centavos"], False)
        return _para_centavos(_primeiro(valor, ("valor", "amount", "value")), True)
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int) and not em_reais:
        return valor if valor >= 0 else None
    texto = str(valor).strip().replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        numero = Decimal(texto)
    except InvalidOperation:
        return None
    if numero < 0:
        return None
    return int((numero * 100 if em_reais else numero).quantize(Decimal("1")))


def _custo(item):
    bruto = _primeiro(item, _CHAVES_CENTAVOS)
    if bruto is not None:
        return _para_centavos(bruto, em_reais=False)
    bruto = _primeiro(item, _CHAVES_REAIS)
    if bruto is not None:
        return _para_centavos(bruto, em_reais=True)
    return None


def _campos(item):
    campos = _primeiro(item, _CHAVES_CAMPOS) or []
    if isinstance(campos, dict):
        campos = list(campos.keys())
    nomes = []
    for c in campos if isinstance(campos, list) else [campos]:
        nome = c.get("nome") or c.get("name") or c.get("campo") or c.get("tipo") if isinstance(c, dict) else c
        if nome:
            nomes.append(str(nome))
    return nomes


def ler_catalogo(dados):
    """Converte a resposta do catálogo em [{sku, nome, custo_centavos, campos, fallback}]."""
    lidos, ignorados = [], 0
    for item in _itens(dados):
        if not isinstance(item, dict):
            ignorados += 1
            continue
        sku = _primeiro(item, _CHAVES_SKU)
        custo = _custo(item)
        if not sku or custo is None:
            ignorados += 1
            continue
        fallback = item.get("fallback")
        lidos.append({
            "sku": str(sku)[:80],
            "nome": str(_primeiro(item, _CHAVES_NOME) or sku)[:80],
            "custo_centavos": custo,
            "campos": _campos(item),
            "fallback": fallback.get("status") if isinstance(fallback, dict) else fallback,
        })
    if ignorados:
        chaves = sorted({k for i in _itens(dados) if isinstance(i, dict) for k in i})[:30]
        log.warning("Catálogo: %s item(ns) sem SKU ou preço reconhecível. Chaves vistas: %s", ignorados, chaves)
    return lidos


def aceita_placa(campos):
    """Sem lista de campos, assumimos placa (o formulário que existe hoje)."""
    return not campos or any(_CAMPOS_PLACA.search(c) for c in campos)


_UF = re.compile(r"crlv[-_]?(ac|al|ap|am|ba|ce|df|es|go|ma|mt|ms|mg|pa|pb|pr|pe|pi|rj|rn|rs|ro|rr|sc|sp|se|to)(?:[-_]|$)", re.I)


def classificar(sku):
    """CRLV de um estado vai para o card CRLV-e; o resto para o card Consultas."""
    m = _UF.search(sku or "")
    if m:
        return Servico.Grupo.CRLV, m.group(1).upper()
    if "crlv" in (sku or "").lower():
        return Servico.Grupo.CRLV, ""
    return Servico.Grupo.CONSULTAS, ""


def _codigo_livre(sku):
    base = slugify(sku)[:45] or "servico"
    codigo, n = base, 2
    while Servico.objects.filter(codigo=codigo).exists():
        codigo, n = f"{base}-{n}", n + 1
    return codigo


def sincronizar(cliente=None, criar_novos=True):
    """Atualiza custos, marca SKUs que sumiram e cria os novos como inativos.

    Retorna um resumo com o que mudou, incluindo serviços cujo preço ficou abaixo do custo.
    """
    itens = ler_catalogo((cliente or ClienteFonte()).catalogo())
    if not itens:
        raise ValueError("O catálogo veio vazio ou num formato não reconhecido. Nada foi alterado.")

    agora = timezone.now()
    por_sku = {i["sku"]: i for i in itens}
    resumo = {"atualizados": 0, "criados": [], "fora_do_catalogo": [], "abaixo_do_custo": [], "total_catalogo": len(itens)}

    with transaction.atomic():
        existentes = Servico.objects.select_for_update().filter(fonte=Servico.Fonte.CONSULTA)
        conhecidos = set()
        for s in existentes:
            conhecidos.add(s.sku_fonte)
            item = por_sku.get(s.sku_fonte)
            if item is None:
                if s.no_catalogo:
                    s.no_catalogo = False
                    s.save(update_fields=["no_catalogo"])
                resumo["fora_do_catalogo"].append(s.nome)
                continue
            if s.custo_centavos != item["custo_centavos"]:
                log.info("Catálogo: custo de %s mudou de %s para %s", s.sku_fonte, s.custo_centavos, item["custo_centavos"])
            s.custo_centavos = item["custo_centavos"]
            s.custo_atualizado_em = agora
            s.no_catalogo = True
            s.catalogo_info = {"nome": item["nome"], "campos": item["campos"], "fallback": item["fallback"]}
            s.save(update_fields=["custo_centavos", "custo_atualizado_em", "no_catalogo", "catalogo_info"])
            resumo["atualizados"] += 1
            if (s.ativo and s.preco_centavos < s.custo_centavos) or (
                    s.publico_ativo and s.preco_publico_centavos < s.custo_centavos):
                resumo["abaixo_do_custo"].append(s.nome)

        if criar_novos:
            ordem = (Servico.objects.order_by("-ordem").values_list("ordem", flat=True).first() or 0) + 1
            preco_inicial = lambda c: c + settings.MARGEM_MINIMA_CENTAVOS  # noqa: E731
            for item in itens:
                if item["sku"] in conhecidos:
                    continue
                grupo, uf = classificar(item["sku"])
                Servico.objects.create(
                    codigo=_codigo_livre(item["sku"]), nome=item["nome"], sku_fonte=item["sku"],
                    grupo=grupo, uf=uf, assincrono=grupo == Servico.Grupo.CRLV,
                    fonte=Servico.Fonte.CONSULTA, formulario=Servico.Formulario.PLACA,
                    preco_centavos=preco_inicial(item["custo_centavos"]),
                    preco_publico_centavos=preco_inicial(item["custo_centavos"]),
                    ativo=False, publico_ativo=False, ordem=ordem,
                    custo_centavos=item["custo_centavos"], custo_atualizado_em=agora,
                    catalogo_info={"nome": item["nome"], "campos": item["campos"], "fallback": item["fallback"]},
                )
                ordem += 1
                resumo["criados"].append(item["nome"])

    if resumo["abaixo_do_custo"]:
        log.error("Catálogo: serviços à venda abaixo do custo (bloqueados até ajuste): %s", resumo["abaixo_do_custo"])
    return resumo


def registrar_cobranca(servico_id, valor_cobrado):
    """Se a fonte cobrou mais do que o custo conhecido, o custo sobe na hora (protege as próximas vendas)."""
    if not isinstance(valor_cobrado, int) or valor_cobrado <= 0:
        return
    atualizados = Servico.objects.filter(pk=servico_id, fonte=Servico.Fonte.CONSULTA).exclude(
        custo_centavos__gte=valor_cobrado).update(custo_centavos=valor_cobrado, custo_atualizado_em=timezone.now())
    if atualizados:
        log.warning("Catálogo: serviço %s cobrado a %s centavos, acima do custo salvo. Custo atualizado.", servico_id, valor_cobrado)
