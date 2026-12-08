from .reader import read_orders
from .report import write_summary
from .totals import sum_by_customer


def build_summary(order_path, output_path):
    """Read orders, total amounts by customer, and save the result."""
    orders = read_orders(order_path)
    totals = sum_by_customer(orders)
    write_summary(output_path, totals)
    return len(totals)
