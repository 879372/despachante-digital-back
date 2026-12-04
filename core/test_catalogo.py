from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .catalogo import classificar, ler_catalogo, sincronizar
from .models import Servico, Usuario
from .tests import FonteFalsa


class CatalogoFalso:
    def __init__(self, dados):
        self.dados = dados

    def catalogo(self):
        return self.dados


CATALOGO = {"produtos": [
    {"sku": "veicular-crlv-rn-sf", "nome": "CRLV RN", "precoCentavos": 2000, "campos": ["placa"],
     "fallback": {"status": "SEM_ALTERNATIVA"}},
    {"sku": "veicular-codigo-seguranca-crv-sf", "nome": "Código CRV", "precoCentavos": 300},
    {"sku": "veicular-crlv-sp-sf", "nome": "CRLV SP", "precoCentavos": 2500},
    {"sku": "veicular-debitos-cf", "nome": "Débitos", "preco": "1,90", "campos": [{"nome": "placa"}]},
    {"sku": "pessoa-cpf-sf", "nome": "Pessoa por CPF", "precoCentavos": 150, "campos": ["cpf"]},
]}


@override_settings(MARGEM_MINIMA_CENTAVOS=50)
class LeituraCatalogoTeste(TestCase):
    def test_formatos(self):
        self.assertEqual(ler_catalogo([{"sku": "a", "valorCentavos": 120}])[0]["custo_centavos"], 120)
        self.assertEqual(ler_catalogo({"itens": [{"codigo": "b", "preco": 1.5}]})[0]["custo_centavos"], 150)
        self.assertEqual(ler_catalogo({"c": {"preco": "R$ 2,30"}})[0]["custo_centavos"], 230)
        self.assertEqual(ler_catalogo([{"sku": "sem-preco"}]), [])

    def test_classificar(self):
        self.assertEqual(classificar("veicular-crlv-sp-sf"), (Servico.Grupo.CRLV, "SP"))
        self.assertEqual(classificar("veicular-debitos"), (Servico.Grupo.CONSULTAS, ""))


@override_settings(MARGEM_MINIMA_CENTAVOS=50)
class SincronizacaoTeste(TestCase):
    def setUp(self):
        self.crlv = Servico.objects.get(codigo="crlv-rn")
        self.crv = Servico.objects.get(codigo="codigo-seguranca")

    def test_atualiza_custos_e_cria_novos_inativos(self):
        r = sincronizar(CatalogoFalso(CATALOGO))
        self.crlv.refresh_from_db()
        self.assertEqual(self.crlv.custo_centavos, 2000)
        self.assertEqual((self.crlv.grupo, self.crlv.uf), ("CRLV", "RN"))
        self.assertEqual(len(r["criados"]), 3)
        sp = Servico.objects.get(sku_fonte="veicular-crlv-sp-sf")
        self.assertEqual((sp.grupo, sp.uf, sp.ativo, sp.publico_ativo, sp.assincrono), ("CRLV", "SP", False, False, True))
        self.assertEqual(sp.preco_centavos, 2550)
        debitos = Servico.objects.get(sku_fonte="veicular-debitos-cf")
        self.assertEqual((debitos.grupo, debitos.custo_centavos), ("CONSULTAS", 190))
        # Rodar de novo não duplica
        self.assertEqual(sincronizar(CatalogoFalso(CATALOGO))["criados"], [])

    def test_sku_fora_do_catalogo_bloqueia(self):
        sincronizar(CatalogoFalso({"produtos": [CATALOGO["produtos"][0]]}), criar_novos=False)
        self.crv.refresh_from_db()
        self.assertFalse(self.crv.no_catalogo)
        self.assertFalse(self.crv.vendavel(self.crv.preco_centavos))

    def test_catalogo_vazio_nao_altera(self):
        with self.assertRaises(ValueError):
            sincronizar(CatalogoFalso({"produtos": []}))
        self.crv.refresh_from_db()
        self.assertTrue(self.crv.no_catalogo)

    def test_comando(self):
        with mock.patch("core.catalogo.ClienteFonte", return_value=CatalogoFalso(CATALOGO)):
            call_command("sincronizar_catalogo", "--sem-novos", stdout=mock.MagicMock())
        self.assertEqual(Servico.objects.count(), Servico.objects.filter(custo_centavos__isnull=False).count()
                         + Servico.objects.filter(fonte=Servico.Fonte.COMUNICADO).count())


@override_settings(MARGEM_MINIMA_CENTAVOS=50)
class PrecoMinimoTeste(TestCase):
    def setUp(self):
        self.admin = Usuario.objects.create_user("adm", password="x", is_staff=True)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        self.crv = Servico.objects.get(codigo="codigo-seguranca")
        self.crv.custo_centavos = 300
        self.crv.save()

    def patch(self, **dados):
        return self.api.patch(f"/api/admin/servicos/{self.crv.pk}/", dados, format="json")

    def test_admin_ve_custo_e_minimo(self):
        r = self.api.get("/api/admin/servicos/")
        item = next(s for s in r.data if s["codigo"] == "codigo-seguranca")
        self.assertEqual((item["custo_centavos"], item["preco_minimo_centavos"]), (300, 350))

    def test_recusa_preco_abaixo_do_minimo(self):
        r = self.patch(preco_centavos=349, ativo=True)
        self.assertEqual(r.status_code, 400)
        self.assertIn("preco_centavos", r.data)
        r = self.patch(preco_publico_centavos=200, publico_ativo=True)
        self.assertIn("preco_publico_centavos", r.data)

    def test_aceita_preco_no_minimo_e_inativo_abaixo(self):
        self.assertEqual(self.patch(preco_centavos=350, ativo=True).status_code, 200)
        self.assertEqual(self.patch(preco_publico_centavos=150, publico_ativo=False).status_code, 200)

    def test_nao_deixa_editar_custo(self):
        self.patch(custo_centavos=1)
        self.crv.refresh_from_db()
        self.assertEqual(self.crv.custo_centavos, 300)

    def test_nao_ativa_consulta_que_pede_outro_dado(self):
        self.crv.catalogo_info = {"campos": ["cpf"]}
        self.crv.save()
        self.assertEqual(self.patch(ativo=True).status_code, 400)

    def test_custo_nao_vaza_para_o_painel(self):
        u = Usuario.objects.create_user("cli", password="x")
        api = APIClient()
        api.force_authenticate(u)
        Servico.objects.filter(pk=self.crv.pk).update(custo_centavos=1234)
        corpo = api.get("/api/servicos/").content.decode()
        self.assertNotIn("custo", corpo)
        self.assertNotIn("1234", corpo)


@override_settings(MARGEM_MINIMA_CENTAVOS=50)
class VendaAbaixoDoCustoTeste(TestCase):
    def setUp(self):
        self.u = Usuario.objects.create_user("cliente", password="x", saldo_centavos=10000)
        self.api = APIClient()
        self.api.force_authenticate(self.u)
        self.crv = Servico.objects.get(codigo="codigo-seguranca")

    def test_custo_subiu_acima_do_preco_bloqueia_e_some_da_lista(self):
        Servico.objects.filter(pk=self.crv.pk).update(custo_centavos=self.crv.preco_centavos + 1)
        fonte = FonteFalsa(consulta={})
        with mock.patch("core.servicos.ClienteFonte", return_value=fonte):
            r = self.api.post("/api/pedidos/", {"servico": "codigo-seguranca", "placa": "ABC1D23"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(fonte.chamadas, [])
        self.u.refresh_from_db()
        self.assertEqual(self.u.saldo_centavos, 10000)
        codigos = [s["codigo"] for s in self.api.get("/api/servicos/").data]
        self.assertNotIn("codigo-seguranca", codigos)

    def test_cobranca_acima_do_custo_atualiza_custo(self):
        Servico.objects.filter(pk=self.crv.pk).update(custo_centavos=300)
        fonte = FonteFalsa(consulta={"resultado": {"dados": {"codigoSeguranca": "1"}}, "valorCobradoCentavos": 450})
        with mock.patch("core.servicos.ClienteFonte", return_value=fonte):
            self.api.post("/api/pedidos/", {"servico": "codigo-seguranca", "placa": "ABC1D23"}, format="json")
        self.crv.refresh_from_db()
        self.assertEqual(self.crv.custo_centavos, 450)
