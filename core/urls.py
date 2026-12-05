"""
URL configuration for core project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from accounts.views import routing_view
from core.health import health
from accounts.email_auth import OwnershipConfirmView, OwnershipResetView, OwnershipSignupView
from accounts import email_views

urlpatterns = [
    path('healthz/', health, name='health'),
    path('', routing_view, name='home'),
    path('admin/', admin.site.urls),
    
    # Django-Allauth Google routes
    path('accounts/auth/signup/', OwnershipSignupView.as_view(), name='account_signup'),
    path('accounts/auth/email/', email_views.email_settings, name='account_email'),
    path('accounts/auth/email/recovery/', email_views.recover_reservation, name='email_reservation_recovery'),
    path('accounts/auth/email/proof/<str:token>/', email_views.confirm_challenge, name='email_ownership_proof'),
    re_path(r'^accounts/auth/confirm-email/(?P<key>[-:\w]+)/$', OwnershipConfirmView.as_view(),
            name='account_confirm_email'),
    re_path(r'^accounts/auth/password/reset/key/(?P<uidb36>[0-9A-Za-z]+)-(?P<key>.+)/$',
            OwnershipResetView.as_view(), name='account_reset_password_from_key'),
    path('accounts/auth/3rdparty/', email_views.disabled_social_operation, name='socialaccount_connections'),
    path('accounts/auth/3rdparty/signup/', email_views.disabled_social_operation, name='socialaccount_signup'),
    path('accounts/auth/', include('allauth.urls')),
    
    # Your App routes
    path('accounts/', include('accounts.urls')),
    path('meetings/', include('meetings.urls')),
]

# Serve media files (PNG signatures) during development
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
