from rest_framework.permissions import BasePermission, IsAuthenticated


class EhAdmin(BasePermission):
    def has_permission(self, request, view):
        u = request.user
        return bool(u and u.is_authenticated and u.is_staff and not getattr(u, "primeiro_acesso", False))


# Rotas liberadas enquanto a conta não trocou a senha temporária nem completou o cadastro.
ROTAS_PRIMEIRO_ACESSO = ("/api/eu/", "/api/auth/primeiro-acesso/", "/api/config/")


class AcessoLiberado(IsAuthenticated):
    """Padrão da API: logado e, se for o primeiro acesso, só nas rotas acima."""

    message = "Conclua o primeiro acesso (nova senha e cadastro) para continuar."

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        return not getattr(request.user, "primeiro_acesso", False) or request.path in ROTAS_PRIMEIRO_ACESSO
