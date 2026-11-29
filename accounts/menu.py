"""Server-side copy of the menu prices so order totals are never trusted from the client.

Mirrors beccaskitchen-ui/src/data/meals.ts. Replace with a Meal model once meals live in the DB.
"""
from decimal import Decimal

# Allergens mirror meals.ts (placeholder values there too: confirm with the kitchen before launch).
MENU = {
    1: {"name": "Sunny Sweet Potato", "price": Decimal("5.50"), "allergens": []},
    2: {"name": "Garden Pea & Mint", "price": Decimal("5.50"), "allergens": []},
    3: {"name": "Apple Cinnamon Oats", "price": Decimal("6.00"), "allergens": ["milk"]},
    4: {"name": "Harvest Chicken Bowl", "price": Decimal("7.00"), "allergens": []},
    5: {"name": "Little Lentil Stew", "price": Decimal("6.50"), "allergens": []},
    6: {"name": "Rainbow Soft Bites", "price": Decimal("7.00"), "allergens": ["egg"]},
}

FREE_DELIVERY_MINIMUM = Decimal("50.00")
DELIVERY_FEE = Decimal("5.00")
