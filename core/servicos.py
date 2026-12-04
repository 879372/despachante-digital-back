"""Regras de negócio: carteira, pedidos e sincronização com a fonte."""

import base64
import binascii
import logging
import re
import unicodedata
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .integracao.cliente import ClienteFonte, ErroFonte, higienizar
from .models import Cobranca, Configuracao, ErroPedido, Movimentacao, Pedido, Servico, Usuario

log = logging.getLogger("core.pedidos")

PLACA_RE = re.compile(r"^[A-Z]{3}[0-9][A-Z0-9][0-9]{2}$")
MAX_TENTATIVAS_ENVIO = 8


class SaldoInsuficiente(Exception):
    pass


def normalizar_placa(placa: str) -> str:
    placa = re.sub(r"[^A-Za-z0-9]", "", placa or "").upper()
    if not PLACA_RE.match(placa):
        raise ValueError("Placa inválida. Use o formato ABC1234 ou ABC1D23.")
    return placa


# --- Carteira ---------------------------------------------------------------

def _movimentar(usuario_bloqueado, tipo, valor, descricao, pedido=None):
    usuario_bloqueado.saldo_centavos += valor
    usuario_bloqueado.save(update_fields=["saldo_centavos"])
    return Movimentacao.objects.create(
        usuario=usuario_bloqueado,
        tipo=tipo,
        valor_centavos=valor,
        saldo_apos_centavos=usuario_bloqueado.saldo_centavos,
        descricao=descricao,
        pedido=pedido,
    )


@transaction.atomic
def ajustar_saldo(usuario_id, valor, descricao, tipo=Movimentacao.Tipo.AJUSTE):
    usuario = Usuario.objects.select_for_update().get(pk=usuario_id)
    if usuario.saldo_centavos + valor < 0:
        raise SaldoInsuficiente("O ajuste deixaria o saldo negativo.")
    return _movimentar(usuario, tipo, valor, descricao)


# --- Indicação ----------------------------------------------------------------

def pagar_bonus_indicacao(indicado_id):
    """Credita o bônus para quem indicou e para o indicado. Executa uma única vez."""
    valor = settings.BONUS_INDICACAO_CENTAVOS
    with transaction.atomic():
        indicado = Usuario.objects.select_for_update().get(pk=indicado_id)
        if indicado.bonus_indicacao_pago or not indicado.indicado_por_id or valor <= 0:
            return False
        padrinho = Usuario.objects.select_for_update().get(pk=indicado.indicado_por_id)
        if not padrinho.is_active:
            return False
        nome = (indicado.first_name or indicado.username).split(" ")[0]
        _movimentar(padrinho, Movimentacao.Tipo.BONUS, valor, f"Bônus: indicação de {nome}")
        indicado.bonus_indicacao_pago = True
        indicado.save(update_fields=["bonus_indicacao_pago"])
        _movimentar(indicado, Movimentacao.Tipo.BONUS, valor, "Bônus de boas-vindas (indicação)")
    return True


# --- Pedidos ----------------------------------------------------------------

MENSAGEM_INDISPONIVEL = "Serviço indisponível no momento."


def garantir_vendavel(servico, preco_centavos):
    """Nunca vende abaixo do custo da fonte, nem SKU que saiu do catálogo."""
    if not servico.vendavel(preco_centavos):
        log.error("Venda bloqueada: %s (preço %s, custo %s, no catálogo=%s)",
                  servico.codigo, preco_centavos, servico.custo_centavos, servico.no_catalogo)
        raise ValueError(MENSAGEM_INDISPONIVEL)


def criar_pedido(usuario, servico, placa, cliente=None, dados=None):
    placa = normalizar_placa(placa)
    garantir_vendavel(servico, servico.preco_centavos)
    with transaction.atomic():
        u = Usuario.objects.select_for_update().get(pk=usuario.pk)
        if u.saldo_centavos < servico.preco_centavos:
            raise SaldoInsuficiente("Saldo insuficiente. Adicione saldo para continuar.")
        pedido = Pedido.objects.create(
            usuario=u,
            servico=servico,
            placa=placa,
            valor_centavos=servico.preco_centavos,
            chave_idempotencia=f"ped-{uuid.uuid4().hex}",
            mensagem="Solicitação recebida.",
            dados_entrada=dados,
        )
        _movimentar(u, Movimentacao.Tipo.DEBITO, -servico.preco_centavos, f"{servico.nome} · {placa}", pedido)

    enviar_pedido(pedido, cliente)
    pedido.refresh_from_db()
    return pedido


MENSAGEM_ERRO_PEDIDO = "Não foi possível concluir a solicitação. Entre em contato com o suporte ou tente novamente mais tarde."


def _registrar_erro_pedido(pedido, erro, etapa):
    # Somente metadados controlados: nunca persistir respostas, URLs, tokens ou formulários.
    http = getattr(erro, "http_original", None) or erro.status_http
    if http and 300 <= http < 400:
        motivo = "API retornou redirecionamento em vez da resposta esperada. Verifique URL e WAF."
    elif http == 402 and pedido.servico.fonte == Servico.Fonte.CONSULTA:
        motivo = "Saldo insuficiente na carteira do fornecedor de consultas. Recarregue a conta pré-paga da integração; o saldo do cliente é separado."
    elif erro.rede:
        motivo = "Falha de conexão ou resposta inválida da integração."
    else:
        motivo = "Integração recusou a operação ou retornou resposta inválida."
    ErroPedido.objects.create(pedido=pedido, etapa=getattr(erro, "etapa", "") or etapa,
                             status_http=http, motivo=motivo)
    log.error("Pedido %s: etapa=%s HTTP=%s %s", pedido.pk, getattr(erro, "etapa", "") or etapa, http, motivo)


def enviar_pedido(pedido, cliente=None):
    """Envia (ou reenvia, com a mesma chave de idempotência) para a fonte."""
    if pedido.servico.fonte == pedido.servico.Fonte.COMUNICADO:
        return _enviar_comunicado(pedido, cliente)
    cliente = cliente or ClienteFonte()
    servico = pedido.servico
    Pedido.objects.filter(pk=pedido.pk).update(tentativas_envio=pedido.tentativas_envio + 1)
    try:
        if servico.assincrono:
            codigo, dados = cliente.solicitar_emissao(servico.sku_fonte, pedido.placa, pedido.chave_idempotencia)
        else:
            codigo, dados = cliente.consultar(servico.sku_fonte, pedido.placa, pedido.chave_idempotencia)
    except ErroFonte as erro:
        _registrar_erro_pedido(pedido, erro, "envio")
        pedido.refresh_from_db()
        if erro.temporario and pedido.tentativas_envio < MAX_TENTATIVAS_ENVIO:
            Pedido.objects.filter(pk=pedido.pk).update(status=Pedido.Status.ERRO, mensagem=MENSAGEM_ERRO_PEDIDO)
            return
        _finalizar_com_falha(pedido.pk, erro.mensagem_publica, cobrado=erro.cobrado)
        return

    aplicar_retorno(pedido.pk, dados, enviado=True)


def _status_fonte(dados):
    status = str(dados.get("status") or "").upper()
    if status in ("PENDENTE", "PROCESSANDO", "SUCESSO", "FALHA"):
        return status
    if status in ("SEM_RESULTADO", "NAO_ENCONTRADO"):
        return "SEM_RESULTADO"
    resultado = dados.get("resultado")
    if isinstance(resultado, dict):
        return "SUCESSO" if resultado.get("encontrado", True) else "SEM_RESULTADO"
    return "PROCESSANDO" if dados.get("consultaId") else ""


def _normalizar_chave(chave):
    texto = unicodedata.normalize("NFKD", str(chave)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", texto)


def extrair_codigo_seguranca(dados):
    """Procura recursivamente um campo de código de segurança."""
    if isinstance(dados, dict):
        for chave, valor in dados.items():
            k = _normalizar_chave(chave)
            if "seguranca" in k and isinstance(valor, (str, int)) and str(valor).strip():
                return str(valor).strip()
        for valor in dados.values():
            achado = extrair_codigo_seguranca(valor)
            if achado:
                return achado
    elif isinstance(dados, list):
        for item in dados:
            achado = extrair_codigo_seguranca(item)
            if achado:
                return achado
    return ""


def aplicar_retorno(pedido_id, dados, enviado=False):
    """Atualiza o pedido a partir de um retorno da fonte (envio, status ou webhook)."""
    dados = dados if isinstance(dados, dict) else {}
    status = _status_fonte(dados)

    with transaction.atomic():
        pedido = Pedido.objects.select_for_update().select_related("servico").get(pk=pedido_id)
        if not pedido.aberto:
            return pedido  # já finalizado: avisos atrasados não sobrescrevem
        pedido.ultima_verificacao = timezone.now()
        if enviado:
            pedido.enviado = True
        if dados.get("consultaId") and not pedido.protocolo_fonte:
            pedido.protocolo_fonte = str(dados["consultaId"])[:80]
        if "cobrado" in dados:
            pedido.cobrado_fonte = bool(dados.get("cobrado"))
        if isinstance(dados.get("valorCobradoCentavos"), int):
            pedido.custo_centavos = dados["valorCobradoCentavos"]
            from .catalogo import registrar_cobranca

            registrar_cobranca(pedido.servico_id, pedido.custo_centavos)

        if status in ("PENDENTE", "PROCESSANDO", ""):
            pedido.status = Pedido.Status.PROCESSANDO if status == "PROCESSANDO" else Pedido.Status.PENDENTE
            if pedido.servico.assincrono:
                pedido.mensagem = "Emissão em andamento junto ao órgão. Prazo estimado: 1 a 3 dias úteis."
            else:
                pedido.mensagem = "Em processamento."
            pedido.save()
            return pedido

        if status == "SUCESSO":
            resultado = dados.get("resultado") or {}
            documento = resultado.pop("documento", None) if isinstance(resultado, dict) else None
            if isinstance(documento, dict) and documento.get("base64"):
                try:
                    conteudo = base64.b64decode(documento["base64"], validate=True)
                    ext = str(documento.get("formato") or "pdf").lower().strip(".")[:5]
                    nome = f"{pedido.servico.codigo}-{pedido.placa}-{pedido.pk.hex[:8]}.{ext}"
                    pedido.documento.save(nome, ContentFile(conteudo), save=False)
                except (binascii.Error, ValueError):
                    log.error("Pedido %s: documento base64 inválido", pedido.pk)
            from .documentos import extrair_pdf, sem_binarios
            if not pedido.documento:
                pdf = extrair_pdf(resultado)
                if pdf:
                    pedido.documento.save(f"{pedido.servico.codigo}-{pedido.placa}-{pedido.pk.hex[:8]}.pdf",
                                          ContentFile(pdf), save=False)
            limpo = higienizar(sem_binarios(resultado))
            pedido.resultado = limpo
            pedido.destaque = extrair_codigo_seguranca(limpo)[:120]
            pedido.status = Pedido.Status.SUCESSO
            pedido.mensagem = "Concluído."
            pedido.save()
            if pedido.origem == Pedido.Origem.PUBLICO:
                transaction.on_commit(lambda: notificar_publico(pedido.pk))
            return pedido

    # FALHA ou SEM_RESULTADO
    mensagem = (
        "Nenhum registro encontrado para esta placa."
        if status == "SEM_RESULTADO"
        else "Não foi possível concluir a emissão."
    )
    return _finalizar_com_falha(pedido_id, mensagem, status=status, cobrado=bool(dados.get("cobrado")))


def _finalizar_com_falha(pedido_id, mensagem, status="FALHA", cobrado=False):
    with transaction.atomic():
        pedido = Pedido.objects.select_for_update().get(pk=pedido_id)
        if not pedido.aberto:
            return pedido
        if pedido.servico.fonte == pedido.servico.Fonte.COMUNICADO:
            from .comunicado import sem_segredos
            pedido.dados_entrada = sem_segredos(pedido.dados_entrada)
        pedido.status = Pedido.Status.SEM_RESULTADO if status == "SEM_RESULTADO" else Pedido.Status.FALHA
        pedido.cobrado_fonte = cobrado
        pedido.mensagem = mensagem
        if pedido.origem == Pedido.Origem.PUBLICO:
            pedido.reembolso_pendente = True
            pedido.mensagem = f"{mensagem} O valor pago será estornado para a sua forma de pagamento."
            pedido.save()
            transaction.on_commit(lambda: notificar_publico(pedido.pk))
            return pedido
        if settings.ESTORNAR_FALHAS and not pedido.estornado:
            u = Usuario.objects.select_for_update().get(pk=pedido.usuario_id)
            _movimentar(u, Movimentacao.Tipo.ESTORNO, pedido.valor_centavos, f"Estorno · {pedido.placa}", pedido)
            pedido.estornado = True
            pedido.mensagem = f"{mensagem} O valor foi devolvido ao seu saldo."
        pedido.save()
        return pedido


def sincronizar_pedido(pedido, cliente=None, forcar=False):
    """Consulta o andamento de um pedido aberto. Retorna o pedido atualizado."""
    if not pedido.aberto:
        return pedido
    if not forcar and pedido.ultima_verificacao and timezone.now() - pedido.ultima_verificacao < timedelta(minutes=1):
        return pedido
    if pedido.status == Pedido.Status.CANCELANDO:
        from .cancelamentos import verificar
        return verificar(pedido, cliente)
    if pedido.servico.fonte == pedido.servico.Fonte.COMUNICADO:
        return _sincronizar_comunicado(pedido)
    cliente = cliente or ClienteFonte()

    if not pedido.protocolo_fonte:
        if not pedido.enviado:
            enviar_pedido(pedido, cliente)
        pedido.refresh_from_db()
        return pedido

    try:
        _, dados = cliente.status(pedido.protocolo_fonte)
    except ErroFonte as erro:
        _registrar_erro_pedido(pedido, erro, "consulta")
        Pedido.objects.filter(pk=pedido.pk).update(ultima_verificacao=timezone.now(), status=Pedido.Status.ERRO, mensagem=MENSAGEM_ERRO_PEDIDO)
        pedido.refresh_from_db()
        return pedido
    return aplicar_retorno(pedido.pk, dados)


def sincronizar_abertos(cliente=None, limite=200):
    cliente = cliente or ClienteFonte()
    total = 0
    for pedido in Pedido.objects.filter(status__in=Pedido.ABERTOS).select_related("servico")[:limite]:
        sincronizar_pedido(pedido, None if pedido.servico.fonte == pedido.servico.Fonte.COMUNICADO else cliente, forcar=True)
        total += 1
    return total


# --- Pagamento online -------------------------------------------------------
#
# Dois meios. Padrão em Gestão → Resumo (Configuracao.recarga_meio); cada serviço pode
# ter o seu em Gestão → Serviços (Servico.meio_pagamento).
# - CHECKOUT: link da InfinitePay (Pix ou cartão), o dinheiro cai na conta do despachante.
# - FONTE: Pix gerado direto na carteira pré-paga da fonte (vira crédito de consulta).
# Recarga de saldo e pagamento de CRLV/código de segurança seguem o meio escolhido.
# O comunicado de venda é atendido por outra API: usa o saldo interno do cliente, mas o que faltar
# é sempre pago pelo checkout (nunca pelo Pix da fonte, que vira crédito só das consultas).

MINIMO_CENTAVOS = {Cobranca.Meio.CHECKOUT: 100, Cobranca.Meio.FONTE: 500}


def exige_checkout(servico):
    """Serviços cuja diferença de saldo é sempre paga pelo checkout, qualquer que seja o meio de recarga."""
    return servico.fonte == Servico.Fonte.COMUNICADO


def meio_pagamento(servico=None):
    """Meio do pagamento: o do serviço (se escolhido na Gestão → Serviços) ou o padrão da Gestão."""
    if servico is not None:
        if exige_checkout(servico):
            return Cobranca.Meio.CHECKOUT
        if servico.meio_pagamento:
            return servico.meio_pagamento
    return Configuracao.atual().recarga_meio


def meio_disponivel(meio):
    from .integracao import infinitepay

    if meio == Cobranca.Meio.FONTE:
        return bool(settings.FONTE_DADOS["CHAVE"])
    return infinitepay.configurado()


def valor_a_pagar(usuario, servico):
    """Quanto falta para pagar o serviço, respeitando o mínimo do meio de pagamento."""
    meio = meio_pagamento(servico)
    falta = servico.preco_centavos - usuario.saldo_centavos
    return 0 if falta <= 0 else max(falta, MINIMO_CENTAVOS[meio])


def iniciar_checkout_pedido(usuario, servico, placa, dados=None):
    placa = normalizar_placa(placa)
    garantir_vendavel(servico, servico.preco_centavos)
    usuario = Usuario.objects.get(pk=usuario.pk)
    valor = valor_a_pagar(usuario, servico)
    if valor == 0:
        raise ValueError("Você já tem saldo suficiente para esta consulta.")
    cobranca = Cobranca.objects.create(usuario=usuario, tipo=Cobranca.Tipo.PEDIDO, valor_centavos=valor,
                                       servico=servico, placa=placa, dados_entrada=dados,
                                       meio=meio_pagamento(servico))
    descricao = f"{servico.nome} - placa {placa}" if valor >= servico.preco_centavos else f"{servico.nome} - placa {placa} (complemento)"
    return _gerar_cobranca(cobranca, descricao)


def iniciar_checkout_recarga(usuario, valor_centavos):
    if valor_centavos < 1000:
        raise ValueError("Valor mínimo de recarga: R$ 10,00.")
    if valor_centavos > 500000:
        raise ValueError("Valor máximo por recarga: R$ 5.000,00.")
    cobranca = Cobranca.objects.create(usuario=usuario, tipo=Cobranca.Tipo.RECARGA, valor_centavos=valor_centavos,
                                       meio=meio_pagamento())
    return _gerar_cobranca(cobranca, "Recarga de saldo")


def _gerar_cobranca(cobranca, descricao):
    if cobranca.meio == Cobranca.Meio.FONTE:
        return _gerar_pix_fonte(cobranca)
    return _gerar_link(cobranca, descricao)


# --- Pix direto na carteira da fonte --------------------------------------------

def _data_iso(valor):
    from django.utils.dateparse import parse_datetime

    try:
        return parse_datetime(str(valor)) if valor else None
    except ValueError:
        return None


def _gerar_pix_fonte(cobranca, cliente=None):
    from .integracao.infinitepay import ErroCheckout

    cliente = cliente or ClienteFonte()
    try:
        dados = cliente.criar_recarga(cobranca.valor_centavos, f"rec-{cobranca.id.hex}")
    except ErroFonte as erro:
        if erro.codigo == "NAO_PRE_PAGO" or erro.status_http in (401, 403):
            log.error("Recarga Pix na fonte indisponível (%s %s). Confira a chave/conta pré-paga.", erro.status_http, erro.codigo)
        Cobranca.objects.filter(pk=cobranca.pk).update(status=Cobranca.Status.CANCELADA, mensagem="Falha ao gerar o Pix.")
        if erro.status_http == 429:
            raise ErroCheckout("Muitos Pix gerados em pouco tempo. Tente de novo em alguns minutos.") from erro
        raise ErroCheckout("Não foi possível gerar o Pix agora. Tente novamente.") from erro
    if not isinstance(dados, dict) or not dados.get("id") or not dados.get("pixCopiaECola"):
        log.error("Recarga Pix: resposta sem id/código: %s", str(dados)[:200])
        Cobranca.objects.filter(pk=cobranca.pk).update(status=Cobranca.Status.CANCELADA, mensagem="Falha ao gerar o Pix.")
        raise ErroCheckout("Não foi possível gerar o Pix agora. Tente novamente.")
    cobranca.id_externo = str(dados["id"])[:64]
    cobranca.pix_copia_cola = str(dados["pixCopiaECola"])
    cobranca.pix_qr_base64 = str(dados.get("pixQrBase64") or "")
    cobranca.expira_em = _data_iso(dados.get("expiraEm"))
    cobranca.capture_method = "pix"
    cobranca.save(update_fields=["id_externo", "pix_copia_cola", "pix_qr_base64", "expira_em", "capture_method"])
    if str(dados.get("status") or "").upper() != "PENDENTE":
        _aplicar_recarga_fonte(cobranca.pk, dados)
    return Cobranca.objects.get(pk=cobranca.pk)


def verificar_recarga_fonte(cobranca_id, cliente=None, forcar=False, levantar_erro=False):
    """Confere a cobrança Pix na fonte (a verdade vem sempre do GET) e processa. Idempotente.
    Sem `forcar`, só consulta cobranças pendentes e no máximo a cada 4 segundos."""
    c = Cobranca.objects.get(pk=cobranca_id)
    if c.meio != Cobranca.Meio.FONTE or not c.id_externo:
        return c
    agora = timezone.now()
    if not forcar:
        if c.status != Cobranca.Status.PENDENTE:
            _emitir_pedido_pago(c.pk)
            return Cobranca.objects.get(pk=c.pk)
        if c.verificado_em and agora - c.verificado_em < timedelta(seconds=4):
            return c
    Cobranca.objects.filter(pk=c.pk).update(verificado_em=agora)
    try:
        dados = (cliente or ClienteFonte()).consultar_recarga(c.id_externo)
    except ErroFonte:
        if levantar_erro:
            raise
        return Cobranca.objects.get(pk=c.pk)
    _aplicar_recarga_fonte(c.pk, dados)
    _emitir_pedido_pago(c.pk)
    return Cobranca.objects.get(pk=c.pk)


def _aplicar_recarga_fonte(cobranca_id, dados):
    situacao = str((dados or {}).get("status") or "").upper()
    if situacao == "APROVADO" and dados.get("creditado") is True:
        valor = int(dados.get("valorCentavos") or 0)
        _registrar_pagamento(cobranca_id, {"amount": valor, "paid_amount": valor, "capture_method": "pix"})
        Cobranca.objects.filter(pk=cobranca_id).update(pix_copia_cola="", pix_qr_base64="")
    elif situacao in ("EXPIRADO", "CANCELADO", "RECUSADO"):
        Cobranca.objects.filter(pk=cobranca_id, status=Cobranca.Status.PENDENTE).update(
            status=Cobranca.Status.CANCELADA, pix_copia_cola="", pix_qr_base64="",
            mensagem="O Pix venceu sem pagamento. Gere um novo." if situacao != "RECUSADO" else "O Pix foi recusado. Gere um novo.",
        )
    elif situacao == "ESTORNADO":
        _estornar_recarga_fonte(cobranca_id)


def _estornar_recarga_fonte(cobranca_id):
    """O pagamento foi devolvido depois de aprovado: o crédito sai do saldo do cliente."""
    with transaction.atomic():
        c = Cobranca.objects.select_for_update().get(pk=cobranca_id)
        if c.status == Cobranca.Status.ESTORNADA:
            return
        if c.status == Cobranca.Status.PAGA and c.usuario_id:
            u = Usuario.objects.select_for_update().get(pk=c.usuario_id)
            _movimentar(u, Movimentacao.Tipo.AJUSTE, -c.valor_centavos, "Pix devolvido pelo banco")
            log.warning("Cobrança %s estornada na fonte; saldo do cliente %s agora %s", c.pk, u.pk, u.saldo_centavos)
        c.status = Cobranca.Status.ESTORNADA
        c.pix_copia_cola = c.pix_qr_base64 = ""
        c.mensagem = "Pagamento devolvido pelo banco."
        c.save(update_fields=["status", "pix_copia_cola", "pix_qr_base64", "mensagem"])


def _gerar_link(cobranca, descricao):
    from .integracao import infinitepay

    try:
        url, slug = infinitepay.criar_link(cobranca, descricao)
    except infinitepay.ErroCheckout:
        cobranca.status = cobranca.Status.CANCELADA
        cobranca.mensagem = "Falha ao gerar o link de pagamento."
        cobranca.save(update_fields=["status", "mensagem"])
        raise
    cobranca.link_url = url
    cobranca.slug = slug or ""
    cobranca.save(update_fields=["link_url", "slug"])
    return cobranca


def confirmar_cobranca(cobranca_id, transaction_nsu="", slug="", levantar_erro=False):
    """Confirma no provedor (nunca confiamos só no aviso) e processa. Idempotente.
    levantar_erro=True: repassa falhas de comunicação (o webhook usa para pedir reenvio)."""
    from .integracao import infinitepay

    cobranca = Cobranca.objects.select_related("usuario", "servico").get(pk=cobranca_id)
    if cobranca.meio == Cobranca.Meio.FONTE:
        try:
            return verificar_recarga_fonte(cobranca.pk, levantar_erro=levantar_erro)
        except ErroFonte as exc:
            raise infinitepay.ErroCheckout("Não foi possível confirmar o pagamento agora.") from exc
    if cobranca.status == Cobranca.Status.PAGA:
        _emitir_pedido_pago(cobranca.pk)
        return Cobranca.objects.get(pk=cobranca.pk)
    transaction_nsu = transaction_nsu or cobranca.transaction_nsu
    slug = slug or cobranca.slug
    if transaction_nsu or slug:
        Cobranca.objects.filter(pk=cobranca.pk).update(
            transaction_nsu=(transaction_nsu or "")[:80], slug=(slug or "")[:80]
        )
    try:
        dados = infinitepay.verificar_pagamento(cobranca, transaction_nsu, slug)
    except infinitepay.ErroCheckout:
        if levantar_erro:
            raise
        return Cobranca.objects.get(pk=cobranca.pk)
    if not dados or not dados.get("paid"):
        return Cobranca.objects.get(pk=cobranca.pk)
    _registrar_pagamento(cobranca.pk, dados)
    _emitir_pedido_pago(cobranca.pk)
    return Cobranca.objects.get(pk=cobranca.pk)


def _registrar_pagamento(cobranca_id, dados):
    from .models import Cobranca

    with transaction.atomic():
        c = Cobranca.objects.select_for_update().get(pk=cobranca_id)
        if c.status == Cobranca.Status.PAGA:
            return False
        valor_cobrado = int(dados.get("amount") or 0)
        credito = min(valor_cobrado, c.valor_centavos) if valor_cobrado else c.valor_centavos
        if valor_cobrado and valor_cobrado != c.valor_centavos:
            log.warning("Cobrança %s: amount %s difere do esperado %s", c.pk, valor_cobrado, c.valor_centavos)
        if c.tipo == Cobranca.Tipo.PUBLICO:
            if valor_cobrado and valor_cobrado < c.valor_centavos:
                c.mensagem = "Valor pago menor que o da consulta. Fale com a gente pelo chat."
                c.status = Cobranca.Status.PAGA
                c.pago_em = timezone.now()
                c.valor_pago_centavos = dados.get("paid_amount") or valor_cobrado
                c.save()
                return True
        else:
            u = Usuario.objects.select_for_update().get(pk=c.usuario_id)
            forma = {"pix": "Pix", "credit_card": "cartão"}.get(dados.get("capture_method"), "online")
            _movimentar(u, Movimentacao.Tipo.PAGAMENTO, credito, f"Pagamento via {forma}")
        c.status = Cobranca.Status.PAGA
        c.pago_em = timezone.now()
        c.capture_method = str(dados.get("capture_method") or "")[:20]
        c.valor_pago_centavos = dados.get("paid_amount") or valor_cobrado or None
        c.mensagem = "Pagamento confirmado."
        c.save()
    if c.usuario_id and settings.BONUS_INDICACAO_GATILHO == "primeira_recarga":
        pagar_bonus_indicacao(c.usuario_id)
    return True


def _emitir_pedido_pago(cobranca_id):
    """Depois de pago, faz a consulta automaticamente (uma única vez)."""
    from .models import Cobranca

    with transaction.atomic():
        # PostgreSQL não permite bloquear o lado opcional de um LEFT OUTER JOIN.
        # Só a cobrança precisa do bloqueio para impedir emissão duplicada.
        c = Cobranca.objects.select_for_update(of=("self",)).select_related("usuario", "servico").get(pk=cobranca_id)
        if c.tipo == Cobranca.Tipo.PUBLICO and c.status == Cobranca.Status.PAGA and not c.pedido_id:
            if "menor" in c.mensagem:
                return c
            pedido = _criar_pedido_publico(c)
            c.pedido = pedido
            c.mensagem = "Pagamento confirmado e consulta solicitada."
            c.dados_entrada = None
            c.save(update_fields=["pedido", "mensagem", "dados_entrada"])
            return c
        if c.tipo != Cobranca.Tipo.PEDIDO or c.status != Cobranca.Status.PAGA or c.pedido_id:
            return c
        if not c.servico.ativo:
            c.mensagem = "Pagamento confirmado. O serviço está indisponível agora; o valor ficou no seu saldo."
            c.save(update_fields=["mensagem"])
            return c
        try:
            pedido = criar_pedido(c.usuario, c.servico, c.placa, dados=c.dados_entrada)
        except (SaldoInsuficiente, ValueError) as exc:
            c.mensagem = f"Pagamento confirmado e creditado no saldo, mas a consulta não foi feita: {exc}"
            c.save(update_fields=["mensagem"])
            return c
        c.pedido = pedido
        c.mensagem = "Pagamento confirmado e consulta solicitada."
        c.dados_entrada = None  # o pedido guarda o formulário a partir daqui
        c.save(update_fields=["pedido", "mensagem", "dados_entrada"])
        return c


def sincronizar_cobrancas(limite=100):
    """Contingência: reconfere cobranças pendentes que já têm slug e transaction_nsu."""
    from .models import Cobranca

    pendentes = Cobranca.objects.filter(status=Cobranca.Status.PENDENTE, meio=Cobranca.Meio.CHECKOUT).exclude(slug="").exclude(transaction_nsu="")
    total = 0
    for c in pendentes[:limite]:
        confirmar_cobranca(c.pk)
        total += 1
    pix = Cobranca.objects.filter(status=Cobranca.Status.PENDENTE, meio=Cobranca.Meio.FONTE).exclude(id_externo="")
    for c in pix[:limite]:
        verificar_recarga_fonte(c.pk, forcar=True)
        total += 1
    return total


# --- Site público (cliente final, sem login) ----------------------------------

def iniciar_checkout_publico(servico, placa, nome, email, telefone, dados=None):
    import secrets

    from .models import Cobranca

    placa = normalizar_placa(placa)
    if not servico.publico_ativo or servico.preco_publico_centavos < 100:
        raise ValueError(MENSAGEM_INDISPONIVEL)
    garantir_vendavel(servico, servico.preco_publico_centavos)
    cobranca = Cobranca.objects.create(
        tipo=Cobranca.Tipo.PUBLICO, valor_centavos=servico.preco_publico_centavos, servico=servico, placa=placa,
        comprador_nome=nome, comprador_email=email, comprador_telefone=telefone,
        token_acesso=secrets.token_urlsafe(32), dados_entrada=dados,
    )
    return _gerar_link(cobranca, f"{servico.nome} - placa {placa}")


def _criar_pedido_publico(cobranca):
    pedido = Pedido.objects.create(
        origem=Pedido.Origem.PUBLICO,
        servico=cobranca.servico,
        placa=cobranca.placa,
        valor_centavos=cobranca.valor_centavos,
        comprador_nome=cobranca.comprador_nome,
        comprador_email=cobranca.comprador_email,
        comprador_telefone=cobranca.comprador_telefone,
        token_acesso=cobranca.token_acesso,
        dados_entrada=cobranca.dados_entrada,
        chave_idempotencia=f"pub-{uuid.uuid4().hex}",
        mensagem="Pagamento confirmado. Consulta em andamento.",
    )
    enviar_pedido(pedido)
    pedido.refresh_from_db()
    if pedido.aberto:  # demorado (ex.: CRLV): avisa que recebeu; o resultado vai em outro e-mail
        transaction.on_commit(lambda: notificar_publico(pedido.pk))
    return pedido


def notificar_publico(pedido_id):
    """E-mail para o comprador do site público com o link de acesso. Nunca derruba o fluxo."""
    from .emails import enviar_aviso_pedido_publico

    try:
        pedido = Pedido.objects.select_related("servico").get(pk=pedido_id)
        if pedido.comprador_email and pedido.token_acesso:
            enviar_aviso_pedido_publico(pedido)
    except Exception:  # noqa: BLE001
        log.exception("Falha ao avisar comprador do pedido %s", pedido_id)


@transaction.atomic
def marcar_reembolsado(pedido_id):
    pedido = Pedido.objects.select_for_update().get(pk=pedido_id)
    if not pedido.reembolso_pendente:
        raise ValueError("Este pedido não tem reembolso pendente.")
    pedido.reembolso_pendente = False
    pedido.reembolsado_em = timezone.now()
    pedido.mensagem = "Não foi possível concluir. O valor foi estornado."
    pedido.save(update_fields=["reembolso_pendente", "reembolsado_em", "mensagem"])
    return pedido


# --- Comunicado de venda (segunda fonte) -----------------------------------------

def _url_notificacao_comunicado(pedido):
    cfg = settings.CARVEN
    if not cfg["WEBHOOK_BASE"] or not cfg["WEBHOOK_TOKEN"]:
        return ""
    return f"{cfg['WEBHOOK_BASE'].rstrip('/')}/api/comunicado/retorno/{cfg['WEBHOOK_TOKEN']}/{pedido.pk}/"


def _marcar_comunicado_bloqueado(pedido):
    motivo = "A integração bloqueou a comunicação por limite do comprador; exige liberação do suporte."
    ErroPedido.objects.get_or_create(pedido=pedido, etapa="liberação", status_http=200, motivo=motivo)
    Pedido.objects.filter(pk=pedido.pk).update(
        status=Pedido.Status.ERRO, ultima_verificacao=timezone.now(),
        mensagem="Comunicação bloqueada por limite do comprador. Entre em contato com o suporte para solicitar a liberação.")


@transaction.atomic
def _enviar_comunicado(pedido, cliente=None):
    """Insere (se ainda não tem protocolo) e transmite. Pode ser chamado de novo com segurança."""
    from .comunicado import montar_payload, sem_segredos
    from .integracao.carven import ClienteComunicado, ErroComunicado

    cli = cliente or ClienteComunicado()
    pedido = Pedido.objects.select_for_update().select_related("servico").get(pk=pedido.pk)
    if not pedido.aberto or pedido.envio_incerto:
        return
    if pedido.enviado:
        return _verificar_comunicado(pedido.pk, cli)
    Pedido.objects.filter(pk=pedido.pk).update(tentativas_envio=pedido.tentativas_envio + 1)
    etapa = "inserção"
    try:
        if not pedido.protocolo_fonte:
            if not pedido.dados_entrada:
                _finalizar_com_falha(pedido.pk, "Dados do comunicado ausentes.")
                return
            payload = montar_payload(pedido.dados_entrada, pedido.placa, _url_notificacao_comunicado(pedido))
            protocolo, bloqueada = cli.inserir(payload)
            Pedido.objects.filter(pk=pedido.pk).update(protocolo_fonte=protocolo[:80])
            if bloqueada:
                _marcar_comunicado_bloqueado(pedido)
                return
            pedido.protocolo_fonte = protocolo
        etapa = "transmissão"
        cli.transmitir(pedido.protocolo_fonte)
    except ErroComunicado as erro:
        _registrar_erro_pedido(pedido, erro, etapa)
        pedido.refresh_from_db()
        if erro.temporario and not pedido.protocolo_fonte and not erro.nao_enviado:
            # A API não documenta chave de idempotência nem consulta por placa.
            # Um timeout/5xx pode ocorrer depois de a inserção ter sido aceita.
            Pedido.objects.filter(pk=pedido.pk).update(
                envio_incerto=True, status=Pedido.Status.ERRO,
                ultima_verificacao=timezone.now(),
                mensagem="Não foi possível confirmar o envio. Entre em contato com o suporte para conferir o registro antes de tentar novamente.")
            return
        if erro.nao_enviado and not pedido.protocolo_fonte:
            _finalizar_com_falha(pedido.pk, MENSAGEM_ERRO_PEDIDO)
            return
        if erro.temporario:
            Pedido.objects.filter(pk=pedido.pk).update(
                status=Pedido.Status.ERRO, ultima_verificacao=timezone.now(), mensagem=MENSAGEM_ERRO_PEDIDO)
            return
        Pedido.objects.filter(pk=pedido.pk).update(dados_entrada=sem_segredos(pedido.dados_entrada))
        _finalizar_com_falha(pedido.pk, MENSAGEM_ERRO_PEDIDO)
        return

    pedido.refresh_from_db()
    Pedido.objects.filter(pk=pedido.pk).update(
        enviado=True, status=Pedido.Status.PROCESSANDO, ultima_verificacao=timezone.now(),
        mensagem="Comunicação enviada ao órgão. Aguardando confirmação.",
        dados_entrada=sem_segredos(pedido.dados_entrada),
    )
    _verificar_comunicado(pedido.pk, cli)


def _sincronizar_comunicado(pedido):
    from .integracao.carven import ClienteComunicado

    cli = ClienteComunicado()
    if pedido.envio_incerto:
        return pedido
    if not pedido.protocolo_fonte or not pedido.enviado:
        # sem protocolo: inserir; com protocolo e sem transmissão: transmitir (ou esperar liberação)
        if pedido.protocolo_fonte:
            return _verificar_comunicado(pedido.pk, cli, transmitir_se_cadastrada=True)
        _enviar_comunicado(pedido, cli)
        pedido.refresh_from_db()
        return pedido
    return _verificar_comunicado(pedido.pk, cli)


def _verificar_comunicado(pedido_id, cli, transmitir_se_cadastrada=False):
    from .integracao import carven

    pedido = Pedido.objects.select_related("servico").get(pk=pedido_id)
    if not pedido.aberto:
        return pedido
    try:
        dados = cli.detalhes(pedido.protocolo_fonte)
    except carven.ErroComunicado as erro:
        _registrar_erro_pedido(pedido, erro, "consulta")
        Pedido.objects.filter(pk=pedido.pk).update(ultima_verificacao=timezone.now(), status=Pedido.Status.ERRO, mensagem=MENSAGEM_ERRO_PEDIDO)
        pedido.refresh_from_db()
        return pedido

    codigo, erro_txt = carven.situacao(dados)
    if codigo in (carven.COMUNICADA, carven.CERTIDAO):
        return _concluir_comunicado(pedido, cli, codigo)
    if codigo in (carven.CANCELADA, carven.ERRO, carven.EXCLUIDA, carven.NAO_DESBLOQUEADA) or (
            codigo == carven.CADASTRADA and erro_txt and pedido.enviado):
        motivo = erro_txt or carven.SITUACOES.get(codigo, "")
        return _finalizar_com_falha(pedido.pk, f"O órgão recusou a comunicação: {motivo[:135]}." if motivo
                                    else "O órgão recusou a comunicação.")
    if codigo == carven.CADASTRADA and transmitir_se_cadastrada and not pedido.enviado:
        _enviar_comunicado(pedido, cli)
        pedido.refresh_from_db()
        return pedido
    if codigo == carven.BLOQUEADA:
        _marcar_comunicado_bloqueado(pedido)
        pedido.refresh_from_db()
        return pedido
    mensagem = "Comunicação enviada ao órgão. Aguardando confirmação."
    Pedido.objects.filter(pk=pedido.pk).update(ultima_verificacao=timezone.now(), status=Pedido.Status.PROCESSANDO,
                                               mensagem=mensagem)
    pedido.refresh_from_db()
    return pedido


def _concluir_comunicado(pedido, cli, codigo):
    from .integracao import carven

    try:
        pdf = cli.comprovante(pedido.protocolo_fonte)
    except carven.ErroComunicado as erro:
        _registrar_erro_pedido(pedido, erro, "comprovante")
        Pedido.objects.filter(pk=pedido.pk).update(
            ultima_verificacao=timezone.now(), status=Pedido.Status.ERRO, mensagem="Venda comunicada, mas não foi possível obter o comprovante. Entre em contato com o suporte ou tente novamente mais tarde.")
        pedido.refresh_from_db()
        return pedido
    with transaction.atomic():
        p = Pedido.objects.select_for_update().select_related("servico").get(pk=pedido.pk)
        if not p.aberto:
            return p
        from .comunicado import sem_segredos
        p.dados_entrada = sem_segredos(p.dados_entrada)
        if pdf:
            p.documento.save(f"{p.servico.codigo}-{p.placa}-{p.pk.hex[:8]}.pdf", ContentFile(pdf), save=False)
        p.resultado = {"protocolo": p.protocolo_fonte, "situacao": carven.SITUACOES.get(codigo, "Comunicada"),
                       "comunicado_em": timezone.localtime().strftime("%d/%m/%Y %H:%M")}
        p.status = Pedido.Status.SUCESSO
        p.mensagem = "Venda comunicada ao órgão de trânsito. Comprovante disponível."
        p.ultima_verificacao = timezone.now()
        p.save()
        if p.origem == Pedido.Origem.PUBLICO:
            transaction.on_commit(lambda: notificar_publico(p.pk))
    return p
