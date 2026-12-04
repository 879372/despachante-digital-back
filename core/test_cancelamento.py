from unittest import mock
from django.core.files.base import ContentFile
from django.test import TestCase, SimpleTestCase
from rest_framework.test import APIClient

from . import servicos
from .cancelamentos import solicitar
from .integracao.carven import ClienteComunicado, ErroComunicado
from .models import CancelamentoComunicado, Movimentacao, Pedido, Servico, Usuario


class CancelamentoTeste(TestCase):
    def setUp(self):
        self.dono = Usuario.objects.create_user('dono-cancelamento', saldo_centavos=1500)
        self.outro = Usuario.objects.create_user('outro-cancelamento')
        self.gestor = Usuario.objects.create_user('gestor-cancelamento', is_staff=True)
        self.pedido = Pedido.objects.create(usuario=self.dono, servico=Servico.objects.get(codigo='comunicado-venda'),
            placa='ABC1D23', status='SUCESSO', valor_centavos=2500, protocolo_fonte='PROTO-CANCELAR',
            enviado=True, chave_idempotencia='cancelamento-teste', mensagem='Concluído.')
        self.pedido.documento.save('original.pdf', ContentFile(b'%PDF-1.4 original'))
        self.api = APIClient()
        self.api.force_authenticate(self.dono)
        self.cli = mock.Mock()
        self.cli.motivos_cancelamento.return_value = [{'id':'1','nome':'Desistência'}]
        self.cli.cancelar.return_value = {'status':'sucesso','cod':'API017'}
        self.cli.detalhes.return_value = {'situacao':{'codigo':6,'nome':'Cancelada'}}
        patch = mock.patch('core.cancelamentos.ClienteComunicado', return_value=self.cli)
        patch.start()
        self.addCleanup(patch.stop)

    @property
    def url(self):
        return f'/api/pedidos/{self.pedido.pk}/cancelamento/'

    def cancelar(self, **dados):
        return self.api.post(self.url, {'motivo_id':'1','confirmar':True,**dados}, format='json')

    def test_cliente_cancela_proprio_pedido_com_confirmacao_real_da_fonte(self):
        motivos = self.api.get(self.url+'motivos/')
        self.assertEqual(motivos.status_code, 200)
        self.assertTrue(self.api.get(f'/api/pedidos/{self.pedido.pk}/').data['pode_cancelar'])
        r = self.cancelar()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'CANCELADO')
        self.assertFalse(r.data['tem_documento'])
        self.assertFalse(r.data['pode_cancelar'])
        registro = CancelamentoComunicado.objects.get()
        self.assertEqual(registro.solicitante, self.dono)
        self.assertEqual(registro.status, 'CONFIRMADO')
        self.assertEqual(registro.motivo_nome, 'Desistência')
        self.assertIsNotNone(registro.confirmado_em)
        self.cli.cancelar.assert_called_once_with('PROTO-CANCELAR','1')
        self.assertFalse(Movimentacao.objects.exists())
        self.dono.refresh_from_db()
        self.assertEqual(self.dono.saldo_centavos, 1500)
        self.pedido.refresh_from_db()
        self.assertFalse(self.pedido.estornado)
        self.assertFalse(self.pedido.reembolso_pendente)
        self.assertEqual(self.api.get(f'/api/pedidos/{self.pedido.pk}/documento/').status_code, 404)
        servicos.aplicar_retorno(self.pedido.pk, {'status':'SUCESSO','resultado':{}}, enviado=True)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status, 'CANCELADO')
        self.assertEqual(self.cancelar().status_code, 200)
        self.assertEqual(self.cli.cancelar.call_count, 1)

    def test_gestor_pode_cancelar_pedido_de_outro_cliente(self):
        self.api.force_authenticate(self.gestor)
        self.assertEqual(self.cancelar().status_code, 200)
        self.assertEqual(CancelamentoComunicado.objects.get().solicitante, self.gestor)
        detalhe = self.api.get(f'/api/pedidos/{self.pedido.pk}/').data
        self.assertEqual(detalhe['cancelamento']['solicitante'], 'gestor-cancelamento')
        self.assertEqual(detalhe['cancelamento']['motivo'], 'Desistência')

    def test_outro_cliente_nao_consulta_motivos_nem_cancela(self):
        self.api.force_authenticate(self.outro)
        self.assertEqual(self.api.get(self.url+'motivos/').status_code, 404)
        self.assertEqual(self.cancelar().status_code, 404)
        self.cli.motivos_cancelamento.assert_not_called()
        self.cli.cancelar.assert_not_called()
        with self.assertRaises(PermissionError):
            solicitar(self.pedido.pk,self.outro,'1',self.cli)

    def test_anonimo_nao_pode_cancelar(self):
        self.api.force_authenticate(None)
        self.assertEqual(self.cancelar().status_code,401)
        self.cli.cancelar.assert_not_called()

    def test_exige_confirmacao_e_motivo_da_lista_atual(self):
        self.assertEqual(self.cancelar(confirmar=False).status_code,400)
        self.assertEqual(self.cancelar(motivo_id='inexistente').status_code,400)
        self.assertFalse(CancelamentoComunicado.objects.exists())
        self.cli.cancelar.assert_not_called()

    def test_lista_vazia_nao_permite_cancelamento(self):
        self.cli.motivos_cancelamento.return_value = []
        self.assertEqual(self.api.get(self.url+'motivos/').data,{'motivos':[]})
        self.assertEqual(self.cancelar().status_code,400)
        self.cli.cancelar.assert_not_called()

    def test_so_comunicado_transmitido_com_protocolo(self):
        for campos in [{'protocolo_fonte':''},{'enviado':False},{'envio_incerto':True},
                       {'servico':Servico.objects.get(codigo='codigo-seguranca')}]:
            with self.subTest(campos=list(campos)):
                original = {k:getattr(self.pedido,k) for k in campos}
                for k,v in campos.items(): setattr(self.pedido,k,v)
                self.pedido.save()
                self.assertEqual(self.cancelar().status_code,400)
                for k,v in original.items(): setattr(self.pedido,k,v)
                self.pedido.save()
        self.cli.cancelar.assert_not_called()

    def test_recusa_definitiva_preserva_pedido_pdf_e_saldo(self):
        self.cli.cancelar.side_effect = ErroComunicado('sem autorização',status_http=403)
        r = self.cancelar()
        self.assertEqual(r.status_code,502)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status,'SUCESSO')
        self.assertEqual(self.pedido.mensagem,'Concluído.')
        self.assertEqual(CancelamentoComunicado.objects.get().status,'RECUSADO')
        self.assertEqual(self.pedido.erros.get().etapa,'cancelamento')
        self.assertFalse(Movimentacao.objects.exists())
        doc = self.api.get(f'/api/pedidos/{self.pedido.pk}/documento/')
        self.assertEqual(doc.status_code,200)
        doc.close()

    def test_timeout_nao_repete_post_e_reconcilia_pelo_get(self):
        self.cli.cancelar.side_effect = ErroComunicado('timeout',rede=True)
        r = self.cancelar()
        self.assertEqual(r.status_code,202)
        self.assertEqual(r.data['status'],'CANCELANDO')
        self.assertIn('Não foi possível confirmar',r.data['mensagem'])
        self.assertEqual(self.cancelar().status_code,202)
        self.cli.cancelar.assert_called_once()
        self.assertEqual(CancelamentoComunicado.objects.count(),1)
        self.pedido.refresh_from_db()
        servicos.sincronizar_pedido(self.pedido,self.cli,forcar=True)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status,'CANCELADO')
        self.cli.cancelar.assert_called_once()
        self.assertFalse(Movimentacao.objects.exists())

    def test_aceite_http200_nao_conclui_sem_confirmacao(self):
        self.cli.detalhes.return_value = {'situacao':{'codigo':5,'nome':'Comunicada'}}
        r = self.cancelar()
        self.assertEqual(r.status_code,202)
        self.assertEqual(r.data['status'],'CANCELANDO')
        self.assertIsNone(CancelamentoComunicado.objects.get().confirmado_em)
        self.assertEqual(self.api.get(f'/api/pedidos/{self.pedido.pk}/documento/').status_code,404)
        self.cli.detalhes.return_value = {'situacao':{'codigo':6}}
        self.pedido.refresh_from_db()
        servicos.sincronizar_pedido(self.pedido,self.cli,forcar=True)
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.status,'CANCELADO')

    def test_falha_de_login_antes_do_envio_permite_nova_tentativa(self):
        self.cli.cancelar.side_effect = ErroComunicado('login indisponível',status_http=503,nao_enviado=True)
        self.assertEqual(self.cancelar().status_code,502)
        self.cli.cancelar.side_effect = None
        self.assertEqual(self.cancelar().status_code,200)
        self.assertEqual(CancelamentoComunicado.objects.count(),2)

    def test_falha_no_get_nao_altera_para_cancelado(self):
        self.cli.detalhes.side_effect = ErroComunicado('rede',rede=True)
        r = self.cancelar()
        self.assertEqual(r.status_code,202)
        self.assertEqual(r.data['status'],'CANCELANDO')
        self.assertEqual(CancelamentoComunicado.objects.get().status,'PENDENTE')

    def test_erro_nos_motivos_nao_cria_cancelamento(self):
        self.cli.motivos_cancelamento.side_effect = ErroComunicado('rede',rede=True)
        self.assertEqual(self.api.get(self.url+'motivos/').status_code,503)
        self.assertEqual(self.cancelar().status_code,503)
        self.assertFalse(CancelamentoComunicado.objects.exists())
        self.cli.cancelar.assert_not_called()

    def test_download_publico_nao_entrega_comprovante_antigo_apos_cancelamento(self):
        self.pedido.origem='PUBLICO'
        self.pedido.token_acesso='token-publico-cancelamento-12345'
        self.pedido.save()
        self.cancelar()
        r = APIClient().get(f'/api/publico/pedido/{self.pedido.token_acesso}/documento/')
        self.assertEqual(r.status_code,404)


class ClienteCancelamentoTeste(SimpleTestCase):
    def test_rotas_corpo_e_escape_do_protocolo(self):
        cli = ClienteComunicado()
        with mock.patch.object(cli,'_req',return_value={'motivos':[{'id_motivo_cancelamento':0,'nome':'Motivo'}]}) as req:
            self.assertEqual(cli.motivos_cancelamento('PROTO/1'),[{'id':'0','nome':'Motivo'}])
            req.assert_called_once_with('GET','/comunicacao-venda/motivos-cancelamento/PROTO%2F1')
        with mock.patch.object(cli,'_req',return_value={'status':'sucesso','cod':'API017'}) as req:
            cli.cancelar('PROTO/1','0')
            req.assert_called_once_with('POST','/comunicacao-venda/transmitir/cancelar/PROTO%2F1',{'id_motivo_cancelamento':'0'})
