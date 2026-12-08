"""Server-side copy of the menu prices so order totals are never trusted from the client.

Mirrors beccaskitchen-ui/src/data/meals.ts. Replace with a Meal model once meals live in the DB.
"""
from decimal import Decimal

# Allergens and min ages mirror meals.ts (placeholder values there too: confirm with the kitchen before launch).
MENU = {
    1: {"name": "Sunny Sweet Potato", "price": Decimal("8.00"), "allergens": [], "min_age_months": 6},
    2: {"name": "Garden Pea & Mint", "price": Decimal("8.00"), "allergens": [], "min_age_months": 6},
    3: {"name": "Apple Cinnamon Oats", "price": Decimal("8.50"), "allergens": ["milk"], "min_age_months": 8},
    4: {"name": "Harvest Chicken Bowl", "price": Decimal("9.50"), "allergens": [], "min_age_months": 9},
    5: {"name": "Little Lentil Stew", "price": Decimal("9.00"), "allergens": [], "min_age_months": 9},
    6: {"name": "Rainbow Soft Bites", "price": Decimal("9.50"), "allergens": ["egg"], "min_age_months": 10},
}

# Pickup is free and the default. Delivery is extra (mirrors src/data/fulfillment.ts):
DELIVERY_FEE = Decimal("7.00")              # one-time orders...
FREE_DELIVERY_MINIMUM = Decimal("60.00")    # ...free at or above this subtotal
PLAN_DELIVERY_FEE = Decimal("8.00")         # weekly plans: added to the weekly price
