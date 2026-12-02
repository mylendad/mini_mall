"""Минимальный стаб Catalog для кросс-сервисного checkout-сценария.

Отвечает на ``GET /api/v1/products/{id}`` активными продуктами с
фиксированными SKU (совпадают с stocked SKU инвентаря). Запускается как
подпроцесс с портом из аргумента командной строки.
"""

import sys
import uuid

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

SKU = "E2E-SKU"
SKU_2 = "E2E-SKU-2"
PRODUCT_ID = "6f1a1f0e-6c5e-4d61-9f5b-3f0f4e2a7b11"
PRODUCT_ID_2 = "7a2b2f1e-6c5e-4d61-9f5b-4a1f5e3b8c22"

PRODUCTS = {
    PRODUCT_ID: {"sku": SKU, "price": "100.00"},
    PRODUCT_ID_2: {"sku": SKU_2, "price": "50.00"},
}

app = FastAPI()


@app.get("/api/v1/products/{product_id}")
def get_product(product_id: uuid.UUID):
    product = PRODUCTS.get(str(product_id))
    if product is None:
        return JSONResponse(status_code=404, content={"detail": "not found"})
    return {
        "id": str(product_id),
        "sku": product["sku"],
        "price": product["price"],
        "currency": "RUB",
        "is_active": True,
        "name": "E2E product",
    }


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8199
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
