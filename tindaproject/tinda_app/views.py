import logging
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Count, DecimalField, F, Sum
from django.db.models.functions import TruncDate
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .forms import RegisterForm
from .models import (
    LOW_STOCK_LEVEL,
    InventoryProduct,
    InventorySale,
    LedgerCustomer,
    LedgerEntry,
)

log = logging.getLogger(__name__)

MAX_AMOUNT = Decimal("99999999.99")  # fits the DecimalField(max_digits=10, decimal_places=2)
MAX_QTY = 1_000_000
MONEY = DecimalField(max_digits=16, decimal_places=2)


# ---------- helpers ----------

def parse_money(value):
    """Turn text like '12.5' or '1,200' into Decimal. Returns None if it is not a valid number."""
    try:
        text = str(value).replace(",", "").replace("₱", "").strip()
        amount = Decimal(text)
        if not amount.is_finite():  # rejects 'NaN' and 'Infinity'
            return None
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def parse_int(value):
    """Turn text like '12' into 12. Returns None if it is not a whole number."""
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def clean_name(value):
    """Trim a name and collapse repeated spaces, so 'Juan  Cruz' and 'Juan Cruz' match."""
    return " ".join(str(value).split())


def _total(qs):
    """Sum of the 'amount' field, or 0 if there are no rows."""
    return qs.aggregate(t=Sum("amount"))["t"] or Decimal("0")


def _cost_sum():
    """Total puhunan of the pieces sold (unit cost x quantity)."""
    return Sum(F("quantity") * F("unit_cost"), output_field=MONEY)


def _percent(part, whole):
    return round(part / whole * 100, 1) if whole else Decimal("0")


# ---------- login page ----------

def index(request):
    if request.user.is_authenticated:
        return redirect("landing")
    return render(request, "index.html", {"form": AuthenticationForm()})


# ---------- register page ----------

def register(request):
    if request.user.is_authenticated:
        return redirect("landing")
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)   # sign them in right away
            return redirect("landing")
    else:
        form = RegisterForm()
    return render(request, "base.html", {"form": form})


# ---------- dashboard (landing) ----------

def _sales_summary(user, days=7):
    """Sales totals, cash/utang split, and a per-day revenue/tubo series for the dashboard."""
    zero = Decimal("0")
    today = timezone.localdate()
    sales = InventorySale.objects.filter(
        owner=user, created_at__date__gte=today - timedelta(days=days - 1)
    )

    t = sales.aggregate(revenue=Sum("total"), cost=_cost_sum(), count=Count("id"))
    revenue, cost = t["revenue"] or zero, t["cost"] or zero

    by_payment = {
        r["payment_type"]: r["amount"]
        for r in sales.order_by().values("payment_type").annotate(amount=Sum("total"))
    }
    cash = by_payment.get(InventorySale.CASH, zero)
    utang = by_payment.get(InventorySale.UTANG, zero)

    per_day = {
        r["day"]: r
        for r in sales.order_by().annotate(day=TruncDate("created_at"))
        .values("day").annotate(revenue=Sum("total"), cost=_cost_sum())
    }

    series = []
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        row = per_day.get(day)
        day_revenue = row["revenue"] if row else zero
        series.append({
            "label": day.strftime("%a"),
            "revenue": day_revenue,
            "tubo": day_revenue - row["cost"] if row else zero,
        })
    peak = max([d["revenue"] for d in series] + [Decimal("1")])
    for d in series:
        d["revenue_h"] = int(d["revenue"] / peak * 100)
        d["tubo_h"] = int(max(d["tubo"], zero) / peak * 100)

    return {
        "count": t["count"],
        "revenue": revenue,
        "tubo": revenue - cost,
        "cash": cash,
        "utang": utang,
        "cash_pct": int(cash / revenue * 100) if revenue else 0,
        "series": series,
    }


@login_required
def landing(request):
    # Only this user's data
    customers = LedgerCustomer.objects.filter(owner=request.user)
    entries = LedgerEntry.objects.filter(customer__owner=request.user)

    # Totals for the donut chart
    total_owed = customers.filter(balance__gt=0).aggregate(t=Sum("balance"))["t"] or Decimal("0")
    total_utang = _total(entries.filter(kind=LedgerEntry.UTANG))
    total_paid = _total(entries.filter(kind=LedgerEntry.PAYMENT))

    collected_pct = int(total_paid / total_utang * 100) if total_utang else 0
    collected_pct = min(collected_pct, 100)

    # Last 7 days for the bar graph
    today = timezone.localdate()
    week = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        day_entries = entries.filter(created_at__date=day)
        week.append({
            "label": day.strftime("%a"),
            "utang": _total(day_entries.filter(kind=LedgerEntry.UTANG)),
            "paid": _total(day_entries.filter(kind=LedgerEntry.PAYMENT)),
        })

    # Bar heights as a percent of the busiest day
    peak = max([max(d["utang"], d["paid"]) for d in week] + [Decimal("1")])
    for d in week:
        d["utang_h"] = int(d["utang"] / peak * 100)
        d["paid_h"] = int(d["paid"] / peak * 100)

    context = {
        "total_owed": total_owed,
        "total_utang": total_utang,
        "total_paid": total_paid,
        "collected_pct": collected_pct,
        "week": week,
        "sales": _sales_summary(request.user, days=7),
    }
    return render(request, "landing.html", context)


# ---------- main calculator ----------

CENT = Decimal("0.01")

# key: (label shown in the dropdown, markup %). None = the owner types their own markup.
MARKUP_CATEGORIES = {
    "essentials": ("Fast-Moving / Essentials (12%)", Decimal("12")),
    "snacks": ("Snacks / Candy (20%)", Decimal("20")),
    "drinks": ("Drinks / Softdrinks (15%)", Decimal("15")),
    "cigarettes": ("Cigarettes (8%)", Decimal("8")),
    "fresh": ("Fresh / Frozen / Ice (25%)", Decimal("25")),
    "custom": ("Custom markup", None),
}

# Round the price UP to this step. None = exact (to the centavo).
ROUNDING_STEPS = {"1": Decimal("1"), "0.5": Decimal("0.5"), "0.25": Decimal("0.25"), "exact": None}


def _compute_price(data):
    """Work out the selling price and tubo for one item. Returns (result, error)."""
    category = MARKUP_CATEGORIES.get(data["category"])
    if category is None:
        return None, "Choose a category."
    target = category[1]
    if target is None:
        target = parse_money(data["custom"])
        if target is None or target < 0 or target > 1000:
            return None, "Enter a custom markup between 0 and 1,000%."

    cost = parse_money(data["cost"])
    if cost is None or cost <= 0 or cost > MAX_AMOUNT:
        return None, "Puhunan must be a valid amount greater than 0."
    extra = parse_money(data["extra"] or "0")
    if extra is None or extra < 0 or extra > MAX_AMOUNT:
        return None, "Dagdag gastos must be a valid amount of 0 or more."

    # Pack: turn the pack price into a cost per piece. Kilo and liter: the price you typed is already per kilo / per liter.
    if data["by_pack"]:
        pieces = parse_int(data["pieces"])
        if pieces is None or not 1 <= pieces <= MAX_QTY:
            return None, "Enter how many pieces are in the pack (1 or more)."
        # Dagdag gastos for a pack covers the whole pack, so split it across the pieces too
        cost = (cost + extra) / pieces
        extra = Decimal("0")
    total_cost = cost.quantize(CENT, rounding=ROUND_HALF_UP) + extra
    if total_cost <= 0:
        return None, "That works out to less than ₱0.01 per piece. Check your numbers."

    # Price = cost + markup, rounded UP so you never sell below your target
    exact = (total_cost * (1 + target / 100)).quantize(CENT, rounding=ROUND_CEILING)
    step = ROUNDING_STEPS[data["rounding"]]
    price = exact if step is None else (exact / step).to_integral_value(rounding=ROUND_CEILING) * step
    price = price.quantize(CENT)
    tubo = price - total_cost

    result = {
        "price": price,
        "exact": exact,
        "cost": total_cost,
        "tubo": tubo,
        "markup": tubo / total_cost * 100,
        "margin": tubo / price * 100,
        "target": target,
        "day": None,
    }

    # Optional: tubo per day / week / month
    if data["daily"]:
        daily = parse_int(data["daily"])
        if daily is None or not 0 <= daily <= MAX_QTY:
            return None, "Benta kada araw must be a whole number of 0 or more."
        result.update(day=tubo * daily, week=tubo * daily * 7, month=tubo * daily * 30)
    return result, None


@login_required
def calculator(request):
    data = {"rounding": "1"}
    result = None
    error = None
    # Only this user's products that are still waiting for a selling price
    products = InventoryProduct.objects.filter(owner=request.user, price__lte=0).order_by("name")

    if request.method == "POST":
        fields = ("item", "category", "custom", "cost", "extra", "pieces", "daily", "rounding")
        data = {k: request.POST.get(k, "").strip() for k in fields}
        data["item"] = clean_name(data["item"])[:100]

        # Only one way of buying can be chosen: piece, pack, kilo, or liter
        mode = request.POST.get("buy_mode", "piece")
        data["by_pack"] = mode == "pack"
        data["by_kilo"] = mode == "kilo"
        data["by_liter"] = mode == "liter"

        if data["rounding"] not in ROUNDING_STEPS:
            data["rounding"] = "1"
        # The product must be one of yours that has no selling price yet.
        # Its category (set in Inventory) decides the markup automatically.
        product = next((p for p in products if p.name == data["item"]), None)
        if product is None:
            error = "Choose a product that is waiting for a selling price."
        else:
            data["category"] = product.category
            data["category_label"] = MARKUP_CATEGORIES.get(product.category, ("", None))[0]
            result, error = _compute_price(data)

            # "Save price to product" button: store the calculated price in the inventory
            if result and not error and request.POST.get("action") == "save":
                product.cost = result["cost"]      # puhunan per piece, from the calculator
                product.price = result["price"]
                product.save(update_fields=["cost", "price", "updated_at"])
                messages.success(
                    request,
                    f"Saved {product.name}: puhunan ₱{result['cost']:,.2f}, selling price ₱{result['price']:,.2f}.",
                )
                return redirect("calculator")

    context = {
        "data": data,
        "products": products,
        "result": result,
        "error": error,
        "categories": [(key, label) for key, (label, _) in MARKUP_CATEGORIES.items()],
    }
    return render(request, "main_calcu.html", context)


# ---------- customer ledger (utang) ----------

@login_required
def ledger(request):
    customers = LedgerCustomer.objects.filter(owner=request.user)
    owing = customers.filter(balance__gt=0)
    total_owed = owing.aggregate(t=Sum("balance"))["t"] or Decimal("0")
    entries = (
        LedgerEntry.objects.filter(customer__owner=request.user)
        .select_related("customer")[:50]
    )
    context = {
        "customers": customers,
        "owing": owing,
        "total_owed": total_owed,
        "entries": entries,
    }
    return render(request, "ledger.html", context)


@login_required
@require_POST
def add_utang(request):
    name = clean_name(request.POST.get("name", ""))
    amount = parse_money(request.POST.get("amount", ""))

    if not name or len(name) > 100:
        messages.error(request, "Enter a customer name (up to 100 characters).")
        return redirect("ledger")
    if amount is None or amount <= 0 or amount > MAX_AMOUNT:
        messages.error(request, "Enter a valid utang amount greater than 0.")
        return redirect("ledger")

    with transaction.atomic():
        customer = (
            LedgerCustomer.objects.select_for_update()
            .filter(owner=request.user, name__iexact=name)
            .first()
        )
        if customer is None:
            customer = LedgerCustomer.objects.create(owner=request.user, name=name, balance=0)

        new_balance = customer.balance + amount
        if new_balance > MAX_AMOUNT:
            messages.error(request, "That amount is too large for this customer's balance.")
            return redirect("ledger")

        customer.balance = new_balance
        customer.save(update_fields=["balance"])
        LedgerEntry.objects.create(
            customer=customer,
            kind=LedgerEntry.UTANG,
            amount=amount,
            balance_after=new_balance,
        )

    messages.success(request, f"Saved utang of ₱{amount:,.2f} for {customer.name}.")
    return redirect("ledger")


@login_required
@require_POST
def record_payment(request):
    amount = parse_money(request.POST.get("amount", ""))
    customer_id = parse_int(request.POST.get("customer", ""))

    if customer_id is None:
        messages.error(request, "Choose a customer.")
        return redirect("ledger")
    if amount is None or amount <= 0:
        messages.error(request, "Enter a valid payment amount greater than 0.")
        return redirect("ledger")

    with transaction.atomic():
        customer = (
            LedgerCustomer.objects.select_for_update()
            .filter(pk=customer_id, owner=request.user)
            .first()
        )
        if customer is None:
            messages.error(request, "That customer was not found.")
            return redirect("ledger")
        if amount > customer.balance:
            messages.error(
                request,
                f"Payment can't be more than what {customer.name} owes (₱{customer.balance:,.2f}).",
            )
            return redirect("ledger")

        new_balance = customer.balance - amount
        customer.balance = new_balance
        customer.save(update_fields=["balance"])
        LedgerEntry.objects.create(
            customer=customer,
            kind=LedgerEntry.PAYMENT,
            amount=amount,
            balance_after=new_balance,
        )

    messages.success(request, f"Saved payment of ₱{amount:,.2f} from {customer.name}.")
    return redirect("ledger")


# ---------- inventory management ----------

def _stock_warning(request, product):
    """Show a low-stock / out-of-stock alert for one product, if needed."""
    if product.quantity <= 0:
        messages.warning(request, f"{product.name} is now out of stock.")
    elif product.quantity <= LOW_STOCK_LEVEL:
        messages.warning(request, f"Low stock: {product.name} has only {product.quantity} left.")


@login_required
def inventory(request):
    """Inventory page: product list, add/edit form, record-sale form, delete confirmation."""
    products = list(InventoryProduct.objects.filter(owner=request.user))

    # Edit mode: /inventory/?edit=<id>
    edit_product = None
    edit_id = request.GET.get("edit")
    if edit_id:
        edit_product = next((p for p in products if str(p.pk) == edit_id), None)
        if edit_product is None:
            messages.error(request, "That product was not found.")

    # Delete confirmation: /inventory/?delete=<id>
    delete_product_obj = None
    delete_id = request.GET.get("delete")
    if delete_id:
        delete_product_obj = next((p for p in products if str(p.pk) == delete_id), None)
        if delete_product_obj is None:
            messages.error(request, "That product was not found.")

    needs_restock = [p for p in products if p.quantity <= LOW_STOCK_LEVEL]
    stock_value = sum((p.cost * p.quantity for p in products), Decimal("0"))

    context = {
        "products": products,
        "sellable": [p for p in products if p.quantity > 0 and p.price > 0],
        "needs_restock": needs_restock,
        "product_count": len(products),
        "low_count": sum(1 for p in products if p.is_low),
        "out_count": sum(1 for p in products if p.is_out),
        "stock_value": stock_value,
        "low_level": LOW_STOCK_LEVEL,
        "edit_product": edit_product,
        "delete_product": delete_product_obj,
        "sales": InventorySale.objects.filter(owner=request.user)[:10],
        "customers": LedgerCustomer.objects.filter(owner=request.user),
        "categories": [(key, label) for key, (label, _) in MARKUP_CATEGORIES.items()],
    }
    return render(request, "inventory.html", context)


@login_required
@require_POST
def save_product(request):
    """Add a new product, or update an existing one (when product_id is sent)."""
    # Which product are we editing? (blank = adding a new one)
    editing = None
    raw_id = request.POST.get("product_id", "").strip()
    if raw_id:
        pid = parse_int(raw_id)
        editing = InventoryProduct.objects.filter(pk=pid, owner=request.user).first() if pid else None
        if editing is None:
            messages.error(request, "That product was not found.")
            return redirect("inventory")

    def back():
        if editing:
            return redirect(f"{reverse('inventory')}?edit={editing.pk}")
        return redirect("inventory")

    name = clean_name(request.POST.get("name", ""))
    quantity = parse_int(request.POST.get("quantity", ""))
    category = request.POST.get("category", "essentials")

    if not name or len(name) > 100:
        messages.error(request, "Enter a product name (up to 100 characters).")
        return back()
    if category not in MARKUP_CATEGORIES:
        messages.error(request, "Choose a category for the product.")
        return back()
    if quantity is None or quantity < 0 or quantity > MAX_QTY:
        messages.error(request, f"Quantity must be a whole number from 0 to {MAX_QTY:,}.")
        return back()

    duplicate = InventoryProduct.objects.filter(owner=request.user, name__iexact=name)
    if editing:
        duplicate = duplicate.exclude(pk=editing.pk)
    if duplicate.exists():
        hint = "" if editing else " Use Edit on that product to change it."
        messages.error(request, f"You already have a product named {name}.{hint}")
        return back()

    if editing:
        editing.name = name
        editing.quantity = quantity
        editing.category = category
        if request.POST.get("reset_price") == "1":
            editing.price = Decimal("0")   # back to "waiting for a selling price"
        editing.save()
        product = editing
        messages.success(request, f"Updated {product.name}.")
    else:
        product = InventoryProduct.objects.create(
            owner=request.user, name=name, cost=Decimal("0"), price=Decimal("0"), quantity=quantity, category=category
        )
        messages.success(
            request,
            f"Added {product.name} to your inventory. Set its puhunan and selling price in the Main calculator.",
        )

    if 0 < product.price < product.cost:
        messages.warning(
            request,
            f"The selling price of {product.name} is lower than its puhunan, so you lose money on each piece.",
        )
    _stock_warning(request, product)
    return redirect("inventory")


@login_required
@require_POST
def record_sale(request):
    """Record a sale. Checks stock first. Utang sales also add an entry to the customer ledger."""
    back = "sales" if request.POST.get("next") == "sales" else "inventory"  # return to the page the form was on
    product_id = parse_int(request.POST.get("product", ""))
    quantity = parse_int(request.POST.get("quantity", ""))
    payment = request.POST.get("payment", InventorySale.CASH)
    customer_name = clean_name(request.POST.get("customer_name", ""))

    if product_id is None:
        messages.error(request, "Choose a product to sell.")
        return redirect(back)
    if quantity is None or quantity < 1 or quantity > MAX_QTY:
        messages.error(request, "Quantity sold must be a whole number of 1 or more.")
        return redirect(back)
    if payment not in (InventorySale.CASH, InventorySale.UTANG):
        payment = InventorySale.CASH
    if payment == InventorySale.UTANG and (not customer_name or len(customer_name) > 100):
        messages.error(request, "Enter the customer's name (up to 100 characters) for an utang sale.")
        return redirect(back)

    with transaction.atomic():
        product = (
            InventoryProduct.objects.select_for_update()
            .filter(pk=product_id, owner=request.user)
            .first()
        )
        if product is None:
            messages.error(request, "That product was not found.")
            return redirect(back)

        # Has the selling price been set in the Main calculator?
        if product.price <= 0:
            messages.error(
                request,
                f"{product.name} has no selling price yet. Set it in the Main calculator first.",
            )
            return redirect(back)

        # Sufficient stock?  NO -> show stock error, try again
        if quantity > product.quantity:
            if product.quantity == 0:
                messages.error(request, f"{product.name} is out of stock.")
            else:
                messages.error(
                    request,
                    f"Not enough stock. You only have {product.quantity} of {product.name}, "
                    f"but tried to sell {quantity}.",
                )
            return redirect(back)

        total = product.price * quantity
        if total > MAX_AMOUNT:
            messages.error(request, "That sale total is too large. Sell fewer pieces at a time.")
            return redirect(back)

        # Utang sale: check the customer's new balance BEFORE changing anything
        customer = None
        new_balance = None
        if payment == InventorySale.UTANG:
            customer = (
                LedgerCustomer.objects.select_for_update()
                .filter(owner=request.user, name__iexact=customer_name)
                .first()
            )
            new_balance = (customer.balance if customer else Decimal("0")) + total
            if new_balance > MAX_AMOUNT:
                messages.error(request, "That amount is too large for this customer's utang balance.")
                return redirect(back)
            if customer is None:
                customer = LedgerCustomer.objects.create(
                    owner=request.user, name=customer_name, balance=0
                )

        # Save sale and update stock
        product.quantity -= quantity
        product.save(update_fields=["quantity", "updated_at"])
        InventorySale.objects.create(
            owner=request.user,
            product=product,
            product_name=product.name,
            quantity=quantity,
            unit_price=product.price,
            unit_cost=product.cost,
            total=total,
            payment_type=payment,
            customer=customer,
        )

        # Utang sale: add ledger entry
        if customer is not None:
            customer.balance = new_balance
            customer.save(update_fields=["balance"])
            LedgerEntry.objects.create(
                customer=customer,
                kind=LedgerEntry.UTANG,
                amount=total,
                balance_after=new_balance,
            )

    if customer is not None:
        messages.success(
            request,
            f"Sold {quantity} x {product.name} for ₱{total:,.2f}. Added to {customer.name}'s utang.",
        )
    else:
        messages.success(request, f"Sold {quantity} x {product.name} for ₱{total:,.2f} (cash).")
    _stock_warning(request, product)
    return redirect(back)


@login_required
@require_POST
def delete_product(request):
    """Remove a product. Only works from the 'Confirm delete?' step."""
    pid = parse_int(request.POST.get("product_id", ""))
    product = InventoryProduct.objects.filter(pk=pid, owner=request.user).first() if pid else None

    if product is None:
        messages.error(request, "That product was not found.")
        return redirect("inventory")
    if request.POST.get("confirm") != "yes":
        return redirect(f"{reverse('inventory')}?delete={product.pk}")

    name = product.name
    product.delete()
    messages.success(request, f"Removed {name} from your inventory. Past sales are kept in the history.")
    return redirect("inventory")


# ---------- transactions (history of sales, utang and payments) ----------

TRANSACTION_TYPES = [("sale", "Sale"), ("utang", "Utang"), ("payment", "Payment")]
PAYMENT_METHODS = [("cash", "Cash"), ("utang", "Utang")]
TRANSACTIONS_PER_PAGE = 10
SAME_ACTION_WINDOW = timedelta(seconds=5)  # an utang sale saves its sale and ledger entry together

# What each Type filter keeps. An utang sale counts as both a sale and utang.
TYPE_TESTS = {
    "sale": lambda row: row["type"] == "sale" or row["from_sale"],
    "utang": lambda row: row["payment"] == "utang",
    "payment": lambda row: row["type"] == "payment",
}


def _parse_filter_date(value, label, errors):
    """Return a date, or None (and add an error message) if the text is not a real date."""
    if not value:
        return None
    try:
        parsed = parse_date(value)  # raises ValueError for dates like 2026-02-31
    except ValueError:
        parsed = None
    if parsed is None:
        errors.append(f"{label} is not a valid date.")
    return parsed


def _sale_item(sale):
    return {
        "name": sale.product_name,
        "qty": sale.quantity,
        "price": sale.unit_price,
        "subtotal": sale.total,
    }


def _sale_to_row(sale):
    is_utang = sale.payment_type == InventorySale.UTANG
    return {
        "pk": f"S{sale.pk}",
        "type": "sale",
        "get_type_display": "Sale",
        "created_at": sale.created_at,
        "amount": sale.total,
        "payment": "utang" if is_utang else "cash",
        "get_payment_display": "Utang" if is_utang else "Cash",
        "customer": sale.customer.name if sale.customer else "",
        "note": "",
        "from_sale": False,
        "items": [_sale_item(sale)],
    }


def _ledger_entry_to_row(entry, sale=None):
    """One row per ledger entry. If it came from an utang sale, the sold item is attached."""
    is_utang = entry.kind == LedgerEntry.UTANG
    label = "Payment"
    if is_utang:
        label = "Utang sale" if sale else "Utang"
    return {
        "pk": f"L{entry.pk}",
        "type": "utang" if is_utang else "payment",
        "get_type_display": label,
        "created_at": entry.created_at,
        "amount": entry.amount,
        "payment": "utang" if is_utang else "cash",
        "get_payment_display": "Utang" if is_utang else "Cash",
        "customer": entry.customer.name,
        "note": f"Balance after: ₱{entry.balance_after:,.2f}",
        "from_sale": sale is not None,
        "items": [_sale_item(sale)] if sale else [],
    }


def _find_utang_sale(entry, utang_sales):
    """An utang sale also writes a ledger entry. Return that sale (or None) for this entry."""
    if entry.kind != LedgerEntry.UTANG:
        return None
    for sale in utang_sales:
        if (
            sale.customer_id == entry.customer_id
            and sale.total == entry.amount
            and abs(sale.created_at - entry.created_at) <= SAME_ACTION_WINDOW
        ):
            return sale
    return None


def _row_matches(row, text):
    words = [row["customer"], row["note"], *(item["name"] for item in row["items"])]
    return text in " ".join(words).lower()


@login_required
def transactions(request):
    filters = {key: request.GET.get(key, "").strip()[:80] for key in ("q", "type", "payment", "start", "end")}
    errors = []

    if filters["type"] and filters["type"] not in dict(TRANSACTION_TYPES):
        errors.append("That transaction type doesn't exist, so all types are shown.")
        filters["type"] = ""
    if filters["payment"] and filters["payment"] not in dict(PAYMENT_METHODS):
        errors.append("That payment method doesn't exist, so all methods are shown.")
        filters["payment"] = ""

    start = _parse_filter_date(filters["start"], "From date", errors)
    end = _parse_filter_date(filters["end"], "To date", errors)
    if start and end and start > end:
        errors.append("The From date was after the To date, so we swapped them.")
        start, end = end, start
        filters["start"], filters["end"] = start.isoformat(), end.isoformat()

    context = {
        "types": TRANSACTION_TYPES,
        "payments": PAYMENT_METHODS,
        "filters": filters,
        "has_filters": any(filters.values()),
        "form_errors": errors,
        "rows": [],
        "page_obj": None,
        "querystring": "",
        "load_error": False,
        "summary": {"count": 0, "sales": Decimal("0"), "utang": Decimal("0"), "payments": Decimal("0")},
    }

    try:
        # Only this user's data, limited to the date range
        sales = InventorySale.objects.filter(owner=request.user).select_related("customer")
        entries = LedgerEntry.objects.filter(customer__owner=request.user).select_related("customer")
        if start:
            sales = sales.filter(created_at__date__gte=start)
            entries = entries.filter(created_at__date__gte=start)
        if end:
            sales = sales.filter(created_at__date__lte=end)
            entries = entries.filter(created_at__date__lte=end)
        sales = list(sales)
        entries = list(entries)
    except DatabaseError:
        log.exception("Could not load transactions for user %s", request.user.pk)
        context["load_error"] = True
        return render(request, "transactions.html", context)

    # Every ledger entry becomes a row. Utang sales are matched to their entry, so each shows once.
    utang_sales = [s for s in sales if s.payment_type == InventorySale.UTANG]
    matched_sale_ids = set()
    rows = []
    for entry in entries:
        # Only offer sales that are not already matched, so two look-alike entries can't claim the same sale
        free_sales = [s for s in utang_sales if s.pk not in matched_sale_ids]
        sale = _find_utang_sale(entry, free_sales)
        if sale:
            matched_sale_ids.add(sale.pk)
        rows.append(_ledger_entry_to_row(entry, sale))
    # Cash sales are not in the ledger. Also keep any utang sale that has no ledger entry.
    rows += [
        _sale_to_row(s) for s in sales
        if s.payment_type != InventorySale.UTANG or s.pk not in matched_sale_ids
    ]

    # Type, payment and search filters
    if filters["type"]:
        rows = [r for r in rows if TYPE_TESTS[filters["type"]](r)]
    if filters["payment"]:
        rows = [r for r in rows if r["payment"] == filters["payment"]]
    if filters["q"]:
        rows = [r for r in rows if _row_matches(r, filters["q"].lower())]
    rows.sort(key=lambda r: (r["created_at"], r["pk"]), reverse=True)

    zero = Decimal("0")
    context["summary"] = {
        "count": len(rows),
        "sales": sum((r["amount"] for r in rows if TYPE_TESTS["sale"](r)), zero),
        "utang": sum((r["amount"] for r in rows if TYPE_TESTS["utang"](r)), zero),
        "payments": sum((r["amount"] for r in rows if TYPE_TESTS["payment"](r)), zero),
    }

    page_obj = Paginator(rows, TRANSACTIONS_PER_PAGE).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    context.update(page_obj=page_obj, rows=list(page_obj), querystring=params.urlencode())
    return render(request, "transactions.html", context)


# ---------- sales analytics ----------

ANALYTICS_PERIODS = [("7", "Last 7 days"), ("30", "Last 30 days"), ("all", "All time")]


@login_required
def sales_analytics(request):
    period = request.GET.get("period", "7")
    if period not in dict(ANALYTICS_PERIODS):
        period = "7"
    days = None if period == "all" else int(period)
    chart_days = days or 30  # "All time" still draws the last 30 days
    today = timezone.localdate()
    zero = Decimal("0")

    context = {"period": period, "periods": ANALYTICS_PERIODS, "has_sales": False, "load_error": False}
    try:
        all_sales = InventorySale.objects.filter(owner=request.user)   # only this user's sales
        sales = all_sales
        if days:
            sales = sales.filter(created_at__date__gte=today - timedelta(days=days - 1))

        t = sales.aggregate(revenue=Sum("total"), cost=_cost_sum(), units=Sum("quantity"), count=Count("id"))
        if not t["count"]:
            return render(request, "sales_analytics.html", context)

        by_payment = {
            r["payment_type"]: r["amount"]
            for r in sales.order_by().values("payment_type").annotate(amount=Sum("total"))
        }
        products = [
            {"name": r["product_name"], "units": r["units"], "revenue": r["revenue"], "tubo": r["revenue"] - r["cost"]}
            for r in sales.order_by().values("product_name")
            .annotate(units=Sum("quantity"), revenue=Sum("total"), cost=_cost_sum())
        ]
        per_day = {
            r["day"]: r
            for r in all_sales.filter(created_at__date__gte=today - timedelta(days=chart_days - 1))
            .order_by().annotate(day=TruncDate("created_at")).values("day")
            .annotate(revenue=Sum("total"), cost=_cost_sum())
        }
        previous = None
        if days:  # the same number of days just before this period, for the comparison
            previous = all_sales.filter(
                created_at__date__gte=today - timedelta(days=2 * days - 1),
                created_at__date__lt=today - timedelta(days=days - 1),
            ).aggregate(r=Sum("total"))["r"]
    except DatabaseError:
        log.exception("Could not load sales analytics for user %s", request.user.pk)
        context["load_error"] = True
        return render(request, "sales_analytics.html", context)

    revenue, cost = t["revenue"] or zero, t["cost"] or zero
    tubo = revenue - cost

    # Bar graph: one entry per day, empty days count as 0
    series = []
    for i in range(chart_days - 1, -1, -1):
        day = today - timedelta(days=i)
        row = per_day.get(day)
        day_revenue = row["revenue"] if row else zero
        series.append({
            "date": day,
            "label": day.strftime("%a") if chart_days <= 7 else str(day.day),
            "revenue": day_revenue,
            "tubo": day_revenue - row["cost"] if row else zero,
        })
    peak = max([d["revenue"] for d in series] + [Decimal("1")])
    for d in series:
        d["revenue_h"] = int(d["revenue"] / peak * 100)
        d["tubo_h"] = int(max(d["tubo"], zero) / peak * 100)

    context.update(
        has_sales=True,
        totals={
            "revenue": revenue,
            "tubo": tubo,
            "margin": _percent(tubo, revenue),
            "units": t["units"] or 0,
            "count": t["count"],
            "average": (revenue / t["count"]).quantize(Decimal("0.01")),
        },
        change=_percent(revenue - previous, previous) if previous else None,
        cash=by_payment.get(InventorySale.CASH, zero),
        utang=by_payment.get(InventorySale.UTANG, zero),
        cash_pct=int(by_payment.get(InventorySale.CASH, zero) / revenue * 100) if revenue else 0,
        top_products=sorted(products, key=lambda p: p["revenue"], reverse=True)[:5],
        best_seller=max(products, key=lambda p: p["units"]),
        top_earner=max(products, key=lambda p: p["tubo"]),
        series=series,
        best_day=max(series, key=lambda d: d["revenue"]),
        chart_days=chart_days,
    )
    return render(request, "sales_analytics.html", context)


# ---------- sales page (sales.html) ----------

@login_required
def sales(request):
    """Sales page: record a sale, see totals and charts, and the latest sales."""
    today = timezone.localdate()
    mine = InventorySale.objects.filter(owner=request.user)
    context = {
        "sellable": InventoryProduct.objects.filter(
            owner=request.user, quantity__gt=0, price__gt=0
        ).order_by("name"),
        "summary": _sales_summary(request.user, days=7),
        "today_total": mine.filter(created_at__date=today).aggregate(t=Sum("total"))["t"] or Decimal("0"),
        "recent_sales": mine.select_related("customer").order_by("-created_at")[:20],
        "cash_value": InventorySale.CASH,
        "utang_value": InventorySale.UTANG,
    }
    return render(request, "sales.html", context)