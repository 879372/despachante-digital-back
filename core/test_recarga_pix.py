"""Pix direto na carteira pré-paga da fonte (meio FONTE) e a chave que alterna os meios."""

import hashlib
import hmac
import json
import time
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .integracao.cliente import ErroFonte
from .models import Cobranca, Configuracao, Movimentacao, Pedido, Servico, Usuario

FONTE = {"URL": "http://x", "CHAVE": "k", "SEGREDO_WEBHOOK": "seg", "TIMEOUT": 5}
IP = {"HANDLE": "loja", "API_KEY": "", "WEBHOOK_BASE": "", "WEBHOOK_TOKEN": "pg", "VALIDADE_HORAS": 2}


def recarga(status="PENDENTE", creditado=False, valor=5000, rid="ri_abc123"):
    return {"id": rid, "metodo": "PIX", "finalidade": "RECARGA", "status": status, "valorCentavos": valor,
            "pixCopiaECola": "00020126580014br.gov.bcb.pix", "pixQrBase64": "iVBORw0KGgo",
            "expiraEm": "2026-11-25T14:03:11.000Z", "criadoEm": "2026-11-24T14:03:11.412Z",
            "pagoEm": None, "creditado": creditado}


@override_settings(FONTE_DADOS=FONTE, INFINITEPAY=IP, WEBHOOK_TOKEN_ROTA="tok", RECARGA_MEIO_INICIAL="FONTE",
                   BONUS_INDICACAO_GATILHO="primeira_recarga")
class RecargaPixFonteTeste(TestCase):
    def setUp(self):
        cache.clear()
        self.padrinho = Usuario.objects.create_user("pad", password="x-senha-123")
        self.u = Usuario.objects.create_user("pix", password="x-senha-123", saldo_centavos=1000, indicado_por=self.padrinho)
        self.api = APIClient()
        self.api.force_authenticate(self.u)
        self.fonte = mock.Mock()
        self.fonte.criar_recarga.return_value = recarga()
        self.fonte.consultar_recarga.return_value = recarga()
        p = mock.patch("core.servicos.ClienteFonte", return_value=self.fonte)
        p.start()
        self.addCleanup(p.stop)

    def gerar(self, valor=5000):
        return self.api.post("/api/pagamentos/recarga/", {"valor_centavos": valor}, format="json")

    def consultar(self, cid):
        Cobranca.objects.filter(pk=cid).update(verificado_em=None)
        return self.api.get(f"/api/pagamentos/{cid}/")

    def saldo(self, u=None):
        return Usuario.objects.get(pk=(u or self.u).pk).saldo_centavos

    def test_gera_pix_na_tela_sem_creditar(self):
        r = self.gerar()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["meio"], "FONTE")
        self.assertIsNone(r.data["url"])
        self.assertEqual(r.data["pix_copia_cola"], "00020126580014br.gov.bcb.pix")
        self.assertEqual(r.data["pix_qr_base64"], "iVBORw0KGgo")
        self.assertNotIn("id_externo", r.data)
        valor, idem = self.fonte.criar_recarga.call_args.args
        c = Cobranca.objects.get()
        self.assertEqual((valor, idem), (5000, f"rec-{c.id.hex}"))
        self.assertEqual(c.id_externo, "ri_abc123")
        self.assertEqual(self.saldo(), 1000)

    def test_aprovado_e_creditado_libera_saldo_uma_vez_e_bonus(self):
        cid = self.gerar().data["id"]
        self.assertEqual(self.consultar(cid).data["status"], "PENDENTE")
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=True)
        r = self.consultar(cid)
        self.assertEqual(r.data["status"], "PAGA")
        self.assertNotIn("pix_copia_cola", r.data)
        self.consultar(cid)
        self.assertEqual(self.saldo(), 1000 + 5000 + 500)  # recarga + bônus de boas-vindas
        self.assertEqual(self.saldo(self.padrinho), 500)
        self.assertEqual(Movimentacao.objects.filter(usuario=self.u, tipo="PAGAMENTO").count(), 1)
        self.assertEqual(Cobranca.objects.get().pix_qr_base64, "")

    def test_aprovado_sem_creditado_ainda_nao_libera(self):
        cid = self.gerar().data["id"]
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=False)
        self.assertEqual(self.consultar(cid).data["status"], "PENDENTE")
        self.assertEqual(self.saldo(), 1000)

    def test_consulta_na_fonte_no_maximo_a_cada_4s(self):
        cid = self.gerar().data["id"]
        self.api.get(f"/api/pagamentos/{cid}/")
        self.api.get(f"/api/pagamentos/{cid}/")
        self.assertEqual(self.fonte.consultar_recarga.call_count, 1)

    def test_expirado_cancela(self):
        cid = self.gerar().data["id"]
        self.fonte.consultar_recarga.return_value = recarga("EXPIRADO")
        r = self.consultar(cid)
        self.assertEqual(r.data["status"], "CANCELADA")
        self.assertEqual(self.saldo(), 1000)

    def test_estornado_depois_de_pago_tira_do_saldo(self):
        cid = self.gerar().data["id"]
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=True)
        self.consultar(cid)
        self.fonte.consultar_recarga.return_value = recarga("ESTORNADO")
        from . import servicos
        servicos.verificar_recarga_fonte(cid, forcar=True)
        self.assertEqual(Cobranca.objects.get().status, "ESTORNADA")
        self.assertEqual(self.saldo(), 1000 + 500)  # só o bônus fica
        servicos.verificar_recarga_fonte(cid, forcar=True)
        self.assertEqual(self.saldo(), 1000 + 500)

    def test_limite_de_recargas_vira_mensagem_amigavel(self):
        self.fonte.criar_recarga.side_effect = ErroFonte("x", status_http=429, codigo="LIMITE_RECARGAS")
        r = self.gerar()
        self.assertEqual(r.status_code, 502)
        self.assertIn("alguns minutos", r.data["detail"])
        self.assertEqual(Cobranca.objects.get().status, "CANCELADA")

    def test_conta_pos_paga_nao_expoe_detalhe(self):
        self.fonte.criar_recarga.side_effect = ErroFonte("Conta pós-paga buscars", status_http=409, codigo="NAO_PRE_PAGO")
        r = self.gerar()
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("buscars", json.dumps(r.data).lower())

    def test_pagar_crlv_gera_pix_integral_e_emite_apos_credito(self):
        crlv = Servico.objects.get(codigo="crlv-rn")  # R$ 50,00; saldo R$ 10,00 não reduz o Pix
        self.fonte.criar_recarga.return_value = recarga(valor=5000)
        self.fonte.solicitar_emissao.return_value = (202, {"consultaId": "cns_1", "status": "PENDENTE"})
        r = self.api.post("/api/pagamentos/pedido/", {"servico": "crlv-rn", "placa": "abc1d23"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["valor_centavos"], crlv.preco_centavos)
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=True, valor=5000)
        r = self.consultar(r.data["id"])
        self.assertTrue(r.data["pedido_id"])
        self.assertEqual(Pedido.objects.get().servico, crlv)
        self.assertEqual(self.saldo(), 1500)  # saldo anterior + bônus

    def test_codigo_com_saldo_exige_pix_e_so_consulta_depois_do_credito(self):
        from . import servicos
        codigo = Servico.objects.get(codigo="codigo-seguranca")
        codigo.preco_centavos = 690
        codigo.meio_pagamento = "FONTE"
        codigo.save()
        self.u.saldo_centavos = 1500
        self.u.save()
        self.fonte.criar_recarga.return_value = recarga(valor=690)
        self.fonte.consultar.return_value = (200, {"resultado": {"encontrado": True,
                                                            "dados": {"codigo_seguranca": "12345678901"}}})
        r = self.api.post("/api/pagamentos/pedido/", {"servico": codigo.codigo, "placa": "ABC1D23"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["valor_centavos"], 690)
        cid = r.data["id"]
        self.assertFalse(Pedido.objects.exists())
        self.fonte.consultar.assert_not_called()
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=False, valor=690)
        self.assertEqual(self.consultar(cid).data["status"], "PENDENTE")
        self.assertFalse(Pedido.objects.exists())
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=True, valor=690)
        resposta = self.consultar(cid)
        self.assertTrue(resposta.data["pedido_id"])
        self.assertEqual(Pedido.objects.get().status, "SUCESSO")
        self.consultar(cid)
        servicos.verificar_recarga_fonte(cid, forcar=True)
        self.assertEqual(Pedido.objects.count(), 1)
        self.assertEqual(self.fonte.consultar.call_count, 1)
        self.assertEqual(Movimentacao.objects.filter(tipo="DEBITO").count(), 1)
        self.assertEqual(Movimentacao.objects.filter(tipo="PAGAMENTO").count(), 1)
        self.assertEqual(self.saldo(), 2000)  # saldo anterior intacto + bônus

    def test_nao_permite_pular_pix_mesmo_com_saldo(self):
        r = self.api.post("/api/pedidos/", {"servico": "codigo-seguranca", "placa": "ABC1D23"}, format="json")
        self.assertEqual(r.status_code, 402)
        self.assertIn("Pix", r.data["detail"])
        self.assertFalse(Pedido.objects.exists())
        self.assertFalse(Movimentacao.objects.exists())
        self.fonte.consultar.assert_not_called()

    def test_minimo_do_pix_direto_e_5_reais(self):
        crv = Servico.objects.get(codigo="codigo-seguranca")
        self.u.saldo_centavos = crv.preco_centavos - 50
        self.u.save()
        from . import servicos
        self.assertEqual(servicos.valor_a_pagar(self.u, crv), crv.preco_centavos)
        crv.preco_centavos = 300
        self.assertEqual(servicos.valor_a_pagar(self.u, crv), 500)

    def _assinar(self, corpo, ts):
        return "sha256=" + hmac.new(b"seg", ts.encode() + b"." + corpo, hashlib.sha256).hexdigest()

    def avisar(self, recarga_id, evento="recarga.aprovada"):
        corpo = json.dumps({"deliveryId": "wr1", "evento": evento, "recargaId": recarga_id,
                            "statusUrl": f"/v1/carteira/recarga/{recarga_id}"}).encode()
        ts = str(int(time.time()))
        return self.client.post("/api/retorno/tok/", corpo, content_type="application/json",
                                HTTP_X_BUSCARS_TIMESTAMP=ts, HTTP_X_BUSCARS_SIGNATURE=self._assinar(corpo, ts))

    def test_webhook_de_recarga_confere_no_get_e_credita(self):
        self.gerar()
        Cobranca.objects.update(verificado_em=None)
        self.fonte.consultar_recarga.return_value = recarga("APROVADO", creditado=True)
        self.assertEqual(self.avisar("ri_abc123").status_code, 204)
        self.fonte.consultar_recarga.assert_called_with("ri_abc123")
        self.assertEqual(Cobranca.objects.get().status, "PAGA")

    def test_webhook_de_recarga_desconhecida_e_ignorado(self):
        self.assertEqual(self.avisar("ri_do_painel").status_code, 204)
        self.fonte.consultar_recarga.assert_not_called()

    def test_webhook_sem_conseguir_conferir_pede_reenvio(self):
        self.gerar()
        self.fonte.consultar_recarga.side_effect = ErroFonte("rede", rede=True)
        self.assertEqual(self.avisar("ri_abc123").status_code, 503)

    def test_chave_alterna_para_checkout(self):
        admin = APIClient()
        admin.force_authenticate(Usuario.objects.create_user("adm", password="x-senha-123", is_staff=True))
        self.assertEqual(self.api.patch("/api/admin/config/", {"recarga_meio": "CHECKOUT"}, format="json").status_code, 403)
        self.assertEqual(admin.get("/api/admin/config/").data["recarga_meio"], "FONTE")
        self.assertEqual(admin.patch("/api/admin/config/", {"recarga_meio": "XPTO"}, format="json").status_code, 400)
        r = admin.patch("/api/admin/config/", {"recarga_meio": "CHECKOUT"}, format="json")
        self.assertEqual(r.data["recarga_meio"], "CHECKOUT")
        self.assertEqual(Configuracao.atual().recarga_meio, "CHECKOUT")
        cfg = self.client.get("/api/config/").json()
        self.assertEqual((cfg["recarga_meio"], cfg["recarga_minimo_centavos"]), ("CHECKOUT", 100))
        with mock.patch("core.integracao.infinitepay.criar_link", return_value=("https://checkout/abc", "abc")):
            r = self.gerar()
        self.assertEqual(r.data["meio"], "CHECKOUT")
        self.assertEqual(r.data["url"], "https://checkout/abc")
        self.fonte.criar_recarga.assert_not_called()


@override_settings(FONTE_DADOS=FONTE, INFINITEPAY=IP, RECARGA_MEIO_INICIAL="FONTE")
class MeioPorServicoTeste(TestCase):
    """Cada serviço pode ter seu Pix (InfinitePay ou Buscars); vazio segue o padrão da Gestão."""

    def setUp(self):
        cache.clear()
        self.crlv = Servico.objects.create(codigo="crlv-t", nome="CRLV", preco_centavos=3000, sku_fonte="x")
        self.cod = Servico.objects.create(codigo="cod-t", nome="Código", preco_centavos=2000, sku_fonte="y")
        self.com = Servico.objects.create(codigo="com-t", nome="Comunicado", preco_centavos=2000, sku_fonte="z",
                                          fonte=Servico.Fonte.COMUNICADO)
        self.u = Usuario.objects.create_user("cli", password="x-senha-123")
        self.api = APIClient()
        self.api.force_authenticate(self.u)
        self.admin = APIClient()
        self.admin.force_authenticate(Usuario.objects.create_user("adm2", password="x-senha-123", is_staff=True))
        self.fonte = mock.Mock()
        self.fonte.criar_recarga.return_value = recarga()
        p = mock.patch("core.servicos.ClienteFonte", return_value=self.fonte)
        p.start()
        self.addCleanup(p.stop)

    def pagar(self, s):
        with mock.patch("core.integracao.infinitepay.criar_link", return_value=("https://checkout/abc", "abc")):
            return self.api.post("/api/pagamentos/pedido/", {"servico": s.codigo, "placa": "ABC1D23"}, format="json")

    def test_cada_servico_usa_seu_pix(self):
        r = self.admin.patch(f"/api/admin/servicos/{self.crlv.pk}/", {"meio_pagamento": "CHECKOUT"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.pagar(self.crlv).data["meio"], "CHECKOUT")
        self.assertEqual(self.pagar(self.cod).data["meio"], "FONTE")  # padrão da Gestão
        self.admin.patch(f"/api/admin/servicos/{self.cod.pk}/", {"meio_pagamento": "CHECKOUT"}, format="json")
        Configuracao.objects.update_or_create(pk=1, defaults={"recarga_meio": "CHECKOUT"})
        self.admin.patch(f"/api/admin/servicos/{self.cod.pk}/", {"meio_pagamento": "FONTE"}, format="json")
        self.assertEqual(self.pagar(self.cod).data["meio"], "FONTE")
        lista = {s["codigo"]: s["pagamento"] for s in self.api.get("/api/servicos/").data}
        self.assertEqual(lista["crlv-t"], {"meio": "CHECKOUT", "ativo": True, "minimo_centavos": 100})
        self.assertEqual(lista["cod-t"], {"meio": "FONTE", "ativo": True, "minimo_centavos": 500})

    def test_comunicado_nao_aceita_pix_buscars(self):
        r = self.admin.patch(f"/api/admin/servicos/{self.com.pk}/", {"meio_pagamento": "FONTE"}, format="json")
        self.assertEqual(r.status_code, 400)
        flags = {s["codigo"]: s["aceita_pix_buscars"] for s in self.admin.get("/api/admin/servicos/").data}
        self.assertFalse(flags["com-t"])
        self.assertTrue(flags["crlv-t"])
        from . import servicos
        self.assertEqual(servicos.meio_pagamento(self.com), "CHECKOUT")
