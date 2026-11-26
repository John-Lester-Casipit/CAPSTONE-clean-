from django.conf import settings
from django.db import models
from django.utils import timezone

# A product with this many pieces or fewer is flagged as "low stock"
LOW_STOCK_LEVEL = 5


# ---------- Customer ledger ----------

class LedgerCustomer(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                              related_name='ledger_customers')
    name = models.CharField(max_length=100)
    balance = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    @property
    def is_paid(self):
        return self.balance <= 0

    def __str__(self):
        return self.name


class LedgerEntry(models.Model):
    UTANG = 'utang'
    PAYMENT = 'payment'
    KIND_CHOICES = [(UTANG, 'Utang'), (PAYMENT, 'Payment')]

    customer = models.ForeignKey(LedgerCustomer, on_delete=models.CASCADE,
                                 related_name='entries')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    balance_after = models.DecimalField(max_digits=10, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


# ---------- Inventory management ----------

class InventoryProduct(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                              related_name='inventory_products')
    name = models.CharField(max_length=100)
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)    # puhunan per piece
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)   # selling price per piece
    quantity = models.PositiveIntegerField(default=0)                          # pieces in stock
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    category = models.CharField(max_length=20, default="essentials")

    class Meta:
        ordering = ['name']

    @property
    def is_out(self):
        return self.quantity <= 0

    @property
    def is_low(self):
        return 0 < self.quantity <= LOW_STOCK_LEVEL

    def __str__(self):
        return self.name


class InventorySale(models.Model):
    CASH = 'cash'
    UTANG = 'utang'
    PAYMENT_CHOICES = [(CASH, 'Cash'), (UTANG, 'Utang')]

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                              related_name='inventory_sales')
    # The product can be deleted later, so its name and prices are copied here
    product = models.ForeignKey(InventoryProduct, null=True, blank=True,
                                on_delete=models.SET_NULL, related_name='sales')
    product_name = models.CharField(max_length=100)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    payment_type = models.CharField(max_length=10, choices=PAYMENT_CHOICES, default=CASH)
    customer = models.ForeignKey(LedgerCustomer, null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name='inventory_sales')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.quantity} x {self.product_name}"


# ---------- Transactions ----------

class Transaction(models.Model):
    TYPE_CHOICES = [("sale", "Sale"), ("utang", "Utang"), ("payment", "Payment")]
    PAYMENT_CHOICES = [("cash", "Cash"), ("gcash", "GCash"), ("utang", "Utang")]

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="transactions")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    payment = models.CharField(max_length=10, choices=PAYMENT_CHOICES, default="cash")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    customer = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=255, blank=True)


class TransactionItem(models.Model):
    transaction = models.ForeignKey(Transaction, on_delete=models.CASCADE, related_name="items")
    name = models.CharField(max_length=120)
    qty = models.PositiveIntegerField(default=1)
    price = models.DecimalField(max_digits=10, decimal_places=2)

    @property
    def subtotal(self):
        return self.qty * self.price
