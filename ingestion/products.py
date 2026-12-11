import csv
import io
import re
from decimal import Decimal, InvalidOperation

from .errors import IngestionError


MAX_CSV_ROWS = 5000
PRODUCT_COLUMNS = ("product_id", "name", "description", "category", "price", "stock")


def parse_product_csv(raw_content):
    try:
        text = raw_content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestionError("The CSV must be saved as UTF-8 text.") from exc

    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not reader.fieldnames:
            raise IngestionError("The CSV must include a header row.")
        headers = [header.strip().lower() if header else "" for header in reader.fieldnames]
        if len(headers) != len(set(headers)):
            raise IngestionError("The CSV contains duplicate column names.")
        missing = [column for column in PRODUCT_COLUMNS if column not in headers]
        if missing:
            raise IngestionError(f"Missing required CSV columns: {', '.join(missing)}.")

        reader.fieldnames = headers
        products = []
        seen_ids = set()
        for row_number, row in enumerate(reader, start=2):
            if row_number - 1 > MAX_CSV_ROWS:
                raise IngestionError(f"CSV files may contain at most {MAX_CSV_ROWS} product rows.")
            if row is None:
                continue
            if None in row:
                extra_values = row.pop(None)
                if any(value.strip() for value in extra_values if value):
                    raise IngestionError(f"CSV row {row_number} has more fields than the header.")
            if all(value is None or not value.strip() for value in row.values()):
                continue

            product = {}
            for column in PRODUCT_COLUMNS:
                value = row.get(column)
                if value is None or not value.strip():
                    raise IngestionError(f"CSV row {row_number} is missing {column}.")
                product[column] = value.strip()
            field_limits = {"product_id": 128, "name": 500, "description": 10000, "category": 128}
            for column, maximum_length in field_limits.items():
                if len(product[column]) > maximum_length:
                    raise IngestionError(
                        f"CSV row {row_number} {column} must be {maximum_length} characters or fewer."
                    )

            normalized_id = product["product_id"].casefold()
            if normalized_id in seen_ids:
                raise IngestionError(f"CSV row {row_number} repeats product_id {product['product_id']}.")
            seen_ids.add(normalized_id)

            try:
                if len(product["price"]) > 12:
                    raise IngestionError(f"CSV row {row_number} price is too large.")
                price = Decimal(product["price"])
            except InvalidOperation as exc:
                raise IngestionError(f"CSV row {row_number} has an invalid price.") from exc
            if not price.is_finite() or price < 0 or price > Decimal("999999999.99"):
                raise IngestionError(f"CSV row {row_number} price must be between 0 and 999999999.99.")
            if price.as_tuple().exponent < -2:
                raise IngestionError(f"CSV row {row_number} price may have at most 2 decimal places.")

            if not re.fullmatch(r"[0-9]+", product["stock"]):
                raise IngestionError(f"CSV row {row_number} stock must be a non-negative whole number.")
            if len(product["stock"]) > 19:
                raise IngestionError(f"CSV row {row_number} stock is too large.")
            stock = int(product["stock"])
            if stock > 9223372036854775807:
                raise IngestionError(f"CSV row {row_number} stock is too large.")

            product["price"] = format(price, ".2f")
            product["stock"] = stock
            products.append(product)
    except csv.Error as exc:
        raise IngestionError(f"The CSV could not be parsed: {exc}") from exc

    if not products:
        raise IngestionError("The CSV contains no product rows.")
    return products


def product_text(product):
    return "\n".join(
        (
            f"Product ID: {product['product_id']}",
            f"Name: {product['name']}",
            f"Description: {product['description']}",
            f"Category: {product['category']}",
            f"Price: {product['price']}",
            f"Stock: {product['stock']}",
        )
    )
