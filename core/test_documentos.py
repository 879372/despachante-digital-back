import base64
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from .models import Pedido, Servico, Usuario
from .servicos import aplicar_retorno

PDF = b"%PDF-1.4 teste original"


def resultado():
    return {"dados": {"codigoSeguranca": "12345678901", "detalhes": {"VEICULAR": {
        "RELATORIO_ARQUIVO": {"OCORRENCIAS": [{
            "MIME_TYPE": "application/pdf", "FILE_BASE64": base64.b64encode(PDF).decode(),
            "IMAGE_FILE": [{"MIME_TYPE": "image/png", "FILE_BASE64": base64.b64encode(b"imagem").decode()}]
        }]}}}}}


class PdfConsultaTeste(TestCase):
    def setUp(self):
        self.usuario = Usuario.objects.create_user("dono-pdf")
        self.pedido = Pedido.objects.create(usuario=self.usuario, servico=Servico.objects.get(codigo="codigo-seguranca"),
                                            placa="ABC1D23", valor_centavos=690, chave_idempotencia="pdf-teste",
                                            status="SUCESSO", resultado=resultado())
        self.api = APIClient()
        self.api.force_authenticate(self.usuario)

    def test_pedido_existente_disponibiliza_pdf_sem_consultar_novamente(self):
        with mock.patch("core.servicos.ClienteFonte", side_effect=AssertionError("Não consultar novamente")):
            detalhe = self.api.get(f"/api/pedidos/{self.pedido.pk}/")
            self.assertTrue(detalhe.data["tem_documento"])
            self.assertIsNone(detalhe.data["resultado"])
            r = self.api.get(f"/api/pedidos/{self.pedido.pk}/documento/")
            self.assertEqual(r["Content-Type"], "application/pdf")
            self.assertIn("attachment", r["Content-Disposition"])
            self.assertEqual(b"".join(r.streaming_content), PDF)
            r.close()
        self.assertEqual(Pedido.objects.count(), 1)

    def test_outro_cliente_nao_acessa_pdf(self):
        self.api.force_authenticate(Usuario.objects.create_user("outro-pdf"))
        self.assertEqual(self.api.get(f"/api/pedidos/{self.pedido.pk}/documento/").status_code, 404)

    def test_so_gestor_ve_resultado_sem_base64(self):
        self.api.force_authenticate(Usuario.objects.create_user("gestor-pdf", is_staff=True))
        r = self.api.get(f"/api/pedidos/{self.pedido.pk}/")
        self.assertEqual(r.data["resultado"]["dados"]["codigoSeguranca"], "12345678901")
        self.assertNotIn("FILE_BASE64", str(r.data))

    def test_site_entrega_pdf_e_oculta_dados_brutos(self):
        self.pedido.origem = "PUBLICO"
        self.pedido.usuario = None
        self.pedido.token_acesso = "token-publico-pdf-123456789"
        self.pedido.save()
        self.api.force_authenticate(None)
        r = self.api.get(f"/api/publico/pedido/{self.pedido.token_acesso}/")
        self.assertTrue(r.data["tem_documento"])
        self.assertIsNone(r.data["resultado"])
        download = self.api.get(f"/api/publico/pedido/{self.pedido.token_acesso}/documento/")
        self.assertEqual(b"".join(download.streaming_content), PDF)
        download.close()

    def test_nova_consulta_salva_pdf_original_e_remove_base64_do_resultado(self):
        self.pedido.status = "PENDENTE"
        self.pedido.resultado = None
        self.pedido.save()
        aplicar_retorno(self.pedido.pk, {"status": "SUCESSO", "resultado": resultado()})
        self.pedido.refresh_from_db()
        self.assertTrue(self.pedido.documento)
        self.assertNotIn("FILE_BASE64", str(self.pedido.resultado))
        with self.pedido.documento.open("rb") as f:
            self.assertEqual(f.read(), PDF)

    def test_base64_invalido_nao_disponibiliza_pdf(self):
        self.pedido.resultado = {"FILE_BASE64": "inválido"}
        self.pedido.save()
        r = self.api.get(f"/api/pedidos/{self.pedido.pk}/")
        self.assertFalse(r.data["tem_documento"])
        self.assertEqual(self.api.get(f"/api/pedidos/{self.pedido.pk}/documento/").status_code, 404)
