
def fetch_arnav_products():
    if not ARNAV_KEY:
        raise RuntimeError("Render me API_KEY missing hai.")

    response = requests.get(
        "https://arnavreseller.shop/api/v1/reseller",
        headers={
            "X-API-Key": ARNAV_KEY,
            "Accept": "application/json"
        },
        timeout=30
    )

    if response.status_code == 404:
        raise RuntimeError(
            "Arnav endpoint 404 de raha hai. "
            "API provider se correct products endpoint confirm karein."
        )

    response.raise_for_status()

    body = response.json()

    if body.get("success") is False:
        raise RuntimeError(str(body.get("message", "Arnav API error")))

    products = body.get("products")

    if not isinstance(products, list):
        raise RuntimeError("Arnav response me products list nahi mili.")

    return [p for p in products if isinstance(p, dict)]


def normalize_arnav_product(item):
    pid = str(item.get("pid") or item.get("id") or "").strip()
    name = str(item.get("product_name") or item.get("name") or "Arnav Product")

    plans = []

    for plan in item.get("durations", []):
        if not isinstance(plan, dict):
            continue

        label = plan.get("plan") or plan.get("duration") or "Plan"
        price = plan.get("reseller_price", plan.get("price", plan.get("base_price")))

        try:
            amount = Decimal(str(price))
            if amount > 0:
                plans.append({
                    "name": str(label),
                    "price": str(amount)
                })
        except (InvalidOperation, TypeError):
            continue

    return {
        "arnav_pid": pid,
        "name": name,
        "description": str(item.get("category") or ""),
        "plans": plans
    }
