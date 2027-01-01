from django.urls import path

from menu import team

app_name = "team"

urlpatterns = [
    path("", team.home, name="home"),
    path("auth/line/", team.auth_line, name="auth-line"),
    path("link/<str:token>/", team.link, name="link"),
    path("income/", team.income, name="income"),
    path("income/<int:pk>/", team.income, name="income-edit"),
    path("income/<int:pk>/detail/", team.income_detail, name="income-detail"),
    path("prep/", team.prep, name="prep"),
    path("prep/<int:pk>/delivered/", team.delivered, name="delivered"),
    path("expense/", team.expense, name="expense"),
    path("expense/<int:pk>/", team.expense, name="expense-edit"),
    path("expense/<int:pk>/detail/", team.expense_detail, name="expense-detail"),
    path("receipt/<int:pk>/", team.receipt, name="receipt"),
    path("receipt/<int:pk>/all/", team.receipts, name="receipts"),
    path("receipt/photo/<int:pk>/", team.receipt_photo, name="receipt_photo"),
    path("delete/<str:kind>/<int:pk>/", team.delete, name="delete"),
    path("mine/", team.mine, name="mine"),
    path("shop/", team.shop, name="shop"),
    path("review/", team.review, name="review"),
    path("ledger/", team.ledger, name="ledger"),
    path("close/", team.close, name="close"),
    path("split/", team.split_view, name="split"),
    path("reports/", team.reports, name="reports"),
    path("reports/<str:ym>/", team.report, name="report"),
    path("tax/", team.tax, name="tax"),
    path("summary/", team.summary, name="summary"),
    path("summary/<str:page>/", team.summary, name="summary_page"),
    path("capital/", team.capital, name="capital"),
    path("capital/<int:pk>/slip/", team.capital_slip, name="capital_slip"),
    path("order/<int:pk>/slip/", team.order_slip, name="order_slip"),
    path("order/photo/<int:pk>/", team.order_photo, name="order_photo"),
    path("bill/<int:pk>/pay/", team.bill_pay, name="bill-pay"),
    path("members/", team.members, name="members"),
]
