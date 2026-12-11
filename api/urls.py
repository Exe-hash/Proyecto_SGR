from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    CompromisoViewSet,
    DelegacionViewSet,
    EvidenciaMovilViewSet,
    MisOpcionesAPIView,
    VecinoViewSet,
)

app_name = "api"

router = DefaultRouter()
router.register(r"delegaciones", DelegacionViewSet, basename="delegacion")
router.register(r"vecinos", VecinoViewSet, basename="vecino")
router.register(r"compromisos", CompromisoViewSet, basename="compromiso")
router.register(r"evidencias", EvidenciaMovilViewSet, basename="evidencia")

urlpatterns = [
    path("mis-opciones/", MisOpcionesAPIView.as_view(), name="mis-opciones"),
    path("", include(router.urls)),
]