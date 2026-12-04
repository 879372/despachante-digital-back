"""Acesso criado pela Gestão, primeiro acesso, indicação e recuperação de senha."""

import logging
import secrets

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken

from . import servicos
from .emails import enviar_acesso_criado, enviar_redefinicao_senha
from .integracao import infinitepay
from .models import Movimentacao, Usuario
from .validacoes import documento_valido, so_digitos, telefone_valido

log = logging.getLogger("core.conta")


class ThrottlePublico(SimpleRateThrottle):
    """Limita rotas públicas (cadastro, senha) por IP."""

    scope = "publico"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _buscar_padrinho(codigo):
    codigo = (codigo or "").strip().upper()
    if not codigo:
        return None
    return Usuario.objects.filter(codigo_indicacao__iexact=codigo, is_active=True).first()


def gerar_senha_temporaria(tamanho=12):
    """Senha aleatória legível (sem 0/O, 1/l/I), com letras e números."""
    letras = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ"
    numeros = "23456789"
    while True:
        senha = "".join(secrets.choice(letras + numeros) for _ in range(tamanho))
        if any(c in numeros for c in senha) and any(c in letras for c in senha):
            return senha


class NovoUsuarioSerializer(serializers.Serializer):
    """Gestão cria o acesso só com o e-mail; o resto o cliente preenche no primeiro acesso."""

    email = serializers.EmailField(max_length=254)
    nome = serializers.CharField(max_length=150, required=False, allow_blank=True)
    codigo_indicacao = serializers.CharField(max_length=16, required=False, allow_blank=True)

    def validate_email(self, v):
        v = v.strip().lower()
        if Usuario.objects.filter(email__iexact=v).exists() or Usuario.objects.filter(username__iexact=v).exists():
            raise serializers.ValidationError("Este e-mail já está cadastrado.")
        return v

    def validate_nome(self, v):
        return " ".join((v or "").split())

    def validate_codigo_indicacao(self, v):
        if not (v or "").strip():
            return None
        padrinho = _buscar_padrinho(v)
        if not padrinho:
            raise serializers.ValidationError("Código de indicação não encontrado.")
        return padrinho


def _enviar_acesso(usuario, senha):
    try:
        enviar_acesso_criado(usuario, senha)
        return True
    except Exception:  # noqa: BLE001 - a senha também aparece para o gestor
        log.exception("Falha ao enviar o acesso do usuário %s por e-mail", usuario.pk)
        return False


def criar_acesso(dados, criado_por):
    """Cria a conta com senha temporária. Retorna (usuario, senha, email_enviado)."""
    senha = gerar_senha_temporaria()
    with transaction.atomic():
        usuario = Usuario(username=dados["email"], email=dados["email"], first_name=dados.get("nome") or "",
                          indicado_por=dados.get("codigo_indicacao"), primeiro_acesso=True)
        usuario.set_password(senha)
        usuario.save()
    log.info("Acesso %s criado pela Gestão (usuário %s)", usuario.pk, criado_por.pk)
    if usuario.indicado_por_id and settings.BONUS_INDICACAO_GATILHO == "cadastro":
        servicos.pagar_bonus_indicacao(usuario.pk)
    return usuario, senha, _enviar_acesso(usuario, senha)


def nova_senha_temporaria(usuario, criado_por):
    """Gera outra senha temporária e volta a pedir a troca no próximo login."""
    senha = gerar_senha_temporaria()
    usuario.set_password(senha)
    usuario.primeiro_acesso = True
    usuario.save(update_fields=["password", "primeiro_acesso"])
    log.info("Nova senha temporária para o usuário %s (por %s)", usuario.pk, criado_por.pk)
    return senha, _enviar_acesso(usuario, senha)


class PrimeiroAcessoSerializer(serializers.Serializer):
    nome = serializers.CharField(max_length=150, min_length=3)
    documento = serializers.CharField(max_length=18)
    telefone = serializers.CharField(max_length=20)
    password = serializers.CharField(write_only=True, min_length=8, max_length=128)
    aceite = serializers.BooleanField()

    def validate_nome(self, v):
        v = " ".join(v.split())
        if len(v.split(" ")) < 2:
            raise serializers.ValidationError("Informe nome e sobrenome (ou a razão social).")
        return v

    def validate_documento(self, v):
        d = so_digitos(v)
        if not documento_valido(d):
            raise serializers.ValidationError("CPF ou CNPJ inválido.")
        if Usuario.objects.filter(documento=d).exclude(pk=self.context["usuario"].pk).exists():
            raise serializers.ValidationError("Este CPF/CNPJ já possui cadastro.")
        return d

    def validate_telefone(self, v):
        if not telefone_valido(v):
            raise serializers.ValidationError("Telefone inválido. Use DDD + número, ex.: (84) 99999-1234.")
        return so_digitos(v)

    def validate_aceite(self, v):
        if not v:
            raise serializers.ValidationError("É preciso aceitar os termos de uso.")
        return v

    def validate(self, dados):
        usuario = self.context["usuario"]
        if usuario.check_password(dados["password"]):
            raise serializers.ValidationError({"password": ["Crie uma senha diferente da temporária."]})
        try:
            validate_password(dados["password"], usuario)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc
        return dados


@api_view(["POST"])
def primeiro_acesso(request):
    """Troca a senha temporária e completa o cadastro. Libera o resto do sistema."""
    usuario = request.user
    if not usuario.primeiro_acesso:
        return Response({"detail": "Seu cadastro já está completo."}, status=status.HTTP_400_BAD_REQUEST)
    ser = PrimeiroAcessoSerializer(data=request.data, context={"usuario": usuario})
    ser.is_valid(raise_exception=True)
    d = ser.validated_data
    try:
        with transaction.atomic():
            usuario.first_name = d["nome"]
            usuario.documento = d["documento"]
            usuario.telefone = d["telefone"]
            usuario.set_password(d["password"])
            usuario.primeiro_acesso = False
            usuario.save()
    except IntegrityError:
        return Response({"documento": ["Este CPF/CNPJ já possui cadastro."]}, status=status.HTTP_400_BAD_REQUEST)
    # A troca de senha invalida tokens antigos só no próximo login; devolvemos tokens novos.
    return Response(_tokens(usuario))


def _tokens(usuario):
    refresh = RefreshToken.for_user(usuario)
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


@api_view(["GET"])
@permission_classes([AllowAny])
def config_publica(request):
    meio = servicos.meio_pagamento()
    return Response({
        "bonus_indicacao_centavos": settings.BONUS_INDICACAO_CENTAVOS,
        "bonus_gatilho": settings.BONUS_INDICACAO_GATILHO,
        "suporte_email": settings.SUPORTE_EMAIL,
        # Comunicado de venda: sempre pelo checkout.
        "checkout_ativo": infinitepay.configurado(),
        # Recarga de saldo e pagamento de CRLV/código de segurança.
        "recarga_meio": meio,
        "recarga_ativa": servicos.meio_disponivel(meio),
        "recarga_minimo_centavos": servicos.MINIMO_CENTAVOS[meio],
    })


@api_view(["GET"])
def minhas_indicacoes(request):
    u = request.user
    indicados = u.indicados.order_by("-date_joined")
    recebido = (
        Movimentacao.objects.filter(usuario=u, tipo=Movimentacao.Tipo.BONUS, descricao__startswith="Bônus: indicação")
        .values_list("valor_centavos", flat=True)
    )
    return Response({
        "codigo": u.codigo_indicacao,
        "bonus_centavos": settings.BONUS_INDICACAO_CENTAVOS,
        "gatilho": settings.BONUS_INDICACAO_GATILHO,
        "total_indicados": indicados.count(),
        "total_recebido_centavos": sum(recebido),
        "indicados": [
            {
                "nome": (i.first_name or "Cliente").split(" ")[0],
                "desde": i.date_joined,
                "bonus_pago": i.bonus_indicacao_pago,
            }
            for i in indicados[:50]
        ],
    })


# --- Recuperação de senha -------------------------------------------------

MENSAGEM_ESQUECI = "Se este e-mail estiver cadastrado, você receberá um link para criar uma nova senha em instantes."


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ThrottlePublico])
def esqueci_senha(request):
    email = str(request.data.get("email", "")).strip().lower()
    usuario = Usuario.objects.filter(email__iexact=email, is_active=True).first() if email else None
    if usuario and usuario.has_usable_password():
        uid = urlsafe_base64_encode(force_bytes(usuario.pk))
        token = default_token_generator.make_token(usuario)
        link = f"{settings.FRONTEND_URL}/redefinir-senha?uid={uid}&token={token}"
        try:
            enviar_redefinicao_senha(usuario, link)
        except Exception:  # noqa: BLE001 - não revelar ao público
            log.exception("Falha ao enviar e-mail de redefinição para usuário %s", usuario.pk)
    # Resposta sempre igual: não revela se o e-mail existe.
    return Response({"detail": MENSAGEM_ESQUECI, "suporte_email": settings.SUPORTE_EMAIL})


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ThrottlePublico])
def redefinir_senha(request):
    invalido = Response(
        {"detail": "Link inválido ou expirado. Peça um novo em \"Esqueceu a senha?\"."},
        status=status.HTTP_400_BAD_REQUEST,
    )
    try:
        pk = force_str(urlsafe_base64_decode(str(request.data.get("uid", ""))))
        usuario = Usuario.objects.get(pk=pk, is_active=True)
    except (ValueError, TypeError, OverflowError, Usuario.DoesNotExist):
        return invalido
    if not default_token_generator.check_token(usuario, str(request.data.get("token", ""))):
        return invalido
    senha = str(request.data.get("password", ""))
    try:
        validate_password(senha, usuario)
    except DjangoValidationError as exc:
        return Response({"password": list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
    usuario.set_password(senha)
    usuario.save(update_fields=["password"])
    return Response({"detail": "Senha alterada com sucesso. Você já pode entrar."})
