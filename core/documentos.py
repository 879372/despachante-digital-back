"""Leitura do PDF original retornado pela consulta, sem novas chamadas à fonte."""

import base64
import binascii
from io import BytesIO

from django.http import FileResponse, Http404


CAMPOS_BINARIOS = {"file_base64", "imagem_base64", "image_file", "base64"}


def extrair_pdf(valor):
    if isinstance(valor, dict):
        for chave, conteudo in valor.items():
            if chave.lower() in {"file_base64", "base64"} and isinstance(conteudo, str):
                try:
                    pdf = base64.b64decode(conteudo, validate=True)
                except (ValueError, binascii.Error):
                    continue
                if pdf.lstrip().startswith(b"%PDF-"):
                    return pdf
        for filho in valor.values():
            pdf = extrair_pdf(filho)
            if pdf:
                return pdf
    elif isinstance(valor, list):
        for filho in valor:
            pdf = extrair_pdf(filho)
            if pdf:
                return pdf
    return None


def sem_binarios(valor):
    if isinstance(valor, dict):
        return {k: sem_binarios(v) for k, v in valor.items() if k.lower() not in CAMPOS_BINARIOS}
    if isinstance(valor, list):
        return [sem_binarios(v) for v in valor]
    return valor


def tem_documento(pedido):
    if pedido.status in ("CANCELANDO", "CANCELADO"):
        return False
    return bool(pedido.documento or (pedido.status == "SUCESSO" and extrair_pdf(pedido.resultado)))


def baixar_pdf_resultado(pedido):
    pdf = extrair_pdf(pedido.resultado) if pedido.status == "SUCESSO" else None
    if not pdf:
        raise Http404
    return FileResponse(BytesIO(pdf), content_type="application/pdf", as_attachment=True,
                        filename=f"{pedido.servico.codigo.upper()}-{pedido.placa}.pdf")
