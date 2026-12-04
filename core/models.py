import re
import secrets
import unicodedata
import uuid

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


class Usuario(AbstractUser):
    """Cliente do despachante (ou operador). Tem carteira própria em centavos."""

    telefone = models.CharField(max_length=20, blank=True)
    documento = models.CharField("CPF/CNPJ", max_length=18, blank=True)
    saldo_centavos = models.BigIntegerField(default=0)

    # Programa de indicação
    codigo_indicacao = models.CharField(max_length=16, unique=True, null=True, blank=True)
    indicado_por = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="indicados"
    )
    bonus_indicacao_pago = models.BooleanField(default=False)
    # Conta criada pela Gestão com senha temporária: no primeiro login troca a senha e completa o cadastro.
    primeiro_acesso = models.BooleanField(default=False)

    class Meta:
        verbose_name = "usuário"
        constraints = [
            models.UniqueConstraint(
                fields=["documento"], condition=~models.Q(documento=""), name="documento_unico"
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.codigo_indicacao:
            self.codigo_indicacao = gerar_codigo_indicacao(self.first_name or self.username)
        super().save(*args, **kwargs)


def caminho_privado(pasta):
    """Nome aleatório no armazenamento (S3 ou disco): não expõe o nome original nem é adivinhável."""

    def _caminho(instancia, nome_original):
        from django.utils import timezone

        ext = (nome_original.rsplit(".", 1)[-1].lower() if "." in nome_original else "bin")[:5]
        agora = timezone.now()
        return f"{pasta}/{agora:%Y/%m}/{uuid.uuid4().hex}.{ext}"

    _caminho.__name__ = f"caminho_{pasta}"
    _caminho.__qualname__ = f"caminho_{pasta}"
    return _caminho


def caminho_documentos(instancia, nome):
    return caminho_privado("documentos")(instancia, nome)


def caminho_comprovantes(instancia, nome):  # usado pela migração 0007 (histórico)
    return caminho_privado("comprovantes")(instancia, nome)


def caminho_chat(instancia, nome):
    return caminho_privado("chat")(instancia, nome)


def gerar_codigo_indicacao(base=""):
    texto = unicodedata.normalize("NFKD", base or "").encode("ascii", "ignore").decode().upper()
    prefixo = re.sub(r"[^A-Z]", "", texto.split("@")[0].split(" ")[0])[:6] or "INDICA"
    for _ in range(20):
        codigo = f"{prefixo}{secrets.randbelow(9000) + 1000}"
        if not Usuario.objects.filter(codigo_indicacao=codigo).exists():
            return codigo
    return f"{prefixo}{secrets.token_hex(3).upper()}"


class Servico(models.Model):
    codigo = models.SlugField(unique=True, help_text="Código interno usado pelo frontend")
    nome = models.CharField(max_length=80)
    descricao = models.CharField(max_length=255, blank=True)
    preco_centavos = models.PositiveIntegerField(help_text="Preço de venda ao cliente")
    class Fonte(models.TextChoices):
        CONSULTA = "CONSULTA", "Consultas veiculares"
        COMUNICADO = "COMUNICADO", "Comunicação de venda"

    class Formulario(models.TextChoices):
        PLACA = "PLACA", "Só a placa"
        COMUNICADO_VENDA = "COMUNICADO_VENDA", "Comunicado de venda"

    # Dados internos: qual fonte atende e o produto nela. Nunca são serializados.
    fonte = models.CharField(max_length=12, choices=Fonte.choices, default=Fonte.CONSULTA)
    sku_fonte = models.CharField(max_length=80)
    formulario = models.CharField(max_length=20, choices=Formulario.choices, default=Formulario.PLACA)
    assincrono = models.BooleanField(default=False, help_text="Emissão demorada (ex.: CRLV-e)")
    ativo = models.BooleanField(default=True, help_text="Disponível no painel dos despachantes")
    # Site público (cliente final, sem login)
    preco_publico_centavos = models.PositiveIntegerField(default=0, help_text="Preço no site público")
    publico_ativo = models.BooleanField(default=False, help_text="Disponível no site público")
    ordem = models.PositiveSmallIntegerField(default=0)
    # Por onde o cliente paga a diferença de saldo neste serviço. Vazio = segue o padrão da Gestão.
    meio_pagamento = models.CharField(
        max_length=10, blank=True, default="",
        choices=[("CHECKOUT", "Pix InfinitePay (sua conta)"), ("FONTE", "Pix Buscars (créditos de consulta)")],
        help_text="Vazio = usa o meio padrão definido na Gestão",
    )

    # Como aparece na tela de escolha: card próprio, dentro do card "CRLV-e" (por UF) ou do card "Consultas".
    class Grupo(models.TextChoices):
        PROPRIO = "", "Card próprio"
        CRLV = "CRLV", "CRLV-e (por estado)"
        CONSULTAS = "CONSULTAS", "Consultas"

    grupo = models.CharField(max_length=10, choices=Grupo.choices, default="", blank=True)
    uf = models.CharField(max_length=2, blank=True, default="", help_text="Estado, para o CRLV-e")

    # Custo na fonte (preço do SKU para a nossa chave), vindo do catálogo. Nunca vai para o cliente.
    custo_centavos = models.PositiveIntegerField(null=True, blank=True, help_text="Custo por consulta na fonte")
    custo_atualizado_em = models.DateTimeField(null=True, blank=True)
    no_catalogo = models.BooleanField(default=True, help_text="O SKU ainda existe no catálogo da fonte")
    catalogo_info = models.JSONField(default=dict, blank=True, help_text="Dados do SKU no catálogo (campos, fallback)")
    # Exemplo mascarado do que a consulta devolve: [{"campo": "Marca", "valor": "FIAT"}, ...]
    exemplo = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["ordem", "nome"]
        verbose_name = "serviço"

    def __str__(self):
        return self.nome

    @property
    def controla_custo(self):
        return self.fonte == self.Fonte.CONSULTA

    @property
    def preco_minimo_centavos(self):
        """Menor preço de venda aceito: custo + margem mínima. None = custo ainda desconhecido."""
        from django.conf import settings

        if not self.controla_custo or self.custo_centavos is None:
            return None
        return self.custo_centavos + Configuracao.margem_para(self.custo_centavos)

    def vendavel(self, preco_centavos):
        """Pode ser vendido por este preço sem prejuízo?"""
        if not self.controla_custo:
            return True
        if not self.no_catalogo:
            return False
        from .catalogo import aceita_placa

        if not aceita_placa(self.catalogo_info or {}):
            return False
        return self.custo_centavos is None or preco_centavos >= self.custo_centavos


class Pedido(models.Model):
    class Status(models.TextChoices):
        PENDENTE = "PENDENTE", "Pendente"
        PROCESSANDO = "PROCESSANDO", "Em processamento"
        SUCESSO = "SUCESSO", "Concluído"
        SEM_RESULTADO = "SEM_RESULTADO", "Sem resultado"
        FALHA = "FALHA", "Falhou"
        ERRO = "ERRO", "Erro — requer atenção"
        CANCELANDO = "CANCELANDO", "Cancelamento em verificação"
        CANCELADO = "CANCELADO", "Cancelado"

    ABERTOS = (Status.PENDENTE, Status.PROCESSANDO, Status.ERRO, Status.CANCELANDO)

    class Origem(models.TextChoices):
        PAINEL = "PAINEL", "Painel"
        PUBLICO = "PUBLICO", "Site público"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="pedidos")
    origem = models.CharField(max_length=8, choices=Origem.choices, default=Origem.PAINEL, db_index=True)
    # Comprador do site público (sem conta). O token dá acesso ao resultado.
    comprador_nome = models.CharField(max_length=150, blank=True)
    comprador_email = models.EmailField(blank=True, db_index=True)
    comprador_telefone = models.CharField(max_length=20, blank=True)
    token_acesso = models.CharField(max_length=64, unique=True, null=True, blank=True)
    reembolso_pendente = models.BooleanField(default=False)
    reembolsado_em = models.DateTimeField(null=True, blank=True)
    servico = models.ForeignKey(Servico, on_delete=models.PROTECT)
    placa = models.CharField(max_length=7, db_index=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDENTE, db_index=True)
    valor_centavos = models.PositiveIntegerField()
    mensagem = models.CharField(max_length=255, blank=True)

    # Resultado já higienizado (sem referência à fonte)
    resultado = models.JSONField(null=True, blank=True)
    destaque = models.CharField(max_length=120, blank=True, help_text="Ex.: código de segurança")
    # Formulário do serviço (ex.: comunicado de venda). O código de segurança do CRV é apagado após o envio.
    dados_entrada = models.JSONField(null=True, blank=True)
    documento = models.FileField(upload_to=caminho_documentos, blank=True, max_length=200)

    # Controle interno da integração (nunca serializado)
    chave_idempotencia = models.CharField(max_length=64, unique=True)
    protocolo_fonte = models.CharField(max_length=80, blank=True, db_index=True)
    enviado = models.BooleanField(default=False, help_text="A fonte aceitou a solicitação")
    envio_incerto = models.BooleanField(default=False, help_text="Envio sem resposta conclusiva; requer conferência antes de nova inserção")
    tentativas_envio = models.PositiveSmallIntegerField(default=0)
    custo_centavos = models.IntegerField(null=True, blank=True)
    cobrado_fonte = models.BooleanField(null=True)
    estornado = models.BooleanField(default=False)
    ultima_verificacao = models.DateTimeField(null=True, blank=True)

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-criado_em"]

    def __str__(self):
        return f"{self.servico} · {self.placa} · {self.status}"

    @property
    def aberto(self):
        return self.status in self.ABERTOS


class CancelamentoComunicado(models.Model):
    class Status(models.TextChoices):
        PENDENTE = "PENDENTE", "Aguardando confirmação"
        CONFIRMADO = "CONFIRMADO", "Cancelamento confirmado"
        RECUSADO = "RECUSADO", "Não foi possível cancelar"

    pedido = models.ForeignKey(Pedido, on_delete=models.PROTECT, related_name="cancelamentos")
    solicitante = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    motivo_id = models.CharField(max_length=100)
    motivo_nome = models.CharField(max_length=255)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDENTE)
    mensagem = models.CharField(max_length=255, blank=True)
    status_anterior = models.CharField(max_length=15)
    mensagem_anterior = models.CharField(max_length=255, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    confirmado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-criado_em", "-pk"]
        verbose_name = "cancelamento de comunicado"
        verbose_name_plural = "cancelamentos de comunicados"


class ErroPedido(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name="erros")
    criado_em = models.DateTimeField(auto_now_add=True)
    etapa = models.CharField(max_length=30)
    status_http = models.PositiveSmallIntegerField(null=True, blank=True)
    motivo = models.CharField(max_length=255)

    class Meta:
        ordering = ["-criado_em", "-pk"]
        verbose_name = "erro de pedido"
        verbose_name_plural = "erros de pedidos"


class Movimentacao(models.Model):
    class Tipo(models.TextChoices):
        RECARGA = "RECARGA", "Recarga"
        DEBITO = "DEBITO", "Pedido"
        ESTORNO = "ESTORNO", "Estorno"
        AJUSTE = "AJUSTE", "Ajuste manual"
        BONUS = "BONUS", "Bônus de indicação"
        PAGAMENTO = "PAGAMENTO", "Pagamento online"

    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="movimentacoes")
    tipo = models.CharField(max_length=10, choices=Tipo.choices)
    valor_centavos = models.BigIntegerField(help_text="Positivo = entrada, negativo = saída")
    saldo_apos_centavos = models.BigIntegerField()
    descricao = models.CharField(max_length=255)
    pedido = models.ForeignKey(Pedido, null=True, blank=True, on_delete=models.SET_NULL)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-criado_em", "-id"]
        verbose_name = "movimentação"
        verbose_name_plural = "movimentações"


class Conversa(models.Model):
    class Status(models.TextChoices):
        ABERTA = "ABERTA", "Aberta"
        RESOLVIDA = "RESOLVIDA", "Resolvida"

    cliente = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="conversas")
    # Visitante do site público (sem conta)
    visitante_nome = models.CharField(max_length=120, blank=True)
    visitante_contato = models.CharField(max_length=150, blank=True)
    visitante_token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    assunto = models.CharField(max_length=120)
    pedido = models.ForeignKey(Pedido, null=True, blank=True, on_delete=models.SET_NULL, related_name="conversas")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ABERTA, db_index=True)
    ultima_mensagem_em = models.DateTimeField(auto_now_add=True, db_index=True)
    lido_cliente_em = models.DateTimeField(null=True, blank=True)
    lido_equipe_em = models.DateTimeField(null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-ultima_mensagem_em"]

    def __str__(self):
        return f"#{self.pk} {self.assunto}"


class Mensagem(models.Model):
    conversa = models.ForeignKey(Conversa, on_delete=models.CASCADE, related_name="mensagens")
    autor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    da_equipe = models.BooleanField(default=False)
    texto = models.TextField(max_length=2000, blank=True)
    anexo = models.FileField(upload_to=caminho_chat, blank=True, max_length=200)
    anexo_nome = models.CharField(max_length=120, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["criado_em", "id"]


class Cobranca(models.Model):
    """Pagamento online (checkout). O id vira o order_nsu no provedor de pagamento."""

    class Tipo(models.TextChoices):
        RECARGA = "RECARGA", "Recarga de saldo"
        PEDIDO = "PEDIDO", "Pagamento de consulta"
        PUBLICO = "PUBLICO", "Consulta no site público"

    class Status(models.TextChoices):
        PENDENTE = "PENDENTE", "Aguardando pagamento"
        PAGA = "PAGA", "Paga"
        CANCELADA = "CANCELADA", "Cancelada"
        ESTORNADA = "ESTORNADA", "Estornada"

    class Meio(models.TextChoices):
        CHECKOUT = "CHECKOUT", "Checkout (InfinitePay)"
        FONTE = "FONTE", "Pix direto nos créditos de consulta"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="cobrancas")
    tipo = models.CharField(max_length=10, choices=Tipo.choices)
    # Comprador do site público
    comprador_nome = models.CharField(max_length=150, blank=True)
    comprador_email = models.EmailField(blank=True)
    comprador_telefone = models.CharField(max_length=20, blank=True)
    token_acesso = models.CharField(max_length=64, blank=True, help_text="Vira o token do pedido público")
    dados_entrada = models.JSONField(null=True, blank=True, help_text="Formulário do serviço, usado ao criar o pedido")
    valor_centavos = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDENTE, db_index=True)
    # Para pagamento de consulta: o que emitir depois de pago
    servico = models.ForeignKey(Servico, null=True, blank=True, on_delete=models.PROTECT)
    placa = models.CharField(max_length=7, blank=True)
    pedido = models.ForeignKey(Pedido, null=True, blank=True, on_delete=models.SET_NULL, related_name="cobrancas")
    mensagem = models.CharField(max_length=255, blank=True)
    meio = models.CharField(max_length=10, choices=Meio.choices, default=Meio.CHECKOUT)
    # Pix direto na carteira da fonte (meio FONTE). Nunca expor o id externo.
    id_externo = models.CharField(max_length=64, blank=True, db_index=True)
    pix_copia_cola = models.TextField(blank=True)
    pix_qr_base64 = models.TextField(blank=True)
    expira_em = models.DateTimeField(null=True, blank=True)
    verificado_em = models.DateTimeField(null=True, blank=True)
    # Dados do checkout
    link_url = models.URLField(max_length=500, blank=True)
    slug = models.CharField(max_length=80, blank=True, db_index=True)
    transaction_nsu = models.CharField(max_length=80, blank=True)
    capture_method = models.CharField(max_length=20, blank=True)
    valor_pago_centavos = models.PositiveIntegerField(null=True, blank=True)
    recibo_url = models.URLField(max_length=500, blank=True)
    pago_em = models.DateTimeField(null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-criado_em"]
        verbose_name = "cobrança"

    @property
    def order_nsu(self):
        return self.id.hex


class Configuracao(models.Model):
    """Ajustes do sistema alteráveis pela Gestão (linha única, pk=1)."""

    recarga_meio = models.CharField(
        max_length=10, choices=Cobranca.Meio.choices, default=Cobranca.Meio.CHECKOUT,
        help_text="Por onde entram as recargas de saldo e os pagamentos de CRLV/código de segurança",
    )
    # Lucro mínimo por consulta sobre o custo da fonte: vale o maior entre o fixo e o percentual.
    margem_fixa_centavos = models.PositiveIntegerField(null=True, blank=True,
                                                       help_text="Vazio = MARGEM_MINIMA_CENTAVOS do ambiente")
    margem_percentual = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "configuração"
        verbose_name_plural = "configuração"

    @classmethod
    def atual(cls):
        obj = cls.objects.filter(pk=1).first()
        if obj is None:
            obj, _ = cls.objects.get_or_create(pk=1, defaults={"recarga_meio": settings.RECARGA_MEIO_INICIAL})
        return obj

    _cache_margem = None  # (fixa, percentual); limpo a cada requisição e ao salvar

    @property
    def margem_fixa_efetiva(self):
        return settings.MARGEM_MINIMA_CENTAVOS if self.margem_fixa_centavos is None else self.margem_fixa_centavos

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        Configuracao._cache_margem = None

    @classmethod
    def margem_para(cls, custo_centavos):
        """Lucro mínimo exigido para um custo. Lido 1x por requisição (listas com centenas de serviços)."""
        import math

        if cls._cache_margem is None:
            cfg = cls.atual()
            cls._cache_margem = (cfg.margem_fixa_efetiva, float(cfg.margem_percentual))
        fixa, percentual = cls._cache_margem
        return max(fixa, math.ceil(custo_centavos * percentual / 100))


def _limpar_cache_margem(**kwargs):
    Configuracao._cache_margem = None


from django.core.signals import request_started  # noqa: E402
from django.test.signals import setting_changed  # noqa: E402

request_started.connect(_limpar_cache_margem, dispatch_uid="limpar_cache_margem")
setting_changed.connect(_limpar_cache_margem, dispatch_uid="limpar_cache_margem_settings")
