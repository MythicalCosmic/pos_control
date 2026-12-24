from django.urls import path

from installs import public_views as install_views
from licenses import views


urlpatterns = [
    path('register', views.register, name='register'),
    path('heartbeat', views.heartbeat, name='heartbeat'),
    path('plans', views.plans, name='plans'),
    path('plan-change', views.plan_change, name='plan-change'),
    # Control center v2: easy till setup (install codes).
    path('install/redeem', install_views.redeem, name='install-redeem'),
    path('install/brand/<str:raw_token>.alphabrand', install_views.brand_download,
         name='install-brand'),
]
