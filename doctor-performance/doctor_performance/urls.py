from django.urls import path

from .views import health_check, index

urlpatterns = [
    path("", index, name="index"),
    path("icthealth/", index, name="icthealth-index"),
    path("api/health/", health_check, name="health-check"),
]
