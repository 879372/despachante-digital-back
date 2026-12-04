import json
import logging
import mimetypes

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import generics, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from . import catalogo, conta, servicos
from .integracao.cliente import ClienteFonte, ErroFonte, assinatura_valida, extrair_protocolo
from .models import Cobranca, Movimentacao, Pedido, Servico, Usuario
from .permissoes import EhAdmin
from .serializers import (
    CancelarComunicadoSerializer,
    MovimentacaoSerializer,
    NovoPedidoSerializer,
    PedidoAdminSerializer,
    PedidoSerializer,
    ServicoAdminSerializer,
    ServicoSerializer,
    UsuarioAdminSerializer,
    UsuarioSerializer,
)

log = logging.getLogger("core.views")


def _arquivo(campo, nome_download=None):
    if not campo:
        raise Http404
    tipo = mimetypes.guess_type(campo.name)[0] or "application/octet-stream"
    nome = nome_download or campo.name.rsplit("/", 1)[-1]
    return FileResponse(campo.open("rb"), content_type=tipo, as_attachment=True, filename=nome)


# --- Conta ------------------------------------------------------------------

@api_view(["GET", "PATCH"])
def eu(request):
    if request.method == "PATCH":
        ser = UsuarioSerializer(request.user, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)
    return Response(UsuarioSerializer(request.user).data)


# --- Serviços e pedidos -----------------------------------------------------

class ServicosView(generics.ListAPIView):
    serializer_class = ServicoSerializer
    pagination_class = None

    def get_queryset(self):
        return [s for s in Servico.objects.filter(ativo=True) if s.vendavel(s.preco_centavos)]


class PedidosView(generics.ListAPIView):
    serializer_class = PedidoSerializer

    def get_queryset(self):
        qs = Pedido.objects.filter(usuario=self.request.user).select_related("servico").prefetch_related("cancelamentos__solicitante")
        if s := self.request.query_params.get("status"):
            qs = qs.filter(status=s)
        if p := self.request.query_params.get("placa"):
            qs = qs.filter(placa__icontains=p.upper().replace("-", ""))
        return qs

    def get_throttles(self):
        if self.request.method == "POST":
            self.throttle_scope = "pedidos"
            return [ScopedRateThrottle()]
        return super().get_throttles()

    def post(self, request):
        ser = NovoPedidoSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            pedido = servicos.criar_pedido(request.user, ser.validated_data["servico"], ser.validated_data["placa"], dados=ser.validated_data.get("dados"))
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except servicos.SaldoInsuficiente as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_402_PAYMENT_REQUIRED)
        codigo = status.HTTP_201_CREATED if not pedido.aberto else status.HTTP_202_ACCEPTED
        return Response(PedidoSerializer(pedido, context={"request": request}).data, status=codigo)


def _pedido_do_usuario(request, pk):
    qs = Pedido.objects.select_related("servico")
    if not request.user.is_staff:
        qs = qs.filter(usuario=request.user)
    return get_object_or_404(qs, pk=pk)


@api_view(["GET"])
def pedido_detalhe(request, pk):
    pedido = _pedido_do_usuario(request, pk)
    return Response(PedidoSerializer(pedido, context={"request": request}).data)


@api_view(["POST"])
def pedido_atualizar(request, pk):
    """Verifica o andamento na hora (limitado a 1x por minuto por pedido)."""
    pedido = servicos.sincronizar_pedido(_pedido_do_usuario(request, pk))
    return Response(PedidoSerializer(pedido, context={"request": request}).data)


@api_view(["GET"])
def pedido_documento(request, pk):
    pedido = _pedido_do_usuario(request, pk)
    if not pedido.documento:
        from .documentos import baixar_pdf_resultado
        return baixar_pdf_resultado(pedido)
    if pedido.status in (Pedido.Status.CANCELANDO, Pedido.Status.CANCELADO):
        raise Http404
    ext = pedido.documento.name.rsplit(".", 1)[-1]
    return _arquivo(pedido.documento, f"{pedido.servico.codigo.upper()}-{pedido.placa}.{ext}")


# --- Carteira -------------------------------------------------------------------

class ExtratoView(generics.ListAPIView):
    serializer_class = MovimentacaoSerializer

    def get_queryset(self):
        return Movimentacao.objects.filter(usuario=self.request.user)


# --- Administração ----------------------------------------------------------

@api_view(["GET"])
@permission_classes([EhAdmin])
def admin_resumo(request):
    saldo_fonte = None
    try:
        dados = ClienteFonte().saldo()
        saldo_fonte = {
            "modo": dados.get("modoCobranca"),
            "saldo_centavos": dados.get("saldoDisponivelCentavos"),
        }
    except ErroFonte as exc:
        saldo_fonte = {"erro": exc.mensagem_publica}

    pedidos = Pedido.objects.aggregate(
        abertos=Count("id", filter=Q(status__in=Pedido.ABERTOS)),
        concluidos=Count("id", filter=Q(status=Pedido.Status.SUCESSO)),
        receita=Sum("valor_centavos", filter=Q(status=Pedido.Status.SUCESSO)),
        custo=Sum("custo_centavos", filter=Q(status=Pedido.Status.SUCESSO)),
    )
    return Response({
        "saldo_fonte": saldo_fonte,
        "pedidos": pedidos,
        "pagamentos": Cobranca.objects.filter(status=Cobranca.Status.PAGA).aggregate(
            total=Count("id"), recebido=Sum("valor_centavos"),
            hoje=Sum("valor_centavos", filter=Q(pago_em__date=timezone.localdate())),
        ),
        "pagamentos_pendentes": Cobranca.objects.filter(status=Cobranca.Status.PENDENTE).count(),
        "reembolsos_pendentes": Pedido.objects.filter(reembolso_pendente=True).count(),
        "pedidos_site": Pedido.objects.filter(origem=Pedido.Origem.PUBLICO, status=Pedido.Status.SUCESSO).count(),
        "saldo_clientes_centavos": Usuario.objects.aggregate(s=Sum("saldo_centavos"))["s"] or 0,
    })


class AdminUsuariosView(generics.ListCreateAPIView):
    serializer_class = UsuarioAdminSerializer
    permission_classes = [EhAdmin]

    def create(self, request, *args, **kwargs):
        """Cria o acesso só com o e-mail: senha temporária mostrada uma vez e enviada por e-mail."""
        ser = conta.NovoUsuarioSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        usuario, senha, enviado = conta.criar_acesso(ser.validated_data, request.user)
        return Response({**UsuarioAdminSerializer(usuario).data, "senha_temporaria": senha, "email_enviado": enviado},
                        status=status.HTTP_201_CREATED)

    def get_queryset(self):
        qs = Usuario.objects.order_by("username")
        if b := self.request.query_params.get("busca"):
            qs = qs.filter(Q(username__icontains=b) | Q(first_name__icontains=b) | Q(documento__icontains=b))
        return qs


@api_view(["POST"])
@permission_classes([EhAdmin])
def admin_nova_senha(request, pk):
    usuario = get_object_or_404(Usuario, pk=pk)
    if usuario.is_staff and usuario.pk != request.user.pk and not request.user.is_superuser:
        return Response({"detail": "Só um superusuário gera senha para outro gestor."}, status=status.HTTP_403_FORBIDDEN)
    senha, enviado = conta.nova_senha_temporaria(usuario, request.user)
    return Response({"senha_temporaria": senha, "email_enviado": enviado})


class AdminUsuarioDetalheView(generics.RetrieveUpdateAPIView):
    serializer_class = UsuarioAdminSerializer
    permission_classes = [EhAdmin]
    queryset = Usuario.objects.all()


@api_view(["POST"])
@permission_classes([EhAdmin])
def admin_ajuste_saldo(request, pk):
    try:
        valor = int(request.data.get("valor_centavos"))
    except (TypeError, ValueError):
        return Response({"detail": "Informe valor_centavos."}, status=400)
    descricao = (request.data.get("descricao") or "Ajuste manual").strip()[:255]
    try:
        servicos.ajustar_saldo(pk, valor, f"{descricao} (por {request.user.username})")
    except servicos.SaldoInsuficiente as exc:
        return Response({"detail": str(exc)}, status=400)
    except Usuario.DoesNotExist as exc:
        raise Http404 from exc
    return Response(UsuarioAdminSerializer(Usuario.objects.get(pk=pk)).data)


class AdminServicosView(generics.ListAPIView):
    serializer_class = ServicoAdminSerializer
    permission_classes = [EhAdmin]
    pagination_class = None
    queryset = Servico.objects.all()


class AdminServicoDetalheView(generics.RetrieveUpdateAPIView):
    serializer_class = ServicoAdminSerializer
    permission_classes = [EhAdmin]
    queryset = Servico.objects.all()

    def perform_update(self, serializer):
        s = serializer.save()
        # Ao colocar uma consulta à venda, já traz o exemplo de retorno para o card.
        if s.controla_custo and (s.ativo or s.publico_ativo) and not s.exemplo:
            catalogo.carregar_exemplo(s, catalogo.ClienteFonte(timeout=8))


@api_view(["POST"])
@permission_classes([EhAdmin])
def admin_sincronizar_catalogo(request):
    try:
        resumo = catalogo.sincronizar()
    except ErroFonte as exc:
        return Response({"detail": exc.mensagem_publica}, status=status.HTTP_502_BAD_GATEWAY)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({**resumo, "servicos": ServicoAdminSerializer(Servico.objects.all(), many=True).data})


@api_view(["POST"])
@permission_classes([EhAdmin])
def admin_aplicar_margem(request):
    alterados = catalogo.aplicar_margem()
    return Response({"alterados": alterados, "servicos": ServicoAdminSerializer(Servico.objects.all(), many=True).data})


class AdminPedidosView(generics.ListAPIView):
    serializer_class = PedidoAdminSerializer
    permission_classes = [EhAdmin]

    def get_queryset(self):
        qs = Pedido.objects.select_related("servico", "usuario").prefetch_related("erros", "cancelamentos__solicitante")
        if s := self.request.query_params.get("status"):
            qs = qs.filter(status=s)
        if o := self.request.query_params.get("origem"):
            qs = qs.filter(origem=o)
        if self.request.query_params.get("reembolso") == "1":
            qs = qs.filter(reembolso_pendente=True)
        if p := self.request.query_params.get("placa"):
            qs = qs.filter(placa__icontains=p.upper().replace("-", ""))
        return qs


# --- Retorno (webhook) da fonte -------------------------------------------
# URL: /api/retorno/<WEBHOOK_TOKEN_ROTA>/ — cadastre-a no painel do fornecedor.

@csrf_exempt
@require_POST
def retorno_fonte(request, token):
    if token != settings.WEBHOOK_TOKEN_ROTA:
        raise Http404
    corpo = request.body
    ok = assinatura_valida(
        corpo,
        request.headers.get("x-buscars-timestamp", ""),
        request.headers.get("x-buscars-signature", ""),
        settings.FONTE_DADOS["SEGREDO_WEBHOOK"],
    )
    if not ok:
        log.warning("Retorno com assinatura inválida recusado")
        return HttpResponse(status=401)
    try:
        payload = json.loads(corpo or b"{}")
    except ValueError:
        return HttpResponse(status=400)

    evento = str(payload.get("evento") or request.headers.get("x-buscars-event", ""))
    if evento.startswith("recarga."):
        return _retorno_recarga(payload)

    protocolo = extrair_protocolo(payload)
    pedido = Pedido.objects.filter(protocolo_fonte=protocolo).select_related("servico").first() if protocolo else None
    if pedido:
        # O aviso só "cutuca": a verdade vem do GET de status.
        servicos.sincronizar_pedido(pedido, forcar=True)
    else:
        log.info("Retorno para protocolo desconhecido: %s", protocolo)
    return HttpResponse(status=204)


def _retorno_recarga(payload):
    """Aviso de Pix pago/estornado. Só cutuca: o status vem do GET com a nossa chave."""
    recarga_id = str(payload.get("recargaId") or "")[:64]
    c = Cobranca.objects.filter(id_externo=recarga_id, meio=Cobranca.Meio.FONTE).first() if recarga_id else None
    if not c:
        log.info("Aviso de recarga não criada por nós (ex.: painel): %s", recarga_id[:12])
        return HttpResponse(status=204)
    try:
        servicos.verificar_recarga_fonte(c.pk, forcar=True, levantar_erro=True)
    except ErroFonte:
        return HttpResponse(status=503)  # a fonte reenvia o aviso
    return HttpResponse(status=204)


@api_view(["POST"])
@permission_classes([EhAdmin])
def admin_pedido_reembolsado(request, pk):
    try:
        pedido = servicos.marcar_reembolsado(pk)
    except Pedido.DoesNotExist as exc:
        raise Http404 from exc
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)
    return Response(PedidoAdminSerializer(pedido).data)


@api_view(["GET"])
def pedido_motivos_cancelamento(request, pk):
    from . import cancelamentos
    from .integracao.carven import ErroComunicado
    p = _pedido_do_usuario(request, pk)
    try:
        return Response({"motivos": cancelamentos.motivos(p)})
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)
    except ErroComunicado as exc:
        cancelamentos._erro(p, exc)
        return Response({"detail": "Não foi possível consultar os motivos de cancelamento. Tente novamente mais tarde."}, status=503)


@api_view(["POST"])
def pedido_cancelar(request, pk):
    from . import cancelamentos
    from .integracao.carven import ErroComunicado
    from .models import CancelamentoComunicado
    p = _pedido_do_usuario(request, pk)
    ser = CancelarComunicadoSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    try:
        p, c = cancelamentos.solicitar(p.pk, request.user, ser.validated_data["motivo_id"])
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)
    except ErroComunicado as exc:
        cancelamentos._erro(p, exc)
        return Response({"detail": "Não foi possível validar o cancelamento. Tente novamente mais tarde."}, status=503)
    dados = PedidoSerializer(p, context={"request": request}).data
    if c.status == CancelamentoComunicado.Status.RECUSADO:
        return Response({"detail": c.mensagem, "pedido": dados}, status=502)
    return Response(dados, status=202 if c.status == CancelamentoComunicado.Status.PENDENTE else 200)
