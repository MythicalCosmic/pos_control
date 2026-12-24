from django.urls import path

from installs import public_views as install_views
from licenses import views
from releases import public_views as release_views


urlpatterns = [
    path('register', views.register, name='register'),
    path('heartbeat', views.heartbeat, name='heartbeat'),
    path('plans', views.plans, name='plans'),
    path('plan-change', views.plan_change, name='plan-change'),
    # Control center v2: easy till setup, update channels, shared downloads.
    path('install/redeem', install_views.redeem, name='install-redeem'),
    path('install/brand/<str:raw_token>.alphabrand', install_views.brand_download,
         name='install-brand'),
    path('updates/<str:product>/<slug:channel>/manifest.json', release_views.update_manifest,
         name='update-manifest'),
    path('updates/<str:product>/<slug:channel>/<int:release_id>/<str:filename>',
         release_views.update_file, name='update-file'),
    path('downloads/<str:signed>', release_views.shared_download, name='shared-download'),
]
