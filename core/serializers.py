from rest_framework import serializers

from .models import Movimentacao, Pedido, Servico, Usuario


class UsuarioSerializer(serializers.ModelSerializer):
    class Meta:
        model = Usuario
        fields = ["id", "username", "first_name", "last_name", "email", "telefone", "documento",
                  "saldo_centavos", "is_staff", "codigo_indicacao", "primeiro_acesso"]
        read_only_fields = ["saldo_centavos", "is_staff", "codigo_indicacao", "documento", "username", "primeiro_acesso"]


class UsuarioAdminSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, min_length=6)

    class Meta:
        model = Usuario
        fields = ["id", "username", "first_name", "email", "telefone", "documento", "saldo_centavos",
                  "is_staff", "is_active", "password", "date_joined", "codigo_indicacao", "indicado_por_nome",
                  "primeiro_acesso"]
        read_only_fields = ["saldo_centavos", "date_joined", "codigo_indicacao", "primeiro_acesso"]

    indicado_por_nome = serializers.CharField(source="indicado_por.first_name", read_only=True, default=None)

    def validate_documento(self, v):
        from .validacoes import documento_valido, so_digitos
        d = so_digitos(v)
        if not d:
            return ""
        if not documento_valido(d):
            raise serializers.ValidationError("CPF ou CNPJ inválido.")
        if Usuario.objects.filter(documento=d).exclude(pk=getattr(self.instance, "pk", None)).exists():
            raise serializers.ValidationError("Este CPF/CNPJ já possui cadastro.")
        return d

    def validate_telefone(self, v):
        from .validacoes import so_digitos, telefone_valido
        if v and not telefone_valido(v):
            raise serializers.ValidationError("Telefone inválido.")
        return so_digitos(v)

    def validate_email(self, v):
        v = (v or "").strip().lower()
        if v and Usuario.objects.filter(email__iexact=v).exclude(pk=getattr(self.instance, "pk", None)).exists():
            raise serializers.ValidationError("E-mail já cadastrado.")
        return v

    def create(self, dados):
        senha = dados.pop("password", None)
        usuario = Usuario(**dados)
        if senha:
            usuario.set_password(senha)
        else:
            usuario.set_unusable_password()
        usuario.save()
        return usuario

    def update(self, usuario, dados):
        senha = dados.pop("password", None)
        for campo, valor in dados.items():
            setattr(usuario, campo, valor)
        if senha:
            usuario.set_password(senha)
        usuario.save()
        return usuario


class ServicoSerializer(serializers.ModelSerializer):
    """Público: sem nenhum dado interno da integração."""

    pagamento = serializers.SerializerMethodField()

    class Meta:
        model = Servico
        fields = ["id", "codigo", "nome", "descricao", "preco_centavos", "assincrono", "formulario", "pagamento",
                  "grupo", "uf", "exemplo"]

    def get_pagamento(self, s):
        from . import servicos

        meio = servicos.meio_pagamento(s)
        return {"meio": meio, "ativo": servicos.meio_disponivel(meio), "minimo_centavos": servicos.MINIMO_CENTAVOS[meio]}


class ServicoAdminSerializer(serializers.ModelSerializer):
    # Comunicado de venda é atendido por outra API: só aceita o checkout.
    aceita_pix_buscars = serializers.SerializerMethodField()

    class Meta:
        model = Servico
        fields = ["id", "codigo", "nome", "descricao", "preco_centavos", "assincrono", "ativo", "ordem",
                  "preco_publico_centavos", "publico_ativo", "meio_pagamento", "aceita_pix_buscars",
                  "custo_centavos", "preco_minimo_centavos", "custo_atualizado_em", "no_catalogo",
                  "controla_custo", "aceita_placa", "grupo", "uf", "exemplo"]
        read_only_fields = ["codigo", "assincrono", "custo_centavos", "custo_atualizado_em", "no_catalogo", "exemplo"]

    preco_minimo_centavos = serializers.IntegerField(read_only=True, allow_null=True)
    controla_custo = serializers.BooleanField(read_only=True)
    aceita_placa = serializers.SerializerMethodField()

    def get_aceita_placa(self, s):
        from .catalogo import aceita_placa

        return aceita_placa(s.catalogo_info or {})

    def validate_uf(self, uf):
        return (uf or "").upper()[:2]

    def get_aceita_pix_buscars(self, s):
        return s.fonte != Servico.Fonte.COMUNICADO

    def validate_meio_pagamento(self, meio):
        if meio and self.instance is not None and not self.get_aceita_pix_buscars(self.instance):
            raise serializers.ValidationError("Este serviço é sempre pago pelo Pix InfinitePay.")
        return meio

    def validate(self, d):
        ativo = d.get("publico_ativo", getattr(self.instance, "publico_ativo", False))
        preco = d.get("preco_publico_centavos", getattr(self.instance, "preco_publico_centavos", 0))
        if ativo and preco < 100:
            raise serializers.ValidationError({"preco_publico_centavos": "Para ativar no site público, o preço mínimo é R$ 1,00."})

        s = self.instance
        if s is None or not s.controla_custo:
            return d
        ativo_painel = d.get("ativo", s.ativo)
        if (ativo_painel or ativo) and not s.no_catalogo:
            raise serializers.ValidationError({"ativo": "Este serviço saiu do catálogo da fonte e não pode ser ativado."})
        if (ativo_painel or ativo) and not self.get_aceita_placa(s):
            raise serializers.ValidationError({"ativo": "Esta consulta pede outro dado além da placa. O formulário dela ainda não existe."})
        minimo = s.preco_minimo_centavos
        if minimo is None:
            return d
        erros = {}
        brl = lambda c: f"R$ {c / 100:.2f}".replace(".", ",")  # noqa: E731
        texto = f"Abaixo do mínimo: custo {brl(s.custo_centavos)} + margem = {brl(minimo)}."
        if ativo_painel and d.get("preco_centavos", s.preco_centavos) < minimo:
            erros["preco_centavos"] = texto
        if ativo and preco < minimo:
            erros["preco_publico_centavos"] = texto
        if erros:
            raise serializers.ValidationError(erros)
        return d


class PedidoSerializer(serializers.ModelSerializer):
    servico = serializers.CharField(source="servico.nome", read_only=True)
    servico_codigo = serializers.CharField(source="servico.codigo", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    resultado = serializers.SerializerMethodField()
    tem_documento = serializers.SerializerMethodField()
    codigo_seguranca = serializers.CharField(source="destaque", read_only=True)
    pode_cancelar = serializers.SerializerMethodField()
    cancelamento = serializers.SerializerMethodField()

    class Meta:
        model = Pedido
        fields = ["id", "servico", "servico_codigo", "placa", "status", "status_display", "valor_centavos",
                  "mensagem", "codigo_seguranca", "resultado", "tem_documento", "estornado",
                  "criado_em", "atualizado_em", "pode_cancelar", "cancelamento"]

    def get_pode_cancelar(self, obj):
        from .cancelamentos import pode_cancelar
        request = self.context.get("request")
        return bool(request and (request.user.is_staff or request.user.pk == obj.usuario_id) and pode_cancelar(obj))

    def get_cancelamento(self, obj):
        registros = list(obj.cancelamentos.all())
        if not registros:
            return None
        c = registros[0]
        dados = {"status": c.status, "mensagem": c.mensagem, "solicitado_em": c.criado_em,
                 "confirmado_em": c.confirmado_em}
        request = self.context.get("request")
        if request and request.user.is_staff:
            dados.update(motivo=c.motivo_nome, solicitante_id=c.solicitante_id,
                         solicitante=c.solicitante.first_name or c.solicitante.username)
        return dados

    def get_resultado(self, obj):
        from .documentos import sem_binarios
        request = self.context.get("request")
        return sem_binarios(obj.resultado) if request and request.user.is_staff else None

    def get_tem_documento(self, obj):
        from .documentos import tem_documento
        return tem_documento(obj)


class PedidoAdminSerializer(PedidoSerializer):
    erros = serializers.SerializerMethodField()
    usuario = serializers.SerializerMethodField()

    class Meta(PedidoSerializer.Meta):
        fields = PedidoSerializer.Meta.fields + ["usuario", "custo_centavos", "origem", "comprador_email",
                                                 "comprador_telefone", "reembolso_pendente", "reembolsado_em", "erros"]

    def get_erros(self, obj):
        return [{"criado_em": e.criado_em, "etapa": e.etapa, "status_http": e.status_http,
                 "motivo": e.motivo} for e in obj.erros.all()]

    def get_usuario(self, obj):
        if obj.usuario_id:
            return obj.usuario.first_name or obj.usuario.username
        return f"{obj.comprador_nome or 'Visitante'} (site)"


class DadosServicoMixin:
    def validate(self, dados):
        from .comunicado import ComunicadoVendaSerializer
        from .integracao.carven import configurado
        dados = super().validate(dados)
        servico = dados["servico"]
        if servico.fonte == Servico.Fonte.COMUNICADO:
            if not configurado():
                raise serializers.ValidationError({"detail": "Serviço temporariamente indisponível."})
            formulario = ComunicadoVendaSerializer(data=dados.get("dados") or {})
            if not formulario.is_valid():
                raise serializers.ValidationError({"dados": formulario.errors})
            dados["dados"] = formulario.validated_data
        else:
            dados["dados"] = None
        return dados


class NovoPedidoSerializer(DadosServicoMixin, serializers.Serializer):
    dados = serializers.JSONField(required=False, write_only=True)
    servico = serializers.SlugRelatedField(slug_field="codigo", queryset=Servico.objects.filter(ativo=True))
    placa = serializers.CharField(max_length=10)


class MovimentacaoSerializer(serializers.ModelSerializer):
    tipo_display = serializers.CharField(source="get_tipo_display", read_only=True)

    class Meta:
        model = Movimentacao
        fields = ["id", "tipo", "tipo_display", "valor_centavos", "saldo_apos_centavos", "descricao", "criado_em"]


class CancelarComunicadoSerializer(serializers.Serializer):
    motivo_id = serializers.CharField(max_length=100)
    confirmar = serializers.BooleanField()

    def validate_confirmar(self, valor):
        if not valor:
            raise serializers.ValidationError("Confirme o cancelamento para continuar.")
        return valor
