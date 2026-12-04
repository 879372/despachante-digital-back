"""Sincroniza o custo de cada serviço com o catálogo da fonte (GET /v1/catalogo).

O catálogo traz o preço de cada SKU para a nossa chave. Guardamos esse custo no
`Servico` para que o Admin nunca consiga vender abaixo dele. SKUs novos entram
inativos, para revisão de nome e preço antes de liberar.
"""

import logging
import re
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify

from .integracao.cliente import ClienteFonte, ErroFonte, higienizar
from .models import Configuracao, Servico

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
        extras = item.get("camposExtras") or item.get("campos_extras") or []
        lidos.append({
            "sku": str(sku)[:80],
            "nome": str(_primeiro(item, _CHAVES_NOME) or sku)[:80],
            "custo_centavos": custo,
            "campos": _campos(item),
            # Dado principal que a consulta recebe (PLACA, CPF, CHASSI...) e campos extras obrigatórios.
            "chave": str(item.get("chaveTipo") or item.get("chave") or "").strip().upper(),
            "extras": [str(e) for e in extras] if isinstance(extras, list) else [],
            "familia": str(item.get("familia") or ""),
            "fallback": fallback.get("status") if isinstance(fallback, dict) else fallback,
        })
    if ignorados:
        chaves = sorted({k for i in _itens(dados) if isinstance(i, dict) for k in i})[:30]
        log.warning("Catálogo: %s item(ns) sem SKU ou preço reconhecível. Chaves vistas: %s", ignorados, chaves)
    return lidos


def aceita_placa(info):
    """A consulta roda só com a placa? (é o único formulário de consulta que existe hoje)

    Aceita o dicionário salvo em `catalogo_info` ou só a lista de campos.
    """
    if isinstance(info, dict):
        if info.get("chave") and info["chave"] != "PLACA":
            return False
        if info.get("extras"):
            return False
        campos = info.get("campos")
    else:
        campos = info
    return not campos or any(_CAMPOS_PLACA.search(c) for c in campos)


def _info(item):
    return {k: item[k] for k in ("nome", "campos", "chave", "extras", "familia", "fallback")}


# Descrição padrão (o Admin pode editar). A primeira palavra-chave que casar com o nome vence.
DESCRICOES = [
    (r"d[ée]bito", "IPVA, licenciamento e multas em aberto no Detran."),
    (r"renainf|infra", "Multas e infrações registradas no Renainf."),
    (r"renajud", "Restrições judiciais (bloqueios de transferência, circulação ou penhora)."),
    (r"gravame", "Financiamento ou alienação fiduciária ativa no veículo."),
    (r"leil[ãa]o", "Se o veículo já passou por leilão, com data, lote e condição."),
    (r"roubo|furto", "Registros de roubo e furto, ativos ou já baixados."),
    (r"sinistro|perda total|acidente", "Indícios de sinistro, perda total ou acidentes registrados."),
    (r"risco|farol|proced[êe]ncia|check", "Análise de risco: leilão, sinistro, roubo e restrições num só lugar."),
    (r"hist[óo]rico de propriet|hist[óo]rico.*placa", "Quantos donos o veículo já teve e por quanto tempo."),
    (r"propriet", "Dados do proprietário atual registrado no Detran."),
    (r"hist[óo]rico fipe", "Evolução do valor FIPE do modelo ao longo do tempo."),
    (r"fipe|precific", "Valor de mercado pela tabela FIPE para o modelo exato."),
    (r"\bkm\b|quilometr", "Histórico de quilometragem registrada em vistorias e serviços."),
    (r"recall", "Recalls do fabricante pendentes para o chassi."),
    (r"renavam", "Número do RENAVAM e dados básicos a partir da placa."),
    (r"comunicado", "Se existe comunicado de venda registrado e para quem."),
    (r"cronotac", "Validade da aferição do cronotacógrafo (Inmetro)."),
    (r"dpvat", "Situação do DPVAT/SPVAT do veículo."),
    (r"estadual", "Cadastro do veículo na base do Detran do estado: situação, restrições e licenciamento."),
    (r"nacional|agregados|ficha|simples|perfil|total|completa", "Ficha do veículo: marca, modelo, ano, cor, chassi, motor, combustível e município."),
]


def nome_amigavel(nome):
    """Tira jargão do catálogo ("Leilão Input Placa" -> "Leilão", "Fipe" -> "FIPE")."""
    texto = re.sub(r"\(?\s*input\s+placa\s*\)?", "", nome or "", flags=re.I)
    texto = re.sub(r"\bfipe\b", "FIPE", texto, flags=re.I)
    texto = re.sub(r"\s{2,}", " ", texto).strip(" -·")
    return (texto or nome or "")[:80]


def descricao_padrao(nome):
    for padrao, texto in DESCRICOES:
        if re.search(padrao, nome or "", re.I):
            return texto
    return ""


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
    cliente_usado = cliente or ClienteFonte()
    itens = ler_catalogo(cliente_usado.catalogo())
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
            nome_antigo = (s.catalogo_info or {}).get("nome")
            s.catalogo_info = _info(item)
            campos = ["custo_centavos", "custo_atualizado_em", "no_catalogo", "catalogo_info"]
            if s.grupo == Servico.Grupo.CONSULTAS and s.nome in (nome_antigo, item["nome"]) and s.nome != nome_amigavel(item["nome"]):
                s.nome = nome_amigavel(item["nome"])  # só se o Admin ainda não renomeou
                campos.append("nome")
            if not s.descricao and s.grupo == Servico.Grupo.CONSULTAS:
                s.descricao = descricao_padrao(item["nome"])
                campos.append("descricao")
            s.save(update_fields=campos)
            resumo["atualizados"] += 1
            if (s.ativo and s.preco_centavos < s.custo_centavos) or (
                    s.publico_ativo and s.preco_publico_centavos < s.custo_centavos):
                resumo["abaixo_do_custo"].append(s.nome)

        if criar_novos:
            ordem = (Servico.objects.order_by("-ordem").values_list("ordem", flat=True).first() or 0) + 1
            preco_inicial = lambda c: c + Configuracao.margem_para(c)  # noqa: E731
            for item in itens:
                if item["sku"] in conhecidos:
                    continue
                grupo, uf = classificar(item["sku"])
                Servico.objects.create(
                    codigo=_codigo_livre(item["sku"]), sku_fonte=item["sku"],
                    nome=nome_amigavel(item["nome"]) if grupo == Servico.Grupo.CONSULTAS else item["nome"],
                    grupo=grupo, uf=uf, assincrono=grupo == Servico.Grupo.CRLV,
                    fonte=Servico.Fonte.CONSULTA, formulario=Servico.Formulario.PLACA,
                    preco_centavos=preco_inicial(item["custo_centavos"]),
                    preco_publico_centavos=preco_inicial(item["custo_centavos"]),
                    ativo=False, publico_ativo=False, ordem=ordem,
                    custo_centavos=item["custo_centavos"], custo_atualizado_em=agora,
                    catalogo_info=_info(item),
                    descricao=descricao_padrao(item["nome"]) if grupo == Servico.Grupo.CONSULTAS else "",
                )
                ordem += 1
                resumo["criados"].append(item["nome"])

    if hasattr(cliente_usado, "exemplo"):
        resumo["exemplos"] = carregar_exemplos_faltando(cliente_usado)
    if resumo["abaixo_do_custo"]:
        log.error("Catálogo: serviços à venda abaixo do custo (bloqueados até ajuste): %s", resumo["abaixo_do_custo"])
    return resumo


def aplicar_margem():
    """Sobe para custo + margem atual os preços (painel e site) que ficaram abaixo dela.

    Só aumenta: preço acima do mínimo fica como está. Devolve os nomes alterados.
    """
    Configuracao._cache_margem = None
    alterados = []
    with transaction.atomic():
        for s in Servico.objects.select_for_update().filter(fonte=Servico.Fonte.CONSULTA, custo_centavos__isnull=False):
            minimo = s.preco_minimo_centavos
            campos = [c for c in ("preco_centavos", "preco_publico_centavos") if getattr(s, c) < minimo]
            if campos:
                for c in campos:
                    setattr(s, c, minimo)
                s.save(update_fields=campos)
                alterados.append(s.nome)
    if alterados:
        log.info("Margem aplicada: %d serviço(s) reajustado(s)", len(alterados))
    return alterados


def registrar_cobranca(servico_id, valor_cobrado):
    """Se a fonte cobrou mais do que o custo conhecido, o custo sobe na hora (protege as próximas vendas)."""
    if not isinstance(valor_cobrado, int) or valor_cobrado <= 0:
        return
    atualizados = Servico.objects.filter(pk=servico_id, fonte=Servico.Fonte.CONSULTA).exclude(
        custo_centavos__gte=valor_cobrado).update(custo_centavos=valor_cobrado, custo_atualizado_em=timezone.now())
    if atualizados:
        log.warning("Catálogo: serviço %s cobrado a %s centavos, acima do custo salvo. Custo atualizado.", servico_id, valor_cobrado)


# --- Exemplo de retorno ---------------------------------------------------------

_IGNORAR_EXEMPLO = re.compile(r"^(familia|encontrado|consultaId|valorCobrado|cobrado|origemCache|base64|pdf|documento)$", re.I)
MAX_CAMPOS_EXEMPLO = 16


_ACENTOS = {
    "fabricacao": "fabricação", "municipio": "município", "restricoes": "restrições", "restricao": "restrição",
    "situacao": "situação", "proprietario": "proprietário", "proprietarios": "proprietários", "combustivel": "combustível",
    "numero": "número", "informacoes": "informações", "ultima": "última", "ultimo": "último", "observacoes": "observações",
    "especie": "espécie", "potencia": "potência", "procedencia": "procedência", "alienacao": "alienação",
    "exercicio": "exercício", "debitos": "débitos", "debito": "débito", "infracoes": "infrações", "infracao": "infração",
    "codigo": "código", "veiculo": "veículo", "orgao": "órgão", "descricao": "descrição", "endereco": "endereço",
    "tracao": "tração", "importacao": "importação", "transferencia": "transferência", "emissao": "emissão",
    "leilao": "leilão", "condicao": "condição", "comunicacao": "comunicação", "quilometragem": "quilometragem",
    "referencia": "referência", "preco": "preço", "historico": "histórico", "ocorrencia": "ocorrência",
    "ocorrencias": "ocorrências", "licenciamento": "licenciamento", "renavam": "RENAVAM", "uf": "UF", "cpf": "CPF",
    "cnpj": "CNPJ", "fipe": "FIPE", "ipva": "IPVA", "crv": "CRV", "crlv": "CRLV", "km": "km",
}


def _rotulo(chave):
    texto = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(chave)).replace("_", " ").strip().lower()
    texto = " ".join(_ACENTOS.get(p, p) for p in texto.split())
    return texto[:1].upper() + texto[1:]


def _valor(v):
    if isinstance(v, bool):
        return "Sim" if v else "Não"
    if isinstance(v, list):
        if not v:
            return "—"
        if all(not isinstance(x, (dict, list)) for x in v):
            return ", ".join(str(x) for x in v[:4])
        return f"{len(v)} registro(s)"
    if v in (None, ""):
        return "—"
    return str(v)[:60]


def _achar_dados(resp):
    """O exemplo vem no mesmo envelope da consulta: data.resultado.dados (ou variações)."""
    atual = resp
    for _ in range(4):
        if not isinstance(atual, dict):
            return None
        for chave in ("dados", "resultado", "data", "exemplo", "resposta"):
            if isinstance(atual.get(chave), (dict, list)):
                atual = atual[chave]
                break
        else:
            return atual
    return atual if isinstance(atual, dict) else None


def extrair_exemplo(resp):
    """Transforma o exemplo em até 16 linhas campo/valor, sem pistas da fonte."""
    if isinstance(resp, list) and resp and isinstance(resp[0], dict):
        resp = resp[0]
    dados = _achar_dados(higienizar(resp))
    if isinstance(dados, list):
        dados = dados[0] if dados and isinstance(dados[0], dict) else None
    if not isinstance(dados, dict):
        return []
    linhas = []
    for chave, valor in dados.items():
        if _IGNORAR_EXEMPLO.search(str(chave)):
            continue
        if isinstance(valor, dict):
            for sub, v in list(valor.items())[:6]:
                if not isinstance(v, (dict, list)) and not _IGNORAR_EXEMPLO.search(str(sub)):
                    linhas.append({"campo": f"{_rotulo(chave)} · {_rotulo(sub)}", "valor": _valor(v)})
        else:
            linhas.append({"campo": _rotulo(chave), "valor": _valor(valor)})
        if len(linhas) >= MAX_CAMPOS_EXEMPLO:
            break
    return linhas[:MAX_CAMPOS_EXEMPLO]


def carregar_exemplo(servico, cliente=None):
    """Busca e salva o exemplo do serviço. Falhas não bloqueiam nada: o card só fica sem exemplo."""
    try:
        linhas = extrair_exemplo((cliente or ClienteFonte()).exemplo(servico.sku_fonte))
    except ErroFonte as exc:
        log.info("Catálogo: sem exemplo para %s (%s)", servico.sku_fonte, exc.status_http)
        return False
    if linhas:
        Servico.objects.filter(pk=servico.pk).update(exemplo=linhas)
        servico.exemplo = linhas
    return bool(linhas)


def carregar_exemplos_faltando(cliente=None, limite=15):
    """Exemplos das consultas à venda que ainda não têm um. Para após 3 falhas seguidas."""
    if cliente is None or isinstance(cliente, ClienteFonte):
        cliente = ClienteFonte(timeout=8)
    qs = Servico.objects.filter(fonte=Servico.Fonte.CONSULTA, exemplo=[]).filter(
        models.Q(ativo=True) | models.Q(publico_ativo=True))
    carregados = falhas = 0
    for s in qs[:limite]:
        if carregar_exemplo(s, cliente):
            carregados, falhas = carregados + 1, 0
        else:
            falhas += 1
            if falhas >= 3:
                break
    return carregados
