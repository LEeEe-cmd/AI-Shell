import unittest

from orders.totals import sum_by_customer


class TotalsTests(unittest.TestCase):
    def test_accumulates_multiple_orders_per_customer(self):
        orders = [('Lin', 1200), ('Chen', 900), ('Lin', 300)]
        self.assertEqual(sum_by_customer(orders), {'Lin': 1500, 'Chen': 900})
