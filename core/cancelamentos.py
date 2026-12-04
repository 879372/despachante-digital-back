"""Cancelamento confirmado pela fonte, sem nova inserção ou estorno automático."""
from django.db import transaction
from django.utils import timezone

from .integracao.carven import ClienteComunicado, ErroComunicado, CANCELADA, situacao
from .models import CancelamentoComunicado, Pedido, Servico


PENDENTE = "Cancelamento solicitado. Aguardando confirmação."
INCERTO = "Não foi possível confirmar o cancelamento. Entre em contato com o suporte antes de tentar novamente."
RECUSADO = "Não foi possível cancelar a comunicação. Entre em contato com o suporte ou tente novamente mais tarde."


def pode_cancelar(pedido):
    return (pedido.servico.fonte == Servico.Fonte.COMUNICADO and bool(pedido.protocolo_fonte)
            and pedido.enviado and not pedido.envio_incerto
            and pedido.status in (Pedido.Status.SUCESSO, Pedido.Status.PROCESSANDO, Pedido.Status.ERRO))


def motivos(pedido, cliente=None):
    if not pode_cancelar(pedido):
        raise ValueError("Este pedido não está disponível para cancelamento.")
    return (cliente or ClienteComunicado()).motivos_cancelamento(pedido.protocolo_fonte)


def _erro(pedido, erro):
    from .servicos import _registrar_erro_pedido
    _registrar_erro_pedido(pedido, erro, "cancelamento")


def solicitar(pedido_id, solicitante, motivo_id, cliente=None):
    cli = cliente or ClienteComunicado()
    with transaction.atomic():
        pedido = Pedido.objects.select_for_update(of=("self",)).select_related("servico").get(pk=pedido_id)
        if not solicitante.is_staff and pedido.usuario_id != solicitante.pk:
            raise PermissionError("Pedido de outro cliente.")
        # Repetições da confirmação nunca reenviam o POST à fonte.
        anterior = pedido.cancelamentos.exclude(status=CancelamentoComunicado.Status.RECUSADO).first()
        if anterior:
            return pedido, anterior
        disponiveis = motivos(pedido, cli)
        escolhido = next((m for m in disponiveis if m["id"] == motivo_id), None)
        if not escolhido:
            raise ValueError("Selecione um motivo disponível para este comunicado.")
        cancelamento = CancelamentoComunicado.objects.create(
            pedido=pedido, solicitante=solicitante, motivo_id=motivo_id, motivo_nome=escolhido["nome"],
            status_anterior=pedido.status, mensagem_anterior=pedido.mensagem, mensagem=PENDENTE)
        pedido.status = Pedido.Status.CANCELANDO
        pedido.mensagem = PENDENTE
        pedido.save(update_fields=["status", "mensagem", "atualizado_em"])
        try:
            cli.cancelar(pedido.protocolo_fonte, motivo_id)
        except ErroComunicado as erro:
            _erro(pedido, erro)
            if erro.temporario and not erro.nao_enviado:
                cancelamento.mensagem = INCERTO
                pedido.mensagem = INCERTO
            else:
                cancelamento.status = CancelamentoComunicado.Status.RECUSADO
                cancelamento.mensagem = RECUSADO
                pedido.status = cancelamento.status_anterior
                pedido.mensagem = cancelamento.mensagem_anterior
            cancelamento.save(update_fields=["status", "mensagem"])
            pedido.save(update_fields=["status", "mensagem", "atualizado_em"])
            return pedido, cancelamento
    # Um 200/API017 significa apenas enviado; o GET confirma o cancelamento.
    verificar(pedido, cli)
    pedido.refresh_from_db()
    cancelamento.refresh_from_db()
    return pedido, cancelamento


def verificar(pedido, cliente=None):
    cli = cliente or ClienteComunicado()
    cancelamento = pedido.cancelamentos.filter(status=CancelamentoComunicado.Status.PENDENTE).first()
    if not cancelamento:
        return pedido
    try:
        dados = cli.detalhes(pedido.protocolo_fonte)
    except ErroComunicado as erro:
        _erro(pedido, erro)
        Pedido.objects.filter(pk=pedido.pk).update(ultima_verificacao=timezone.now())
        return pedido
    with transaction.atomic():
        p = Pedido.objects.select_for_update().get(pk=pedido.pk)
        c = CancelamentoComunicado.objects.select_for_update().get(pk=cancelamento.pk)
        if c.status != CancelamentoComunicado.Status.PENDENTE:
            return p
        p.ultima_verificacao = timezone.now()
        if situacao(dados)[0] == CANCELADA:
            c.status = CancelamentoComunicado.Status.CONFIRMADO
            c.confirmado_em = timezone.now()
            c.mensagem = "Comunicação de venda cancelada."
            c.save(update_fields=["status", "confirmado_em", "mensagem"])
            p.status = Pedido.Status.CANCELADO
            p.mensagem = c.mensagem
        p.save(update_fields=["status", "mensagem", "ultima_verificacao", "atualizado_em"])
    return p
