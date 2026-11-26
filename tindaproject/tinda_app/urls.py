from django.urls import path
from django.contrib.auth import views as auth_views
from . import views

urlpatterns = [
    # Login, logout, register
    path('', views.index, name='index'),
    path('login/', auth_views.LoginView.as_view(template_name='index.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('register/', views.register, name='register'),

    # Dashboard and calculator
    path('landing/', views.landing, name='landing'),
    path('calculator/', views.calculator, name='calculator'),

    # Customer ledger
    path('ledger/', views.ledger, name='ledger'),
    path('ledger/add/', views.add_utang, name='add_utang'),
    path('ledger/pay/', views.record_payment, name='record_payment'),

    # Inventory management
    path('inventory/', views.inventory, name='inventory'),
    path('inventory/save/', views.save_product, name='save_product'),
    path('inventory/sale/', views.record_sale, name='record_sale'),
    path('inventory/delete/', views.delete_product, name='delete_product'),

    # Transactions (history of sales, utang and payments)
    path('transactions/', views.transactions, name='transactions'),

    # Sales page and sales analytics
    path('sales/', views.sales, name='sales'),
    path('sales/analytics/', views.sales_analytics, name='sales_analytics'),

    # Forgot password
    path('forgot-password/', auth_views.PasswordResetView.as_view(
        template_name='forget_pass/forget_password.html',
        email_template_name='forget_pass/pass_reset_email.txt',
        subject_template_name='forget_pass/pass_reset_subject.txt',
    ), name='password_reset'),

    path('forgot-password/sent/', auth_views.PasswordResetDoneView.as_view(
        template_name='forget_pass/forget_pass_sent.html',
    ), name='password_reset_done'),

    path('reset/<uidb64>/<token>/', auth_views.PasswordResetConfirmView.as_view(
        template_name='forget_pass/reset_pass.html',
    ), name='password_reset_confirm'),

    path('reset/done/', auth_views.PasswordResetCompleteView.as_view(
        template_name='forget_pass/reset_pass_done.html',
    ), name='password_reset_complete'),
]